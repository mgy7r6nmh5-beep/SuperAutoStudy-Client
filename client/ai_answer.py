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
    "- 填空 fill：只写空缺处本身，题干里已经有的字一个字都不要重复，"
    "也不要带题号。有多个空时按顺序用逗号分隔，例如 \"世界, 历史\"。\n"
    "- 简答 short：写一段不超过 100 字的答案，不要分点、不要换行。\n"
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
    if atype == 2:  # 填空：多个空用逗号分隔，去掉模型爱加的小题号
        parts = []
        for p in re.split(r"\|\|\||[,，;；]", str(raw)):
            p = re.sub(r"^\s*\d+\s*[.、)）]\s*", "", p).strip()
            if p:
                parts.append(p)
        return ", ".join(parts) if parts else None
    # 简答：非空即可
    return raw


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


def _post(cfg, payload, endpoint_fn):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint_fn(cfg), data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": "Bearer " + cfg["api_key"]})
    with urllib.request.urlopen(req, timeout=min(120, cfg.get("timeout_sec", 60))) as r:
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
    "2. answer 字段仍然按前面的规则写。\n"
    "3. 除 title 外，其余字段和取值规则完全不变。"
)


def _vcfg(cfg):
    """识图用的配置：单独填了就用单独的，没填就沿用上面的接口和 key。"""
    return {
        "base_url": (cfg.get("vision_base_url") or cfg.get("base_url") or "").strip(),
        "api_key": (cfg.get("vision_api_key") or cfg.get("api_key") or "").strip(),
        "model": (cfg.get("vision_model") or "").strip(),
        "timeout_sec": cfg.get("timeout_sec", 60),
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
        if img:
            _ask(_vcfg(cfg), q, course_name, endpoint_fn, log, image_url=img)
        else:
            _ask(cfg, q, course_name, endpoint_fn, log)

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
