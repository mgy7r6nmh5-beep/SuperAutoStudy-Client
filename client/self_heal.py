# -*- coding: utf-8 -*-
"""启动自愈 + 定时复核（Python 版，完整移植 Java StuckTaskRecover + TaskScheduleManager）。

四步自愈：
① 已刷完但队列没回写的课 → 按最新日志同步成 FINISHED，避免被当孤儿重刷
② 日志停在 PROCESSING 但队列已 FINISHED → 补成 FINISHED + 进度 100
③ 剩下 PROCESSING/QUEUE/EXAM/PAUSED 的孤儿 → 回到 PENDING
④ ABNORMAL 且 retry_count < 上限 → 回 PENDING 并 +1

定时（每 5 分钟）：
- 异常任务救回队列（带上限）
- 完成度复核：拉课程页看超星是否真的没有待完成任务点，是则标 FINISHED
- 达到重试上限的写清楚原因
"""

import re
import threading
import time

import engine
from engine import (PENDING, PROCESSING, QUEUE, FINISHED, ABNORMAL, PAUSED,
                    MAX_AUTO_RETRY)

EXAM = 3   # Java WkTaskStatusEnum.EXAM，Python 原常量漏了


class SelfHealer:
    def __init__(self, store, log=print):
        self.store = store
        self.log = log
        self._last_verified_id = None
        self._thread = None
        self._running = False
        self._stop_evt = threading.Event()

    # ---------------- 启动自愈
    def recover(self):
        try:
            done = self._sync_finished_from_log()
            stale = self._fix_stale_logs()
            reset = self._reset_orphans()
            retry = self._retry_abnormal()
            total = done + stale + reset + retry
            if total:
                self.log("启动自愈：同步已完成 {} / 修正僵尸日志 {} / 重置中断 {} / 重试失败 {}"
                         .format(done, stale, reset, retry))
            else:
                self.log("启动自愈：没有需要恢复的任务")
            return total
        except Exception as e:
            self.log("启动自愈失败（不影响启动）: {}".format(e))
            return 0

    def _sync_finished_from_log(self):
        """① 日志显示已完成、队列还挂着活动中状态 → 同步成 FINISHED。"""
        rows = self.store.query("""
            SELECT q.id, q.login_account, q.course_name
            FROM th_wk_queue q
            JOIN (SELECT login_account, course_name, MAX(id) AS mid
                  FROM th_wk_log GROUP BY login_account, course_name) m
              ON m.login_account=q.login_account AND m.course_name=q.course_name
            JOIN th_wk_log l ON l.id=m.mid
            WHERE q.status IN (?,?,?,?) AND l.status=?
        """, (PROCESSING, QUEUE, EXAM, PAUSED, FINISHED))
        n = 0
        for r in rows:
            self.store.queue_set_status(r["id"], FINISHED)
            n += 1
        return n

    def _fix_stale_logs(self):
        """② 队列已完成但日志还是 PROCESSING → 补成 FINISHED + 100%。"""
        rows = self.store.query("""
            SELECT l.id FROM th_wk_log l
            JOIN th_wk_queue q ON q.login_account=l.login_account
                              AND q.course_name=l.course_name
            WHERE l.status=? AND q.status=?
        """, (PROCESSING, FINISHED))
        for r in rows:
            self.store.log_update(r["id"], status=FINISHED, current_progress=100.0,
                                  end_time=time.strftime("%Y-%m-%d %H:%M:%S"),
                                  error_message=None)
        return len(rows)

    def _reset_orphans(self):
        """③ 活动状态孤儿 → PENDING。"""
        rows = self.store.query(
            "SELECT id FROM th_wk_queue WHERE status IN (?,?,?,?)",
            (PROCESSING, QUEUE, EXAM, PAUSED))
        for r in rows:
            self.store.queue_set_status(r["id"], PENDING)
        return len(rows)

    def _retry_abnormal(self):
        """④ 异常任务带上限地救回。"""
        rows = self.store.query(
            "SELECT id FROM th_wk_queue WHERE status=? AND COALESCE(retry_count,0) < ?",
            (ABNORMAL, MAX_AUTO_RETRY))
        for r in rows:
            self.store.queue_set_status(r["id"], PENDING, retry_delta=1)
        return len(rows)

    # ---------------- 定时复核
    def start(self):
        """启动后台定时线程（每 5 分钟）。"""
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="self-heal")
        self._thread.start()
        self.log("自愈定时复核已启动（每 5 分钟）")

    def stop(self, timeout=2.0):
        self._running = False
        self._stop_evt.set()
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=timeout)
            except Exception:
                pass

    def _loop(self):
        # 启动后先等 5 分钟再第一次复核，不和刚启动的刷课抢额度
        while self._running:
            if self._stop_evt.wait(300):
                break
            if not self._running:
                break
            try:
                self._heal_abnormal()
                self._mark_retry_limit()
                self._verify_real_completion()
            except Exception as e:
                self.log("定时复核异常（不影响刷课）: {}".format(e))

    def _heal_abnormal(self):
        n = self._retry_abnormal()
        if n:
            self.log("定时自愈：{} 个异常任务重新入队".format(n))

    def _mark_retry_limit(self):
        """到达重试上限的写清楚原因，让用户知道为什么停了。"""
        rows = self.store.query(
            "SELECT id FROM th_wk_queue WHERE status=? AND COALESCE(retry_count,0) >= ?",
            (ABNORMAL, MAX_AUTO_RETRY))
        msg = "已达自动重试上限（{} 轮），可点「续刷 / 重试」恢复".format(MAX_AUTO_RETRY)
        for r in rows:
            task = self.store.one("SELECT * FROM th_wk_queue WHERE id=?", (r["id"],))
            logrow = (self.store.log_latest(task["login_account"], task["course_name"])
                      if task else None)
            if logrow:
                old_msg = logrow.get("error_message") or ""
                if msg not in old_msg:
                    self.store.log_update(logrow["id"],
                                          error_message=(old_msg + "；" if old_msg else "") + msg)

    def _verify_real_completion(self, net_factory=None):
        """完成度复核：轮转取一门课，拉超星课程页确认是否真的没待完成任务点。"""
        net_factory = net_factory or getattr(self, "_net_factory", None)
        if not net_factory:
            return 0
        rows = self.store.query("""
            SELECT * FROM th_wk_queue WHERE status IN (?,?,?,?)
              AND COALESCE(retry_count,0) < ?
            ORDER BY id
        """, (PENDING, PROCESSING, QUEUE, ABNORMAL, MAX_AUTO_RETRY))
        if not rows:
            return 0
        # 轮转游标：从上次验证 id 之后取，防止前面的长课程饿死后面的
        pick = None
        if self._last_verified_id:
            for r in rows:
                if str(r["id"]) > str(self._last_verified_id):
                    pick = r
                    break
        if not pick:
            pick = rows[0]
        self._last_verified_id = pick["id"]

        try:
            user = self.store.get_user(pick["login_account"])
            if not user or not user.get("cookies"):
                return 0
            net = net_factory()
            courses = net.courses()
            course = next((c for c in courses if c["courseId"] == pick["course_id"]), None)
            if not course:
                return 0
            page = net.chapter_page(course)
            real = self._decode_real_progress(page)
            if not real or real["total"] <= 0 or real["pending"] > 0:
                return 0   # 拉不到或确实没刷完 → 不误判
            self.store.queue_set_status(pick["id"], FINISHED)
            logrow = self.store.log_latest(pick["login_account"], pick["course_name"])
            if logrow:
                self.store.log_update(
                    logrow["id"], status=FINISHED, current_progress=100.0,
                    current_chapter_index=0,
                    end_time=time.strftime("%Y-%m-%d %H:%M:%S"), error_message=None,
                    remark="任务完成: {}（超星已确认无待完成任务点，{}/{} 章）".format(
                        pick["course_name"], real["done"], real["total"]))
            self.log("完成度复核: {} 超星已无待完成任务点（{}/{} 章）".format(
                pick["course_name"], real["done"], real["total"]))
            return 1
        except Exception as e:
            self.log("完成度复核失败（不影响刷课）: {}".format(e))
            return 0

    @staticmethod
    def _decode_real_progress(html):
        """移植 Java Decode.decodeRealProgress。"""
        total = done = pending = no_task = 0
        # 直接遍历所有 li（兼容有无 chapter_unit 容器、有无引号）
        for lm in re.finditer(r"<li[^>]*>(.*?)</li>", html or "", re.I | re.S):
            seg = lm.group(1)
            dm = re.search(r"""<div[^>]*id=['"]?(cur[0-9]{1,20})""", seg, re.I)
            if not dm:
                continue
            total += 1
            kjc = re.search(
                r'<input[^>]*class=["\'][^"\']*knowledgeJobCount[^"\']*["\'][^>]*'
                r'value=["\'](-?\d+)["\']', seg, re.I)
            if not kjc:
                kjc = re.search(
                    r'<input[^>]*value=["\'](-?\d+)["\'][^>]*class=["\'][^"\']*knowledgeJobCount',
                    seg, re.I)
            p = int(kjc.group(1)) if kjc else 0
            yi_wan_cheng = "icon_yiwanc" in seg
            if p > 0:
                pending += p
            elif yi_wan_cheng:
                done += 1
            else:
                no_task += 1
        return {"total": total, "done": done, "pending": pending, "no_task": no_task}
