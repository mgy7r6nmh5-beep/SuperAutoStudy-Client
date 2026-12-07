# -*- coding: utf-8 -*-
"""验证码识别组件（OCR）按需下载安装。

组件不随主包分发（onnxruntime+numpy+PIL+模型约 42MB），
用户需要时从 GitHub Releases 下载，官方源慢就走镜像。

安装后布局：
    client/ocr_mini.py, client/_ocr_charset.py, client/_ocr_model.onnx
    python/Lib/site-packages/{onnxruntime,numpy,PIL,...}
"""

import hashlib
import os
import shutil
import tempfile
import threading
import urllib.request
import zipfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
SITE_PACKAGES = os.path.join(ROOT, "python", "Lib", "site-packages")

# 组件文件名与校验值（发版时同步）
OCR_ASSET = "SuperAutoStudy-ocr-1.0.23.zip"
OCR_SHA256 = "098a0d349936c85bc9e5261bb0ef4029c318e53988d0762fa59fa1db0717027e"
RELEASE_TAG = "v1.0.23"
REPO = "mgy7r6nmh5-beep/SuperAutoStudy-Client"

MIRRORS = ("https://ghfast.top/", "https://gh-proxy.com/")
USER_AGENT = "SuperAutoStudy-OCR/1.0"

_state = {"installing": False, "phase": "", "progress": 0, "error": None, "done": False}
_lock = threading.Lock()


def is_installed():
    """检测 OCR 组件是否可用（代码 + 模型 + 运行时都在）。"""
    try:
        for fn in ("ocr_mini.py", "_ocr_charset.py", "_ocr_model.onnx"):
            if not os.path.exists(os.path.join(BASE_DIR, fn)):
                return False
        if not os.path.exists(os.path.join(SITE_PACKAGES, "onnxruntime")):
            return False
        return True
    except Exception:
        return False


def status():
    with _lock:
        st = dict(_state)
    st["available"] = is_installed()
    st["asset"] = OCR_ASSET
    st["size_mb"] = 42
    return st


def _urls():
    direct = "https://github.com/{}/releases/download/{}/{}".format(REPO, RELEASE_TAG, OCR_ASSET)
    # 镜像放前面：国内直连 github.com 拉 release 资产十次有九次读超时，
    # 排第一只是白等 30 秒。直链留最后当兜底（海外网络反而它最快）。
    out = [m.rstrip("/") + "/" + direct for m in MIRRORS]
    out.append(direct)
    return out


def _download(url, dest, progress_cb=None, timeout=30):
    """下载到 dest.part 再原子改名，边下边算 sha256。"""
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "application/octet-stream"})
    h = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress_cb:
                progress_cb(done, total)
    digest = h.hexdigest()
    if OCR_SHA256 and digest.lower() != OCR_SHA256.lower():
        os.remove(tmp)
        raise RuntimeError("校验失败：期望 {} 实际 {}".format(OCR_SHA256[:12], digest[:12]))
    os.replace(tmp, dest)


def _install_zip(zip_path, log=print):
    """解压到目标位置：根目录三文件→client/，site-packages/→python/Lib/site-packages。"""
    with zipfile.ZipFile(zip_path) as z:
        names = z.namelist()
        # 防路径穿越
        for n in names:
            if n.startswith("/") or ".." in n.replace("\\", "/").split("/"):
                raise RuntimeError("压缩包含非法路径: " + n)
        os.makedirs(SITE_PACKAGES, exist_ok=True)
        for n in names:
            if n.endswith("/"):
                continue
            if n.startswith("site-packages/"):
                rel = n[len("site-packages/"):]
                dst = os.path.join(SITE_PACKAGES, rel.replace("/", os.sep))
            else:
                dst = os.path.join(BASE_DIR, n.replace("/", os.sep))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(n) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
    log("OCR 组件解压完成")


def install_async(log=print):
    """后台安装。重复调用返回 False。"""
    with _lock:
        if _state["installing"]:
            return False
        _state.update(installing=True, phase="准备", progress=0, error=None, done=False)

    def _run():
        tmpdir = tempfile.mkdtemp(prefix="sas_ocr_")
        try:
            zip_path = os.path.join(tmpdir, "ocr.zip")
            last = None
            for i, url in enumerate(_urls(), 1):
                host = url.split("//", 1)[-1].split("/", 1)[0]
                with _lock:
                    _state["phase"] = "下载 {}/{} {}".format(i, len(_urls()), host)
                log("OCR 下载源 {}/{}: {}".format(i, len(_urls()), host))

                def _prog(done, total):
                    with _lock:
                        _state["progress"] = int(done * 100 / total) if total else 0
                try:
                    _download(url, zip_path, _prog)
                    last = None
                    break
                except Exception as e:
                    last = e
                    log("  {} 失败: {}".format(host, e))
                    try:
                        os.remove(zip_path + ".part")
                    except OSError:
                        pass
            if last is not None:
                raise RuntimeError("所有下载源都失败: {}".format(last))
            with _lock:
                _state["phase"] = "解压安装"
                _state["progress"] = 95
            _install_zip(zip_path, log)
            with _lock:
                _state.update(installing=False, phase="完成", progress=100, done=True)
            log("验证码识别组件安装成功")
        except Exception as e:
            with _lock:
                _state.update(installing=False, phase="失败", error=str(e))
            log("OCR 安装失败: {}".format(e))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    threading.Thread(target=_run, daemon=True, name="ocr-install").start()
    return True
