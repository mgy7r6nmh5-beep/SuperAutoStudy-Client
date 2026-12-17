# -*- coding: utf-8 -*-
"""章节测验服务（Python 版，替代 Java QuizService）。

- 抓题：/mooc-ans/api/work（带 ktoken），解析题目/选项/提交表单
- AI 建议：OpenAI 兼容接口（复用 app/ai-config.json）
- 手动控制：默认全部人工确认；用户改完答案再提交
- 作业 workid：本模块只处理「章节测验」，抓取时由调用方决定，不自动提交作业
- 存储：SQLite th_wk_quiz 表（与 engine.Store 同一个库）
"""

import base64
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request

import engine
try:
    import ai_answer
    _AI_OK = True
except Exception:
    ai_answer = None
    _AI_OK = False
try:
    import font_decoder
    _FONT_DECODER_OK = True
except Exception as _fd_err:
    font_decoder = None
    _FONT_DECODER_OK = False
from engine import Store, BASE_MOOC1, BASE_MOOC2, now_ms

STATUS_PENDING, STATUS_SUBMITTED, STATUS_FAILED, STATUS_SKIPPED, STATUS_BROKEN = 1, 2, 3, 4, 5

# 题型码 → 名称（对齐 Java QuestionTypeConstant）
# 对齐 Java QuestionTypeConstant：0单选 1多选 2填空 3判断 4简答
TYPE_NAMES = {0: "single", 1: "multiple", 2: "fill", 3: "judge", 4: "short"}
# 题干里的中文题型标签 → 内部类型（比 data 属性靠谱）
TAG_TYPE = {"单选题": "single", "多选题": "multiple", "判断题": "judge",
            "填空题": "blank", "简答题": "short", "论述题": "short",
            "名词解释": "short", "计算题": "short", "问答题": "short"}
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
        self._img_cache = {}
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
        if not self._claim(account, job.get("jobId", "")):
            self._log("[quiz] 已抓过，跳过: {}".format(job.get("name")))
            return -1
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
            # api/work 会先 302 到真正的试卷页，必须跟随重定向
            follow = getattr(self.net, "get_follow", None) or self.net.get
            st, body = follow(url, {"Referer": BASE_MOOC2 + "/",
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
        if paper.get("already_submitted"):
            return -1
        if not paper.get("questions"):
            return self._save_raw(account, course, job, paper, STATUS_BROKEN,
                                  "没解析出题目（可能不是题目页）")
        # 页面 <title> 是「做作业/查看作业」，对用户没意义；用任务点名字（就是测验名）
        if job.get("name"):
            paper["title"] = job["name"]
        qid = self._save_raw(account, course, job, paper, STATUS_PENDING, "")
        self._maybe_auto_submit(paper, qid)
        manual = ai.get("manual") or 0
        if manual:
            self.store.execute("UPDATE th_wk_quiz SET error_message=? WHERE id=?",
                               ("{} 题 AI 没把握，需人工".format(manual), qid))
        return qid

    def _log(self, msg):
        try:
            print(msg, flush=True)
        except Exception:
            pass

    def _parse_paper(self, body, page_url):
        """用正则解析试卷 HTML。有字体混淆时先解码。"""
        paper = {"questions": [], "form": {}, "submit_action": "",
                 "page_url": page_url, "already_submitted": False,
                 "title": "", "ai": {}, "font_decoded": False}

        # 超星字体反爬：页面有 #cxSecretStyle 时解出码点映射，
        # 之后题干和选项都过一遍 decoder；没混淆就原样。
        decoder = None
        if _FONT_DECODER_OK and "cxSecretStyle" in body:
            try:
                decoder = font_decoder.FontDecoder(body)
                paper["font_decoded"] = True
            except Exception as e:
                # 解码器坏了不能让整份卷子抓不到
                self._log("[quiz] 字体解码初始化失败，按原文解析: {}".format(e))
        def dec(t):
            return decoder.decode(t) if decoder else t
        m = re.search(r"<form[^>]*action=[\"']([^\"']+)[\"'][^>]*>", body, re.I)
        if m:
            paper["submit_action"] = html.unescape(m.group(1))
        # Java Decode 遍历整个 form 里的 input（19 个隐藏字段），
        # 少一个服务端就拒 —— 之前只截 <form ...> 起始标签，字段恒为空。
        form_seg = body[m.start():] if m else body
        if m:
            fe = re.search(r"</form>", form_seg, re.I)
            if fe:
                form_seg = form_seg[:fe.end()]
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
            code = int(tm.group(1)) if tm else 0
            # Java Decode 以页面 input[name=answertype{id}] 为准
            atm = re.search(
                r'<input[^>]*name=["\']answertype' + re.escape(qid) +
                r'["\'][^>]*value=["\'](-?\d+)["\']', seg, re.I)
            if not atm:
                atm = re.search(
                    r'<input[^>]*value=["\'](-?\d+)["\'][^>]*'
                    r'name=["\']answertype' + re.escape(qid) + r'["\']', seg, re.I)
            if atm:
                code = int(atm.group(1))
            typ = TYPE_NAMES.get(code, "single")
            # 题干里的【单选题】/【简答题】是最可靠的题型信号：
            # 有些卷子既没有 TiMu data 也没有 answertype input，只靠码值会全判成单选。
            tag_m = re.search(r"【([^】]{1,8}题)】", seg)
            if tag_m and TAG_TYPE.get(tag_m.group(1)):
                typ = TAG_TYPE[tag_m.group(1)]
                code = {v: k for k, v in TYPE_NAMES.items()}.get(typ, code)
            title_m = re.search(r'<div[^>]*class=["\'][^"\']*Zy_TItle[^"\']*["\'][^>]*>(.*?)</div>\s*</div>', seg, re.I | re.S)
            raw_title = title_m.group(1) if title_m else ""
            title = strip_type_tag(dec(strip_tags(raw_title)))
            # 题干常是「1 【简答题】」这种只有题号和题型标签的壳，去掉后才有意义
            title = re.sub(r"^[\s\d.、]+", "", title)
            title = re.sub(r"^【[^】]*】\s*", "", title)
            # 题干整段是图片（超星很常见）：文字抽不出来，至少把图地址带上，
            # 前端能直接显示原题，否则用户看到的是空标题。
            images = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', raw_title, re.I)
            if not title:
                title = "[图片题] 题干是图片，点开原卷查看" if images else ""
            opts = []
            for om in re.finditer(r'<ul[^>]*class=["\'][^"\']*Zy_ulTop[^"\']*["\'][^>]*>(.*?)</ul>', seg, re.I | re.S):
                for lm in re.finditer(r'<li[^>]*>(.*?)</li>', om.group(1), re.I | re.S):
                    pm = re.search(r'<p[^>]*>(.*?)</p>', lm.group(1), re.I | re.S)
                    txt = dec(strip_tags(pm.group(1)) if pm else strip_tags(lm.group(1)))
                    if txt:
                        # Java Decode：选项带字母前缀，AI 校验依赖它
                        letter = chr(ord("A") + len(opts))
                        opts.append("{}. {}".format(letter, txt))
            paper["_page_html"] = body   # 保存抓题页，submit 要从中提取 answerwqbid
        paper["questions"].append({
                "id": qid, "type": typ, "answer_type": code,
                "title": title, "options": opts, "images": images,
                "suggestion": "", "answer": "", "manual": False,
                "confidence": "", "reason": "",
            })
        tm = re.search(r'<title>([^<]+)</title>', body, re.I)
        paper["title"] = dec(strip_tags(tm.group(1)) if tm else "")
        return paper

    def _fetch_image(self, url):
        """把题干图片抓下来转成 data URL 喂给识图模型。

        超星的图在 p.ananas.chaoxing.com，带登录态才能稳定拿到，
        所以必须走 NetClient 的 cookie，不能直接把 URL 丢给模型厂商。
        """
        hit = self._img_cache.get(url)
        if hit:
            return hit
        try:
            st, raw = self.net.get_raw(url, {"Referer": BASE_MOOC2 + "/"})
        except Exception as e:
            self._log("[quiz] 取题干图片失败: {}".format(e))
            return None
        if st != 200 or not raw or len(raw) > 6 * 1024 * 1024:
            self._log("[quiz] 题干图片异常: HTTP {} len={}".format(st, len(raw or b"")))
            return None
        head = raw[:8]
        if head.startswith(b"\x89PNG"):
            mime = "image/png"
        elif raw[:3] == b"GIF":
            mime = "image/gif"
        elif raw[:2] == b"BM":
            mime = "image/bmp"
        else:
            mime = "image/jpeg"
        data = "data:{};base64,{}".format(mime, base64.b64encode(raw).decode("ascii"))
        if len(self._img_cache) < 40:
            self._img_cache[url] = data
        return data

    def _ai_suggest(self, paper):
        """完整移植 Java AiAnswerService.fill。"""
        qs = paper.get("questions", [])
        cfg = (self.ai_config_fn() if self.ai_config_fn else {}) or {}
        mode = (cfg.get("answer_mode") or "confirm").lower()
        if mode == "off":
            # 答题策略关闭 ≠ 不抓题。卷子照样抓下来、照样能手动作答，
            # 只是不调模型。以前这里直接 return -1，等于关了 AI 就看不到题。
            for q in qs:
                q["manual"] = True
                q["note"] = "答题策略已关闭，手动填写"
            return {"has_key": bool(cfg.get("api_key")), "error": "", "mode": mode,
                    "skipped": True, "done": 0, "manual": len(qs)}
        if not _AI_OK:
            return {"has_key": False, "error": "AI 模块未加载", "mode": mode}
        if not cfg.get("api_key"):
            for q in qs:
                q["manual"] = True
                q["note"] = "AI 未配置（缺 api_key）"
            return {"has_key": False, "error": "没填 API Key", "mode": mode}
        ai_answer.fill(qs, paper.get("title", ""), cfg, self.ai_endpoint_fn,
                       log=self._log, image_fetcher=self._fetch_image)
        manual = sum(1 for q in qs if q.get("manual"))
        return {"has_key": True, "model": cfg.get("model", ""), "mode": mode,
                "vision_model": cfg.get("vision_model", ""),
                "done": len(qs) - manual, "manual": manual, "error": ""}

    def _claim(self, account, job_id):
        """同一账号同一 job 已有记录就跳过。

        例外：上一次是 STATUS_BROKEN（抓题失败）时必须允许重试，
        否则一次 403 就把这个测验永久锁死，答题列表再也刷不出来。
        """
        row = self.store.one(
            "SELECT id,status FROM th_wk_quiz WHERE account=? AND job_id=? "
            "ORDER BY id DESC LIMIT 1", (account, job_id))
        if not row:
            return True
        return row["status"] == STATUS_BROKEN

    def _maybe_auto_submit(self, paper, qid):
        """auto_* 且全卷过校验达置信度门槛 → 自动提交。"""
        cfg = self.ai_config_fn() if self.ai_config_fn else {}
        mode = cfg.get("answer_mode", "confirm")
        if not ai_answer or not ai_answer.is_auto(mode):
            return False
        if any(q.get("manual") for q in paper.get("questions", [])):
            return False
        if not ai_answer.confident_enough(paper.get("questions", []),
                                          ai_answer.min_confidence_rank(mode)):
            return False
        answers = {str(q["id"]): q.get("answer") for q in paper.get("questions", [])}
        try:
            r = self.submit(qid, answers)
        except Exception as e:
            self._log("[quiz] 自动提交异常: {}".format(e))
            r = {"ok": False}
        if r.get("ok"):
            self._log("[quiz] 自动提交成功（策略 {}）".format(mode))
            return True
        self.store.execute("UPDATE th_wk_quiz SET error_message=? WHERE id=?",
                           ("AI 自动提交被服务端拒绝，请人工确认后重试", qid))
        return False

    def _save_raw(self, account, course, job, paper, status, note):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        pj = json.dumps(paper or {}, ensure_ascii=False)
        title = (paper or {}).get("title") or job.get("name") or "章节测验"
        if status == STATUS_PENDING:
            # 同一个测验重抓成功：把之前失败/待确认的旧行清掉，
            # 否则列表里同一个测验会出现两条（一条 5 一条 1）。已提交的不动。
            self.store.execute(
                "DELETE FROM th_wk_quiz WHERE account=? AND job_id=? AND status IN (?,?)",
                (account, job.get("jobId", ""), STATUS_PENDING, STATUS_BROKEN))
        cur = self.store.execute(
            "INSERT INTO th_wk_quiz(account,course_id,course_name,job_id,title,paper_json,status,error_message,create_time,update_time) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (account, course.get("courseId", ""), course.get("course_name") or course.get("title", ""),
             job.get("jobId", ""), title, pj, status, note or None, ts, ts))
        return cur

    # ---- 提交 / 控制

    def _follow(self, url, referer=None):
        """GET 并手动跟 301/302，返回 (最终地址, 状态码, body)。"""
        cur = url
        st, body = 0, ""
        for _ in range(5):
            st, body = self.net._req(
                cur, None, {"Referer": referer or BASE_MOOC2 + "/"}, "GET")
            if st not in (301, 302, 303, 307, 308):
                return cur, st, body
            loc = (self.net.last_headers or {}).get("location") or ""
            if not loc:
                return cur, st, body
            cur = urllib.parse.urljoin(cur, loc)
        return cur, st, body

    def _refresh_form(self, paper):
        """抓题抓到的是 api/work 那一跳，里面没有 <form action>，交不了。

        超星现在把提交地址写成 `<form action="addStudentWorkNewWeb?...">`，
        里面的 token / enc_work / totalQuestionNum 每次都不一样，必须现抓。
        相对地址要按**最终**页面解析（api/work 那一跳解析出来是 404）。
        """
        url = paper.get("page_url") or ""
        if not url:
            return False
        final, st, body = self._follow(url)
        if st != 200 or "addStudentWorkNew" not in (body or ""):
            return False
        m = re.search(r"<form[^>]*action=[\"']([^\"']+)[\"'][^>]*>", body, re.I)
        if not m:
            return False
        paper["submit_action"] = html.unescape(m.group(1))
        paper["page_url"] = final
        seg = body[m.start():]
        fe = re.search(r"</form>", seg, re.I)
        if fe:
            seg = seg[:fe.end()]
        form = {}
        for im in re.finditer(r'<input[^>]*name=["\']([^"\']+)["\'][^>]*>', seg, re.I):
            name = im.group(1)
            if name.startswith("answer") or name.startswith("answertype"):
                continue
            vm = re.search(r'value=["\']([^"\']*)["\']', im.group(0), re.I)
            form[name] = html.unescape(vm.group(1)) if vm else ""
        paper["form"] = form
        paper["_page_html"] = body
        return True

    def submit(self, qid, answers):
        row = self.store.one("SELECT * FROM th_wk_quiz WHERE id=?", (qid,))
        if not row:
            return {"ok": False, "error": "记录不存在"}
        if row["status"] == STATUS_SUBMITTED:
            return {"ok": False, "error": "已经交过了"}
        paper = json.loads(row["paper_json"] or "{}")
        # 提交地址里的 token / enc_work 是一次性的，而且抓题抓的是 api/work 那一跳，
        # 拿不到 <form action>。所以每次提交都现抓一次最终作答页，顺带把
        # page_url 换成最终地址 —— 否则相对地址会解析成 /mooc-ans/api/... 直接 404。
        if not self._refresh_form(paper):
            return {"ok": False, "error": "拿不到提交表单（可能已交过或页面改版）"}
        action = paper.get("submit_action", "")
        if not action:
            return {"ok": False, "error": "没有提交地址"}
        # 页面 form 的 action 写的是 addStudentWorkNewWeb，但超星这个版本的接口
        # 只认 /mooc-ans/work/addStudentWorkNew（不带 Web，见页面 saveWork() 里的
        # ajax_url），照 action 原样提交是 404。
        if "addStudentWorkNewWeb" in action:
            action = action.replace("addStudentWorkNewWeb", "addStudentWorkNew")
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
            form["answertype" + q["id"]] = str(q.get("answer_type", 0))
        # 提交必须带 answerwqbid。页面里那个 input 是空的，JS 提交前才填成
        # 「id1,id2,」这种串（见页面 toadd()），所以取不到就自己拼。
        _page = paper.get("_page_html", "")
        wq = re.search(r'name=["\']answerwqbid["\'][^>]*value=["\']([^"\']+)["\']', _page, re.I)
        if not wq:
            wq = re.search(r'value=["\']([^"\']+)["\'][^>]*name=["\']answerwqbid["\']', _page, re.I)
        if wq and wq.group(1).strip():
            form["answerwqbid"] = html.unescape(wq.group(1))
        else:
            form["answerwqbid"] = "".join(
                str(q["id"]) + "," for q in paper.get("questions", []))
        st, body = self.net.post(url, form, {
            "Host": "mooc1.chaoxing.com",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": "https://mooc1.chaoxing.com",
            "Referer": "https://mooc1.chaoxing.com/mooc-ans/work/doHomeWorkNew",
        })
        ok = st == 200 and ('"status":true' in body.replace(" ", "") or '"status":"true"' in body.replace(" ", ""))
        if ok:
            paper["submitted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.store.execute("UPDATE th_wk_quiz SET status=?,paper_json=?,"
                               "error_message=NULL,update_time=? WHERE id=?",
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
        """重试：重置 + 重新问 AI。"""
        row = self.store.one("SELECT * FROM th_wk_quiz WHERE id=?", (qid,))
        if not row:
            return {"ok": False, "error": "记录不存在"}
        paper = json.loads(row["paper_json"] or "{}")
        cfg = self.ai_config_fn() if self.ai_config_fn else {}
        if ai_answer and cfg.get("api_key") and cfg.get("answer_mode") != "off":
            for q in paper.get("questions", []):
                q["manual"] = False
                q["note"] = ""
                q["answer"] = ""
                q["suggestion"] = ""
            # 必须把 image_fetcher 传进去，否则带图的题干会走纯文本分支，
            # 模型只看到「[图片题]」占位符 —— 这就是「重新作答没用」的原因。
            ai_answer.fill(paper.get("questions", []), paper.get("title", ""),
                           cfg, self.ai_endpoint_fn, log=self._log,
                           image_fetcher=self._fetch_image)
            paper["ai"] = {"has_key": True, "mode": cfg.get("answer_mode")}
        self.store.execute(
            "UPDATE th_wk_quiz SET status=?,error_message=NULL,paper_json=? WHERE id=?",
            (STATUS_PENDING, json.dumps(paper, ensure_ascii=False), qid))
        self._maybe_auto_submit(paper, qid)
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
