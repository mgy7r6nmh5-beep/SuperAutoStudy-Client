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
import urllib.error
import urllib.parse
import urllib.request

# 引用 v1 里已验证正确的协议层和存储层
from engine import (Store, UA, SEC_CH_UA, VIDEO_REFERER, BASE_MOOC1, BASE_MOOC2,
                    get_enc, cookie_to_dict, cookie_header, now_ms,
                    parse_chapter_pending, parse_course_card, parse_rt_candidates,
                    STEP_SECONDS, MAX_ROUNDS, MAX_AUTO_RETRY, RISK_MIN_MS, RISK_MAX_MS,
                    RISK_WAIT_MAX_MS, PENDING, PROCESSING, QUEUE, FINISHED, ABNORMAL,
                    STATUS_TEXT)


class EngineError(Exception):
    pass


class NetClient:
    """带强制超时的 HTTP 客户端。任何请求都不会无限阻塞。"""

    def __init__(self, cookies, timeout=15):
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE
        self.cookies = cookie_to_dict(cookies) if isinstance(cookies, str) else dict(cookies)
        self.timeout = timeout

    def get(self, url, headers=None):
        return self._req(url, None, headers, "GET")

    def post(self, url, data, headers=None):
        return self._req(url, data, headers, "POST")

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
        req = urllib.request.Request(url, data=body, headers=hdr, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                text = r.read().decode("utf-8", "replace")
                self._cookies(r.headers.get_all("Set-Cookie") or [])
                return r.status, text
        except urllib.error.HTTPError as e:
            self._cookies(e.headers.get_all("Set-Cookie") or [])
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            return 0, "{}: {}".format(type(e).__name__, e)

    def _cookies(self, values):
        for v in values:
            kv = v.split(";", 1)[0]
            if "=" in kv:
                k, val = kv.split("=", 1)
                if k.strip().lower() not in ("path", "domain", "expires", "max-age"):
                    self.cookies[k.strip()] = val.strip()

    @property
    def uid(self):
        return self.cookies.get("_uid", "")

    @property
    def fid(self):
        return self.cookies.get("fid", "")

    def courses(self):
        st, body = self.post(BASE_MOOC2 + "/mooc2-ans/visit/courselistdata",
                             {"courseType": "1", "courseFolderId": "0", "Query": "",
                              "superstarClass": "0"},
                             {"Origin": BASE_MOOC2,
                              "Referer": BASE_MOOC2 + "/mooc2-ans/visit/interaction"})
        if st != 200:
            raise EngineError("课程列表请求失败: HTTP {}".format(st))
        from engine import parse_course_list
        return parse_course_list(body)

    def chapter_page(self, course):
        url = (BASE_MOOC2 + "/mooc2-ans/mycourse/studentcourse?courseid={}&clazzid={}&cpi={}&ut=s"
               .format(course["courseId"], course["clazzId"], course.get("cpi", "")))
        st, body = self.get(url)
        if st != 200:
            raise EngineError("章节页请求失败: HTTP {}".format(st))
        return body

    def cards(self, course, kid):
        """三个 num 都试，直到拿到 mArg。"""
        out = []
        for num in ("0", "1", "2"):
            url = (BASE_MOOC1 + "/mooc-ans/knowledge/cards?clazzid={}&courseid={}&knowledgeid={}"
                   "&num={}&ut=s&cpi={}&v=20160407-3&mooc2=1"
                   .format(course["clazzId"], course["courseId"], kid, num,
                           course.get("cpi", "")))
            st, body = self.get(url, {"Referer": BASE_MOOC2 + "/"})
            if st != 200:
                continue
            jobs = parse_course_card(body, include_passed=False)
            out.extend(jobs)
            if "mArg" in body:
                break
        return out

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
        self.cancel = threading.Event()
        self.risk_until = 0.0
        self.risk_ms = RISK_MIN_MS
        self.last_report = 0.0
        self.last_report_ts = 0.0
        self.task_start_ts = 0.0
        self.chapter_total = 0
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

    def __init__(self, store, log_fn=None, on_event=None):
        self.store = store
        self.log = log_fn or (lambda m: None)
        self.on_event = on_event or (lambda t, d: None)
        self.ctx = EngineContext()
        self.cmd_q = queue.Queue()
        self.thread = None
        self.running = False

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
        self.thread = threading.Thread(target=self._loop, daemon=True, name="engine-v2")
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
        self.ctx.cancel.set()
        self.cmd_q.put(("switch", qid))
        self.log("切课 → {}".format(row.get("course_name")))
        return True

    def snapshot(self):
        c = self.ctx
        return {"phase": c.phase, "detail": c.detail, "course": c.course,
                "position": c.position, "duration": c.duration, "round": c.round,
                "risk_until": c.risk_until, "current_qid": c.current_qid,
                "last_report_ts": c.last_report_ts, "task_start_ts": c.task_start_ts}

    # ---- 主循环

    def _loop(self):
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
            except Exception as e:
                self.ctx.phase = "error"
                self.ctx.detail = "{}: {}".format(type(e).__name__, e)
                self.log("引擎异常[{}]: {}".format(cmd, self.ctx.detail))
                time.sleep(1)

    def _do_switch(self, qid):
        self.ctx.cancel.clear()
        row = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (qid,))
        if not row:
            return
        # 当前任务回待处理（保留断点）
        if self.ctx.current_qid and self.ctx.current_qid != qid:
            self.store.queue_set_status(self.ctx.current_qid, PENDING)
        # 目标课提到队首
        self.store.execute("UPDATE th_wk_queue SET priority=0 WHERE id=?", (qid,))
        self.store.queue_set_status(qid, PENDING)
        self.ctx.current_qid = None
        self.log("切课就绪")

    def _do_tick(self):
        if self.ctx.current_qid:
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
                retry = int(cur.get("retry_count") or 0)
                if retry + 1 >= MAX_AUTO_RETRY:
                    self.store.queue_set_status(task["id"], ABNORMAL, retry_delta=1)
                else:
                    self.store.queue_set_status(task["id"], PENDING, retry_delta=1)
                self.log("任务异常退回队列: {} ({})".format(task.get("course_name"), e))
            raise
        finally:
            self.ctx.current_qid = None
            self.ctx.phase = "idle"

    def _run_task(self, task):
        acc = task.get("login_account")
        self.ctx.course = task.get("course_name") or ""
        self.ctx.phase = "prepare"
        self.ctx.detail = "准备中"
        self.log("开始任务: {}".format(self.ctx.course))

        user = self.store.get_user(acc)
        if not user or not user.get("cookies"):
            raise EngineError("账号 {} 没有有效 Cookie（请先登录）".format(acc))
        self.store.queue_set_status(task["id"], PROCESSING)
        net = NetClient(user["cookies"])

        courses = net.courses()
        course = next((c for c in courses if c["courseId"] == task["course_id"]), None)
        if not course:
            course = next((c for c in courses if c.get("title", "").strip() == self.ctx.course.strip()), None)
        if not course:
            raise EngineError("课程不在账号下: {}".format(self.ctx.course))
        self.ctx.detail = "扫描章节"
        ok = self._scan_and_study(net, course, task)
        if self.ctx.cancel.is_set():
            # 被切课打断：任务已在 _do_switch 里回 PENDING，这里不要再判失败/加重试
            self.log("任务被切课中断，保留断点")
            return
        self._finish(task, ok, None if ok else "未刷完")

    def _scan_and_study(self, net, course, task):
        page = net.chapter_page(course)
        ids = list(dict.fromkeys(re.findall(r'id=["\']cur(\d{1,20})["\']', page)))
        if not ids:
            ids = sorted(parse_chapter_pending(page).keys(), key=int)
        self.ctx.chapter_total = len(ids)
        if not ids:
            # 章节页为空可能是占位页/未开放，不能当成功，否则课程会被误标完成
            raise EngineError("没有扫到章节（页面可能是占位页或课程未开放）")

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

        for idx in todo:
            if self.ctx.cancel.is_set():
                self.log("任务被取消")
                return False
            kid = ids[idx]
            self.ctx.phase = "chapter"
            self.ctx.detail = "章节 {}/{} ({})".format(idx + 1, len(ids), kid)
            self.log(self.ctx.detail)
            jobs = net.cards(course, kid)
            if not jobs and kid not in failed:
                self._advance(log, idx + 1, len(ids), failed)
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
        return not failed

    def _do_simple_job(self, net, course, job, log, kid):
        """文档/阅读/超链接上报。作业 workid 绝不调用。"""
        typ = job.get("type", "")
        if typ == "workid":
            self.log("[BLOCK] 作业不碰: {}".format(job.get("name")))
            return False
        r = net.report_job_point(course, job, kid, typ)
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
            while pt < dur and not self.ctx.cancel.is_set():
                nxt = min(pt + step, dur)
                isdrag = "4" if nxt >= dur else "0"
                self._wait_slot(step)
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
                    self.log("上报失败: HTTP {} @ {}s".format(
                        result["status"] if result else 0, nxt))
                    time.sleep(3)
                    continue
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

    def _finish(self, task, ok, reason):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        log = self.store.log_latest(task["login_account"], task["course_name"])
        if ok:
            self.store.queue_set_status(task["id"], FINISHED)
            if log:
                self.store.log_update(log["id"], status=FINISHED, current_progress=100.0,
                                      remark="任务完成", error_message=None, end_time=now)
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
