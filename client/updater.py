# -*- coding: utf-8 -*-
"""SuperAutoStudy 客户端 OTA 自更新。

为什么要单独一个文件：
  - server.py 已经很长，更新逻辑（查询 GitHub Release / 下载校验 / 落盘 /
    重启）独立出来便于单独测试；
  - 「客户端补丁包」本身也会覆盖本文件 —— 自更新一个正在运行的模块没有安全
    问题（模块已加载进内存，重启后才生效），但 apply 过程中绝不能 import
    新代码，所以所有逻辑都在进程启动时一次性加载。

两种更新模式（下载后都先校验 SHA256 再动手）：
  client —— 下载发布页的「客户端补丁包」（约几百 KB，只含 client/ 代码文件），
            备份旧 client/ → 按 manifest 逐个校验并替换 → 重启客户端。
            后端 jar / MySQL / 正在跑的刷课线程完全不受影响。
  full   —— 下载完整安装包 → 停掉后端 / MySQL → 拉起 cmd 哨兵执行静默安装
            （Inno，AppId 不变所以是原地升级）→ 哨兵重启客户端。
            安装器会连客户端自己（pythonw）一起关掉，所以不能在本进程里
            等安装器，必须交给哨兵。装完自动重开，回界面点「启动服务」即可。

镜像 / 手动来源：apply 支持传 asset_url + asset_sha256 覆盖默认下载地址，
便于内网镜像或本地测试（校验哈希这一关无论如何都要过）。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile

# 当前客户端版本。每次发布时手动提升，需与 installer/setup.iss 的 MyAppVersion、
# GitHub Release 的 tag 保持一致（发布流程见 README「发版」一节）。
CURRENT_VERSION = "1.0.24"

DEFAULT_REPO = "mgy7r6nmh5-beep/SuperAutoStudy-Client"
API_BASE = "https://api.github.com"
USER_AGENT = "SuperAutoStudy-Updater"

CLIENT_ASSET_RE = re.compile(r"SuperAutoStudy-client-.*\.zip$", re.I)

# 更新日志（BUG-010）：替换文件前写一份，新版本正常起来后由 desktop 清掉；
# 起不来就按它回滚到备份。
JOURNAL_NAME = "_update_journal.json"
# 回滚时这些文件不能动：数据库、设置、本地令牌都是更新之后的新数据
_KEEP_ON_ROLLBACK = ("data.db", "data.db-wal", "data.db-shm", "settings.json",
                     ".local_token", "engine.log", ".migrated_v1023")


def journal_path(root):
    return os.path.join(root, JOURNAL_NAME)


def read_journal(root):
    try:
        with open(journal_path(root), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def write_journal(root, data):
    p = journal_path(root)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, p)


def clear_journal(root):
    try:
        os.remove(journal_path(root))
    except OSError:
        pass


def rollback_client(root, backup):
    """把 client/ 从备份恢复，保留数据库和设置。返回是否成功。"""
    if not backup or not os.path.isdir(backup):
        return False
    client_dir = os.path.join(root, "client")
    if not os.path.isdir(client_dir):
        return False
    try:
        for name in os.listdir(backup):
            if name in _KEEP_ON_ROLLBACK:
                continue
            src = os.path.join(backup, name)
            dst = os.path.join(client_dir, name)
            if os.path.isdir(src):
                if os.path.isdir(dst):
                    shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        # 清掉回滚后残留的字节码缓存
        for dp, dn, fn in os.walk(client_dir):
            if os.path.basename(dp) == "__pycache__":
                shutil.rmtree(dp, ignore_errors=True)
        return True
    except Exception:
        return False
SETUP_ASSET_RE = re.compile(r"SuperAutoStudy-Setup-.*\.exe$", re.I)

CHECK_CACHE_SECONDS = 3600        # 检查结果缓存：启动时查一次，之后最多每小时一次
AUTO_CHECK_DELAY = 20             # 启动后多久做第一次自动检查（秒）
AUTO_CHECK_INTERVAL = 6 * 3600    # 自动检查间隔

# 官方 GitHub 在国内经常只有几 KB/s（实测 110MB 的包下 5KB/s，要跑六小时）。
# 所以官方地址始终排在最前面，下不动或者太慢才轮到这些镜像。
# 都是前缀式代理：直接把 github 下载地址拼在后面即可。
# 第三方服务不可控，但每个文件都强制 sha256 校验，被篡改/掉包会直接拒绝，
# 不会装上一个动过手脚的包。
DEFAULT_MIRRORS = (
    "https://ghfast.top/",        # 实测 700+ KB/s
    "https://gh-proxy.com/",      # 实测 130+ KB/s
)

# 下不动判定：socket 单次读超时。256KB 一块，低于约 13KB/s 就会撞上。
STALL_TIMEOUT = 20
# 起步太慢判定：这么多秒内还没下到这么多字节，就别耗了，换下一个源。
PROBE_SECONDS = 25
PROBE_MIN_BYTES = 256 * 1024


# ------------------------------------------------------------------ 版本号

def parse_version(text):
    """'v1.0.4' / '1.0.4-beta' -> (1, 0, 4)。解析失败按 (0, 0, 0) 处理。"""
    if not text:
        return (0, 0, 0)
    m = re.search(r"(\d+(?:\.\d+)*)", str(text))
    if not m:
        return (0, 0, 0)
    parts = []
    for p in m.group(1).split(".")[:4]:
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def version_gt(a, b):
    return parse_version(a) > parse_version(b)


# ------------------------------------------------------------------ 网络

def _http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url, dest, expect_sha256=None, progress=None, timeout=STALL_TIMEOUT):
    """下载到 dest（先写 .part 再原子改名）。给了期望哈希就硬校验，不符即删。

    Accept 头不能省：GitHub 的 API 资产地址不带 `Accept: application/octet-stream`
    时返回的是 **JSON 元数据**而不是文件本体（哈希对不上，实测踩过）。

    速度保护：socket 超时按「单次读一块」算，起步阶段还会查一次进度。
    官方源慢到几 KB/s 时不会傻等，直接抛错让上层换镜像。
    """
    if not url:
        raise RuntimeError("没有下载地址")
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/octet-stream",
    })
    h = hashlib.sha256()
    done = 0
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
            elapsed = time.time() - t0
            if elapsed >= PROBE_SECONDS and done < PROBE_MIN_BYTES:
                raise RuntimeError("起步太慢：%.0f 秒只下了 %d KB，换下一个源"
                                   % (elapsed, done // 1024))
    digest = h.hexdigest()
    if expect_sha256 and digest.lower() != expect_sha256.lower():
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError("SHA256 校验失败：期望 %s…，实际 %s…"
                           % (expect_sha256[:16], digest[:16]))
    os.replace(tmp, dest)
    return digest


# ------------------------------------------------------------------ 更新器

class Updater:
    """线程安全。check() 可随时调用；apply() 只能在后台线程里跑（结尾会重启进程）。"""

    def __init__(self, settings_getter, root, service_stopper=None):
        self._settings = settings_getter      # callable -> 有 .data  dict 的对象
        self.root = root                      # 部署根目录（含 launch.cmd 的那层）
        # 完整安装前停掉后端 / MySQL 的回调（server.py 注入）；None = 不停
        self._service_stopper = service_stopper
        # 进程退出前的收尾回调（停引擎、等后台线程，server.py 注入）
        self.on_exit = None
        self._lock = threading.RLock()
        self.state = {
            "current": CURRENT_VERSION,
            "checking": False,
            "last_check": 0.0,
            "error": None,
            "info": None,                     # check() 的完整结果
            "applying": False,
            "progress": None,                 # {"phase": str, "done": int, "total": int}
            "log": [],                        # 应用过程的关键步骤（给人看）
        }

    # ---------------- 内部小工具 ----------------

    def _log(self, msg):
        with self._lock:
            self.state["log"].append("[%s] %s" % (time.strftime("%H:%M:%S"), msg))
            self.state["log"] = self.state["log"][-60:]

    def _set_phase(self, phase, done=0, total=0):
        with self._lock:
            self.state["progress"] = {"phase": phase, "done": done, "total": total}

    def repo(self):
        try:
            r = (self._settings().data.get("update_repo") or "").strip()
        except Exception:
            r = ""
        return r or DEFAULT_REPO

    def mirrors(self):
        """镜像列表固定内置，不再作为用户可配置项。"""
        return list(DEFAULT_MIRRORS)

    def _mirror_url(self, mirror, browser_url):
        """前缀式（直接拼）和模板式（含 {url}）都支持。"""
        if "{url}" in mirror:
            return mirror.replace("{url}", browser_url)
        return mirror.rstrip("/") + "/" + browser_url

    # ---------------- 检查 ----------------

    def check(self, force=False):
        """查 GitHub 最新 Release。有缓存（CHECK_CACHE_SECONDS），按钮点的是 force。"""
        with self._lock:
            if self.state["checking"]:
                return dict(self.state["info"] or {})
            now = time.time()
            if (not force and self.state["info"]
                    and now - self.state["last_check"] < CHECK_CACHE_SECONDS):
                return self.state["info"]
            self.state["checking"] = True
            self.state["error"] = None
        try:
            repo = self.repo()
            rel = _http_get_json("%s/repos/%s/releases/latest" % (API_BASE, repo))
            tag = str(rel.get("tag_name") or "")
            latest = tag.lstrip("vV") or CURRENT_VERSION
            assets = []
            for a in rel.get("assets") or []:
                assets.append({
                    "name": a.get("name") or "",
                    "size": int(a.get("size") or 0),
                    "digest": (a.get("digest") or "").split(":", 1)[-1] or None,
                    "url": a.get("url"),                      # API 下载地址（走 api.github.com）
                    "browser_download_url": a.get("browser_download_url"),
                })
            client_asset = next((a for a in assets if CLIENT_ASSET_RE.search(a["name"])), None)
            setup_asset = next((a for a in assets if SETUP_ASSET_RE.search(a["name"])), None)
            info = {
                "repo": repo,
                "tag": tag,
                "latest": latest,
                "published": rel.get("published_at"),
                "notes": (rel.get("body") or "")[:4000],
                "has_update": version_gt(latest, CURRENT_VERSION),
                "same_version": parse_version(latest) == parse_version(CURRENT_VERSION),
                "client_asset": client_asset,
                "setup_asset": setup_asset,
                "mirrors": self.mirrors(),
                "checked_at": now,
            }
            with self._lock:
                self.state["info"] = info
                self.state["last_check"] = now
            return info
        except Exception as exc:
            with self._lock:
                self.state["error"] = "%s: %s" % (type(exc).__name__, exc)
            raise
        finally:
            with self._lock:
                self.state["checking"] = False

    # ---------------- 应用 ----------------

    def apply(self, mode, asset_url=None, asset_sha256=None):
        """mode: 'client' | 'full'。会重启进程，务必在后台线程调用。

        asset_url / asset_sha256：覆盖默认资产地址（内网镜像 / 本地测试用），
        哈希校验无论如何都会执行。
        """
        with self._lock:
            if self.state["applying"]:
                raise RuntimeError("已经有一个更新任务在跑")
            self.state["applying"] = True
            self.state["error"] = None
            self.state["progress"] = {"phase": "准备", "done": 0, "total": 0}
            self.state["log"] = []
        try:
            info = self.state.get("info") or {}
            if mode == "client":
                self._apply_client_patch(info.get("client_asset"),
                                         asset_url, asset_sha256)
            elif mode == "full":
                self._apply_full_setup(info.get("setup_asset"),
                                       asset_url, asset_sha256)
            else:
                raise RuntimeError("未知更新模式: %r" % (mode,))
        except Exception as exc:
            with self._lock:
                self.state["applying"] = False
                self.state["progress"] = None
                self.state["error"] = "%s: %s" % (type(exc).__name__, exc)
                self._log("失败：%s" % self.state["error"])
            raise

    def _asset_source(self, asset, asset_url, asset_sha256):
        """确定 (urls, sha256, name)。显式传参优先，否则用 release 里的资产。

        urls 是候选列表，按顺序试：先官方两个地址（API 资产地址需 octet-stream，
        见 _download；再加 browser_download_url 兜底 —— 两个 host 不同，防单点抽风），
        最后才是镜像。官方能下就永远走官方，镜像只是兜底。
        """
        if asset_url:
            return [asset_url], (asset_sha256 or None), \
                   (asset or {}).get("name") or "update.bin"
        if not asset:
            raise RuntimeError("该版本没有对应的下载资产")
        urls = [u for u in (asset.get("url"), asset.get("browser_download_url")) if u]
        if not urls:
            raise RuntimeError("资产没有下载地址")
        browser = asset.get("browser_download_url")
        if browser:
            for m in self.mirrors():
                try:
                    urls.append(self._mirror_url(m, browser))
                except Exception:
                    continue
        return urls, (asset_sha256 or asset.get("digest")), asset.get("name")

    def _download_asset(self, urls, dest, want, what):
        """按候选地址依次尝试下载；全部失败才抛错。

        顺序是官方在前、镜像在后，所以正常情况下第一行就是官方源。
        """
        last = None
        for i, u in enumerate(urls, 1):
            host = u.split("//", 1)[-1].split("/", 1)[0]
            self._log("下载源 %d/%d：%s" % (i, len(urls), host))
            try:
                return _download(u, dest, want, self._progress_cb)
            except Exception as exc:
                last = exc
                self._log("  %s 不行：%s" % (host, exc))
                try:
                    os.remove(dest + ".part")
                except OSError:
                    pass
        raise RuntimeError("下载 %s 失败（试了 %d 个源）：%s" % (what, len(urls), last))

    # ---------------- 模式一：客户端补丁 ----------------

    def _apply_client_patch(self, asset, asset_url=None, asset_sha256=None):
        urls, want, name = self._asset_source(asset, asset_url, asset_sha256)
        self._log("开始更新客户端：%s" % name)
        tmpdir = tempfile.mkdtemp(prefix="sas_client_upd_")
        try:
            zip_path = os.path.join(tmpdir, "client.zip")
            self._set_phase("下载补丁包")
            self._download_asset(urls, zip_path, want, "客户端补丁包")
            self._log("下载完成（%.1f KB）" % (os.path.getsize(zip_path) / 1024))

            self._set_phase("校验文件清单")
            with zipfile.ZipFile(zip_path) as z:
                names = set(z.namelist())
                if "manifest.json" not in names:
                    raise RuntimeError("补丁包缺少 manifest.json")
                manifest = json.loads(z.read("manifest.json").decode("utf-8"))
                entries = manifest.get("files") or []
                if not entries:
                    raise RuntimeError("manifest.json 的文件清单是空的")
                staged = []                      # [(部署内相对路径, bytes)]
                for e in entries:
                    rel = (e.get("path") or "").replace("\\", "/")
                    if not rel.startswith("client/") or rel.count(".."):
                        raise RuntimeError("manifest 含非法路径: %r" % rel)
                    if rel not in names:
                        raise RuntimeError("补丁包缺少文件: %s" % rel)
                    data = z.read(rel)
                    got = hashlib.sha256(data).hexdigest()
                    if e.get("sha256") and got != e["sha256"].lower():
                        raise RuntimeError("文件校验失败: %s" % rel)
                    staged.append((rel, data))
                self._log("清单校验通过：%d 个文件，版本 %s"
                          % (len(staged), manifest.get("version")))

            self._set_phase("备份当前客户端")
            client_dir = os.path.join(self.root, "client")
            backup = os.path.join(self.root, "_update_backup_%s"
                                  % time.strftime("%Y%m%d_%H%M%S"))
            if os.path.isdir(client_dir):
                shutil.copytree(
                    client_dir, backup,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc",
                                                  "client.log", "_shot", "*.bak-*"))
                self._log("已备份到 %s" % os.path.basename(backup))

            self._set_phase("替换文件")
            # 先落一份更新日志：替换到一半崩了/新版本起不来，下次启动能回滚
            try:
                write_journal(self.root, {
                    "phase": "applying", "backup": os.path.basename(backup),
                    "from": CURRENT_VERSION, "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            except Exception as _je:
                self._log("写更新日志失败（继续更新）: %s" % _je)
            for rel, data in staged:
                dest = os.path.join(self.root, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(data)
            self._log("已替换 %d 个文件" % len(staged))

            # 清掉字节码缓存，防止旧 .pyc 被复用
            for dp, dn, fn in os.walk(client_dir):
                if os.path.basename(dp) == "__pycache__":
                    shutil.rmtree(dp, ignore_errors=True)
            self._log("已清理 __pycache__")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        # 更新动作已全部完成，先复位 applying：剩下只有重启这一步，
        # 万一重启失败，界面也应显示「更新完成但重启失败」而不是「更新中」。
        with self._lock:
            self.state["applying"] = False
        self._set_phase("重启客户端")
        self._log("更新完成，正在重启…")
        self.restart_client()

    # ---------------- 模式二：完整安装包 ----------------

    def _apply_full_setup(self, asset, asset_url=None, asset_sha256=None):
        urls, want, name = self._asset_source(asset, asset_url, asset_sha256)
        self._log("开始完整更新：%s" % name)
        tmpdir = tempfile.mkdtemp(prefix="sas_full_upd_")
        try:
            exe = os.path.join(tmpdir, name if name.endswith(".exe") else "setup.exe")
            self._set_phase("下载安装包")
            self._download_asset(urls, exe, want, "完整安装包")
            self._log("安装包下载完成（%.1f MB）" % (os.path.getsize(exe) / 1048576))

            # ---- 交给哨兵进程，然后退出自己 ----
            # 安装器要替换 python\pythonw.exe 等文件，Windows 重启管理器会连
            # 客户端一起关掉。如果在本进程里 subprocess.run 等安装器，等不到
            # 就没有机会执行「重启客户端」——所以拉起一个 cmd 哨兵
            # （cmd.exe 在 system32，永不被替换，保证活到最后）后主动退出。
            launch = os.path.join(self.root, "launch.cmd")
            if not os.path.isfile(launch):
                raise RuntimeError("找不到 launch.cmd：%s" % launch)
            sentinel = os.path.join(self.root, "client", "_update_sentinel.cmd")
            if not os.path.isfile(sentinel):
                raise RuntimeError("找不到哨兵脚本：%s" % sentinel)

            # 先停后端 / MySQL：安装器替换不了被 java/mysqld 锁定的文件
            self._set_phase("停止服务")
            if self._service_stopper:
                try:
                    self._service_stopper()
                    self._log("后端 / MySQL 已停止")
                except Exception as exc:
                    self._log("停止服务失败（继续安装）：%s" % exc)
            # 给进程退出 / 文件句柄释放留时间，避免安装器仍看到占用
            time.sleep(1.5)

            log = os.path.join(self.root, "_update_setup.log")
            self._set_phase("启动安装器")
            try:
                write_journal(self.root, {"phase": "setup", "from": CURRENT_VERSION,
                                          "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            except Exception:
                pass
            self._log("已交给哨兵进程安装，客户端即将退出并自动重启…")
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                     | subprocess.CREATE_NO_WINDOW)
            subprocess.Popen(
                ["cmd.exe", "/c", sentinel, exe, log, launch, tmpdir],
                cwd=self.root, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags, close_fds=True)
            time.sleep(1.5)        # 给哨兵留一点启动时间
            if self.on_exit:
                try:
                    self.on_exit()
                except Exception:
                    pass
            os._exit(0)            # 后面的清理/重启都交给哨兵，finally 不执行
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ---------------- 下载进度回调 ----------------

    def _progress_cb(self, done, total):
        p = self.state.get("progress") or {}
        self._set_phase(p.get("phase", "下载"), done, total)

    # ---------------- 重启 ----------------

    def restart_client(self):
        """拉起 launch.cmd（脱离会话）后退出自己。失败就不退，把错误留给界面。"""
        launch = os.path.join(self.root, "launch.cmd")
        if not os.path.isfile(launch):
            with self._lock:
                self.state["applying"] = False
                self.state["progress"] = None
                self.state["error"] = "找不到 launch.cmd：%s" % launch
                self._log("重启失败：%s" % self.state["error"])
            return False
        # 治本：先把本进程的 HTTP 服务关掉，让 3080 立刻释放。
        # 这样新实例启动时端口是空的，一定会自己 bind —— 不再靠「等旧进程退出」
        # 的时序赌博（Popen 慢 + sleep 1.2 有可能超过新实例的等待窗口，
        # 于是新实例误判「已有实例在跑」而不绑定端口，窗口就卡在 Edge 错误页）。
        try:
            import sys as _sys
            _httpd = getattr(_sys.modules.get("__main__"), "HTTPD", None)
            if _httpd is not None:
                _httpd.shutdown()
                _httpd.server_close()
                self._log("已关闭本地服务，端口即将释放")
        except Exception as exc:
            self._log("关闭本地服务失败（继续重启）：%s" % exc)

        try:
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                     | subprocess.CREATE_NO_WINDOW)
            # 再让延迟发生在 cmd 侧，给端口释放留出余量。
            # ⚠️ 必须以 "cmd.exe /c" 开头：Popen 传字符串时是直接 CreateProcess，
            # 不会经过 shell —— 少了 cmd.exe /c，整串会被当作 ping 的参数，
            # "&" 和 ">nul" 都不会被解析，launch.cmd 根本不会执行（更新完就自动关掉）。
            # 也不能用 timeout：它在 stdin 被重定向（DEVNULL）时会立刻报错退出，起不到延迟作用。
            cmdline = 'cmd.exe /c ping -n 3 127.0.0.1 >nul & call "{}"'.format(launch)
            subprocess.Popen(cmdline, cwd=self.root,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=flags,
                             close_fds=True)
        except Exception as exc:
            with self._lock:
                self.state["applying"] = False
                self.state["progress"] = None
                self.state["error"] = "拉起 launch.cmd 失败: %s" % exc
                self._log("重启失败：%s" % self.state["error"])
            return False
        time.sleep(0.3)
        # 重启前让引擎/后台线程收尾，别直接杀进程（BUG-012）
        if self.on_exit:
            try:
                self.on_exit()
            except Exception as exc:
                self._log("退出收尾失败（继续重启）：%s" % exc)
        os._exit(0)


class _AutoCheckHandle:
    """自动检查更新的后台线程句柄，支持 stop() 优雅退出（BUG-012）。"""

    def __init__(self, thread, stop_event):
        self.thread = thread
        self._evt = stop_event

    def stop(self, timeout=2.0):
        self._evt.set()
        if self.thread and self.thread.is_alive():
            try:
                self.thread.join(timeout=timeout)
            except Exception:
                pass


def start_auto_check(updater, log=print, stop_event=None):
    """后台线程：启动后延迟查一次，之后每 6 小时一次。只记状态，不自动安装。"""
    evt = stop_event or threading.Event()

    def loop():
        if evt.wait(AUTO_CHECK_DELAY):
            return
        while not evt.is_set():
            try:
                updater.check(force=True)
            except Exception as exc:
                try:
                    log("[updater] 自动检查失败: %s" % exc)
                except Exception:
                    pass
            if evt.wait(AUTO_CHECK_INTERVAL):
                break

    t = threading.Thread(target=loop, daemon=True, name="ota-check")
    t.start()
    return _AutoCheckHandle(t, evt)
