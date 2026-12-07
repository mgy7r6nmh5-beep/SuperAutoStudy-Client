# -*- coding: utf-8 -*-
"""扩展功能：章节学习次数 / 自动签到 / 外部通知 / 验证码 / 题库答题。

全部走 NetClient（已有 keep-alive 连接复用），不引入第三方依赖。
验证码识别依赖可选的 ddddocr（装了才自动识别，没装则下载图片提示人工处理）。
"""

import json
import re
import time
import urllib.parse

MOBILE = "https://mobilelearn.chaoxing.com"
MOOC1 = "https://mooc1.chaoxing.com"

# ---------------------------------------------------------------- 章节学习次数

SETLOG_RE = re.compile(r'<script[^>]+src="(https://fystat-ans\.chaoxing\.com/log/setlog[^"]+)"')


def access_chapter(net, course, kid):
    """访问章节页，返回 HTML（含服务端生成的 setlog URL）。"""
    url = (MOOC1 + "/mooc-ans/mycourse/studentstudyAjax?" + urllib.parse.urlencode({
        "courseId": course["courseId"], "clazzid": course["clazzId"],
        "chapterId": kid, "cpi": course.get("cpi", ""),
        "verificationcode": "", "mooc2": 1,
        "microTopicId": 0, "editorPreview": 0,
    }))
    st, body = net.get(url, {"Referer": MOOC1 + "/"})
    return body if st == 200 else None


def send_setlog(net, html):
    """从页面里提取 setlog URL 并请求——这是真正计次的接口。"""
    m = SETLOG_RE.search(html or "")
    if not m:
        return False
    try:
        net.get(m.group(1), {"Referer": MOOC1 + "/"})
        return True
    except Exception:
        return False


def send_monitor(net, course, kid):
    """monitor 心跳：模拟前端 setInterval 的停留上报。"""
    url = (MOBILE + "/api/monitor?" + urllib.parse.urlencode({
        "chapterId": kid, "courseId": course["courseId"],
        "clazzid": course["clazzId"], "cpi": course.get("cpi", ""), "mooc2": 1,
    }))
    try:
        net.get(url, {"Referer": MOOC1 + "/"})
    except Exception:
        pass


def increase_learning_count(net, course, kids, target, log=print, cancel=None,
                            sleep_sec=30, progress=None):
    """轮询访问章节，把学习次数刷到 target 次。

    对齐参考实现：访问章节 → 发 setlog → 心跳 → 停 30 秒 → 再心跳 → 计 1 次。
    """
    if not kids or target <= 0:
        return 0
    done = 0
    fail_streak = 0
    while done < target:
        for kid in kids:
            if done >= target:
                break
            if cancel and cancel.is_set():
                log("学习次数：被取消（已完成 {} 次）".format(done))
                return done
            html = access_chapter(net, course, kid)
            if not html:
                fail_streak += 1
                if fail_streak >= 10:
                    log("学习次数：连续失败 10 次，终止")
                    return done
                continue
            fail_streak = 0
            send_setlog(net, html)
            send_monitor(net, course, kid)
            # 停留模拟（分段睡，方便取消）
            end = time.time() + sleep_sec
            while time.time() < end:
                if cancel and cancel.is_set():
                    return done
                time.sleep(min(1.0, end - time.time()))
            send_monitor(net, course, kid)
            done += 1
            if progress:
                progress(done, target)
            if done % 5 == 0 or done == target:
                log("学习次数：{}/{}".format(done, target))
    return done


# ---------------------------------------------------------------- 自动签到

SIGN_DONE = {"success", "successful", "签到成功", "已经签到", "您已经签到", "已签到"}


def _uid(net):
    return net.cookies.get("_uid", "")


def _fid(net):
    return net.cookies.get("fid", "")


def get_activity_list(net, course):
    """课程活动列表（签到用）。"""
    url = (MOBILE + "/v2/apis/active/student/activelist?" + urllib.parse.urlencode({
        "fid": _fid(net), "courseId": course["courseId"],
        "classId": course["clazzId"], "showNotStartedActive": 0,
        "_": int(time.time() * 1000),
    }))
    st, body = net.get(url, {"Referer": MOOC1 + "/"})
    if st != 200:
        return []
    try:
        d = json.loads(body)
        if d.get("result") != 1:
            return []
        return (d.get("data") or {}).get("activeList") or []
    except Exception:
        return []


def pending_signs(activities):
    """挑出进行中的签到活动。activeType=2 为签到，status=1 为进行中。"""
    out = []
    for a in activities or []:
        if str(a.get("activeType")) not in ("2", "sign"):
            continue
        if a.get("status") != 1:
            continue
        aid = a.get("activeId") or a.get("id")
        if not aid:
            continue
        nm = (a.get("nameOne") or "") + (a.get("nameTwo") or "") or a.get("name") or "签到"
        out.append({"activeId": str(aid), "name": nm.strip()})
    return out


def sign_in_course(net, course, log=print):
    """完成课程当前进行中的普通签到，返回成功次数。"""
    acts = get_activity_list(net, course)
    pending = pending_signs(acts)
    if not pending:
        return 0
    signed = 0
    for a in pending:
        aid = a["activeId"]
        log("签到中: {} (id={})".format(a["name"], aid))
        try:
            # 预签到
            net.get(MOBILE + "/newsign/preSign?" + urllib.parse.urlencode({
                "general": 1, "sys": 1, "ls": 1, "appType": 15, "tid": "",
                "ut": "s", "uid": _uid(net), "activePrimaryId": aid,
                "courseId": course["courseId"], "classId": course["clazzId"],
            }), {"Referer": MOOC1 + "/"})
            # 正式签到（普通签到，无位置）
            st, txt = net.get(MOBILE + "/pptSign/stuSignajax?" + urllib.parse.urlencode({
                "activeId": aid, "uid": _uid(net), "fid": _fid(net),
                "courseId": course["courseId"], "classId": course["clazzId"],
                "clientip": "", "objectId": "aaa", "name": "",
                "useragent": "", "latitude": -1, "longitude": -1, "appType": "15",
            }), {"Referer": MOOC1 + "/"})
        except Exception as e:
            log("签到异常: {}".format(e))
            continue
        text = str(txt or "").strip().lower().strip(".!。！,，;； \t\r\n")
        if text in SIGN_DONE:
            signed += 1
            log("签到成功: {}".format(a["name"]))
        else:
            log("签到未成功（{}）: {}".format(text[:40], a["name"]))
    return signed


# ---------------------------------------------------------------- 外部通知

def notify(url, title, body, log=print):
    """POST 到 webhook（Server酱/钉钉/企业微信/bark 通用 JSON）。"""
    if not url:
        return False
    payload = json.dumps({"title": title, "text": body, "content": body,
                          "msg": title + "\n" + body}, ensure_ascii=False).encode()
    try:
        import urllib.request
        req = urllib.request.Request(url, data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except Exception as e:
        log("通知发送失败: {}".format(e))
        return False


# ---------------------------------------------------------------- 验证码

class Captcha:
    """超星 9010 验证码：取图 → 识别（可选）→ 提交。"""

    def __init__(self, net):
        self.net = net
        self._ocr = None
        try:
            import ddddocr
            self._ocr = ddddocr.DdddOcr(show_ad=False)
        except Exception:
            self._ocr = None

    @property
    def ocr_available(self):
        return self._ocr is not None

    def fetch_image(self):
        """拿验证码图片字节。"""
        st, body = self.net.get_raw(MOOC1 + "/processVerifyPng.ac?t={}".format(
            int(time.time() * 1000)))
        return body if st == 200 else None

    def submit(self, code):
        st, _ = self.net.get(MOOC1 + "/html/processVerify.ac?" + urllib.parse.urlencode(
            {"ucode": code, "app": 0}), {"Referer": MOOC1 + "/"})
        return st in (200, 302)

    def try_pass(self, log=print):
        """尝试自动过验证码；没装 ddddocr 返回 False 让调用方提示人工。"""
        if not self._ocr:
            return False
        img = self.fetch_image()
        if not img:
            return False
        try:
            code = self._ocr.classification(img)
        except Exception:
            return False
        ok = self.submit(code)
        log("验证码自动识别{}: {}".format("成功" if ok else "失败", code))
        return ok
