# -*- coding: utf-8 -*-
"""SuperAutoStudy 客户端 —— 桌面窗口

启动本地服务（server.py），然后用系统自带的 Edge WebView2 打开一个
原生窗口（无地址栏、无浏览器外壳），看起来就是一个正经桌面程序。

用法：
    pythonw desktop.py      （无控制台，正常使用）
    python  desktop.py      （带控制台，排查问题用）

启动脚本用的是 pythonw，出错了什么都看不见 —— 所以这里把致命错误
弹成 Windows 消息框，而不是让它静默退出。
"""

import ctypes
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Windows 控制台/重定向默认 GBK，日志里出现「•」会抛 UnicodeEncodeError（BUG-001）
for _name in ("stdout", "stderr"):
    _f = getattr(sys, _name, None)
    if _f is not None:
        try:
            _f.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

# 模块级：本进程正在使用的 HTTP 服务实例。
# updater 在 OTA 重启前会主动 shutdown 它，让 3080 立刻释放 —— 这是
# 「更新后新实例起不来」那个竞态的治本手段（详见 updater.restart_client）。
HTTPD = None


def fatal(title, message):
    """弹一个系统消息框（不依赖 tkinter）。"""
    try:
        ctypes.windll.user32.MessageBoxW(None, str(message), str(title), 0x10)
    except Exception:
        pass
    try:
        if sys.stderr is not None:
            sys.stderr.write("{}: {}\n".format(title, message))
    except Exception:
        pass


def fallback_to_browser(port, reason):
    """窗口后端起不来时的退路：改用系统浏览器，本地服务继续跑。

    触发条件就是那句「窗口启动失败：failed to load ...Python.Runtime.dll」——
    pywebview 要靠 pythonnet 加载 .NET，机器上 .NET 版本不够、或者安装路径
    带中文导致路径传给 .NET 时乱码，都会走到这里。
    这时候数据库和后端其实已经正常启动了，没必要让用户白等一场。
    """
    import webbrowser

    url = "http://127.0.0.1:{}".format(port)
    tok = _read_token()
    if tok:
        url += "/?t=" + tok
    opened = False
    try:
        opened = bool(webbrowser.open(url))
    except Exception:
        opened = False

    msg = ("{}\n\n"
           "本地服务已经启动，界面可以直接用浏览器打开：\n"
           "    {}\n").format(reason, url)
    if not opened:
        msg += "\n浏览器没能自动打开，请手动把上面的地址复制到浏览器。\n"
    msg += ("\n点「确定」后程序会继续在后台运行。\n"
            "要退出请在界面里点「退出程序」（设置页最下面）。")
    fatal("SuperAutoStudy 窗口打不开（已改用浏览器）", msg)

    # 以前这里 while True: sleep(3600)，只能去任务管理器杀进程（BUG-009）。
    # 现在等 /api/exit 给的退出信号。
    try:
        import server as _svc
        _svc.EXIT.wait()
        try:
            _svc.shutdown_all()
        except Exception:
            pass
    except Exception:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass



def wait_port(port, timeout=12.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        with socket.socket() as s:
            s.settimeout(0.3)
            try:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    return True
            except OSError:
                pass
        time.sleep(0.15)
    return False


def probe_state(port, timeout=1.5):
    """端口上实例的 /api/state；连不上或不是 JSON 返回 None。"""
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:{}/api/state".format(port), timeout=timeout) as r:
            if not (200 <= r.status < 300):
                return None
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def http_ok(port, timeout=1.5):
    """端口上是否有一个「能正常应答」的本地服务。

    只探测 TCP 端口是不够的：OTA 更新重启时，旧实例的端口在退出前一直可连，
    但它已经不再服务了。真正请求一次接口才能区分「活着的实例」和「将死的僵尸」。
    """
    return probe_state(port, timeout) is not None


def _same_root(state):
    root = ((state or {}).get("services") or {}).get("root") or ""
    if not root:
        return False
    try:
        return os.path.normcase(os.path.abspath(root)) == os.path.normcase(os.path.abspath(ROOT))
    except Exception:
        return False


def _read_token():
    try:
        with open(os.path.join(BASE_DIR, ".local_token"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _rollback_if_update_broken():
    """上次 OTA 替换文件后新版本起不来：自动回滚到备份再试（BUG-010）。"""
    try:
        import updater as _upd
        j = _upd.read_journal(ROOT)
        if not j or j.get("phase") != "applying":
            return False
        backup = os.path.join(ROOT, j.get("backup") or "")
        ok = _upd.rollback_client(ROOT, backup)
        _upd.clear_journal(ROOT)
        return ok
    except Exception:
        return False


def main():
    global HTTPD

    try:
        import server as svc
    except Exception as exc:  # 依赖缺失 / 语法错误
        if _rollback_if_update_broken():
            import importlib
            importlib.invalidate_caches()
            try:
                import server as svc
            except Exception as exc2:
                fatal("SuperAutoStudy 启动失败",
                      "加载本地服务模块失败（已尝试回滚更新）：\n{}".format(exc2))
                return 1
        else:
            fatal("SuperAutoStudy 启动失败",
                  "加载本地服务模块失败：\n{}\n\n"
                  "请确认压缩包已完整解压（python 与 client 目录都在）。".format(exc))
            return 1

    port = svc.CLIENT_PORT
    httpd = None

    reuse = False
    state = None
    if wait_port(port, timeout=0.4):
        # 端口上有服务。但 OTA 更新重启时，它可能是「正在退出」的旧实例
        # （updater 先拉起新客户端，自己稍后才 os._exit）。所以不能看一眼就复用：
        # 连续做 HTTP 健康检查，只有自始至终都能正常应答，才认定真有实例在跑；
        # 中途失去响应就说明是僵尸，由本进程接管服务，否则 3080 会彻底没人监听。
        for _ in range(4):                     # 约 6 秒
            time.sleep(1.5)
            state = probe_state(port, 1.5)
            if state is None:
                break
        else:
            reuse = True

    if reuse:
        # 3080 上可能是另一个安装目录的旧版本在跑（BUG-003）。以前直接复用，
        # 用户以为开的是新版本，其实请求全被旧版本接走了。
        if not _same_root(state):
            other = ((state or {}).get("services") or {}).get("root") or "未知"
            fatal("SuperAutoStudy 已在别处运行",
                  "本地端口 {} 被另一个 SuperAutoStudy 实例占用：\n{}\n\n"
                  "当前目录：{}\n\n"
                  "请先关闭那个实例（或结束它的 pythonw.exe）再启动本程序。"
                  .format(port, other, ROOT))
            return 1
        # 同一个目录的实例在跑（比如 OTA 重启中）：复用没问题

    if not reuse:
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), svc.Handler)
        except OSError as exc:
            fatal("SuperAutoStudy 启动失败",
                  "本地端口 {} 被占用，且不像是本程序的服务：\n{}".format(port, exc))
            return 1
        HTTPD = httpd
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        # 防休眠和引擎都不在 server.main() 里启动（desktop 自建 HTTPServer）
        try:
            if not svc._KEEP_AWAKE.get("active") and svc._KEEP_AWAKE.get("supported"):
                svc.start_keep_awake_thread()
        except Exception as _e:
            print("[desktop] 防休眠启动失败: {}".format(_e))
        # 打开客户端只初始化，不自动开刷。由用户在界面点「启动引擎」开始，
        # 避免一打开就跑 retry 到上限 / 课程名失效的任务反复报错。
        if not wait_port(port):
            fatal("SuperAutoStudy 启动失败", "本地服务没能起来（端口 {}）。".format(port))
            return 1

    # 服务已经正常起来：把上次更新的日志清掉，表示新版本可用（BUG-010）
    try:
        import updater as _upd
        if _upd.read_journal(ROOT):
            _upd.clear_journal(ROOT)
    except Exception:
        pass
    # 定时检查更新（和 server.main 一样，桌面入口自建服务时也得启）
    try:
        svc.start_auto_update_check()
    except Exception as _ue:
        print("[desktop] 自动检查更新启动失败: {}".format(_ue))

    try:
        import webview
    except Exception as exc:
        fallback_to_browser(port, "缺少 WebView2 运行环境，无法打开窗口：\n{}".format(exc))
        return 0

    url = "http://127.0.0.1:{}".format(port)
    tok = _read_token()
    if tok:
        url += "/?t=" + tok
    webview.create_window(
        "SuperAutoStudy",
        url,
        width=1380, height=900,
        min_size=(1024, 680),
        background_color="#0E1116",
        text_select=True,
    )
    try:
        webview.start()
    except Exception as exc:
        fallback_to_browser(port, "窗口启动失败：\n{}".format(exc))
        return 0
    finally:
        if httpd is not None:
            httpd.shutdown()
        try:
            import server as _svc
            _svc.shutdown_all()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
