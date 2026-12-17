# -*- coding: utf-8 -*-
"""旧数据迁移：把 v1.0.22 及更早版本的数据迁到 v1.0.23 的 SQLite。

两个来源：
1. 客户端补丁备份 `_update_backup_*/data.db`（如果之前已是 SQLite 架构）
2. 旧 MySQL 数据目录 `mysql57/data/tihai`（v1.0.22 及更早）

迁移是**增量**的：只补当前 SQLite 里没有的记录，不覆盖现有数据。
用户无感，启动时自动跑一次（用标记文件避免重复）。
"""

import json
import os
import shutil
import sqlite3
import subprocess
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE_DIR)
DB_PATH = os.path.join(BASE_DIR, "data.db")
MARK_PATH = os.path.join(BASE_DIR, ".migrated_v1023")

TABLES = ("th_wk_user", "th_wk_queue", "th_wk_log", "th_wk_quiz")


def _log(msg):
    try:
        print("[migrate] " + msg, flush=True)
    except Exception:
        pass


def _short_path(path):
    """Windows 8.3 短路径：把中文目录换成纯 ASCII 的短名，旧版 mysqld 才认。"""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024)
        if n and buf.value:
            return buf.value
    except Exception:
        pass
    return path


def _write_text_ini(path, text):
    """写 my.ini：优先 ASCII（短路径后），不行退回 GBK（中文 Windows 的 ANSI），最后 UTF-8。"""
    for enc in ("ascii", "gbk", "utf-8"):
        try:
            with open(path, "w", encoding=enc) as f:
                f.write(text)
            return enc
        except UnicodeEncodeError:
            continue
    with open(path, "w", encoding="utf-8", errors="replace") as f:
        f.write(text)
    return "utf-8"


def _table_cols(conn, table):
    return [r[1] for r in conn.execute("PRAGMA table_info({})".format(table))]


def _migrate_from_sqlite_backup(conn):
    """从 _update_backup_*/data.db 增量导入。"""
    import glob
    backups = sorted(glob.glob(os.path.join(ROOT, "_update_backup_*", "data.db")))
    if not backups:
        return 0
    # 用最新的备份
    src = backups[-1]
    _log("发现客户端备份: " + os.path.basename(os.path.dirname(src)))
    s = sqlite3.connect(src)
    n = 0
    for table in TABLES:
        try:
            scols = _table_cols(s, table)
            dcols = _table_cols(conn, table)
            common = [c for c in scols if c in dcols]
            if not common:
                continue
            rows = s.execute("SELECT {} FROM {}".format(",".join(common), table)).fetchall()
            cols = ",".join(common)
            marks = ",".join("?" * len(common))
            before = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
            # 按主键 id 去重
            for r in rows:
                # 旧版本抓的题目是 GBK 被当 UTF-8 解出来的乱码（含 U+FFFD），
                # 导进来只会污染界面，直接跳过。
                if any(isinstance(v, str) and "\ufffd" in v for v in r):
                    continue
                rid = r[common.index("id")] if "id" in common else None
                if rid is not None and conn.execute(
                        "SELECT 1 FROM {} WHERE id=?".format(table), (rid,)).fetchone():
                    continue
                # 按业务主键去重：账号按 account，其余按 id
                if table == "th_wk_user" and "account" in common:
                    acc = r[common.index("account")]
                    if acc and conn.execute(
                            "SELECT 1 FROM th_wk_user WHERE account=?", (acc,)).fetchone():
                        continue
                conn.execute("INSERT INTO {} ({}) VALUES ({})".format(table, cols, marks), r)
            after = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
            if after > before:
                _log("  {}: +{} 条".format(table, after - before))
                n += after - before
        except Exception as e:
            _log("  {} 跳过: {}".format(table, e))
    s.close()
    return n


def _mysql_export():
    """临时启动 mysqld，用 mysql.exe 导出表为 JSON。返回 {table: [row,...]}。"""
    bindir = os.path.join(ROOT, "mysql57", "bin")
    mysqld = os.path.join(bindir, "mysqld.exe")
    mysql = os.path.join(bindir, "mysql.exe")
    mysqladmin = os.path.join(bindir, "mysqladmin.exe")
    datadir = os.path.join(ROOT, "mysql57", "data")
    if not all(os.path.exists(p) for p in (mysqld, mysql, datadir)):
        _log("旧 MySQL 运行时不完整，跳过 MySQL 迁移")
        return {}

    # 中文安装路径写进 my.ini 旧版 mysqld 读不了；以前用 ascii 写直接崩。
    # 先换成 8.3 短路径，再按 ascii→gbk→utf-8 回退（BUG-002）。
    base_ascii = _short_path(os.path.join(ROOT, "mysql57")).replace("\\", "/")
    data_ascii = _short_path(datadir).replace("\\", "/")
    log_ascii = _short_path(BASE_DIR).replace("\\", "/") + "/_migration_mysql.log"
    tmp_ini = os.path.join(BASE_DIR, "_migration_my.ini")
    ini_text = (
        "[mysqld]\n"
        "basedir={}\n"
        "datadir={}\n"
        "port=3307\n"
        "bind-address=127.0.0.1\n"
        "skip-networking=0\n"
        "log-error={}\n"
        "innodb_log_file_size=16M\n"
        "innodb_log_files_in_group=2\n"
        "default-authentication-plugin=mysql_native_password\n"
        # 旧版把 root 密码写死在代码里。改成跳过权限表启动，迁移期间不校验密码，
        # 用完即关（BUG-008）。
        "skip-grant-tables\n"
    ).format(base_ascii, data_ascii, log_ascii)
    _write_text_ini(tmp_ini, ini_text)

    def _mysql_cmd(sql, timeout=10):
        return subprocess.run(
            [mysql, "-h", "127.0.0.1", "-P", "3307", "-uroot", "-N", "-B", "-e", sql],
            capture_output=True, timeout=timeout)

    proc = None
    try:
        CREATE_NO_WINDOW = 0x08000000
        proc = subprocess.Popen(
            [mysqld, "--defaults-file={}".format(tmp_ini), "--console"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW)
        # 等 mysqld 就绪
        for _ in range(30):
            try:
                r = _mysql_cmd("SELECT 1", timeout=5)
            except Exception:
                r = None
            if r is not None and r.returncode == 0:
                break
            time.sleep(0.5)
        else:
            _log("mysqld 没能启动，跳过 MySQL 迁移")
            return {}

        result = {}
        for table in TABLES:
            r = _mysql_cmd("SELECT * FROM tihai.{}".format(table), timeout=30)
            if r.returncode != 0:
                continue
            lines = r.stdout.decode("utf-8", "replace").splitlines()
            # 先看列数
            r2 = _mysql_cmd("SHOW COLUMNS FROM tihai.{}".format(table), timeout=10)
            cols = [l.split("\t")[0] for l in r2.stdout.decode("utf-8", "replace").splitlines()]
            rows = []
            for line in lines:
                vals = line.split("\t")
                if len(vals) != len(cols):
                    continue
                rows.append(dict(zip(cols, [None if v == "NULL" else v for v in vals])))
            result[table] = rows
        return result
    except Exception as e:
        _log("MySQL 导出失败: {}".format(e))
        return {}
    finally:
        if proc:
            # 先让 mysqld 正常关，等不到再强杀，避免 InnoDB 写一半（BUG-008）
            try:
                if os.path.exists(mysqladmin):
                    subprocess.run(
                        [mysqladmin, "-h", "127.0.0.1", "-P", "3307", "-uroot", "shutdown"],
                        capture_output=True, timeout=15)
            except Exception:
                pass
            try:
                proc.wait(timeout=15)
            except Exception:
                try:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"],
                                   capture_output=True)
                except Exception:
                    pass
        for p in (tmp_ini, os.path.join(BASE_DIR, "_migration_mysql.log")):
            try:
                os.remove(p)
            except OSError:
                pass


def _import_mysql_data(conn, data):
    n = 0
    for table, rows in data.items():
        if not rows:
            continue
        dcols = _table_cols(conn, table)
        common = [c for c in rows[0] if c in dcols]
        if not common:
            continue
        marks = ",".join("?" * len(common))
        before = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        for row in rows:
            rid = row.get("id")
            if rid and conn.execute("SELECT 1 FROM {} WHERE id=?".format(table), (rid,)).fetchone():
                continue
            # 账号按 account 去重（MySQL 用雪花 ID，和 SQLite 的 id 不同）
            if table == "th_wk_user" and row.get("account"):
                if conn.execute("SELECT 1 FROM th_wk_user WHERE account=?",
                                (row["account"],)).fetchone():
                    continue
            conn.execute("INSERT INTO {} ({}) VALUES ({})".format(
                table, ",".join(common), marks),
                tuple(row.get(c) for c in common))
        after = conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
        if after > before:
            _log("  {}: +{} 条".format(table, after - before))
            n += after - before
    return n


def migrate(force=False):
    """执行迁移。返回导入条数。"""
    if os.path.exists(MARK_PATH) and not force:
        return 0
    if not os.path.exists(DB_PATH):
        return 0
    _log("开始检查旧数据…")
    conn = sqlite3.connect(DB_PATH)
    n = 0
    try:
        n += _migrate_from_sqlite_backup(conn)
        mysql_data = _mysql_export()
        if mysql_data:
            n += _import_mysql_data(conn, mysql_data)
        # 旧库里的明文密码不迁移（BUG-007）
        for table in ("th_wk_user", "th_wk_queue"):
            try:
                conn.execute("UPDATE {} SET password='' WHERE password IS NOT NULL AND password<>''".format(table))
            except Exception:
                pass
        conn.commit()
    finally:
        conn.close()
    with open(MARK_PATH, "w", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " imported={}\n".format(n))
    _log("迁移完成，共导入 {} 条".format(n))
    return n


if __name__ == "__main__":
    migrate(force=True)
