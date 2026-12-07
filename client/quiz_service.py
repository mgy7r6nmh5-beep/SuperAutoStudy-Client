# -*- coding: utf-8 -*-
"""章节测验服务（Python 版，替代 Java QuizService）。

- 抓题：/mooc-ans/api/work（带 ktoken），解析题目/选项/提交表单
- AI 建议：OpenAI 兼容接口（复用 app/ai-config.json）
- 手动控制：默认全部人工确认；用户改完答案再提交
- 作业 workid：本模块只处理「章节测验」，抓取时由调用方决定，不自动提交作业
- 存储：SQLite th_wk_quiz 表（与 engine.Store 同一个库）
"""

import html
import json
import os
import re
import time
import urllib.parse
import urllib.request

import engine
from engine import Store, BASE_MOOC1, BASE_MOOC2, now_ms

STATUS_PENDING, STATUS_SUBMITTED, STATUS_FAILED, STATUS_SKIPPED, STATUS_BROKEN = 1, 2, 3, 4, 5

# 题型码 → 名称（对齐 Java QuestionTypeConstant）
TYPE_NAMES = {1: "single", 2: "multiple", 3: "judge", 4: "blank", 5: "short"}
QZ_TYPE_NAME = {"single": "单选题", "multiple": "多选题", "judge": "判断题",
                "blank": "填空题", "short": "简答题"}


def strip_tags(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def strip_type_tag(s):
    return re.sub(r"^【[^】]*】", "", s or "").strip()


class QuizService:
    def __init__(self, store, net, ai_config_fn=None, ai_endpoint_fn=None):
        self.store = store
        self.net = net
        # 复用 server.py 现成的 AI 配置读取/地址拼接，不另起炉灶
        self.ai_config_fn = ai_config_fn
        self.ai_endpoint_fn = ai_endpoint_fn
        self._ensure_table()

    def _ensure_table(self):
        self.store.execute("""CREATE TABLE IF NOT EXISTS th_wk_quiz (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT, course_id TEXT, course_name TEXT, job_id TEXT,
            title TEXT, paper_json TEXT, status INTEGER DEFAULT 1,
            error_message TEXT, create_time TEXT, update_time TEXT
        )""")

    # ---- 列表 / 计数

    def list(self, account, limit=30):
        rows = self.store.query(
            "SELECT * FROM th_wk_quiz WHERE account=? AND status IN (1,5) "
            "ORDER BY id DESC LIMIT ?", (account, limit))
        out = []
        for r in rows:
            try:
                p = json.loads(r["paper_json"] or "{}")
            except Exception:
                p = {}
            out.append({
                "id": r["id"], "account": r["account"],
                "course_name": r["course_name"], "title": r["title"],
                "status": r["status"], "error_message": r["error_message"],
                "create_time": r["create_time"], "update_time": r["update_time"],
                "questions": p.get("questions", []),
                "ai": p.get("ai", {}),
                "submit_action": p.get("submit_action", ""),
                "page_url": p.get("page_url", ""),
                "already_submitted": p.get("already_submitted", False),
            })
        return out

    def pending_count(self, account):
        r = self.store.one(
            "SELECT COUNT(*) AS n FROM th_wk_quiz WHERE account=? AND status IN (1,5)",
            (account,))
        return r["n"] if r else 0

    def recent(self, account, limit=10):
        rows = self.store.query(
            "SELECT * FROM th_wk_quiz WHERE account=? AND status=2 "
            "ORDER BY update_time DESC LIMIT ?", (account, limit))
        out = []
        for r in rows:
            try:
                p = json.loads(r["paper_json"] or "{}")
            except Exception:
                p = {}
            out.append({
                "id": r["id"], "title": r["title"],
                "course_name": r["course_name"],
                "score": p.get("score"), "full_score": p.get("full_score"),
                "score_at": p.get("score_at"), "update_time": r["update_time"],
            })
        return out

    # ---- 抓题

    def prepare(self, course, job, account, job_info=None):
        """抓一份章节测验并落库（status=1 待人工确认）。workid 由调用方保证是测验不是作业。"""
        ji = job_info or {}
        other = job.get("otherInfo") or ""
        knowledge_id = ji.get("knowledgeid") or ""
        cpi = ji.get("cpi") or ""
        if not knowledge_id:
            m = re.search(r"nodeId_(.*?)-", other)
            if m:
                knowledge_id = m.group(1)
        if not cpi:
            m = re.search(r"cpi_(\d+)", other)
            if m:
                cpi = m.group(1)
        work_id = (job.get("jobId") or "").replace("work-", "")

        # 建课程上下文
        self.net.get(BASE_MOOC1 + "/visit/stucoursemiddle?courseid={}&clazzid={}&vc=1&cpi={}"
                     .format(course["courseId"], course["clazzId"], cpi))

        url = (BASE_MOOC1 + "/mooc-ans/api/work?api=1&workId={}&jobid={}&originJobId={}"
               "&needRedirect=true&skipHeader=true&knowledgeid={}&ktoken={}&cpi={}"
               "&ut=s&clazzId={}&enc={}&mooc2=1&courseid={}").format(
            work_id, job.get("jobId", ""), job.get("jobId", ""), knowledge_id,
            ji.get("ktoken") or job.get("ktoken") or "", cpi, course["clazzId"],
            job.get("enc", ""), course["courseId"])

        paper = None
        err = ""
        for attempt in range(3):
            st, body = self.net.get(url, {"Referer": BASE_MOOC2 + "/",
                                          "Connection": "close" if attempt else None})
            if st == 200 and "singleQuesId" in body:
                paper = self._parse_paper(body, url)
                break
            if "selectWorkQuestionYiPiYue" in body or "已提交" in body:
                paper = {"questions": [], "already_submitted": True,
                         "title": job.get("name", ""), "page_url": url}
                break
            err = "HTTP {} / {}".format(st, body[:120])
            time.sleep(1)
        if not paper:
            return self._save_raw(account, course, job, None, STATUS_BROKEN, err)

        # AI 建议（默认不自动提交，全部人工确认）
        ai = self._ai_suggest(paper)
        paper["ai"] = ai
        return self._save_raw(account, course, job, paper, STATUS_PENDING, "")

    def _parse_paper(self, body, page_url):
        """用正则解析试卷 HTML。"""
        paper = {"questions": [], "form": {}, "submit_action": "",
                 "page_url": page_url, "already_submitted": False,
                 "title": "", "ai": {}}
        m = re.search(r"<form[^>]*action=[\"']([^\"']+)[\"'][^>]*>", body, re.I)
        if m:
            paper["submit_action"] = html.unescape(m.group(1))
        form_seg = body[m.start():m.end()] if m else body
        # 隐藏字段
        for im in re.finditer(r'<input[^>]*name=["\']([^"\']+)["\'][^>]*>', form_seg, re.I):
            name = im.group(1)
            if name.startswith("answer") or name.startswith("answertype"):
                continue
            vm = re.search(r'value=["\']([^"\']*)["\']', im.group(0), re.I)
            paper["form"][name] = html.unescape(vm.group(1)) if vm else ""
        # 题目
        for qm in re.finditer(r'<div[^>]*class=["\'][^"\']*singleQuesId[^"\']*["\'][^>]*data=["\']([^"\']+)["\'][^>]*>(.*?)(?=<div[^>]*singleQuesId|</form>)',
                              body, re.I | re.S):
            qid, seg = qm.group(1), qm.group(2)
            tm = re.search(r'<div[^>]*class=["\'][^"\']*TiMu[^"\']*["\'][^>]*data=["\'](\d+)["\']', seg, re.I)
            code = int(tm.group(1)) if tm else 1
            typ = TYPE_NAMES.get(code, "single")
            title_m = re.search(r'<div[^>]*class=["\'][^"\']*Zy_TItle[^"\']*["\'][^>]*>(.*?)</div>\s*</div>', seg, re.I | re.S)
            title = strip_tags(title_m.group(1)) if title_m else ""
            title = strip_type_tag(title)
            opts = []
            for om in re.finditer(r'<ul[^>]*class=["\'][^"\']*Zy_ulTop[^"\']*["\'][^>]*>(.*?)</ul>', seg, re.I | re.S):
                for lm in re.finditer(r'<li[^>]*>(.*?)</li>', om.group(1), re.I | re.S):
                    pm = re.search(r'<p[^>]*>(.*?)</p>', lm.group(1), re.I | re.S)
                    txt = strip_tags(pm.group(1)) if pm else strip_tags(lm.group(1))
                    if txt:
                        opts.append(txt)
            paper["questions"].append({
                "id": qid, "type": typ, "answer_type": code,
                "title": title, "options": opts,
                "suggestion": "", "answer": "", "manual": False,
                "confidence": "",
            })
        tm = re.search(r'<title>([^<]+)</title>', body, re.I)
        paper["title"] = strip_tags(tm.group(1)) if tm else ""
        return paper

    def _ai_suggest(self, paper):
        """调 AI 给每题出建议——直接用项目已有的 ai-config.json 配置。
        失败不阻塞，用户仍可在答题页手动填。"""
        if not self.ai_config_fn:
            return {"has_key": False, "error": "没有 AI 配置读取器"}
        cfg = self.ai_config_fn()
        if not cfg.get("api_key"):
            return {"has_key": False, "error": "没填 API Key"}
        mode = cfg.get("answer_mode", "confirm")
        if mode == "off":
            return {"has_key": True, "error": "答题策略已关闭", "mode": mode}
        endpoint = (self.ai_endpoint_fn(cfg) if self.ai_endpoint_fn else
                    (cfg.get("base_url", "").rstrip("/") + "/v1/chat/completions"))
        out = {"has_key": True, "model": cfg.get("model", ""),
               "mode": mode, "done": 0, "error": ""}
        for q in paper.get("questions", []):
            opts = "\n".join(q.get("options") or [])
            prompt = ("你是超星章节测验助手。只输出答案，不要解释。\n"
                      "题型：{}\n题目：{}\n选项：{}\n答案：".format(
                          QZ_TYPE_NAME.get(q.get("type"), ""), q.get("title", ""), opts))
            body = json.dumps({
                "model": cfg.get("model", ""),
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 80, "temperature": 0, "stream": False,
            }).encode("utf-8")
            req = urllib.request.Request(endpoint, data=body, method="POST", headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": "Bearer " + cfg["api_key"],
            })
            try:
                with urllib.request.urlopen(req, timeout=min(60, cfg.get("timeout_sec", 60))) as r:
                    j = json.loads(r.read().decode("utf-8"))
                ans = j["choices"][0]["message"]["content"].strip()
                q["suggestion"] = ans
                q["manual"] = False
                out["done"] += 1
            except Exception as e:
                q["manual"] = True
                out["error"] = str(e)[:100]
        # answer_mode=auto_* 且全部有答案时，由调用方决定是否自动提交；
        # 默认 confirm 全部人工确认，保持"手动控制"
        return out

    def _save_raw(self, account, course, job, paper, status, note):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        pj = json.dumps(paper or {}, ensure_ascii=False)
        title = (paper or {}).get("title") or job.get("name") or "章节测验"
        cur = self.store.execute(
            "INSERT INTO th_wk_quiz(account,course_id,course_name,job_id,title,paper_json,status,error_message,create_time,update_time) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (account, course.get("courseId", ""), course.get("course_name") or course.get("title", ""),
             job.get("jobId", ""), title, pj, status, note or None, ts, ts))
        return cur

    # ---- 提交 / 控制

    def submit(self, qid, answers):
        row = self.store.one("SELECT * FROM th_wk_quiz WHERE id=?", (qid,))
        if not row:
            return {"ok": False, "error": "记录不存在"}
        if row["status"] == STATUS_SUBMITTED:
            return {"ok": False, "error": "已经交过了"}
        paper = json.loads(row["paper_json"] or "{}")
        action = paper.get("submit_action", "")
        if not action:
            return {"ok": False, "error": "没有提交地址"}
        url = action if action.startswith("http") else urllib.parse.urljoin(
            paper.get("page_url") or BASE_MOOC1 + "/mooc-ans/work/", action)
        host = urllib.parse.urlparse(url).netloc
        if not host.endswith("chaoxing.com") or "questionError" in url:
            return {"ok": False, "error": "提交地址不安全，已拒绝"}
        form = dict(paper.get("form") or {})
        for q in paper.get("questions", []):
            ans = answers.get(str(q["id"])) or q.get("answer") or q.get("suggestion")
            if not ans:
                return {"ok": False, "error": "第 {} 题没有答案".format(q["id"])}
            form["answer" + q["id"]] = str(ans)
            form["answertype" + q["id"]] = str(q.get("answer_type", 1))
        st, body = self.net.post(url, form, {
            "Host": "mooc1.chaoxing.com",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://mooc1.chaoxing.com",
            "Referer": "https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew",
        })
        ok = st == 200 and ('"status":true' in body.replace(" ", "") or '"status":"true"' in body.replace(" ", ""))
        if ok:
            paper["submitted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.store.execute("UPDATE th_wk_quiz SET status=?,paper_json=?,update_time=? WHERE id=?",
                               (STATUS_SUBMITTED, json.dumps(paper, ensure_ascii=False),
                                time.strftime("%Y-%m-%d %H:%M:%S"), qid))
        else:
            self.store.execute("UPDATE th_wk_quiz SET status=?,error_message=?,update_time=? WHERE id=?",
                               (STATUS_FAILED, "HTTP {}: {}".format(st, body[:120]),
                                time.strftime("%Y-%m-%d %H:%M:%S"), qid))
        return {"ok": ok, "status": st, "body": body[:300]}

    def skip(self, qid, reason=""):
        self.store.execute("UPDATE th_wk_quiz SET status=?,error_message=? WHERE id=?",
                           (STATUS_SKIPPED, reason or "用户跳过", qid))
        return {"ok": True}

    def retry(self, qid):
        row = self.store.one("SELECT * FROM th_wk_quiz WHERE id=?", (qid,))
        if not row:
            return {"ok": False, "error": "记录不存在"}
        self.store.execute("UPDATE th_wk_quiz SET status=?,error_message=NULL WHERE id=?",
                           (STATUS_PENDING, qid))
        return {"ok": True}

    def score(self, qid):
        """查得分：重新抓批阅页，解析分数。"""
        row = self.store.one("SELECT * FROM th_wk_quiz WHERE id=?", (qid,))
        if not row:
            return {"ok": False, "error": "记录不存在"}
        paper = json.loads(row["paper_json"] or "{}")
        url = paper.get("page_url", "")
        if not url:
            return {"ok": False, "error": "没有原页面地址"}
        st, body = self.net.get(url)
        if st != 200:
            return {"ok": False, "error": "HTTP {}".format(st)}
        m = re.search(r"本次成绩\s*[:：]?\s*(\d+(?:\.\d+)?)\s*分", strip_tags(body))
        full = re.search(r"满分\s*[:：]?\s*(\d+(?:\.\d+)?)\s*分", strip_tags(body))
        if m:
            paper["score"] = float(m.group(1))
            paper["full_score"] = float(full.group(1)) if full else None
            paper["score_at"] = row["update_time"]
            self.store.execute("UPDATE th_wk_quiz SET paper_json=? WHERE id=?",
                               (json.dumps(paper, ensure_ascii=False), qid))
        return {"ok": True, "score": paper.get("score"),
                "full_score": paper.get("full_score"), "score_at": paper.get("score_at")}
