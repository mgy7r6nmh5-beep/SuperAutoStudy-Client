# -*- coding: utf-8 -*-
"""章节测验 AI 作答（Python 版，完整移植 Java AiAnswerService）。

要点（和 Java 一字不差）：
- 硬约束提示词：锁死 JSON 输出形态 + 逐题型规定 answer 格式 + 正反例
- 一题一问（批量问小模型会漏题/串题）
- 每题 3 次重试（2s/4s 退避），请求类失败快速收手不重复 N 遍
- 答案按题型校验：单选只字母、多选≥2字母升序、判断 true/false、填空简答非空
- 置信度 high/medium/low + reason

答案字段写回 question: suggestion / answer / confidence / reason / manual / note
"""

import json
import re
import time
import urllib.request

# 与 Java SYSTEM_PROMPT 完全一致
SYSTEM_PROMPT = (
    "你是大学在线课程的答题助手。用户会给你一份测验的全部题目。\n"
    "\n"
    "【输出形态，必须严格遵守】\n"
    "1. 只输出一个 JSON 对象。第一个字符必须是 { ，最后一个字符必须是 } 。\n"
    "2. 禁止用 ``` 包裹，禁止输出「好的」「以下是答案」这类开场白，禁止解释思路。\n"
    "3. 结构固定为：\n"
    '{"answers":[{"id":"题目id","answer":"答案",'
    '"confidence":"high","reason":"依据"}]}\n'
    "4. answers 必须**逐题**给出，用户给几道题就回几条，id 原样抄回去，"
    "顺序与题目顺序一致，一道都不能漏。\n"
    "\n"
    "【answer 字段怎么写，按题型区分】\n"
    "- 单选 single：只写一个大写字母，例如 \"B\"。"
    "禁止写汉字、禁止抄选项原文、禁止写多个字母。\n"
    "- 多选 multiple：写所有正确项的大写字母，按字母升序连写，例如 \"ACD\"。"
    "多选题正确答案至少有 2 个，只写一个字母一定是错的。\n"
    "- 判断 judge：只写 true 或 false。"
    "禁止写「对」「错」「正确」「错误」「是」「否」，也不要写 A / B。\n"
    "- 填空 fill：只写空缺处本身，题干里已经有的字一个字都不要重复。"
    "只有一个空时不带题号；有多个空时**每个空前面标出题号**，"
    "按顺序用逗号分隔，例如 \"1. 世界, 2. 历史\"。\n"
    "- 简答 short：写一段不超过 100 字的答案，不要换行。"
    "题干里有多个小问（1. 2. 3. / (1)(2)(3)）时，"
    "**每个小问的答案前标出题号**，用逗号隔开，例如 \"1. a=-7, b=-6, 2. a=2, b=1\"；"
    "只有一个问就不带题号。\n"
    "\n"
    "【另外两个字段】\n"
    "- reason：不超过 20 字的中文依据。\n"
    "- confidence：只能是 high / medium / low。拿不准就给 low，不要为了好看给 high。\n"
    "\n"
    "【例子】\n"
    '题目：{"id":"1","type":"single","title":"本科阶段不少于()学时",'
    '"options":["A. 16","B. 32"]}\n'
    '正确输出：{"answers":[{"id":"1","answer":"B",'
    '"confidence":"high","reason":"本科要求32学时"}]}\n'
    '题目：{"id":"2","type":"judge","title":"劳动创造历史。"}\n'
    '正确输出：{"answers":[{"id":"2","answer":"true",'
    '"confidence":"medium","reason":"纲要原文"}]}\n'
    "错误输出（不要这样）：答案是B。\n"
    "错误输出（不要这样）：```json {\"answers\":[...]} ```\n"
    '错误输出（不要这样）：{"answers":[{"id":"2","answer":"对"}]}'
)

# QuizMode
MODE_OFF, MODE_CONFIRM = "off", "confirm"
AUTO_MODES = ("auto_high", "auto_medium", "auto_any")
MIN_RANK = {"auto_high": 3, "auto_medium": 2, "auto_any": 1}


def is_auto(mode):
    return mode in AUTO_MODES


def min_confidence_rank(mode):
    return MIN_RANK.get(mode, 4)


def confidence_rank(c):
    return {"high": 3, "medium": 2, "low": 1}.get((c or "").lower(), 0)


def brief(s, n=60):
    s = str(s or "")
    return s[:n] + ("…" if len(s) > n else "")


def _option_letters(q):
    out = []
    for opt in q.get("options") or []:
        s = str(opt)
        dot = s.find(".")
        if dot > 0:
            letter = s[:dot].strip().upper()
            if letter and letter not in out:
                out.append(letter)
    return set(out)


def _first_letter(raw):
    m = re.search(r"[A-Za-z]", raw or "")
    return m.group().upper() if m else None


def validate_answer(q, raw):
    """按题型校验答案，返回规范化答案；None 表示不可用。"""
    if not raw:
        return None
    atype = q.get("answer_type", 1)
    raw = str(raw).strip()
    if atype == 0:  # 单选
        letters = _option_letters(q)
        a = _first_letter(raw)
        return a if (a and a in letters) else None
    if atype == 1:  # 多选
        letters = _option_letters(q)
        picked = set()
        for ch in raw.upper():
            if ch in letters:
                picked.add(ch)
        if len(picked) < 2:   # 只给一个字母宁可人工看
            return None
        return "".join(sorted(picked))
    if atype == 3:  # 判断（Java 码 3）
        v = raw.lower()
        if v.startswith("t") or v in ("对", "正确", "是", "true"):
            return "true"
        if v.startswith("f") or v in ("错", "错误", "否", "false"):
            return "false"
        a = _first_letter(raw)
        if a:
            for opt in q.get("options") or []:
                opt = str(opt)
                if opt.startswith(a + ".") or opt.startswith(a + "："):
                    val = re.split(r"[.：]", opt, 1)[-1].strip()
                    if val in ("对", "正确"):
                        return "true"
                    if val in ("错", "错误"):
                        return "false"
        return None
    if atype == 2:  # 填空：多个空要标题号，答案之间用逗号
        return _numbered(_split_fill(raw))
    # 简答：模型自己按「1. … 2. …」分小问时，把题号统一成逗号分隔；
    # 只认开头就是题号的，避免把「由公式(2)可得」这种正文误切
    if _LEAD_MARK_RE.match(raw):
        pieces = _pieces(raw)
        if len(pieces) >= 2:
            return _numbered(pieces)
    return raw


_NUM_RE = re.compile(r"^\s*(\d{1,2})\s*[.、)）]\s*")

# 题号标记：一1. / 1. / 1、 / (1) / 一、。「2.5」这种小数不算（后面紧跟数字就不算题号）
_MARK_SPLIT_RE = re.compile(
    r"(?:[一二三四五六七八九十]\s*\d{1,2}\s*[.、)）]"   # 一1. 大题号 + 小题号
    r"|[（(]\s*\d{1,2}\s*[)）]"                        # (1)
    r"|\d{1,2}\s*[.、)）]"                             # 1.
    r"|[一二三四五六七八九十]\s*[、.．])"               # 一、
    r"(?=[^\d])")

# 开头就是题号才算「按小问写」，避免把正文里的 (2) 当题号
_LEAD_MARK_RE = re.compile(
    r"^\s*(?:[一二三四五六七八九十]\s*\d{1,2}\s*[.、)）]"
    r"|[（(]\s*\d{1,2}\s*[)）]|\d{1,2}\s*[.、)）]|[一二三四五六七八九十]\s*[、.．])")

# 「一、填空题」这种大题标题单独被切出来时扔掉，它不是一个小问
_SECTION_RE = re.compile(r"^(?:填空|选择|判断|简答|计算|论述|名词解释|单选|多选|大题|解答|证明)题?$")


def _pieces(text):
    """按题号把答案切成若干小问，顺手扔掉空段和大题标题。"""
    out = []
    for p in _MARK_SPLIT_RE.split(text):
        p = p.strip(" ,，;；、")
        if not p or _SECTION_RE.match(p):
            continue
        out.append(p)
    return out


def _strip_num(p):
    """去掉模型自己加的「1.」前缀。像「1.5」这种小数不能动。"""
    m = _NUM_RE.match(p)
    if not m:
        return p
    rest = p[m.end():].strip()
    if not rest or rest.isdigit():
        return p
    return rest


def _split_fill(raw):
    """把填空答案拆成一个个空。

    模型有两种写法：整卷「1. a=-7, b=-6；2. a=2, b=1」的（按题号切，
    不能按逗号切，否则每个空都被当一题），以及只写「世界, 历史」的。
    """
    s = str(raw).replace("|||", ",")
    if _MARK_SPLIT_RE.search(s):
        pieces = _pieces(s)
        if pieces:
            return pieces
    return [p.strip() for p in re.split(r"[,，;；]", s) if p.strip()]


def _numbered(parts):
    """多个空/多个小问时标出题号：1. xxx, 2. yyy。只有一个就原样返回。"""
    parts = [str(p).strip() for p in parts if str(p).strip()]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return ", ".join("{}. {}".format(i + 1, p) for i, p in enumerate(parts))


def _mark_all(questions, note):
    for q in questions:
        q["manual"] = True
        q["note"] = note
        q["answer"] = ""


def _escape_ctrl_in_strings(s):
    """JSON 字符串里不允许裸换行/制表符，模型写 LaTeX 多行公式时经常犯。"""
    out = []
    in_str = False
    esc = False
    for ch in s:
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
            continue
        if esc:
            out.append(ch)
            esc = False
            continue
        if ch == "\\":
            out.append(ch)
            esc = True
        elif ch == '"':
            out.append(ch)
            in_str = False
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        else:
            out.append(ch)
    return "".join(out)


def _loads_loose(text):
    """容忍模型把 LaTeX 原样塞进 JSON（\\frac、\\times 不是合法转义，json.loads 会炸）。"""
    last = None
    for cand in (text,
                 _escape_ctrl_in_strings(text),
                 re.sub(r'(?<!\\)\\(?![\\"/bfnrtu])', r"\\\\", _escape_ctrl_in_strings(text))):
        try:
            return json.loads(cand)
        except Exception as e:
            last = e
    raise last


def _salvage_answers(text):
    """JSON 实在修不好时的兜底：按字段名硬抠。少一条答案总比整卷作废强。"""
    out = []
    for m in re.finditer(r'\{\s*"id"\s*:\s*"([^"]*)"(.*?)\}\s*(?=,|\]|$)', text, re.S):
        body = m.group(0)

        def field(name):
            mm = re.search(r'"' + name + r'"\s*:\s*"((?:[^"\\]|\\.)*)"', body, re.S)
            return mm.group(1) if mm else ""

        node = {"id": m.group(1), "answer": field("answer"),
                "confidence": field("confidence"), "reason": field("reason"),
                "title": field("title")}
        if node["answer"]:
            out.append(node)
    return out


def _parse_answers(content):
    """从 AI 输出里提取 answers 数组，容忍代码块包裹和坏转义。"""
    if not content:
        raise ValueError("空响应")
    text = content.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("没有 JSON 对象: " + brief(text, 40))
    seg = text[start:end + 1]
    try:
        obj = _loads_loose(seg)
        arr = obj.get("answers")
        if isinstance(arr, list):
            return arr
    except Exception as e:
        salvaged = _salvage_answers(seg)
        if salvaged:
            return salvaged
        raise ValueError("解析失败: " + brief(e, 60))
    salvaged = _salvage_answers(seg)
    if salvaged:
        return salvaged
    raise ValueError("没有 answers 数组")


def _apply_answer(q, node):
    raw = str(node.get("answer") or "").strip()
    conf = str(node.get("confidence") or "").strip().lower()
    reason = brief(node.get("reason") or "", 60)
    # 留一份模型原话，核对准确率时能看出来是哪一步把答案拧歪的
    q["ai_raw"] = raw[:300]
    # 识图模型会顺带把题干转成文字，存回去让界面显示真题目
    t = str(node.get("title") or "").strip()
    if t:
        q["title"] = t[:300]
        q["ocr_text"] = t[:300]
    q["confidence"] = conf
    q["reason"] = reason
    checked = validate_answer(q, raw)
    if checked is None:
        q["manual"] = True
        q["suggestion"] = raw
        q["note"] = "AI 答案不合法: " + brief(raw, 30)
        return
    q["suggestion"] = checked
    q["answer"] = checked
    q["manual"] = False
    q["note"] = ""


def _post(cfg, payload, endpoint_fn, timeout=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint_fn(cfg), data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": "Bearer " + cfg["api_key"]})
    t = timeout or cfg.get("timeout_sec") or 60
    with urllib.request.urlopen(req, timeout=t) as r:
        body = r.read().decode("utf-8", "replace")
    obj = json.loads(body)
    return obj["choices"][0]["message"]["content"]


# ---------------------------------------------------------------- 识图（多模态）
# 超星很多简答题的题干整段是图片，纯文本模型拿到的是空标题，只能人工看。
# 这类题转给视觉模型：先让它把题干读成文字（写回 title），再照常作答。

VISION_PROMPT = (
    "\n\n【这道题的题干是图片，输出形态改成下面这个（title 必填）】\n"
    '{"answers":[{"id":"题目id","title":"把图片里的题干转成纯文字",'
    '"answer":"答案","confidence":"high","reason":"依据"}]}\n'
    "1. title 一定要有，把图片里的题干完整抄成文字（公式、符号、上下标都要准确）。\n"
    "   **不要写 LaTeX，不要出现反斜杠**：上下标用 Unicode（AᵀA、x²、√2），"
    "分式写成 a/b，希腊字母直接写 α β λ。\n"
    "2. **如果一张图里有多个小问（1. 2. 3. 或 一、二、）**：\n"
    "   - 每个小问都要作答，一个都不能漏；\n"
    "   - answer 里按原题顺序写，**每个小问前面必须标出题号**，用逗号隔开，"
    "例如「1. a=-7, b=-6, 2. a=2, b=1」；\n"
    "   - 只有一个问就只给答案，不要加题号；\n"
    "   - 不要只答第一问，不要用「略」「见上」；\n"
    "   - 拿不准的那一问也要给出最可能的答案，并在 reason 里说明。\n"
    "3. 除 title 外，其余字段和取值规则完全不变。"
)

# 一张图里塞 3~5 个小问时，整卷一次问模型会漏答、串位（实测 6 份这种卷子全错）。
# 改成两步：先只做「转写 + 按小问切开」，再对每个小问单独问一次——
# 单小问的准确率实测是 6/6，把多小问拆开就能把正确率拉回来。
SPLIT_PROMPT = (
    "你是 OCR + 题目切分工具。图片是一份测验的题目，可能包含多个小问。\n"
    "只做两件事：把题干完整转成文字，并按小问切开。不要作答。\n"
    "\n"
    "【输出，只输出 JSON】\n"
    '{"stem":"整段题干（原样转写，保留编号）",'
    '"subs":[{"no":1,"text":"第1小问的完整文字"},{"no":2,"text":"第2小问的完整文字"}]}\n'
    "\n"
    "【切分规则】\n"
    "- 按 1. 2. 3. 或 (1)(2)(3) 或 一、二、三、 或 ① ② ③ 这类编号切。\n"
    "- 「一、填空题」「二、选择题」这种大题标题不要单独成为一个小问，"
    "把小问归到对应大题下，text 里保留「填空题1」这类前缀。\n"
    "- 选择题要把选项一起放进 text，例如「1. xxx（ ） A. … B. … C. … D. …」。\n"
    "- 图片里只有一道题就只给一条 subs。\n"
    "\n"
    "【转写要求】\n"
    "- 不要写 LaTeX，不要出现反斜杠；上下标用 Unicode（x₁²、AᵀA、√2），"
    "分式写 a/b，矩阵写成 [1 2; 3 4] 这种。\n"
    "- 数字、正负号、下标要一字不差，看不清就照最接近的写，不要瞎猜。"
)


def _vision_json(cfg, prompt, image_url, endpoint_fn, max_tokens=1500):
    """让识图模型只回 JSON。"""
    payload = {
        "model": cfg["model"], "temperature": 0.1, "stream": False,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": [
                {"type": "text", "text": "开始"},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]},
        ],
    }
    content = _post(cfg, payload, endpoint_fn)
    s, e = content.find("{"), content.rfind("}")
    if s < 0 or e <= s:
        raise ValueError("没有 JSON: " + brief(content, 40))
    return _loads_loose(_escape_ctrl_in_strings(content[s:e + 1]))


def _answer_subs(cfg, q, subs, course_name, endpoint_fn, log):
    """逐个小学问单独作答，答案标上题号用逗号连起来。"""
    answers = []
    for s in subs:
        tmp = {"id": str(s.get("no") or len(answers) + 1), "type": "short",
               "answer_type": 4, "title": str(s.get("text") or ""), "options": []}
        _ask(cfg, tmp, course_name, endpoint_fn, log)
        if tmp.get("manual"):
            tmp["manual"] = False
            tmp["note"] = ""
            _ask(cfg, tmp, course_name, endpoint_fn, log)
        a = (tmp.get("suggestion") or "").strip()
        if not a:
            q["suggestion"] = _numbered(answers) or ""
            q["manual"] = True
            q["confidence"] = "low"
            q["note"] = "第 {} 小问没答出来，前面 {} 问已填".format(s.get("no"), len(answers))
            return False
        answers.append(a)
    q["suggestion"] = _numbered(answers)
    q["answer"] = q["suggestion"]
    q["manual"] = False
    q["confidence"] = "medium"
    q["note"] = "按 {} 个小问分别作答".format(len(answers))
    return True


def _vcfg(cfg):
    """识图用的配置：单独填了就用单独的，没填就沿用上面的接口和 key。"""
    return {
        "base_url": (cfg.get("vision_base_url") or cfg.get("base_url") or "").strip(),
        "api_key": (cfg.get("vision_api_key") or cfg.get("api_key") or "").strip(),
        "model": (cfg.get("vision_model") or "").strip(),
        # 识图模型要先把整张图读完再算，一张图里塞 5 个小问时实测要 100 秒以上。
        # 用文本那个 120 秒会卡在超时上重试一遍，等于白等两分钟。
        "timeout_sec": int(cfg.get("vision_timeout_sec") or 240),
        "max_tokens": int(cfg.get("vision_max_tokens") or 600),
    }


def vision_ready(cfg):
    v = _vcfg(cfg or {})
    return bool(v["model"] and v["api_key"] and v["base_url"])


def _build_payload(cfg, q, course_name, image_url=None):
    user_obj = json.dumps({
        "course": course_name or "",
        "question": {"id": str(q["id"]), "type": q.get("type", ""),
                     "title": q.get("title", ""),
                     "options": q.get("options", [])}
    }, ensure_ascii=False)
    system = SYSTEM_PROMPT + (VISION_PROMPT if image_url else "")
    if image_url:
        content = [
            {"type": "text", "text": user_obj},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]
    else:
        content = user_obj
    return {
        "model": cfg["model"],
        "temperature": 0.2,
        "stream": False,
        "max_tokens": int(cfg.get("max_tokens") or (600 if image_url else 150)),
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
    }


def _ask(cfg, q, course_name, endpoint_fn, log=print, image_url=None):
    """问一道题，3 次重试。image_url 给了就走识图模型。"""
    try:
        payload = _build_payload(cfg, q, course_name, image_url)
    except Exception as e:
        q["manual"] = True
        q["note"] = "构造请求失败: " + str(e)
        return

    content = None
    last = None
    for attempt in range(1, 4):
        try:
            content = _post(cfg, payload, endpoint_fn)
            break
        except Exception as e:
            last = e
            log("AI 调用失败（第 {} 次）: {}".format(attempt, e))
            if attempt < 3:
                time.sleep(2 * attempt)
    if content is None:
        q["manual"] = True
        q["note"] = "AI 调用失败: " + brief(last)
        return

    try:
        arr = _parse_answers(content)
    except Exception as e:
        q["manual"] = True
        q["note"] = "AI 返回无法解析: " + brief(e)
        return

    hit = None
    for n in arr:
        if str(q["id"]) == str(n.get("id", "")):
            hit = n
            break
    if hit is None:
        q["manual"] = True
        q["note"] = "AI 漏答此题"
        return
    _apply_answer(q, hit)


def _pick_image(q, fetcher):
    """取这道题的题干图片（data URL）。取不到就返回 None，退回纯文本。"""
    urls = q.get("images") or []
    if not urls or not fetcher:
        return None
    try:
        return fetcher(urls[0])
    except Exception:
        return None


def fill(questions, course_name, cfg, endpoint_fn, log=print, image_fetcher=None):
    """完整移植 Java AiAnswerService.fill：一题一问 + 校验 + 快速收手。
    直接改 questions（dict 列表），返回同一个列表。

    image_fetcher：可选，url -> data URL。给了且配了识图模型时，
    带图的题走视觉模型（先读题干再作答），纯文本题还是走原模型。
    """
    if not questions:
        return questions
    if not cfg or not cfg.get("api_key"):
        _mark_all(questions, "AI 未配置（缺 api_key）")
        return questions

    can_vision = bool(image_fetcher) and vision_ready(cfg)

    def ask_one(q):
        img = _pick_image(q, image_fetcher) if can_vision else None
        if not img:
            _ask(cfg, q, course_name, endpoint_fn, log)
            return
        v = _vcfg(cfg)
        # 默认一次请求搞定：图片 + 提问一起发（快，1 次往返）。
        # split_subs=True 才走「先切小问、再逐问作答」的老路（慢 N 倍，实测也没更准）。
        if not cfg.get("split_subs"):
            _ask(v, q, course_name, endpoint_fn, log, image_url=img)
            return
        obj = None
        try:
            obj = _vision_json(v, SPLIT_PROMPT, img, endpoint_fn)
        except Exception as e:
            log("题干切分失败，退回整卷作答: {}".format(e))
        subs = [s for s in ((obj or {}).get("subs") or [])
                if str(s.get("text") or "").strip()]
        stem = str((obj or {}).get("stem") or "").strip()
        if stem:
            q["ocr_text"] = stem[:600]
            q["title"] = stem[:300]
        if len(subs) >= 2:
            _answer_subs(cfg, q, subs, course_name, endpoint_fn, log)
        else:
            _ask(v, q, course_name, endpoint_fn, log, image_url=img)

    for q in questions:
        ask_one(q)
        if not q.get("manual"):
            continue
        note = q.get("note") or ""
        # 请求本身发不出去的失败，一题一问只会重复 N 遍并卡很久 → 直接收手
        if (note.startswith("AI 调用失败") or note.startswith("AI 未配置")
                or note.startswith("构造请求失败")):
            _mark_all(questions, "AI 不可用，先去看设置里的接口地址 / key / 模型")
            break
        # 只是这一题没答好，单独再问一遍
        q["manual"] = False
        q["note"] = ""
        ask_one(q)

    for q in questions:
        # 历史数据/模型自由发挥时可能还是 |||，统一成逗号，界面上读着才顺
        for k in ("suggestion", "answer"):
            v = q.get(k)
            if isinstance(v, str) and "|||" in v:
                q[k] = re.sub(r"\s*\|\|\|\s*", ", ", v)
        if q.get("manual"):
            q["answer"] = ""
            if not q.get("note"):
                q["note"] = "AI 未给出可用答案，请手动填写"
    return questions


def confident_enough(questions, min_rank):
    """整份卷子都够格自动交吗。"""
    for q in questions:
        if not (q.get("answer") or "").strip():
            return False
        if confidence_rank(q.get("confidence")) < min_rank:
            return False
    return True
