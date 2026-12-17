# -*- coding: utf-8 -*-
"""SuperAutoStudy 引擎 v2 —— 重写版。

设计原则（v1 的教训）：
1. 流程控制不依赖数据库状态 —— DB 只做持久化/展示，引擎内部维护自己的队列和当前任务
2. 所有网络调用强制超时，单个请求失败不会卡死引擎
3. 事件驱动：切课通过命令队列，任何时刻都能打断
4. 状态显式：每一步都写日志，卡住时能立刻看到停在哪
5. 缺数据（如用户不存在）抛明确异常，不静默吞掉

架构：
    StudyEngine2
      ├── cmd_queue: Queue[(cmd, args)]   # start/stop/switch/retry
      ├── worker thread: _loop()          # 单线程，串行消费命令和刷课
      ├── ctx: EngineContext              # 内存态：当前任务/进度/风控
      └── store: Store                    # SQLite，只读写，不控制流程
"""

import hashlib
import json
import os
import queue
import re
import ssl
import threading
import time
import traceback
import http.client
import urllib.error
import urllib.parse
import urllib.request

# 引用 v1 里已验证正确的协议层和存储层
import extras
from engine import (REPORT_MAX_RETRIES, Store, UA, SEC_CH_UA, VIDEO_REFERER, BASE_MOOC1, BASE_MOOC2,
                    get_enc, cookie_to_dict, cookie_header, now_ms,
                    parse_chapter_pending, parse_course_card, parse_rt_candidates,
                    make_ssl_context,
                    STEP_SECONDS, MAX_ROUNDS, MAX_AUTO_RETRY, RISK_MIN_MS, RISK_MAX_MS,
                    RISK_WAIT_MAX_MS, PENDING, PROCESSING, QUEUE, FINISHED, ABNORMAL,
                    STATUS_TEXT)


class EngineError(Exception):
    pass


def classify_error(exc):
    """异常分类，返回 (kind, retryable, 提示)。区分「重试也没用」和「环境抖动」。"""
    msg = str(exc) or ""
    low = msg.lower()
    if isinstance(exc, UnicodeError) or "codec can't" in low or "unicodeencodeerror" in low:
        return "encoding", False, "字符编码错误，任务已中止（不是任务本身的问题）"
    if any(k in msg for k in ("登录", "Cookie", "cookie", "passport", "重新登录")):
        return "auth", False, "登录失效，请重新登录后再刷"
    if any(k in msg for k in ("9010", "风控", "验证码")):
        return "risk", True, "命中平台风控"
    if ("HTTP 0" in msg or "timed out" in low or "timeout" in low
            or "请求失败" in msg or "Connection" in msg or "连接" in msg):
        return "network", True, "网络异常"
    return "other", True, msg[:120]


# 风控退避状态（对齐 Java CourseUtil 的 static 字段）
# Java: 首次 3 分钟，连续命中翻倍到 15 分钟上限；任意上报成功复位。
_risk_backoff_ms = RISK_MIN_MS
_risk_blocked_until = 0.0


def smart_decode(raw):
    """超星页面编码不统一：有的是 UTF-8，有的是 GBK。
    用替换字符数量判定，避免 UTF-8 把 GBK 字节解成一堆 U+FFFD。"""
    if not raw:
        return ""
    try:
        u = raw.decode("utf-8")
        # 严格 UTF-8 成功时，用「常见 GBK 乱码字符」判定：
        # GBK 中文字节碰巧构成合法 UTF-8 时会解出大量罕见 CJK/控制字符。
        suspicious = sum(1 for ch in u if 0x0400 <= ord(ch) <= 0x04FF
                         or 0x0600 <= ord(ch) <= 0x06FF
                         or ord(ch) < 0x20 and ch not in "\r\t\n")
        if suspicious < max(3, len(u) * 0.01):
            return u
    except UnicodeDecodeError:
        pass
    for enc in ("gb18030", "gbk"):
        try:
            g = raw.decode(enc)
            if g.count("\ufffd") <= 2:
                return g
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _risk_is_blocked():
    return time.time() * 1000 < _risk_blocked_until


def _enter_risk_backoff(log=print):
    """命中 9010：同一个惩罚窗口不重复翻倍。"""
    global _risk_backoff_ms, _risk_blocked_until
    now = time.time() * 1000
    if now < _risk_blocked_until:
        return
    _risk_blocked_until = now + _risk_backoff_ms
    log("命中超星风控，退避 {}s（连续命中会翻倍）".format(int(_risk_backoff_ms / 1000)))
    _risk_backoff_ms = min(RISK_MAX_MS, _risk_backoff_ms * 2)


def _clear_risk_backoff():
    global _risk_backoff_ms, _risk_blocked_until
    _risk_backoff_ms = RISK_MIN_MS
    _risk_blocked_until = 0.0


def _await_risk_clear(what, log=print):
    """退避期内一条请求都不发（否则超星滚动续期风控窗口）。"""
    deadline = time.time() * 1000 + RISK_WAIT_MAX_MS
    announced = False
    while _risk_is_blocked():
        if time.time() * 1000 > deadline:
            return False
        wait = (_risk_blocked_until - time.time() * 1000) / 1000.0
        if not announced:
            log("风控退避期内暂停一切请求，等 {:.0f}s: {}".format(max(0, wait), what))
            announced = True
        time.sleep(min(max(0.5, wait), 5.0))
    return True


class NetClient:
    """带强制超时的 HTTP 客户端。任何请求都不会无限阻塞。"""

    def __init__(self, cookies, timeout=25, account=None, store=None):
        self.ctx = make_ssl_context()
        self.cookies = cookie_to_dict(cookies) if isinstance(cookies, str) else dict(cookies)
        self.timeout = timeout
        # cookie 变更落库（对齐 Java saveFromResponse → updateWkUserCookies）
        self.account = account
        self.store = store
        # keep-alive 连接池：每线程按 host 复用 HTTPSConnection。
        # 每次 urlopen 都重新 TLS 握手是「课程列表 30 秒」的根因。
        self._conns = {}
        self._conn_lock = threading.Lock()
        self.last_headers = {}

    def _conn(self, host):
        c = self._conns.get(host)
        if c is None:
            c = http.client.HTTPSConnection(host, timeout=self.timeout, context=self.ctx)
            self._conns[host] = c
        return c

    def _drop(self, host):
        c = self._conns.pop(host, None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def get(self, url, headers=None):
        return self._req(url, None, headers, "GET")

    def get_follow(self, url, headers=None, max_hop=4):
        """GET 并手动跟随 301/302/303（http.client 不会自动跟）。

        /mooc-ans/api/work 现在先回 302 再跳真正的试卷页，不跟随就只能拿到
        一个空 body，章节测验因此「抓不到题」。
        """
        st, body = 0, ""
        for _ in range(max_hop):
            st, body = self._req(url, None, headers, "GET")
            if st not in (301, 302, 303, 307, 308):
                return st, body
            loc = (self.last_headers or {}).get("location") or ""
            if not loc:
                return st, body
            url = urllib.parse.urljoin(url, loc)
        return st, body

    def post(self, url, data, headers=None):
        return self._req(url, data, headers, "POST")

    def get_raw(self, url, headers=None):
        """GET 原始字节（验证码图片、题干图片等二进制）。跟随 301/302。"""
        hdr = {"User-Agent": UA, "Cookie": cookie_header(self.cookies)}
        if headers:
            hdr.update(headers)
        _await_risk_clear("get_raw")
        for _ in range(4):
            parsed = urllib.parse.urlsplit(url)
            host = parsed.netloc
            path = parsed.path + (("?" + parsed.query) if parsed.query else "")
            try:
                with self._conn_lock:
                    conn = self._conn(host)
                conn.request("GET", path, headers=hdr)
                r = conn.getresponse()
                data = r.read()
                self.last_headers = {k.lower(): v for k, v in r.getheaders()}
                # 图片 CDN 先回 301 再给真图，不跟随就只能拿到 0 字节
                if r.status in (301, 302, 303, 307, 308):
                    loc = (self.last_headers or {}).get("location")
                    if loc:
                        url = urllib.parse.urljoin(url, loc)
                        continue
                return r.status, data
            except Exception:
                with self._conn_lock:
                    self._drop(host)
                return 0, b""
        return 0, b""

    def _req(self, url, data, headers, method):
        hdr = {"User-Agent": UA, "Sec-Ch-Ua": SEC_CH_UA,
               "Accept": "application/json, text/javascript, */*; q=0.01",
               "Cookie": cookie_header(self.cookies)}
        if headers:
            hdr.update(headers)
        body = None
        if data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode()
                hdr.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
            elif isinstance(data, bytes):
                body = data
            else:
                body = str(data).encode()
        # 风控退避期内不发任何请求（含 ananas/status、课程页、cards 页）
        _await_risk_clear(url.split("/")[-1][:40])
        parsed = urllib.parse.urlsplit(url)
        host = parsed.netloc
        path = parsed.path + (("?" + parsed.query) if parsed.query else "")
        # 网络瞬时故障（超时/连接重置/DNS 抖动）重试 2 次；
        # keep-alive 连接被服务端单方关闭时也要重连重试。
        for attempt in range(3):
            try:
                with self._conn_lock:
                    conn = self._conn(host)
                conn.request(method, path, body=body, headers=hdr)
                r = conn.getresponse()
                raw = r.read()
                self.last_headers = {k.lower(): v for k, v in r.getheaders()}
                text = smart_decode(raw)
                self._cookies([v for k, v in r.getheaders() if k.lower() == "set-cookie"])
                if r.status == 202 or "9010" in text[:2000]:
                    # 命中 9010：先尝试自动过验证码（设置页装了识别组件才有效），
                    # 过了就重试本次请求；没过或没装则进入退避。
                    if attempt < 2 and not getattr(self, "_captcha_tried", False):
                        self._captcha_tried = True
                        try:
                            import extras
                            if extras.Captcha(self).try_pass(log=self._safe_log):
                                self._captcha_tried = False
                                continue
                        except Exception as e:
                            self._safe_log("自动过验证码失败: {}".format(e))
                    _enter_risk_backoff()
                    return r.status, text
                _clear_risk_backoff()
                return r.status, text
            except Exception as e:
                # 只对连接类瞬时故障重试；超时（socket.timeout）重试会把
                # 15s 超时放大成 45s，反而拖垮接口，所以不重试。
                transient = isinstance(e, (ConnectionResetError, ConnectionAbortedError,
                                          BrokenPipeError, http.client.RemoteDisconnected,
                                          http.client.BadStatusLine)) or "timed out" not in str(e).lower()
                if attempt < 2 and transient:
                    # 连接可能已被服务端关闭，丢掉后重连
                    with self._conn_lock:
                        self._drop(host)
                    time.sleep(0.3 * (attempt + 1))
                    continue
                return 0, "{}: {}".format(type(e).__name__, e)

    def _cookies(self, values):
        changed = False
        for v in values:
            kv = v.split(";", 1)[0]
            if "=" in kv:
                k, val = kv.split("=", 1)
                k, val = k.strip(), val.strip()
                if k.lower() not in ("path", "domain", "expires", "max-age"):
                    if self.cookies.get(k) != val:
                        self.cookies[k] = val
                        changed = True
        # Set-Cookie 真的变了才写库，避免每次请求都写一遍 SQLite
        if changed and self.account and self.store:
            try:
                # 落库必须用 ", " 分隔的 Java 格式（cookie_to_dict 按此读回），
                # 不能用 "; " 的 HTTP header 格式——那会让 cookie 被截断成只剩第一个。
                cookie_str = ", ".join("{}={}".format(k, v)
                                       for k, v in self.cookies.items() if v)
                self.store.execute(
                    "UPDATE th_wk_user SET cookies=? WHERE account=?",
                    (cookie_str, self.account))
            except Exception as e:
                self._safe_log("保存 cookie 失败: {}".format(e))

    @property
    def uid(self):
        return self.cookies.get("_uid", "")

    @property
    def fid(self):
        return self.cookies.get("fid", "")

    def courses(self, refresh=False):
        # 课程列表缓存 5 分钟（/api/points 和引擎都会调）
        if not refresh and getattr(self, "_courses_cache", None):
            cs, ts = self._courses_cache
            if time.time() - ts < 300:
                return cs
        from engine import parse_course_list, parse_course_folder
        hdr = {"Origin": BASE_MOOC2,
               "Referer": BASE_MOOC2 + "/mooc2-ans/visit/interaction"}
        st, body = self.post(BASE_MOOC2 + "/mooc2-ans/visit/courselistdata",
                             {"courseType": "1", "courseFolderId": "0", "Query": "",
                              "superstarClass": "0"}, hdr)
        if st != 200:
            # 带上响应体前 120 字，HTTP 0 时能看到真实异常（超时/连接重置）
            raise EngineError("课程列表请求失败: HTTP {} {}".format(st, str(body)[:120]))
        cs = parse_course_list(body)
        # Java CourseUtil 还遍历 visit/interaction 里的课程文件夹
        try:
            ist, inter = self.get(BASE_MOOC2 + "/mooc2-ans/visit/interaction", hdr)
            if ist == 200:
                seen = {c.get("courseId") for c in cs}
                for folder in parse_course_folder(inter):
                    fst, fbody = self.post(
                        BASE_MOOC2 + "/mooc2-ans/visit/courselistdata",
                        {"courseType": "1", "courseFolderId": folder["id"],
                         "Query": "", "superstarClass": "0"}, hdr)
                    if fst != 200:
                        continue
                    for c in parse_course_list(fbody):
                        if c.get("courseId") not in seen:
                            seen.add(c.get("courseId"))
                            cs.append(c)
        except Exception as e:
            self._safe_log("解析课程列表失败: {}".format(e))
        self._courses_cache = (cs, time.time())
        return cs

    def chapter_page(self, course):
        url = (BASE_MOOC2 + "/mooc2-ans/mycourse/studentcourse?courseid={}&clazzid={}&cpi={}&ut=s"
               .format(course["courseId"], course["clazzId"], course.get("cpi", "")))
        st, body = self.get(url)
        if st != 200:
            raise EngineError("章节页请求失败: HTTP {} {}".format(st, str(body)[:120]))
        return body

    def cards(self, course, kid):
        """三个 num 都试，直到拿到 mArg。返回 (jobs, not_open)。

        not_open 对齐 Java Decode.decodeCourseCard：HTML 含「章节未开放」时
        表示这一章还没解锁，调用方要回滚索引而不是当「无任务点」跳过。
        """
        out = []
        not_open = False
        for num in ("0", "1", "2"):
            url = (BASE_MOOC1 + "/mooc-ans/knowledge/cards?clazzid={}&courseid={}&knowledgeid={}"
                   "&num={}&ut=s&cpi={}&v=20160407-3&mooc2=1"
                   .format(course["clazzId"], course["courseId"], kid, num,
                           course.get("cpi", "")))
            st, body = self.get(url, {"Referer": BASE_MOOC2 + "/"})
            if st != 200:
                continue
            if "章节未开放" in body or "not-open-tip" in body:
                not_open = True
                break
            jobs = parse_course_card(body, include_passed=False)
            out.extend(jobs)
            if "mArg" in body:
                break
        return out, not_open

    def video_status(self, object_id):
        url = BASE_MOOC1 + "/ananas/status/{}?k={}&flag=normal".format(object_id, self.fid)
        st, body = self.get(url, {"Referer": VIDEO_REFERER, "Host": "mooc1.chaoxing.com"})
        if st != 200:
            return None
        try:
            j = json.loads(body)
        except Exception:
            return None
        return j if j.get("status") == "success" else None

    def report(self, course, job, dtoken, pt, isdrag, rt):
        dur = int(job.get("duration") or 0)
        enc = get_enc(course["clazzId"], job["jobId"], job["objectId"], pt, dur, self.uid)
        other = job.get("otherInfo") or ""
        mid = ("otherInfo={}&".format(other) if "courseId" in other
               else "otherInfo={}&courseId={}&".format(other, course["courseId"]))
        url = (BASE_MOOC1 + "/mooc-ans/multimedia/log/a/{}/{}/"
               "?clazzId={}&playingTime={}&duration={}&clipTime=0_{}&objectId={}&{}"
               "jobid={}&userid={}&isdrag={}&view=pc&enc={}&rt={}&videoFaceCaptureEnc={}&dtype={}"
               "&_t={}&attDuration={}&attDurationEnc={}&courseEngineInfo=false").format(
            course.get("cpi", ""), dtoken, course["clazzId"], pt, dur, dur, job["objectId"],
            mid, job["jobId"], self.uid, isdrag, enc, rt,
            job.get("videoFaceCaptureEnc") or "", job.get("type") or "Video", now_ms(),
            job.get("attDuration") or dur, job.get("attDurationEnc") or "")
        st, body = self.get(url, {"Referer": VIDEO_REFERER, "Host": "mooc1.chaoxing.com"})
        passed = False
        if st == 200 and body.strip().startswith("{"):
            try:
                passed = bool(json.loads(body).get("isPassed", False))
            except Exception:
                pass
        return {"status": st, "passed": passed,
                "ok": st == 200 and body.strip().startswith("{")}


    def report_job_point(self, course, job, knowledge_id, typ):
        """文档/阅读/超链接任务点上报。workid（作业）调用方必须自己拦截。"""
        if typ == "workid":
            return {"ok": False, "blocked": True, "msg": "作业不碰（workid 已拦截）"}
        # 阅读用 readv2，其他用 ananas/job/{type}
        path = "readv2" if typ == "read" else "document" if typ == "document" else "hyperlink"
        params = {
            "jobid": job.get("jobId", ""),
            "knowledgeid": str(knowledge_id or ""),
            "courseid": course.get("courseId", ""),
            "clazzid": course.get("clazzId", ""),
            "jtoken": job.get("jToken", ""),
        }
        if path != "readv2":
            params["_dc"] = str(now_ms())
        url = BASE_MOOC1 + "/ananas/job/" + path + "?" + urllib.parse.urlencode(params)
        # 占位页重试（与视频上报同理，最多 6 次）
        body = ""
        status = 0
        for attempt in range(6):
            status, body = self.get(url, {"Referer": BASE_MOOC2 + "/",
                                          "Connection": "close" if attempt else None})
            t = body.strip()
            if t.startswith("{"):
                break
            if attempt < 5:
                time.sleep(1.5)
        ok = status == 200 and '"status":false' not in body and '"success":false' not in body
        msg = ""
        try:
            j = json.loads(body)
            msg = j.get("msg") or j.get("message") or ""
        except Exception:
            pass
        return {"ok": ok, "status": status, "msg": msg, "body": body[:200]}


class EngineContext:
    """引擎内存态。数据库状态只用于展示，流程以这里为准。"""

    def __init__(self):
        self.current_qid = None
        self.force_qid = None   # 切课指定的目标课，_do_tick 优先认领
        self.cancel = threading.Event()
        self.risk_until = 0.0
        self.risk_ms = RISK_MIN_MS
        self.last_report = 0.0
        self.last_report_ts = 0.0
        self.task_start_ts = 0.0
        self.chapter_total = 0
        self.skip_reason = None    # 「无章节」这类跳过原因，写进日志备注
        self.rollback_counts = {}   # 章节未开放回滚次数（key: taskId-chapterId）
        self.phase = "idle"
        self.detail = ""
        self.position = 0
        self.duration = 0
        self.round = 0
        self.course = ""
        self.quiz_prepare = None   # (course, job, account, job_info) -> None，由 server 注入


class StudyEngine2:
    """命令驱动的串行刷课引擎。

    外部调用：
        start() / stop() / switch_to(qid) / snapshot()
    内部：worker 线程从 cmd_queue 取命令，逐个执行；刷课过程中
    每步检查 ctx.cancel，切课时置位即可打断，不依赖 DB 状态。
    """

    def __init__(self, store, log_fn=None, on_event=None, settings_fn=None):
        self.store = store
        self._log_fn = log_fn or (lambda m: None)
        # 日志回调自己出错（比如控制台编码炸了）不能把任务带崩
        self.log = self._safe_log
        self.on_event = on_event or (lambda t, d: None)
        # 设置读取（学习次数/通知/未开放策略）
        self.settings_fn = settings_fn or (lambda: {})
        self.ctx = EngineContext()
        self.cmd_q = queue.Queue()
        self.thread = None
        self.running = False

    def _safe_log(self, msg):
        try:
            self._log_fn(msg)
        except Exception:
            pass

    # ---- 外部控制

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        # 崩溃恢复：上次进程被强杀时任务会卡在 PROCESSING(1)，
        # 启动时统一退回 PENDING，否则永远没人认领。
        try:
            n = self.store.one(
                "SELECT COUNT(*) AS n FROM th_wk_queue WHERE status=?", (PROCESSING,))
            if n and n["n"]:
                self.store.execute(
                    "UPDATE th_wk_queue SET status=? WHERE status=?", (PENDING, PROCESSING))
                self.log("崩溃恢复：重置 {} 个中断任务".format(n["n"]))
        except Exception as e:
            self.log("崩溃恢复失败: {}".format(e))
        self.running = True
        # 刷课线程不用 daemon：退出时必须由 stop()/shutdown_all() 收尾，
        # 防止 SQLite 写一半或进度没上报（BUG-012）
        self.thread = threading.Thread(target=self._loop, daemon=False, name="engine-v2")
        self.thread.start()
        self.log("引擎 v2 启动")

    def stop(self):
        self.running = False
        self.ctx.cancel.set()
        self.cmd_q.put(("stop", None))
        if self.thread:
            self.thread.join(timeout=8)
        self.log("引擎 v2 停止")

    def switch_to(self, qid):
        row = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (qid,))
        if not row:
            return False
        # 立即重置目标课重试计数并设为强制目标，不排队等命令
        # （排队要等当前任务扫完章节/播完视频，用户点了半天没反应）
        self.store.execute(
            "UPDATE th_wk_queue SET priority=0, retry_count=0 WHERE id=?", (qid,))
        self.store.queue_set_status(qid, PENDING)
        self.ctx.force_qid = qid
        self.ctx.cancel.set()
        self.ctx.current_qid = None
        self.log("切课 → {}（立即切换）".format(row.get("course_name")))
        return True

    def snapshot(self):
        c = self.ctx
        return {"phase": c.phase, "detail": c.detail, "course": c.course,
                "position": c.position, "duration": c.duration, "round": c.round,
                "risk_until": max(c.risk_until, _risk_blocked_until),
                "current_qid": c.current_qid,
                "last_report_ts": c.last_report_ts, "task_start_ts": c.task_start_ts}

    # ---- 主循环

    def _loop(self):
        consecutive_fail = 0
        while self.running:
            try:
                cmd, arg = self.cmd_q.get(timeout=2.0)
            except queue.Empty:
                # 没有命令时，自动挑一个待处理任务
                cmd, arg = "tick", None
            try:
                if cmd == "stop":
                    break
                elif cmd == "switch":
                    self._do_switch(arg)
                elif cmd == "tick":
                    self._do_tick()
                # 成功执行一次就清零连续失败
                consecutive_fail = 0
            except Exception as e:
                consecutive_fail += 1
                self.ctx.phase = "error"
                self.ctx.detail = "{}: {}".format(type(e).__name__, e)
                self.log("引擎异常[{}] 连续{}次: {}\n{}".format(
                    cmd, consecutive_fail, self.ctx.detail,
                    traceback.format_exc(limit=4)))
                # 指数退避，上限 60 秒：避免瞬时故障刷屏，也避免把线程卡死
                backoff = min(60, 2 ** min(consecutive_fail, 6))
                time.sleep(backoff)
                # 连续失败太多时把当前任务退回队列，防止死循环卡一个任务
                if consecutive_fail >= 5:
                    qid = self.ctx.current_qid
                    if qid:
                        try:
                            self.store.queue_set_status(qid, PENDING, retry_delta=1)
                            self.log("连续失败熔断，任务退回队列: {}".format(qid))
                        except Exception:
                            pass
                        self.ctx.current_qid = None
                    consecutive_fail = 0

    def _do_switch(self, qid):
        self.ctx.cancel.clear()
        row = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (qid,))
        if not row:
            return
        # 当前任务回待处理（保留断点）
        if self.ctx.current_qid and self.ctx.current_qid != qid:
            self.store.queue_set_status(self.ctx.current_qid, PENDING)
        # 目标课提到队首 + 重置重试计数（否则到 MAX_AUTO_RETRY 上限的课
        # 会被 _do_tick 的 retry_count < MAX 条件排除，切了课永远不刷）
        self.store.execute(
            "UPDATE th_wk_queue SET priority=0, retry_count=0 WHERE id=?", (qid,))
        self.store.queue_set_status(qid, PENDING)
        self.ctx.current_qid = None
        self.log("切课就绪: {}".format(row.get("course_name")))
        # 立即认领目标课，不等下一轮 tick（切课要马上有反应）
        task = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (qid,))
        if task:
            self.ctx.current_qid = qid
            self.ctx.cancel.clear()
            try:
                self._run_task(task)
            except Exception as e:
                self.log("切课后执行失败: {}".format(e))
                self.store.queue_set_status(qid, PENDING)

    def _do_tick(self):
        if self.ctx.current_qid:
            return
        # 切课指定的目标课优先认领
        force = getattr(self.ctx, "force_qid", None)
        if force:
            task = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (force,))
            self.ctx.force_qid = None
            if task:
                self.ctx.current_qid = task["id"]
                self.ctx.cancel.clear()
                try:
                    self._run_task(task)
                except Exception as e:
                    self.log("切课执行失败: {}".format(e))
                    self.store.queue_set_status(task["id"], PENDING)
                finally:
                    # 和普通分支一样必须清空，否则引擎永久认领不到新任务
                    self.ctx.current_qid = None
                return
        rows = self.store.query(
            "SELECT * FROM th_wk_queue WHERE status IN (0,2) AND retry_count < {} "
            "ORDER BY priority ASC, creat_time ASC LIMIT 1".format(MAX_AUTO_RETRY))
        if not rows:
            self.ctx.phase = "idle"
            self.ctx.detail = "队列为空或都已完成"
            return
        task = rows[0]
        self.ctx.current_qid = task["id"]
        self.ctx.cancel.clear()
        try:
            self._run_task(task)
        except Exception as e:
            # 异常退出时任务可能卡在 PROCESSING(1)，必须退回 PENDING 才能被再次认领
            cur = self.store.one("SELECT status,retry_count FROM th_wk_queue WHERE id=?", (task["id"],))
            if cur and cur["status"] == PROCESSING:
                kind, retryable, hint = classify_error(e)
                retry = int(cur.get("retry_count") or 0)
                if not retryable:
                    # 编码/登录失效这类重试也没用：直接标异常并写明原因，别耗 5 次
                    self.store.queue_set_status(task["id"], ABNORMAL)
                    self.log("任务中止[{}]: {} — {}".format(
                        kind, task.get("course_name"), hint))
                    try:
                        log = self.store.log_latest(task["login_account"], task["course_name"])
                        if log:
                            self.store.log_update(log["id"], status=ABNORMAL,
                                                  error_message="[{}] {}".format(kind, hint))
                    except Exception:
                        pass
                elif kind == "network":
                    self.store.queue_set_status(task["id"], PENDING)
                    self.log("网络异常退回队列（不计重试）: {} ({})".format(
                        task.get("course_name"), e))
                    time.sleep(30)
                elif retry + 1 >= MAX_AUTO_RETRY:
                    self.store.queue_set_status(task["id"], ABNORMAL, retry_delta=1)
                    self.log("任务异常退回队列（已达重试上限 {}）: {} [{}] ({})".format(
                        MAX_AUTO_RETRY, task.get("course_name"), kind, e))
                else:
                    self.store.queue_set_status(task["id"], PENDING, retry_delta=1)
                    self.log("任务异常退回队列: {} [{}] ({})".format(
                        task.get("course_name"), kind, e))
            raise
        finally:
            self.ctx.current_qid = None
            self.ctx.phase = "idle"

    def _run_task(self, task):
        acc = task.get("login_account")
        self.ctx.course = task.get("course_name") or ""
        self.ctx.skip_reason = None
        self.ctx.phase = "prepare"
        self.ctx.detail = "准备中"
        self.log("开始任务: {}".format(self.ctx.course))

        user = self.store.get_user(acc)
        if not user or not user.get("cookies"):
            raise EngineError("账号 {} 没有有效 Cookie（请先登录）".format(acc))
        self.store.queue_set_status(task["id"], PROCESSING)
        net = NetClient(user["cookies"], account=user.get("account"), store=self.store)

        courses = net.courses()
        course = next((c for c in courses if c["courseId"] == task["course_id"]), None)
        if not course:
            course = next((c for c in courses if c.get("title", "").strip() == self.ctx.course.strip()), None)
        if not course:
            raise EngineError("课程不在账号下: {}".format(self.ctx.course))
        cfg = self.settings_fn() or {}
        self.ctx.detail = "扫描章节"
        ok = self._scan_and_study(net, course, task)
        if self.ctx.cancel.is_set():
            # 被切课打断：必须立即回 PENDING。
            # _do_switch 的回退分支在正常流程里不可达（_do_tick finally 已清空 current_qid）
            self.store.queue_set_status(task["id"], PENDING)
            self.log("任务被切课中断，已回队列")
            return

        # 任务点刷完后，若开启则刷章节学习次数
        if ok and cfg.get("add_learning_count"):
            try:
                target = int(cfg.get("learning_count_target") or 100)
                page = net.chapter_page(course)
                kids = list(dict.fromkeys(
                    re.findall(r'id=["\']cur(\d{1,20})["\']', page)))
                self.ctx.detail = "学习次数 0/{}".format(target)
                self.log("开始刷章节学习次数（目标 {} 次）".format(target))
                done = extras.increase_learning_count(
                    net, course, kids, target, log=self.log,
                    cancel=self.ctx.cancel,
                    progress=lambda d, t: setattr(
                        self.ctx, "detail", "学习次数 {}/{}".format(d, t)))
                self.log("学习次数完成 {}/{}".format(done, target))
            except Exception as e:
                self.log("学习次数失败（不影响任务点）: {}".format(e))

        self._finish(task, ok, None if ok else "未刷完",
                     remark=getattr(self.ctx, "skip_reason", None))
        # 完成/异常都推送通知
        try:
            url = (cfg.get("notify_url") or "").strip()
            if url:
                extras.notify(url,
                              "刷课完成" if ok else "刷课异常",
                              "{} · {}".format(self.ctx.course,
                                               "任务点已完成" if ok else "未刷完，请查看日志"),
                              log=self.log)
        except Exception:
            pass

    def _scan_and_study(self, net, course, task):
        page = net.chapter_page(course)
        ids = list(dict.fromkeys(re.findall(r'id=["\']cur(\d{1,20})["\']', page)))
        if not ids:
            ids = sorted(parse_chapter_pending(page).keys(), key=int)
        self.ctx.chapter_total = len(ids)
        if not ids:
            # 先分清两种情况，否则会把「登录掉了」当成「这课没章节」白跳过
            low = page.lower()
            if "passport" in low or "请登录" in page or "relogin" in low:
                raise EngineError("登录态失效，请重新登录后再刷")
            # 体育、讲座、阶段测试这类课程本来就没有章节页，
            # 之前当成异常抛出去，结果每门课重试 5 次、整队列空转。
            self.ctx.skip_reason = "无章节，已跳过"
            self.log("该课程没有章节（体育/讲座/阶段测试类常见），无需刷，直接标记完成")
            return True

        log = self.store.log_latest(task["login_account"], task["course_name"])
        if not log:
            log = self.store.log_new(task["login_account"], task["course_name"])
        start = int(log.get("current_chapter_index") or 0)
        failed = set(filter(None, (log.get("failed_chapters") or "").split(",")))

        # 待刷索引列表：正常情况下从断点继续；如果断点已到末尾但还有失败章节，
        # 本轮只重刷失败章节（对应 Java 的 retryOnly 机制）
        if start >= len(ids) and failed:
            todo = [i for i, kid in enumerate(ids) if kid in failed]
            self.log("断点已到末尾，本轮重刷 {} 个失败章节".format(len(todo)))
        elif start >= len(ids):
            # 已全部刷完且无失败 —— 视为完成
            self.log("所有章节已刷完")
            return True
        else:
            todo = list(range(start, len(ids)))

        # 用 while + 独立游标：for 循环里改 idx 不会回退，
        # 「章节未开放回滚」用 for 是无效的（会静默跳过未开放章节）。
        ti = 0
        while ti < len(todo):
            idx = todo[ti]
            if self.ctx.cancel.is_set():
                self.log("任务被取消")
                return False
            kid = ids[idx]
            self.ctx.phase = "chapter"
            self.ctx.detail = "章节 {}/{} ({})".format(idx + 1, len(ids), kid)
            self.log(self.ctx.detail)
            jobs, not_open = net.cards(course, kid)
            if not_open:
                # 未开放章节策略：retry（回滚重试，默认）/ ask（询问）/ continue（跳过）
                action = (self.settings_fn() or {}).get("notopen_action", "retry")
                if action == "continue":
                    self.log("章节未开放，按设置跳过: {}".format(kid))
                    ti += 1
                    continue
                if action == "ask":
                    # 询问一次，用户选择是否继续跳过后续未开放章节
                    if not getattr(self.ctx, "notopen_ask_done", False):
                        self.ctx.notopen_ask_done = True
                        ans = self._ask_notopen(kid)
                        self.ctx.notopen_skip = (ans == "continue")
                    if getattr(self.ctx, "notopen_skip", False):
                        self.log("章节未开放，按选择跳过: {}".format(kid))
                        ti += 1
                        continue
                # retry：回滚一个索引重试（对齐 Java RollBackManager，3 次上限）
                rollback_key = "{}-{}".format(task["id"], kid)
                cnt = int(self.ctx.rollback_counts.get(rollback_key, 0)) + 1
                self.ctx.rollback_counts[rollback_key] = cnt
                if cnt > 3:
                    self.log("章节未开放（已达回滚上限）: {}".format(kid))
                    failed.add(kid)
                    ti += 1
                else:
                    # 真正回退游标（for 循环里改 idx 无效）
                    ti = max(0, ti - 1)
                    self.log("章节未开放，回滚重试 {}/3: {}".format(cnt, kid))
                continue
            if not jobs and kid not in failed:
                self._advance(log, idx + 1, len(ids), failed)
                ti += 1
                continue
            chapter_ok = True
            for job in jobs:
                if self.ctx.cancel.is_set():
                    return False
                if job.get("type") == "video":
                    if not self._study_video(net, course, job, log):
                        chapter_ok = False
                elif job.get("type") in ("document", "read", "hyperlink"):
                    if not self._do_simple_job(net, course, job, log, kid):
                        chapter_ok = False
                elif job.get("type") == "workid":
                    # 作业不碰；章节测验交给已有答题模块抓题（不自动提交，人工确认）
                    cb = getattr(self.ctx, "quiz_prepare", None)
                    if cb:
                        try:
                            cb(course, job, task["login_account"], job)
                            self.log("[quiz] 已抓题待人工确认: {}".format(job.get("name")))
                        except Exception as e:
                            self.log("[quiz] 抓题失败: {}".format(e))
                    else:
                        self.log("[BLOCK] 作业不碰: {}".format(job.get("name")))
                else:
                    self.log("跳过未知任务点类型: {}".format(job.get("type")))
            if chapter_ok:
                failed.discard(kid)
            else:
                failed.add(kid)
            self._advance(log, idx + 1, len(ids), failed)
            ti += 1
        return not failed

    def _ask_notopen(self, kid):
        """遇到未开放章节时的询问。无人值守默认 continue（跳过），
        避免刷课线程被弹窗卡死。"""
        cb = getattr(self.ctx, "ask_notopen", None)
        if cb:
            try:
                return cb(kid)
            except Exception:
                pass
        self.log("未开放章节 {}：无人值守，自动跳过".format(kid))
        return "continue"

    def _do_simple_job(self, net, course, job, log, kid):
        """文档/阅读/超链接上报。作业 workid 绝不调用。"""
        typ = job.get("type", "")
        if typ == "workid":
            self.log("[BLOCK] 作业不碰: {}".format(job.get("name")))
            return False
        # Java CourseUtil 从 otherInfo 的 nodeId_XXX- 提取 knowledgeid，
        # 而不是直接用章节 id（curXXX）——两者不一致会导致上报被拒。
        m = re.search(r"nodeId_(.*?)-", job.get("otherInfo") or "")
        real_kid = m.group(1) if m else kid
        r = net.report_job_point(course, job, real_kid, typ)
        ok = r.get("ok", False)
        self.log("{}上报[{}]: {} {}".format(typ, r.get("status"),
                                          job.get("name", ""), "" if ok else r.get("msg", "")))
        if ok:
            self.on_event("job_done", {"type": typ, "job": job.get("name", "")})
        return ok

    def _study_video(self, net, course, job, log):
        info = net.video_status(job["objectId"])
        if not info:
            self.log("视频状态获取失败: {}".format(job.get("name")))
            return False
        dur = int(info.get("duration") or job.get("duration") or 0)
        job["duration"] = dur
        if dur <= 0:
            return False

        local = int(log.get("video_position_seconds") or 0) if log.get("video_position_job_id") == job["jobId"] else 0
        plat = int((job.get("playTime") or 0) / 1000)
        pt = min(max(max(local, plat), 0), max(0, dur - STEP_SECONDS))
        cap = max(0, dur - max(1, STEP_SECONDS))

        self.ctx.course = course.get("title", "")
        self.ctx.duration = dur
        self.ctx.position = pt
        self.ctx.phase = "video"
        self.ctx.detail = job.get("name", "")
        self.ctx.task_start_ts = time.time()
        self.ctx.last_report_ts = time.time()
        self.log("开始视频: {} ({}s, 从 {}s)".format(job.get("name"), dur, pt))
        self.on_event("video_start", {"job": job.get("name"), "duration": dur, "position": pt})

        step = int(job.get("reportTimeInterval") or 0) or STEP_SECONDS
        rts = parse_rt_candidates(job.get("otherInfo"))
        for rnd in range(MAX_ROUNDS):
            if self.ctx.cancel.is_set():
                return False
            self.ctx.round = rnd + 1
            # Java CourseUtil.videoProgressLog：每遍第一条以 isdrag=3(从头)/2(续播)
            # 发起起播报，之后 0，最后 4。缺了起播报协议不完整。
            start_isdrag = "3" if pt <= 0 else "2"
            try:
                net.report(course, job, info.get("dtoken", ""), pt, start_isdrag, "")
                self.log("起播报: {} @ {}s (isdrag={})".format(
                    job.get("name"), pt, start_isdrag))
            except Exception as e:
                self.log("起播报失败: {}".format(e))
            while pt < dur and not self.ctx.cancel.is_set():
                nxt = min(pt + step, dur)
                isdrag = "4" if nxt >= dur else "0"
                self._wait_slot(step)
                # Java CourseUtil：连续 6 次占位页就判本轮失败并退避，
                # 否则 404/202 会无限重试卡死 worker。
                report_fail = int(getattr(self.ctx, "report_fail", 0))
                if report_fail >= REPORT_MAX_RETRIES:
                    self.log("上报连续失败 {} 次，暂停本轮并退避".format(report_fail))
                    _enter_risk_backoff(self.log)
                    self.ctx.report_fail = 0
                    return False
                result = None
                for rt in rts:
                    result = net.report(course, job, info.get("dtoken", ""), nxt, isdrag, rt)
                    if result["ok"]:
                        break
                if result and result["passed"]:
                    self.store.log_update(log["id"], video_position_seconds=dur,
                                          video_position_job_id=job["jobId"],
                                          remark="任务完成", error_message=None)
                    self.log("视频计分: {}".format(job.get("name")))
                    self.on_event("video_done", job.get("name"))
                    return True
                if not result or not result["ok"]:
                    self.ctx.report_fail = report_fail + 1
                    self.log("上报失败: HTTP {} @ {}s (连续 {}/{})".format(
                        result["status"] if result else 0, nxt,
                        self.ctx.report_fail, REPORT_MAX_RETRIES))
                    time.sleep(3)
                    continue
                self.ctx.report_fail = 0
                # 当前章节未完成，进度算到「上一章 + 本章视频比例」；
                # 重刷失败章节时 current_chapter_index 是虚高值，不能直接当完成数
                total_chapters = max(1, int(self.ctx.chapter_total or 10))
                # current_chapter_index 表示「已完成章节数」；重刷时可能等于 total，clamp 避免假100%
                cur_idx = max(0, min(int(log.get("current_chapter_index") or 0),
                                     total_chapters - 1))
                frac = float(nxt) / max(1, dur)
                overall = min(99.0, (cur_idx + frac) * 100.0 / total_chapters)
                self.store.log_update(log["id"], video_position_seconds=nxt,
                                      video_position_job_id=job["jobId"],
                                      current_progress=overall,
                                      current_job=job.get("name", ""))
                log["current_progress"] = overall
                self.ctx.last_report_ts = time.time()
                self.ctx.position = nxt
                self.on_event("video_tick", {"job": job.get("name"), "position": nxt, "duration": dur})
                pt = nxt
            if self.ctx.cancel.is_set():
                return False
        return False

    def _wait_slot(self, step):
        left = self.ctx.last_report + max(1.0, float(step)) - time.time()
        if left > 0:
            # 分段等待，随时响应 cancel
            end = time.time() + left
            while time.time() < end and not self.ctx.cancel.is_set():
                time.sleep(min(0.5, end - time.time()))
        self.ctx.last_report = time.time()

    def _advance(self, log, idx, total, failed):
        done = max(0, min(idx, total) - len(failed))
        pct = min(99.0, done * 100.0 / max(1, total))
        self.store.log_update(log["id"], current_chapter_index=idx,
                              current_progress=pct,
                              failed_chapters=",".join(sorted(failed)) or None,
                              end_time=time.strftime("%Y-%m-%d %H:%M:%S"))

    def _finish(self, task, ok, reason, remark=None):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        log = self.store.log_latest(task["login_account"], task["course_name"])
        if ok:
            self.store.queue_set_status(task["id"], FINISHED)
            if log:
                self.store.log_update(log["id"], status=FINISHED, current_progress=100.0,
                                      remark=remark or "任务完成", error_message=None,
                                      end_time=now)
        else:
            retry = int(task.get("retry_count") or 0)
            if retry + 1 >= MAX_AUTO_RETRY:
                self.store.queue_set_status(task["id"], ABNORMAL, retry_delta=1)
            else:
                self.store.queue_set_status(task["id"], PENDING, retry_delta=1)
            if log:
                self.store.log_update(log["id"], status=ABNORMAL,
                                      error_message=reason, end_time=now)
        self.log("任务结束: {} → {}".format(self.ctx.course,
                                            "完成" if ok else reason))
        self.on_event("task_done", {"course": self.ctx.course, "ok": ok})
