# -*- coding: utf-8 -*-
"""SuperAutoStudy Python 刷课引擎。

替代 Java 后端 + MySQL 的核心逻辑：
- SQLite 持久化（queue / log / user / quiz 四张表）
- 超星协议：getEnc 签名、章节扫描、视频上报、风控退避
- 单线程调度，支持运行中立即切课

设计原则：只依赖标准库，不引入 requests / bs4，保证随包可用。
"""

import hashlib
import json
import os
import random
import re
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# ------------------------------------------------------------------ 常量

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0")
SEC_CH_UA = ('"Chromium";v="129", "Google Chrome";v="129", "Not=A?Brand";v="99"')
VIDEO_REFERER = "https://mooc1.chaoxing.com/ananas/modules/video/index.html?v=2023-1110-1610"

BASE_MOOC1 = "https://mooc1.chaoxing.com"
BASE_MOOC2 = "https://mooc2-ans.chaoxing.com"

# StudyPolicy 对齐 Java
STEP_SECONDS = 60
MAX_ROUNDS = 2
MAX_AUTO_RETRY = 5
RISK_MIN_MS = 180000
RISK_MAX_MS = 900000
RISK_WAIT_MAX_MS = 600000
REPORT_MAX_RETRIES = 6
REPORT_RETRY_DELAY = 2.0

# 状态
PENDING, PROCESSING, QUEUE, FINISHED, ABNORMAL, PAUSED = 0, 1, 2, 4, 5, 6
STATUS_TEXT = {0: "待处理", 1: "进行中", 2: "队列中", 4: "已完成", 5: "异常", 6: "暂停"}

# workid 是章节测验，Java SuperStarTaskServiceImpl 会调 prepareQuiz 抓题（不提交），
# 不能在这里过滤，否则 engine_v2 的 quiz_prepare 分支永远不可达。
SKIP_JOB_TYPES = set()


# ------------------------------------------------------------------ 工具

def now_ms():
    return int(time.time() * 1000)


def get_enc(clazz_id, job_id, object_id, playing_time, duration, user_id):
    """与 Java CourseUtil.getEnc 逐字一致。"""
    raw = "[{}][{}][{}][{}][{}][d_yHJ!$pdA~5][{}][0_{}]".format(
        clazz_id, user_id, job_id, object_id,
        int(playing_time) * 1000, int(duration) * 1000, int(duration))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def cookie_to_dict(cookie_str):
    """照抄 Java CourseUtil.convertCookieStringToMap：按 ", " 切，每段取 ";" 前的 k=v。
    expires=Wed, 06 Jan... 里的逗号会误切出无 "=" 的碎片，被自然忽略。
    """
    out = {}
    if not cookie_str:
        return out
    if cookie_str.startswith("[") and cookie_str.endswith("]"):
        cookie_str = cookie_str[1:-1]
    for entry in cookie_str.split(", "):
        first = entry.split(";")[0]
        k, sep, v = first.partition("=")
        if not sep:
            continue
        k, v = k.strip(), v.strip()
        if not k:
            continue
        if k in out:
            out[k] = out[k] + "," + v
        else:
            out[k] = v
    return out

def cookie_header(cookie_dict):
    return "; ".join("{}={}".format(k, v) for k, v in cookie_dict.items() if v)


# ------------------------------------------------------------------ 存储

class Store:
    """SQLite 持久化。线程安全：每个线程独立连接，写操作加锁。"""

    def __init__(self, path):
        self.path = path
        self._lock = threading.RLock()
        parent = os.path.dirname(path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=10000")
        return c

    def _init_schema(self):
        c = self._conn()
        try:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS th_wk_user (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT, password TEXT, school_name TEXT, name TEXT,
                fid TEXT, cookies TEXT
            );
            CREATE TABLE IF NOT EXISTS th_wk_queue (
                id TEXT PRIMARY KEY,
                login_account TEXT, password TEXT,
                course_id TEXT, course_name TEXT,
                priority INTEGER DEFAULT 1,
                status INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                creat_time TEXT,
                machine_num TEXT
            );
            CREATE TABLE IF NOT EXISTS th_wk_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                login_account TEXT, course_name TEXT,
                current_chapter_index INTEGER DEFAULT 0,
                chapter_id TEXT, failed_chapters TEXT,
                video_position_seconds INTEGER,
                video_position_job_id TEXT,
                current_job_id INTEGER DEFAULT 0,
                current_job TEXT,
                current_progress REAL DEFAULT 0,
                status INTEGER DEFAULT 0,
                error_message TEXT, remark TEXT,
                start_time TEXT, end_time TEXT,
                machine_num TEXT
            );
            CREATE TABLE IF NOT EXISTS th_wk_quiz (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT, course_id TEXT, course_name TEXT, job_id TEXT,
                title TEXT, paper_json TEXT, status INTEGER DEFAULT 1,
                error_message TEXT, create_time TEXT, update_time TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_log_acc_course
                ON th_wk_log(login_account, course_name, id);
            CREATE INDEX IF NOT EXISTS idx_queue_status ON th_wk_queue(status, priority);
            """)
            c.commit()
        finally:
            c.close()

    def query(self, sql, args=()):
        c = self._conn()
        try:
            return [dict(r) for r in c.execute(sql, args).fetchall()]
        finally:
            c.close()

    def one(self, sql, args=()):
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def execute(self, sql, args=()):
        with self._lock:
            c = self._conn()
            try:
                cur = c.execute(sql, args)
                c.commit()
                return cur.lastrowid
            finally:
                c.close()

    # ---- user
    def get_user(self, account=None):
        if account:
            return self.one("SELECT * FROM th_wk_user WHERE account=? ORDER BY id DESC LIMIT 1", (account,))
        return self.one("SELECT * FROM th_wk_user ORDER BY id DESC LIMIT 1")

    def save_user(self, account, password, cookies, school_name="", name="", fid=""):
        """只存会话 cookie，不存明文密码（BUG-007）。password 参数保留只为兼容旧调用。"""
        old = self.get_user(account)
        if old:
            self.execute("UPDATE th_wk_user SET password='',cookies=?,school_name=?,name=?,fid=? WHERE id=?",
                         (cookies, school_name, name, fid, old["id"]))
            return old["id"]
        return self.execute(
            "INSERT INTO th_wk_user(account,password,school_name,name,fid,cookies) VALUES(?,?,?,?,?,?)",
            (account, "", school_name, name, fid, cookies))

    def purge_passwords(self):
        """把历史版本存下的明文密码清空。"""
        n = 0
        for table in ("th_wk_user", "th_wk_queue"):
            try:
                before = self.one("SELECT COUNT(*) AS n FROM {} WHERE password IS NOT NULL AND password<>''".format(table))
                self.execute("UPDATE {} SET password='' WHERE password IS NOT NULL AND password<>''".format(table))
                n += int((before or {}).get("n") or 0)
            except Exception:
                pass
        return n

    # ---- queue
    def queue_all(self):
        return self.query("""SELECT q.*,
                (SELECT l.status FROM th_wk_log l
                  WHERE l.login_account=q.login_account AND l.course_name=q.course_name
                  ORDER BY l.id DESC LIMIT 1) AS lstatus,
                (SELECT l.current_progress FROM th_wk_log l
                  WHERE l.login_account=q.login_account AND l.course_name=q.course_name
                  ORDER BY l.id DESC LIMIT 1) AS progress,
                (SELECT l.current_job FROM th_wk_log l
                  WHERE l.login_account=q.login_account AND l.course_name=q.course_name
                  ORDER BY l.id DESC LIMIT 1) AS current_job
            FROM th_wk_queue q ORDER BY q.priority ASC, q.creat_time ASC""")

    def queue_add(self, course_id, course_name, account, password="", priority=1):
        existing = self.one("SELECT * FROM th_wk_queue WHERE course_id=? AND login_account=?",
                            (course_id, account))
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if existing:
            if existing["status"] == FINISHED:
                # 已完成课程重新加入：重置为待处理重新复核
                self.execute("""UPDATE th_wk_queue SET status=0,retry_count=0,priority=?,creat_time=?
                                WHERE id=?""", (priority, ts, existing["id"]))
            return existing["id"]
        qid = str(now_ms())
        self.execute("""INSERT INTO th_wk_queue
            (id,login_account,password,course_id,course_name,priority,status,retry_count,creat_time)
            VALUES(?,?,?,?,?,?,0,0,?)""",
                     (qid, account, "", course_id, course_name, priority, ts))
        return qid

    def queue_remove(self, qid):
        self.execute("DELETE FROM th_wk_queue WHERE id=?", (qid,))

    def queue_set_priority(self, qid, priority):
        self.execute("UPDATE th_wk_queue SET priority=? WHERE id=?", (priority, qid))

    def queue_set_status(self, qid, status, retry_delta=0):
        self.execute("UPDATE th_wk_queue SET status=?,retry_count=retry_count+? WHERE id=?",
                     (status, retry_delta, qid))

    # ---- log
    def log_latest(self, account, course_name):
        return self.one("""SELECT * FROM th_wk_log
                           WHERE login_account=? AND course_name=?
                           ORDER BY id DESC LIMIT 1""", (account, course_name))

    def log_new(self, account, course_name):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        lid = self.execute("""INSERT INTO th_wk_log
            (login_account,course_name,status,current_chapter_index,start_time)
            VALUES(?,?,?,0,?)""", (account, course_name, PROCESSING, ts))
        return self.one("SELECT * FROM th_wk_log WHERE id=?", (lid,))

    def log_update(self, lid, **fields):
        if not fields:
            return
        cols = ",".join("{}=?".format(k) for k in fields)
        self.execute("UPDATE th_wk_log SET {} WHERE id=?".format(cols),
                     tuple(fields.values()) + (lid,))

    def live_rows(self):
        """当前进行中的任务（供状态接口）。"""
        return self.query("""SELECT q.id,q.course_id,q.course_name,q.status,q.priority,
                    l.current_chapter_index,l.current_progress,l.current_job,l.status AS lstatus,
                    l.failed_chapters,l.video_position_seconds,l.video_position_job_id,
                    l.start_time,l.end_time,
                    l.error_message,l.remark
                 FROM th_wk_queue q LEFT JOIN th_wk_log l
                   ON l.id=(SELECT MAX(id) FROM th_wk_log WHERE login_account=q.login_account
                            AND course_name=q.course_name)
                 ORDER BY q.priority,q.creat_time""")


# ------------------------------------------------------------------ HTTP

def make_ssl_context():
    """HTTPS 上下文：默认校验证书（BUG-011）。

    以前全局设成 CERT_NONE，HTTPS 等于没有身份校验，Cookie/密码可能被中间人截走。
    只有明确设了环境变量 SAT_INSECURE_TLS=1（比如内网代理自签证书）才退回不校验。
    """
    ctx = ssl.create_default_context()
    if os.environ.get("SAT_INSECURE_TLS") == "1":
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


class ChaoxingClient:
    """超星协议客户端。默认校验证书。"""

    def __init__(self, cookies):
        self.ctx = make_ssl_context()
        self.cookies = cookie_to_dict(cookies) if isinstance(cookies, str) else dict(cookies)

    def request(self, url, data=None, headers=None, timeout=20, method=None):
        hdr = {
            "User-Agent": UA,
            "Sec-Ch-Ua": SEC_CH_UA,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Cookie": cookie_header(self.cookies),
        }
        if headers:
            hdr.update(headers)
        body = None
        if data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode("utf-8")
                hdr.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = data
        req = urllib.request.Request(url, data=body, headers=hdr, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self.ctx) as r:
                text = r.read().decode("utf-8", "replace")
                self._absorb_set_cookie(r.headers.get_all("Set-Cookie") or [])
                return r.status, text
        except urllib.error.HTTPError as e:
            self._absorb_set_cookie(e.headers.get_all("Set-Cookie") or [])
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            return 0, str(e)

    def _absorb_set_cookie(self, values):
        for v in values:
            kv = v.split(";", 1)[0]
            if "=" in kv:
                k, val = kv.split("=", 1)
                self.cookies[k.strip()] = val.strip()

    def cookie_string(self):
        return cookie_header(self.cookies)

    def uid(self):
        return self.cookies.get("_uid", "")

    def fid(self):
        return self.cookies.get("fid", "")

    def course_list(self, folder_id="0"):
        url = BASE_MOOC2 + "/mooc2-ans/visit/courselistdata"
        st, body = self.request(url, {
            "courseType": "1", "courseFolderId": folder_id,
            "Query": "", "superstarClass": "0",
        }, headers={"Origin": BASE_MOOC2, "Referer": BASE_MOOC2 + "/mooc2-ans/visit/interaction"})
        if st != 200:
            return []
        return parse_course_list(body)

    def student_course(self, course_id, clazz_id, cpi):
        url = (BASE_MOOC2 + "/mooc2-ans/mycourse/studentcourse?courseid={}&clazzid={}&cpi={}&ut=s"
               .format(course_id, clazz_id, cpi))
        return self.request(url)

    def knowledge_cards(self, course_id, clazz_id, knowledge_id, num, cpi):
        url = (BASE_MOOC1 + "/mooc-ans/knowledge/cards?clazzid={}&courseid={}&knowledgeid={}"
               "&num={}&ut=s&cpi={}&v=20160407-3&mooc2=1"
               .format(clazz_id, course_id, knowledge_id, num, cpi))
        for attempt in range(4):
            st, body = self.request(url, headers={"Referer": BASE_MOOC2 + "/"})
            if st == 200 and ("mArg=" in body or "章节未开放" in body):
                return st, body
            if st == 200 and body.strip():
                return st, body
            time.sleep(0.7)
        return st, body

    def video_status(self, object_id):
        url = BASE_MOOC1 + "/ananas/status/{}?k={}&flag=normal".format(object_id, self.fid())
        st, body = self.request(url, headers={"Referer": VIDEO_REFERER, "Host": "mooc1.chaoxing.com"})
        try:
            j = json.loads(body)
        except Exception:
            return None
        if j.get("status") != "success":
            return None
        return j

    def video_report(self, course, job, dtoken, playing_time, isdrag, rt):
        cpi = course.get("cpi", "")
        clazz_id = course.get("clazzId", "")
        course_id = course.get("courseId", "")
        object_id = job.get("objectId", "")
        job_id = job.get("jobId", "")
        duration = int(job.get("duration") or 0)
        user_id = self.uid()
        enc = get_enc(clazz_id, job_id, object_id, playing_time, duration, user_id)
        # Java 原样拼接 otherInfo，不做 URL 编码 —— 里面的 &courseId= 是独立参数
        other = job.get("otherInfo") or ""
        if "courseId" in other:
            mid_text = "otherInfo={}&".format(other)
        else:
            mid_text = "otherInfo={}&courseId={}&".format(other, course_id)
        url = (BASE_MOOC1 + "/mooc-ans/multimedia/log/a/{}/{}/"
               "?clazzId={}&playingTime={}&duration={}&clipTime=0_{}&objectId={}&{}"
               "jobid={}&userid={}&isdrag={}&view=pc&enc={}&rt={}&videoFaceCaptureEnc={}&dtype={}"
               "&_t={}&attDuration={}&attDurationEnc={}&courseEngineInfo=false").format(
            cpi, dtoken, clazz_id, playing_time, duration, duration, object_id,
            mid_text, job_id, user_id, isdrag, enc, rt,
            job.get("videoFaceCaptureEnc") or "", job.get("type") or "Video",
            now_ms(), job.get("attDuration") or duration,
            job.get("attDurationEnc") or "")
        st, body = self.request(url, headers={"Referer": VIDEO_REFERER, "Host": "mooc1.chaoxing.com"})
        passed = False
        if st == 200 and body.strip().startswith("{"):
            try:
                passed = bool(json.loads(body).get("isPassed", False))
            except Exception:
                pass
        return {"status": st, "passed": passed,
                "blocked": st != 200 and not body.strip().startswith("{")}


# ------------------------------------------------------------------ 页面解析

def parse_course_list(html):
    """从 courselidata 页面解析课程。每个课程块：
    <a class="color1" href="...stucoursemiddle?courseid=X&clazzid=Y&cpi=Z...">
    ...
    <span class="course-name ..." title="课程名">
    """
    out = []
    # 只取 color1 链接（每个课程一个），避免 tabindex 的重复链接
    heads = list(re.finditer(r'<a\s+class="color1"\s+href="([^"]*stucoursemiddle\?[^"]*)"', html, re.I))
    for i, m in enumerate(heads):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(m.group(1)).query)
        cid = (qs.get("courseid") or [""])[0]
        clz = (qs.get("clazzid") or [""])[0]
        if not cid or not clz:
            continue
        # 标题：从本链接之后到下一个链接之前找 course-name
        tail = html[m.end(): heads[i + 1].start() if i + 1 < len(heads) else m.end() + 5000]
        nm = re.search(r'class="course-name[^"]*"[^>]*title="([^"]*)"', tail, re.I)
        out.append({"courseId": cid, "clazzId": clz,
                    "cpi": (qs.get("cpi") or [""])[0],
                    "title": nm.group(1).strip() if nm else ""})
    return out

def parse_chapter_pending(html):
    out = {}
    for m in re.finditer(r'<div\s+id=["\']cur(\d{1,20})["\'](.*?)</div>', html, re.I | re.S):
        kid, seg = m.group(1), m.group(2)
        cnt = re.search(r'knowledgeJobCount["\']?\s*[:=]\s*["\']?(\d+)', seg, re.I)
        out[kid] = int(cnt.group(1)) if cnt else 0
    return out


def parse_course_card(html, include_passed=False):
    # 真实页面是 `mArg = {...};`（等号两边有空格），不是 `mArg={...}`
    m = re.search(r'mArg\s*=\s*(\{.*?\})\s*;', html, re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        arg = json.loads(raw)
    except Exception:
        return []
    # ktoken / mtEnc / defenc 这些参数不在 mArg 顶层，而是在 mArg.defaults 里。
    # 以前只在顶层找，取到的永远是空串，于是 api/work 一律 403（章节测验抓不到题）。
    d = arg.get("defaults") or {}
    defaults = {}
    for k in ("ktoken", "mtEnc", "reportTimeInterval", "defenc", "cardid",
              "cpi", "qnenc", "knowledgeid"):
        v = arg.get(k)
        if v is None or v == "":
            v = d.get(k)
        defaults[k] = "" if v is None else v
    jobs = []
    for att in arg.get("attachments", []) or []:
        typ = att.get("type", "")
        if typ in SKIP_JOB_TYPES:
            continue
        prop = att.get("property") or {}
        job_id = att.get("jobid") or prop.get("jobid") or ""
        if not job_id:
            continue
        passed = bool(att.get("isPassed", False))
        if passed and not include_passed:
            continue
        jobs.append({
            "jobId": job_id, "type": typ,
            # 作业/测验的名称在 property.title 里，attachments 顶层没有 name
            "name": att.get("name") or prop.get("name") or prop.get("title") or "",
            "objectId": att.get("objectId") or "",
            "duration": int(att.get("duration") or 0),
            "playTime": int(att.get("playTime") or 0),
            "otherInfo": att.get("otherInfo") or "",
            "jToken": att.get("jtoken") or defaults.get("ktoken", ""),
            "enc": att.get("enc") or "", "mid": att.get("mid") or "",
            "videoFaceCaptureEnc": att.get("videoFaceCaptureEnc") or "",
            "attDuration": int(att.get("attDuration") or 0),
            "attDurationEnc": att.get("attDurationEnc") or "",
            "passed": passed,
            "reportTimeInterval": int(defaults.get("reportTimeInterval") or 0),
            "ktoken": defaults.get("ktoken", ""),
        })
    return jobs


def parse_rt_candidates(other_info):
    out = []
    m = re.search(r'rt_([^\-]*)', other_info or "")
    if m and re.fullmatch(r'\d+(\.\d+)?', m.group(1)):
        out.append(m.group(1))
    for v in ("0.9", "1"):
        if v not in out:
            out.append(v)
    return out


# ------------------------------------------------------------------ 刷课引擎

class StudyEngine:
    """单线程刷课调度器。

    核心特性：
    - 单线程：同一时刻只推进一门课（符合超星风控要求）
    - 立即切课：switch_to(qid) 会中断当前任务，下一轮循环优先刷指定课程
    - 断点续刷：位置写入 th_wk_log，重启后从 max(本地,平台) 继续
    """

    def __init__(self, store, log_fn=None):
        self.store = store
        self.log_fn = log_fn or (lambda msg: None)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._current_qid = None
        self._switch_to = None
        self._lock = threading.RLock()
        self.risk_backoff_ms = RISK_MIN_MS
        self.risk_blocked_until = 0.0
        self.last_report_at = 0.0
        self.on_event = None  # 可选回调，通知前端

    # ---- 公开控制

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=False, name="study-engine")
        self._thread.start()
        self.log("引擎已启动（单线程）")

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        self.log("引擎已停止")

    def switch_to(self, qid):
        """立即切课：中断当前任务，把目标课设为下一个要刷的。"""
        row = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (qid,))
        if not row:
            return False
        with self._lock:
            self._switch_to = qid
            # 把目标课优先级临时提到最高，保证下一轮被选中
            self.store.execute("UPDATE th_wk_queue SET priority=0 WHERE id=?", (qid,))
            # 当前任务打回待处理（保留断点）
            if self._current_qid and self._current_qid != qid:
                self.store.queue_set_status(self._current_qid, PENDING)
            if self._current_qid == qid:
                self._switch_to = None
        self._wake.set()
        self.log("切课请求：{}".format(row.get("course_name")))
        return True

    @property
    def current_qid(self):
        return self._current_qid

    def log(self, msg):
        try:
            self.log_fn(msg)
        except Exception:
            pass

    # ---- 风控

    def await_risk_clear(self):
        """退避期内一条请求都不发。"""
        while not self._stop.is_set():
            left = self.risk_blocked_until - time.time()
            if left <= 0:
                return True
            if left > RISK_WAIT_MAX_MS / 1000.0:
                return False
            time.sleep(min(max(0.5, left), 5.0))
        return False

    def enter_risk_backoff(self):
        now = time.time()
        if now < self.risk_blocked_until:
            return
        self.risk_blocked_until = now + self.risk_backoff_ms / 1000.0
        self.risk_backoff_ms = min(RISK_MAX_MS, self.risk_backoff_ms * 2)
        self.log("风控退避 {:.0f} 秒".format(self.risk_blocked_until - now))

    def clear_risk_backoff(self):
        self.risk_backoff_ms = RISK_MIN_MS
        self.risk_blocked_until = 0.0

    def await_report_slot(self, step):
        """任意两次上报间隔 ≥ step 秒（1秒/秒，不倍速）。"""
        want = max(1.0, float(step))
        left = self.last_report_at + want - time.time()
        if left > 0:
            # 可被切课打断
            self._wake.wait(timeout=left)
            self._wake.clear()
        self.last_report_at = time.time()

    # ---- 主循环

    def _run(self):
        while not self._stop.is_set():
            try:
                row = self._pick_next()
                if not row:
                    self._current_qid = None
                    self._wake.wait(timeout=3.0)
                    self._wake.clear()
                    continue
                with self._lock:
                    self._current_qid = row["id"]
                    self._switch_to = None
                self._execute_task(row)
            except Exception as e:
                self.log("引擎异常：{}".format(e))
                time.sleep(2)
            finally:
                with self._lock:
                    self._current_qid = None

    def _pick_next(self):
        # 有进行中/排队中的任务时不认领新的（单课串行）
        busy = self.store.one("SELECT id FROM th_wk_queue WHERE status IN (1,2) LIMIT 1")
        if busy:
            return None
        rows = self.store.query(
            "SELECT * FROM th_wk_queue WHERE status=0 AND retry_count<? "
            "ORDER BY priority ASC, creat_time ASC LIMIT 1", (MAX_AUTO_RETRY,))
        if not rows:
            return None
        row = rows[0]
        if self.store.execute("UPDATE th_wk_queue SET status=2 WHERE id=? AND status=0",
                              (row["id"],)).rowcount > 0:
            return row
        return None

    def _execute_task(self, task):
        account = task.get("login_account")
        user = self.store.get_user(account)
        if not user or not user.get("cookies"):
            self.store.queue_set_status(task["id"], ABNORMAL)
            self.log("任务 {} 无登录态".format(task.get("course_name")))
            return
        if not self.await_risk_clear():
            self.store.queue_set_status(task["id"], PENDING)
            return

        self.store.queue_set_status(task["id"], PROCESSING)
        log = self.store.log_latest(account, task["course_name"])
        if log:
            self.store.log_update(log["id"], status=PROCESSING, error_message=None,
                                  remark=None, end_time=None)
        else:
            log = self.store.log_new(account, task["course_name"])

        client = ChaoxingClient(user["cookies"])
        courses = client.course_list()
        course = next((c for c in courses if c["courseId"] == task["course_id"]), None)
        if not course:
            course = next((c for c in courses if c.get("title", "").strip() == task["course_name"].strip()), None)
        if not course:
            self._finish_task(task, log, False, "课程不在账号下")
            return

        ok = self._process_course(client, course, task, log)
        self._finish_task(task, log, ok, None if ok else "未刷完")

    def _finish_task(self, task, log, ok, reason):
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if ok:
            self.store.queue_set_status(task["id"], FINISHED)
            self.store.log_update(log["id"], status=FINISHED, current_progress=100.0,
                                  remark="任务完成", error_message=None, end_time=now)
        else:
            retry = task.get("retry_count") or 0
            if retry + 1 >= MAX_AUTO_RETRY:
                self.store.queue_set_status(task["id"], ABNORMAL, retry_delta=1)
                self.store.log_update(log["id"], status=ABNORMAL,
                                      error_message=reason or "未刷完", end_time=now)
            else:
                self.store.queue_set_status(task["id"], PENDING, retry_delta=1)
                self.store.log_update(log["id"], status=ABNORMAL,
                                      error_message=reason or "未刷完", end_time=now)
        self.log("课程{}：{}".format(task.get("course_name"), "完成" if ok else reason))
        if self.on_event:
            self.on_event("task_done", task.get("course_name"))

    def _process_course(self, client, course, task, log):
        """遍历章节刷任务点。返回是否全部完成。"""
        st, page = client.student_course(course["courseId"], course["clazzId"], course.get("cpi", ""))
        if st != 200:
            return False
        pending = parse_chapter_pending(page)
        # 章节列表：从页面里的 li[data-id] 或 curN 提取
        chapter_ids = re.findall(r'id=["\']cur(\d{1,20})["\']', page)
        if not chapter_ids:
            chapter_ids = sorted(pending.keys(), key=lambda x: int(x))
        total = len(chapter_ids)
        if not total:
            return False

        start_idx = int(log.get("current_chapter_index") or 0)
        chap_id = log.get("chapter_id")
        if chap_id and chap_id in chapter_ids:
            start_idx = chapter_ids.index(chap_id)
        start_idx = min(start_idx, total)

        failed = set(filter(None, (log.get("failed_chapters") or "").split(",")))
        all_ok = True
        for idx in range(start_idx, total):
            if self._stop.is_set():
                return False
            # 切课检查：目标课被换掉时立即让出
            with self._lock:
                if self._switch_to and self._switch_to != task["id"]:
                    return False
            kid = chapter_ids[idx]
            self.log("刷章节 {}/{}：{}".format(idx + 1, total, kid))
            if pending.get(kid, 0) == 0 and kid not in failed:
                self._advance(log, idx + 1, total, "")
                continue

            jobs = []
            for num in ("0", "1", "2"):
                st, html = client.knowledge_cards(course["courseId"], course["clazzId"], kid, num,
                                                  course.get("cpi", ""))
                found = parse_course_card(html, include_passed=False)
                jobs.extend(found)
                if "章节未开放" in html:
                    break
            if not jobs:
                self._advance(log, idx + 1, total, "")
                continue

            chapter_ok = True
            for job in jobs:
                if self._stop.is_set():
                    return False
                typ = job.get("type", "")
                if typ == "video":
                    if not self._study_video(client, course, job, log, kid):
                        chapter_ok = False
                else:
                    # document/read/hyperlink 的上报在 Java 里另走 ananas/job，
                    # 这里先标记未通过，避免假完成
                    chapter_ok = False
            if not chapter_ok:
                failed.add(kid)
            self._advance(log, idx + 1, total, ",".join(sorted(failed)))
        return all_ok and not failed

    def _advance(self, log, idx, total, failed_str):
        self.store.log_update(log["id"],
                              current_chapter_index=idx,
                              current_progress=min(100.0, idx * 100.0 / max(1, total)),
                              failed_chapters=failed_str or None,
                              end_time=time.strftime("%Y-%m-%d %H:%M:%S"))

    def _study_video(self, client, course, job, log, chapter_id):
        info = client.video_status(job["objectId"])
        if not info:
            return False
        duration = int(info.get("duration") or job.get("duration") or 0)
        job["duration"] = duration
        if duration <= 0:
            return False

        # 断点：max(本地同 job 位置, 平台记录位置)
        local = 0
        if log.get("video_position_job_id") == job["jobId"]:
            local = int(log.get("video_position_seconds") or 0)
        platform = int((job.get("playTime") or 0) / 1000)
        start = max(local, platform)
        start = min(max(start, 0), max(0, duration - STEP_SECONDS))
        cap = max(0, duration - max(1, STEP_SECONDS))

        step = int(job.get("reportTimeInterval") or 0) or STEP_SECONDS
        self.store.log_update(log["id"], current_job=job.get("name", ""),
                              video_position_seconds=start,
                              video_position_job_id=job["jobId"],
                              start_time=time.strftime("%Y-%m-%d %H:%M:%S"))
        if self.on_event:
            self.on_event("video_start", {"job": job.get("name", ""), "duration": duration,
                                          "position": start, "course": course.get("title", "")})

        rts = parse_rt_candidates(job.get("otherInfo"))
        for rnd in range(MAX_ROUNDS):
            if self._stop.is_set():
                return False
            if not self.await_risk_clear():
                return False
            pt = start
            first = True
            while pt < duration:
                if self._stop.is_set():
                    return False
                with self._lock:
                    if self._switch_to and self._switch_to != log.get("_qid"):
                        # 切课：保留当前断点后让出
                        self.store.log_update(log["id"], video_position_seconds=pt,
                                              video_position_job_id=job["jobId"])
                        return False
                nxt = min(pt + step, duration)
                isdrag = "4" if nxt >= duration else ("0" if first else "0")
                self.await_report_slot(step)
                result = None
                for rt in rts:
                    result = client.video_report(course, job, info.get('dtoken', ''), nxt, isdrag, rt)
                    if result["status"] == 200:
                        break
                    if result["status"] == 403:
                        continue
                if result and result["passed"]:
                    self.clear_risk_backoff()
                    self.store.log_update(log["id"], video_position_seconds=duration,
                                          video_position_job_id=job["jobId"],
                                          remark="任务完成", error_message=None)
                    if self.on_event:
                        self.on_event("video_done", job.get("name", ""))
                    return True
                if result and result["blocked"]:
                    self.enter_risk_backoff()
                    break
                self.store.log_update(log["id"], video_position_seconds=nxt,
                                      video_position_job_id=job["jobId"])
                if self.on_event:
                    self.on_event("video_tick", {"job": job.get("name", ""), "position": nxt,
                                                 "duration": duration, "round": rnd + 1})
                pt = nxt
                first = False
        return False


def parse_course_folder(html):
    """移植 Java Decode.decodeCourseFolder：ul.file-list > li[fileid]。"""
    out = []
    for m in re.finditer(r'<li[^>]*fileid=["\']([^"\']+)["\'][^>]*>(.*?)</li>',
                         html or "", re.I | re.S):
        fid = m.group(1)
        rm = re.search(r'<input[^>]*class=["\'][^"\']*rename-input[^"\']*["\'][^>]*'
                       r'value=["\']([^"\']*)["\']', m.group(2), re.I)
        if not rm:
            rm = re.search(r'<input[^>]*value=["\']([^"\']*)["\'][^>]*'
                           r'class=["\'][^"\']*rename-input', m.group(2), re.I)
        out.append({"id": fid, "rename": html_unescape(rm.group(1)) if rm else ""})
    return out


def parse_course_point(html):
    """移植 Java Decode.decodeCoursePoint：章节 id → {title, job_count, locked}。"""
    points = {}
    has_locked = False
    # 直接遍历所有 li，不依赖 chapter_unit 容器（兼容有无引号的 class）
    for lm in re.finditer(r'<li[^>]*>(.*?)</li>', html or "", re.I | re.S):
        seg = lm.group(1)
        dm = re.search(r"""<div[^>]*id=['"]?(cur[0-9]{1,20})""", seg, re.I)
        if not dm:
            continue
        kid = dm.group(1)
        tm = re.search(r'<a[^>]*class=["\'][^"\']*clicktitle[^"\']*["\'][^>]*>(.*?)</a>',
                       seg, re.I | re.S)
        title = html_unescape(strip_tags(tm.group(1))) if tm else ""
        job_count = 1
        km = re.search(
            r'<input[^>]*class=["\'][^"\']*knowledgeJobCount[^"\']*["\'][^>]*'
            r'value=["\'](-?\d+)["\']', seg, re.I)
        if not km:
            km = re.search(
                r'<input[^>]*value=["\'](-?\d+)["\'][^>]*class=["\'][^"\']*knowledgeJobCount',
                seg, re.I)
        locked = False
        if km:
            try:
                job_count = int(km.group(1))
            except ValueError:
                job_count = 1
        elif "解锁" in seg or "bntHoverTips" in seg:
            locked = True
            has_locked = True
        points[kid] = {"id": kid, "title": title,
                       "job_count": job_count, "locked": locked}
    return {"points": points, "has_locked": has_locked}


def html_unescape(s):
    import html as _html
    return _html.unescape(s or "")


def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()
