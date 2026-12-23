# -*- coding: utf-8 -*-
"""SuperAutoStudy 本地服务 —— Python 单体版。

不再依赖 MySQL / Java / RabbitMQ。所有刷课逻辑在 engine.py + engine_v2.py，
答题在 quiz_service.py，数据存 SQLite（client/data.db）。

本文件只负责：
- 静态托管 client/web/
- 提供 /api/* 给前端（状态、任务点、课程、答题、设置、OTA）
- 防休眠
"""

import ctypes
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
WEB_DIR = os.path.join(BASE_DIR, "web")
CLIENT_PORT = 3080
SETTINGS_PATH = os.path.join(BASE_DIR, "settings.json")
UPDATE_DIR = os.path.join(ROOT, "_update")
LOG_PATH = os.path.join(BASE_DIR, "engine.log")
TOKEN_PATH = os.path.join(BASE_DIR, ".local_token")


def _force_utf8_stdio():
    """Windows 控制台默认 GBK，日志里出现「•」这类字符时 print 会抛
    UnicodeEncodeError，异常顺着 log 回调把刷课任务直接打断。统一改成 UTF-8。"""
    for name in ("stdout", "stderr"):
        f = getattr(sys, name, None)
        if f is None:
            continue
        try:
            f.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_force_utf8_stdio()

# 本地接口令牌：写接口必须带上，防止本机其他程序/网页随便调登录、改配置。
# 写一份到 client/.local_token，桌面端拿它拼启动 URL。
# 注意要沿用已有令牌：OTA 重启时新进程会先 import server，如果这里重新生成，
# 正在退出的旧实例内存里还是旧令牌，文件却是新的，桌面端拿到的就对不上。
def _load_or_create_token():
    try:
        with open(TOKEN_PATH, encoding="utf-8") as f:
            t = f.read().strip()
        if len(t) >= 16:
            return t
    except Exception:
        pass
    t = secrets.token_hex(16)
    try:
        with open(TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(t)
    except Exception:
        pass
    return t


LOCAL_TOKEN = _load_or_create_token()

# 桌面端回退到浏览器模式时靠它等待退出
EXIT = threading.Event()
# 进程级退出信号：后台线程都盯着它，正常退出时能收尾（BUG-012）
SHUTDOWN = threading.Event()
_THREADS = []
_THREADS_LOCK = threading.Lock()
_AUTO_CHECK = {"handle": None}

# ---- 导入本地模块
import engine
import engine_v2
import quiz_service
import migration
import ocr_installer
import self_heal

STORE = engine.Store(os.path.join(BASE_DIR, "data.db"))
# 账号密码不再落库，启动时把旧版本存下的明文清掉（BUG-007）
try:
    STORE.purge_passwords()
except Exception as _pe:
    pass


def _log(msg):
    line = "{} {}".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    # 日志本身绝不能抛异常：以前 print 在 GBK 控制台遇到「•」直接炸，
    # 任务跟着挂掉（BUG-001）
    try:
        print("[server] " + msg, flush=True)
    except Exception:
        pass
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _api_err(stage, e):
    """统一接口错误：带 error_type / stage，并把完整堆栈写日志（BUG-013）。"""
    _log("接口 {} 异常: {}\n{}".format(stage, e, traceback.format_exc()))
    return {"ok": False, "code": 500, "error": str(e),
            "error_type": type(e).__name__, "stage": stage}


def _spawn(name, fn):
    """后台线程统一入口：异常必须落到日志里，不能静默死掉（BUG-004）。"""
    def _run():
        try:
            fn()
        except Exception:
            _log("后台线程 {} 异常:\n{}".format(name, traceback.format_exc()))
    t = threading.Thread(target=_run, daemon=True, name=name)
    with _THREADS_LOCK:
        _THREADS.append(t)
    t.start()
    return t


def shutdown_all():
    """按顺序收尾：停引擎 → 停后台线程 → 清防休眠（BUG-012）。

    /api/exit、窗口关闭、更新重启都走这里，避免进程被直接杀掉导致
    SQLite 写入中断或更新文件只替换一半。
    """
    SHUTDOWN.set()
    try:
        ENGINE.stop()
    except Exception as e:
        _log("停止引擎失败: {}".format(e))
    try:
        HEALER.stop()
    except Exception as e:
        _log("停止自愈线程失败: {}".format(e))
    if _AUTO_CHECK["handle"] is not None:
        try:
            _AUTO_CHECK["handle"].stop()
        except Exception:
            pass
    cur = threading.current_thread()
    for t in list(_THREADS):
        if t.is_alive() and t is not cur:
            try:
                t.join(timeout=3)
            except Exception:
                pass
    try:
        _set_execution_state(_ES_CONTINUOUS)
    except Exception:
        pass
    _log("后台线程已收尾，进程退出")


ENGINE = engine_v2.StudyEngine2(STORE, log_fn=_log,
                                on_event=lambda t, d: _log("event {} {}".format(t, d)),
                                settings_fn=lambda: SETTINGS.data)


# ------------------------------------------------------------------ 设置

DEFAULT_SETTINGS = {
    "keep_awake": True,
    "add_learning_count": False,
    "learning_count_target": 100,
    "notopen_action": "retry",
    "notify_url": "",
}
ANSWER_MODES = ("off", "confirm", "auto_high", "auto_medium", "auto_any")
AI_BASE_URL = "https://api.deepseek.com"
AI_MODEL = "deepseek-chat"
# 题干是图片时用的识图模型。DeepSeek-V4.1-Flash 实测能读图、
# 多小问也算得对（110 秒/份）；嫌慢可换 Qwen/Qwen3-VL-30B-A3B-Instruct（13 秒但多小问会错）。
VISION_MODEL = "deepseek-ai/DeepSeek-V4.1-Flash"
AI_TIMEOUT_SEC = 60


class Settings:
    def __init__(self, path):
        self.path = path
        self.data = dict(DEFAULT_SETTINGS)
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                self.data.update({k: saved[k] for k in DEFAULT_SETTINGS if k in saved})
        except Exception:
            pass

    def save(self, patch):
        if isinstance(patch, dict):
            for k in DEFAULT_SETTINGS:
                if k in patch:
                    self.data[k] = patch[k]
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            _log("保存设置失败: {}".format(e))
        return self.data


SETTINGS = Settings(SETTINGS_PATH)


# ------------------------------------------------------------------ AI 配置（沿用原格式）

def ai_config_path():
    p = os.path.join(ROOT, "app", "ai-config.json")
    if not os.path.exists(p):
        p = os.path.join(BASE_DIR, "ai-config.json")
    return p


def load_ai_config():
    cfg = {"base_url": AI_BASE_URL, "api_key": "", "model": AI_MODEL,
           "vision_base_url": "", "vision_api_key": "", "vision_model": VISION_MODEL,
           "timeout_sec": AI_TIMEOUT_SEC, "answer_mode": "confirm"}
    try:
        with open(ai_config_path(), encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            for k in ("base_url", "api_key", "model", "vision_base_url",
                      "vision_api_key", "vision_model"):
                if isinstance(saved.get(k), str) and saved[k].strip():
                    cfg[k] = saved[k].strip()
            try:
                cfg["timeout_sec"] = int(saved.get("timeout_sec") or AI_TIMEOUT_SEC)
            except (TypeError, ValueError):
                pass
            mode = str(saved.get("answer_mode") or "").lower()
            if mode in ANSWER_MODES:
                cfg["answer_mode"] = mode
    except Exception:
        pass
    return cfg


def save_ai_config(patch):
    cfg = load_ai_config()
    for k in ("base_url", "model", "vision_base_url", "vision_model"):
        v = (patch or {}).get(k)
        if isinstance(v, str):
            cfg[k] = v.strip()
    key = (patch or {}).get("api_key")
    if isinstance(key, str):
        key = key.strip()
        if key and "****" not in key:
            cfg["api_key"] = key
    vkey = (patch or {}).get("vision_api_key")
    if isinstance(vkey, str):
        vkey = vkey.strip()
        # 留空表示「沿用上面的 key」，界面回填的是掩码，别把掩码存进去
        if "****" in vkey:
            pass
        else:
            cfg["vision_api_key"] = vkey
    try:
        cfg["timeout_sec"] = max(10, min(300, int((patch or {}).get("timeout_sec") or cfg["timeout_sec"])))
    except (TypeError, ValueError):
        pass
    mode = str((patch or {}).get("answer_mode") or "").lower()
    if mode in ANSWER_MODES:
        cfg["answer_mode"] = mode
    path = ai_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return cfg


def mask_key(key):
    if not key:
        return ""
    return key[:3] + "****" + key[-4:] if len(key) > 8 else "****"


def ai_endpoint(cfg):
    base = (cfg.get("base_url") or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if not base.endswith("/v1"):
        base += "/v1"
    return base + "/chat/completions"


def test_ai_config(cfg):
    if not cfg.get("api_key"):
        return {"ok": False, "error": "还没填 api_key"}
    payload = {"model": cfg["model"],
               "messages": [{"role": "user", "content": "只回两个字：能用"}],
               "max_tokens": 8, "temperature": 0, "stream": False}
    req = urllib.request.Request(
        ai_endpoint(cfg), data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST", headers={"Authorization": "Bearer " + cfg["api_key"],
                                "Content-Type": "application/json; charset=utf-8"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=min(60, cfg["timeout_sec"])) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        reply = j["choices"][0]["message"]["content"]
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "ms": int((time.time() - t0) * 1000), "reply": reply}


# ------------------------------------------------------------------ 答题服务

_NET_LOCK = threading.Lock()
_NET_CACHE = {"client": None, "cookie": None}


def _quiz_net():
    """复用 NetClient 实例：courses() 有 5 分钟缓存，实例每次新建就永远不命中。
    cookie 变化（重新登录）时重建。"""
    u = STORE.get_user()
    if not u or not u.get("cookies"):
        return None
    ck = u["cookies"]
    with _NET_LOCK:
        c = _NET_CACHE["client"]
        if c is None or _NET_CACHE["cookie"] != ck:
            c = engine_v2.NetClient(ck, account=u.get("account"), store=STORE)
            _NET_CACHE["client"] = c
            _NET_CACHE["cookie"] = ck
        return c


def _new_net():
    """并发用：共享 cookie 但独立实例，避免多线程共用一个 cookies dict。"""
    u = STORE.get_user()
    if not u or not u.get("cookies"):
        return None
    return engine_v2.NetClient(u["cookies"], account=u.get("account"), store=STORE)


QUIZ = quiz_service.QuizService(STORE, _quiz_net(), load_ai_config, ai_endpoint)

# 启动自愈 + 定时复核
HEALER = self_heal.SelfHealer(STORE, log=_log)
try:
    HEALER.recover()
except Exception as _he_exc:
    _log("自愈失败（不影响启动）: {}".format(_he_exc))

def _heal_with_net():
    HEALER._net_factory = _quiz_net
    HEALER.start()
_spawn("heal-init", _heal_with_net)

# 旧数据迁移：放后台线程，避免临时启动 mysqld 阻塞服务启动
def _bg_migrate():
    try:
        n = migration.migrate()
        if n:
            _log("旧数据迁移完成: {} 条".format(n))
        # 迁移可能把旧库里的明文密码带进来，清掉
        try:
            STORE.purge_passwords()
        except Exception:
            pass
    except Exception as _mig_exc:
        _log("数据迁移失败（不影响启动）: {}".format(_mig_exc))

_spawn("migrate", _bg_migrate)


def quiz_on_workid(course, job, account, job_info):
    """刷到章节测验时抓题（只抓题，不自动提交）。"""
    try:
        QUIZ.net = _quiz_net()
        QUIZ.prepare(course, job, account, job_info)
    except Exception as e:
        _log("抓题失败: {}".format(e))


# 更新模块：接回项目原有的 updater.py（OTA 逻辑不变）
try:
    import updater as _updater_mod

    def _stop_for_update():
        """完整包安装前停掉引擎（新版没有 MySQL/Java 需要停）。"""
        try:
            ENGINE.stop()
        except Exception:
            pass

    UPDATER = _updater_mod.Updater(lambda: SETTINGS, ROOT, _stop_for_update)
except Exception as _u_exc:
    UPDATER = None
    _log("更新模块加载失败: {}".format(_u_exc))


def update_public_state():
    if UPDATER is None:
        return {"available": False, "reason": "updater 未加载"}
    with UPDATER._lock:
        st = dict(UPDATER.state)
        st["available"] = True
        st.pop("log", None)
        info = st.get("info")
        if info:
            st["info"] = {k: info.get(k) for k in
                          ("tag", "latest", "has_update", "same_version",
                           "published", "notes", "client_asset", "setup_asset", "repo", "mirrors")}
        return st


ENGINE.ctx.quiz_prepare = quiz_on_workid

VERSION = getattr(_updater_mod, "CURRENT_VERSION", "") if UPDATER is not None else ""
if UPDATER is not None:
    UPDATER.on_exit = lambda: shutdown_all()


def start_auto_update_check():
    if UPDATER is None:
        return
    try:
        _AUTO_CHECK["handle"] = _updater_mod.start_auto_check(
            UPDATER, log=_log, stop_event=SHUTDOWN)
    except TypeError:
        try:
            _AUTO_CHECK["handle"] = _updater_mod.start_auto_check(UPDATER)
        except Exception as e:
            _log("自动检查更新启动失败: {}".format(e))
    except Exception as e:
        _log("自动检查更新启动失败: {}".format(e))

# 任务点扫描缓存：5 分钟内重复查看秒开
_POINTS_CACHE = {}   # courseId -> {"at": ts, "data": {...}}
_POINTS_LOCK = threading.Lock()
_POINTS_SCANNING = set()


# ------------------------------------------------------------------ 防休眠

_KEEP_AWAKE = {"supported": False, "active": False, "last_err": None}
_ES_CONTINUOUS, _ES_SYSTEM, _ES_AWAY = 0x80000000, 0x00000001, 0x00000040

# 模块加载时探测一次是否支持（真正启动线程由 main()/desktop.py 负责）
try:
    _KEEP_AWAKE["supported"] = bool(ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS))
except Exception as _e:
    _KEEP_AWAKE["last_err"] = str(_e)


def _set_execution_state(flags):
    try:
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception as e:
        _KEEP_AWAKE["last_err"] = str(e)
        return False


def keep_awake_loop():
    while not SHUTDOWN.is_set():
        if SETTINGS.data.get("keep_awake"):
            if _set_execution_state(_ES_CONTINUOUS | _ES_SYSTEM | _ES_AWAY):
                _KEEP_AWAKE["active"] = True
        else:
            _set_execution_state(_ES_CONTINUOUS)
            _KEEP_AWAKE["active"] = False
        SHUTDOWN.wait(25)
    try:
        _set_execution_state(_ES_CONTINUOUS)
    except Exception:
        pass


def start_keep_awake_thread():
    try:
        _KEEP_AWAKE["supported"] = _set_execution_state(_ES_CONTINUOUS)
    except Exception:
        _KEEP_AWAKE["supported"] = False
    _spawn("keep-awake", keep_awake_loop)


# ------------------------------------------------------------------ 状态

def tail_lines(path, n=300, max_bytes=200000):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
        lines = data.splitlines()
        return lines[-n:] if len(lines) > n else lines
    except Exception:
        return []


def _recent_videos(limit=8):
    """首页「最近完成」用的列表：每门课只取最新一条，新的排前面。

    前端要的是 {course, job, result, status}，旧版只给了 job，结果
    复核完成的记录 current_job 是空的，界面就显示成一行空白 + 红色感叹号。
    """
    rows = STORE.query(
        """SELECT l.course_name, l.status, l.current_job, l.remark
             FROM th_wk_log l
             JOIN (SELECT course_name, MAX(id) AS mid FROM th_wk_log
                    WHERE login_account=(SELECT account FROM th_wk_user LIMIT 1)
                    GROUP BY course_name) m ON l.id = m.mid
            ORDER BY l.id DESC LIMIT ?""", (limit,))
    if not rows:
        rows = STORE.query(
            "SELECT course_name,status,current_job,remark FROM th_wk_log ORDER BY id DESC LIMIT ?",
            (limit,))
    out = []
    for x in rows:
        ok = x["status"] == 4
        remark = x["remark"] or ""
        if not ok:
            result = "异常"
        elif "跳过" in remark:
            result = "已跳过"
        elif "复核" in remark or "无待完成" in remark:
            result = "复核通过"
        else:
            result = "任务完成"
        out.append({
            "course": x["course_name"] or "",
            "status": "ok" if ok else "err",
            # 文件名没有时退回课程名，保证这一行不是空白
            "job": x["current_job"] or x["course_name"] or "",
            "result": result,
        })
    return out


def build_state():
    snap = ENGINE.snapshot()
    running = bool(ENGINE.thread and ENGINE.thread.is_alive())
    user = STORE.get_user()
    rows = STORE.live_rows()

    state = {
        "services": {"engine": running, "backend": running, "root": ROOT, "log": LOG_PATH,
                     "version": VERSION, "pid": os.getpid()},
        "engine": snap,
        "account": {"account": user["account"], "logged_in": bool(user.get("cookies"))} if user else None,
        "stats": {"total": len(rows), "running": 0, "done": 0, "failed": 0, "pending": 0},
        "queue": [], "live": [], "logs": tail_lines(LOG_PATH),
        "settings": SETTINGS.data,
        "quizPending": QUIZ.pending_count(user["account"]) if user else 0,
        "keep_awake": dict(_KEEP_AWAKE, enabled=bool(SETTINGS.data.get("keep_awake"))),
        "recentVideos": _recent_videos(), "update": update_public_state(),
    }

    # 引擎当前正在处理的那一行：靠快照里的 current_qid 认，比看 status 靠谱
    # （引擎跑起来时队列行的 status 未必同步成 1，会出现「正在刷却显示待处理」）
    running_id = str(snap.get("current_qid") or "")

    for r in rows:
        qstatus = r.get("status") or 0
        lstatus = r.get("lstatus")
        errmsg = r.get("error_message")
        idx = int(r.get("current_chapter_index") or 0)
        nfail = len([x for x in (r.get("failed_chapters") or "").split(",") if x.strip()])
        # 「已完成」不能只看 status。旧版（以及 Java 时代迁过来的行）status 是 4，
        # 但断点游标还停在 0、甚至还记着失败章节，实际根本没刷完 —— 这类课程
        # 混进「已完成」里最误导人。判据改成三件事同时成立：
        #   最近一次日志是完成态 + 断点游标走过（idx > 0）+ 没有失败章节
        if running_id and str(r["id"]) == running_id:
            tag, text = "run", "进行中"
        elif lstatus == engine.FINISHED and nfail:
            tag, text = "err", "未刷完（{} 章失败）".format(nfail)
        elif lstatus == engine.FINISHED and idx > 0:
            tag, text = "ok", "已完成"
        elif lstatus == engine.FINISHED:
            tag, text = "pending", "待复核（无进度记录）"
        elif lstatus is None and qstatus == engine.FINISHED:
            tag, text = "pending", "待复核（无刷课记录）"
        elif lstatus == engine.ABNORMAL or qstatus == engine.ABNORMAL:
            tag, text = "err", "异常"
        elif qstatus in (engine.PROCESSING, engine.QUEUE):
            tag, text = "run", "进行中"
        else:
            tag, text = "pending", "待处理"
        state["queue"].append({
            "id": str(r["id"]), "courseId": r.get("course_id"),
            "courseName": r.get("course_name"), "status": qstatus,
            "statusText": text, "tag": tag, "priority": r.get("priority") or 1,
            "progress": round(float(r.get("current_progress") or 0), 1),
            "currentJob": r.get("current_job"), "remark": r.get("remark"),
            "error": errmsg, "chapter": r.get("current_chapter_index") or None,
            "failedChapterCount": len([x for x in (r.get("failed_chapters") or "").split(",") if x.strip()]),
            "resumeVideoSeconds": r.get("video_position_seconds"),
            "retryLimitReached": False,
        })
    for c in state["queue"]:
        state["stats"][{"ok": "done", "err": "failed", "run": "running"}.get(c["tag"], "pending")] += 1

    if snap.get("phase") == "video":
        dur = snap.get("duration") or 0
        pos = snap.get("position") or 0
        state["live"] = [{
            "thread": "引擎", "course": snap.get("course") or "",
            "job": snap.get("detail") or "", "position": pos, "duration": dur,
            "percent": round(pos * 100.0 / max(1, dur), 1),
            "elapsed": 0, "round": snap.get("round") or 1,
        }]
    return state


# ------------------------------------------------------------------ HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p, q = u.path, urllib.parse.parse_qs(u.query)
        # 桌面端用 ?t=<token> 打开页面，这里下发一个 HttpOnly 的同站 cookie，
        # 之后前端 fetch 自动带上，写接口靠它鉴权（BUG-006）
        if (q.get("t") or [""])[0] == LOCAL_TOKEN:
            self._pending_cookie = "sat_token={}; Path=/; HttpOnly; SameSite=Strict".format(LOCAL_TOKEN)
        if p.startswith("/api/"):
            return self._get_api(p, q)
        self._static(p)

    def _authorized(self):
        """写接口必须带令牌：X-Local-Token 头或 sat_token cookie。"""
        tok = self.headers.get("X-Local-Token") or ""
        if not tok:
            m = re.search(r"(?:^|;\s*)sat_token=([^;]+)", self.headers.get("Cookie") or "")
            tok = m.group(1) if m else ""
        if not tok or not secrets.compare_digest(tok, LOCAL_TOKEN):
            return False
        # 浏览器跨站请求会带 Origin，必须是自己这个源
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            host = (self.headers.get("Host") or "").strip()
            if origin not in ("http://" + host, "https://" + host):
                return False
        return True

    def send_response(self, code, message=None):
        super().send_response(code, message)
        ck = getattr(self, "_pending_cookie", None)
        if ck:
            self.send_header("Set-Cookie", ck)
            self._pending_cookie = None

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._authorized():
            return self._json({"ok": False, "error": "forbidden: 缺少本地令牌"}, 403)
        self._post_api(u.path, self._body())

    def do_PATCH(self):
        u = urllib.parse.urlparse(self.path)
        if not self._authorized():
            return self._json({"ok": False, "error": "forbidden: 缺少本地令牌"}, 403)
        self._post_api(u.path, self._body())

    def do_DELETE(self):
        u = urllib.parse.urlparse(self.path)
        if not self._authorized():
            return self._json({"ok": False, "error": "forbidden: 缺少本地令牌"}, 403)
        self._post_api(u.path, {"_delete": True})

    def _static(self, p):
        if p == "/":
            p = "/index.html"
        path = os.path.normpath(os.path.join(WEB_DIR, p.lstrip("/")))
        if not path.startswith(WEB_DIR + os.sep) and path != WEB_DIR:
            return self._json({"error": "forbidden"}, 403)
        if not os.path.isfile(path):
            return self._json({"error": "not found"}, 404)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------- GET API
    def _get_api(self, p, q):
        if p == "/api/state":
            return self._json(build_state())

        if p == "/api/courses":
            try:
                courses = _quiz_net().courses()
                # 前端期望 code/data；同时保留 ok/courses 兼容其他调用
                return self._json({"ok": True, "code": 200,
                                   "courses": courses, "data": courses})
            except Exception as e:
                return self._json(_api_err("courses", e))

        if p == "/api/points":
            cid = (q.get("courseId") or [""])[0]
            refresh = (q.get("refresh") or [""])[0] in ("1", "true")
            if not cid:
                return self._json({"code": 400, "msg": "缺少 courseId", "error": "缺少 courseId"})

            now = time.time()
            with _POINTS_LOCK:
                cached = _POINTS_CACHE.get(cid)
                if cached and not refresh and now - cached["at"] < 300:
                    d = dict(cached["data"])
                    d["fromCache"] = True
                    return self._json({"code": 200, "data": d})

            # 同步扫描（实测约 2 秒），前端的 scanning 轮询协议也兼容
            try:
                net = _quiz_net()
                course = next((c for c in net.courses() if c["courseId"] == cid), None)
                if not course:
                    return self._json({"code": 404, "msg": "课程不存在", "error": "课程不存在"})
                page = net.chapter_page(course)
                kids = list(dict.fromkeys(re.findall(r'id=["\']cur(\d{1,20})["\']', page)))
                jobs = []
                try:
                    texts = {kid: info["title"] for kid, info in
                             engine.parse_course_point(page)["points"].items() if info["title"]}
                except Exception:
                    texts = {}
                # 跳过「无未完成任务点」的章节：chapter_page 已带 knowledgeJobCount，
                # 为 0 说明这章已完成/无任务点，不必再拉 cards（对齐 Java decodeChapterPending）。
                # 77 章的课能省掉绝大多数请求。
                pend_map = {}
                try:
                    for kid, info in engine.parse_course_point(page)["points"].items():
                        pend_map[kid] = info.get("job_count")
                except Exception:
                    pend_map = {}
                todo = [k for k in kids if pend_map.get(k) != 0]
                skipped = len(kids) - len(todo)

                # 剩余章节并发拉（每线程独立 NetClient，共享 cookie）
                def _fetch(kid):
                    try:
                        n = _new_net()
                        if not n:
                            return []
                        cj, _no = n.cards(course, kid)
                        out = []
                        for j in cj:
                            j = dict(j)
                            j["chapter"] = texts.get(kid) or kid
                            out.append(j)
                        return out
                    except Exception:
                        return []
                if todo:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=6) as ex:
                        for part in ex.map(_fetch, todo):
                            jobs.extend(part)
                data = {"jobs": jobs, "scannedChapters": len(todo),
                        "totalChapters": len(kids), "skippedChapters": skipped,
                        "fromCache": False}
                with _POINTS_LOCK:
                    _POINTS_CACHE[cid] = {"at": now, "data": data}
                return self._json({"code": 200, "data": data})
            except Exception as e:
                return self._json(_api_err("points", e))

        if p == "/api/ocr/status":
            return self._json({"ok": True, **ocr_installer.status()})

        if p == "/api/ocr/install":
            # 这是个会下载安装组件的写操作，虽然是 GET 也必须带令牌
            if not self._authorized():
                return self._json({"ok": False, "error": "forbidden: 缺少本地令牌"}, 403)
            started = ocr_installer.install_async(log=_log)
            return self._json({"ok": started,
                               "msg": "开始下载" if started else "正在安装中"})

        if p == "/api/where":
            return self._json({"ok": True, "root": ROOT, "version": VERSION,
                               "pid": os.getpid()})

        if p == "/api/quiz/count":
            user = STORE.get_user()
            return self._json({"ok": True, "code": 200,
                               "count": QUIZ.pending_count(user["account"] if user else "")})

        if p == "/api/quiz/recent":
            user = STORE.get_user()
            items = QUIZ.recent(user["account"] if user else "", int((q.get("limit") or ["10"])[0]))
            return self._json({"ok": True, "code": 200, "items": items, "data": items})
        if p == "/api/quiz":
            user = STORE.get_user()
            items = QUIZ.list(user["account"] if user else "", int((q.get("limit") or ["30"])[0]))
            return self._json({"ok": True, "code": 200, "items": items, "data": items})

        if p == "/api/ai-config":
            cfg = load_ai_config()
            pub = dict(cfg)
            pub["api_key"] = mask_key(cfg["api_key"])
            pub["vision_api_key"] = mask_key(cfg.get("vision_api_key") or "")
            pub["has_key"] = bool(cfg["api_key"])
            pub["path"] = ai_config_path()
            return self._json({"ok": True, "config": pub})

        if p == "/api/update/check":
            if UPDATER is None:
                return self._json({"ok": False, "error": "更新模块未加载"})
            force = (q.get("force") or [""])[0] in ("1", "true")
            try:
                info = UPDATER.check(force=force)
                return self._json({"ok": True, "info": info})
            except Exception as e:
                return self._json(_api_err("update/check", e))

        return self._json({"ok": False, "error": "not found"}, 404)

    # ---------- POST API
    def _post_api(self, p, body):
        if p == "/api/exit":
            # 浏览器回退模式没有窗口可关，给界面一个正经的退出入口（BUG-009）
            EXIT.set()
            self._json({"ok": True, "messages": ["程序即将退出"]})

            def _bye():
                try:
                    shutdown_all()
                except Exception:
                    pass
                os._exit(0)

            threading.Timer(0.4, _bye).start()
            return

        if p == "/api/service/start":
            if not (ENGINE.thread and ENGINE.thread.is_alive()):
                ENGINE.start()
            return self._json({"ok": True, "messages": ["刷课引擎已启动"], "result": "ready"})

        if p == "/api/service/stop":
            ENGINE.stop()
            return self._json({"ok": True, "messages": ["刷课引擎已停止"]})

        if p == "/api/queue/reset":
            n = 0
            for row in STORE.query("SELECT id,status FROM th_wk_queue"):
                # 续刷/重试必须清零 retry_count，否则到上限的课
                # 会被 _do_tick 的 retry_count < MAX 条件永远排除。
                if row["status"] in (engine.PROCESSING, engine.QUEUE,
                                     engine.ABNORMAL, engine.PAUSED):
                    STORE.execute("UPDATE th_wk_queue SET retry_count=0 WHERE id=?",
                                  (row["id"],))
                    STORE.queue_set_status(row["id"], engine.PENDING)
                    n += 1
            return self._json({"ok": True, "messages": ["已重置 {} 个任务".format(n)]})

        if p == "/api/queue/rescan":
            return self._json({"ok": True, "messages": ["已触发队列扫描"]})

        if p == "/api/login":
            return self._do_login(body)

        if p == "/api/enroll":
            return self._do_enroll(body)

        if p == "/api/settings":
            return self._json({"ok": True, "settings": SETTINGS.save(body)})

        if p == "/api/migrate":
            try:
                n = migration.migrate(force=True)
                return self._json({"ok": True, "imported": n})
            except Exception as e:
                return self._json(_api_err("migrate", e))

        if p == "/api/ai-config":
            cfg = save_ai_config(body)
            pub = dict(cfg)
            pub["api_key"] = mask_key(cfg["api_key"])
            pub["vision_api_key"] = mask_key(cfg.get("vision_api_key") or "")
            pub["has_key"] = bool(cfg["api_key"])
            return self._json({"ok": True, "config": pub})

        if p == "/api/ai-config/test":
            return self._json(test_ai_config(load_ai_config()))

        if p == "/api/update/apply":
            if UPDATER is None:
                return self._json({"ok": False, "error": "更新模块未加载"})
            mode = str(body.get("mode") or "").strip()
            if mode not in ("client", "full"):
                return self._json({"ok": False, "error": "mode 必须是 client 或 full"})
            asset_url = str(body.get("asset_url") or "").strip()
            asset_sha256 = str(body.get("asset_sha256") or "").strip()
            if asset_url and not asset_url.lower().startswith(("http://", "https://")):
                return self._json({"ok": False, "error": "asset_url 只支持 http(s)"})
            if asset_url and not asset_sha256:
                return self._json({"ok": False, "error": "自定义 asset_url 必须同时提供 sha256"})

            def _do_apply():
                try:
                    UPDATER.apply(mode, asset_url or None, asset_sha256 or None)
                except Exception as e:
                    _log("更新失败: {}".format(e))

            _spawn("ota", _do_apply)
            return self._json({"ok": True, "messages": ["更新已开始"]})

        m = re.match(r"^/api/quiz/(\d+)/(submit|skip|retry|score)$", p)
        if m:
            qid, action = int(m.group(1)), m.group(2)
            QUIZ.net = _quiz_net()
            if action == "submit":
                r = QUIZ.submit(qid, body.get("answers") or {})
            elif action == "skip":
                r = QUIZ.skip(qid, body.get("reason") or "")
            elif action == "retry":
                r = QUIZ.retry(qid)
            else:
                r = QUIZ.score(qid)
            payload = dict(r)
            payload["code"] = 200 if r.get("ok") else 500
            payload["data"] = dict(payload)
            return self._json(payload)

        m = re.match(r"^/api/course/(.+)$", p)
        if m:
            qid = urllib.parse.unquote(m.group(1))
            if body.get("_delete"):
                STORE.queue_remove(qid)
                return self._json({"ok": True, "removed": 1})
            if "priority" in body:
                STORE.queue_set_priority(qid, int(body["priority"]))
            if "status" in body:
                STORE.queue_set_status(qid, int(body["status"]))
            if body.get("switch"):
                ENGINE.switch_to(qid)
            return self._json({"ok": True})

        return self._json({"ok": False, "error": "not found"}, 404)

    def _do_login(self, body):
        acc = str(body.get("account") or "").strip()
        pwd = str(body.get("password") or "").strip()
        if not acc or not pwd:
            return self._json({"ok": False, "error": "账号密码不能为空"})
        try:
            import base64
            import aes_pure
            # 纯 Python AES-CBC/PKCS7，key=iv=aesKey，与 Java AESCipher 一致。
            # 不依赖 cryptography，目标机开箱即用。
            key = b"u2oh6Vu^HWe4_AES"
            def aes(text):
                return base64.b64encode(
                    aes_pure.aes_cbc_pkcs7_encrypt(text, key)).decode()
            form = urllib.parse.urlencode({
                "fid": "-1", "uname": aes(acc), "password": aes(pwd),
                "refer": "https%3A%2F%2Fi.chaoxing.com", "t": "true",
                "forbidotherlogin": "0", "validate": "", "doubleFactorLogin": "0",
                "independentId": "0"}).encode()
            import ssl
            ctx = engine.make_ssl_context()
            req = urllib.request.Request("https://passport2.chaoxing.com/fanyalogin",
                                         data=form, headers={"User-Agent": engine.UA,
                                         "Content-Type": "application/x-www-form-urlencoded"})
            jar = {}
            with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
                raw = r.read().decode("utf-8", "replace")
                for v in r.headers.get_all("Set-Cookie") or []:
                    kv = v.split(";", 1)[0]
                    if "=" in kv:
                        k, val = kv.split("=", 1)
                        jar[k.strip()] = val.strip()
            result = json.loads(raw)
            if not result.get("status"):
                return self._json({"ok": False, "error": result.get("msg") or "登录失败"})
            cookie = ", ".join("{}={}".format(k, v) for k, v in jar.items())
            STORE.save_user(acc, pwd, cookie)
            courses = engine_v2.NetClient(cookie).courses()
            return self._json({"ok": True, "courses": [
                {"courseId": c["courseId"], "title": c.get("title", "")} for c in courses]})
        except Exception as e:
            return self._json(_api_err("login", e))

    def _do_enroll(self, body):
        user = STORE.get_user()
        if not user:
            return self._json({"ok": False, "error": "请先登录"})
        items = body.get("courses")
        if items is None:
            items = [{"courseId": body.get("courseId"), "courseName": body.get("courseName")}]
        n = 0
        for it in items or []:
            cid = str((it or {}).get("courseId") or "").strip()
            if cid:
                STORE.queue_add(cid, (it or {}).get("courseName") or "",
                                user["account"], user.get("password") or "")
                n += 1
        return self._json({"ok": n > 0, "added": n, "failed": []})


def main():
    start_keep_awake_thread()
    start_auto_update_check()
    srv = ThreadingHTTPServer(("127.0.0.1", CLIENT_PORT), Handler)
    _log("服务已启动 127.0.0.1:{}（Python 单体，无 MySQL/Java）".format(CLIENT_PORT))
    # 打开程序只初始化，不自动开刷；由用户在界面点「启动引擎」开始。
    # 避免一打开就跑 retry 到上限 / 课程名失效的任务反复报错。
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_all()


if __name__ == "__main__":
    main()
