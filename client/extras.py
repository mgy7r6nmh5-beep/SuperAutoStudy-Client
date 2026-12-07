# -*- coding: utf-8 -*-
"""扩展功能：章节学习次数 / 外部通知 / 验证码。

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
            import ocr_mini
            self._ocr = ocr_mini.get_ocr()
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
            code = self._ocr.classify(img)
        except Exception:
            return False
        ok = self.submit(code)
        log("验证码自动识别{}: {}".format("成功" if ok else "失败", code))
        return ok
