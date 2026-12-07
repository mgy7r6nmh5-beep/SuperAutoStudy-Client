# -*- coding: utf-8 -*-
"""把 dist-portable/SuperAutoStudy 打包成便携 ZIP。

对「本身已压缩」的扩展名用 STORED（jar/zip/png/...），其余 DEFLATE，
这样 800MB 的树能在几分钟内压完，体积和全 DEFLATE 几乎一样。
"""
import os
import sys
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)          # 仓库根
SRC = os.path.join(ROOT, "dist-portable", "SuperAutoStudy")
OUT = os.path.join(ROOT, "dist-portable", "SuperAutoStudy-portable-1.0.23.zip")

STORED_EXT = {".jar", ".zip", ".png", ".jpg", ".jpeg", ".gz", ".7z", ".mp4", ".xz"}

# 绝对不能进发布包的东西。
# ai-config.json 里是用户自己的大模型 key，quiz-dump 是抓题失败时的原始页面
# （含账号 cookie 和课程内容）。就算有人手动把它们拷进了暂存树，这里也拦一道。
SKIP_REL = {
    # v1.0.23 起账号/cookie/密码存 SQLite，绝不能进发布包
    "client/data.db",
    "client/data.db-wal",
    "client/data.db-shm",
    "client/data.db.bak",
    "app/ai-config.json",
    "app/ai-config.json.bak",
    "client/ai-config.json",
    "client/engine.log",
    "client/settings.json",
    # 日志和临时文件不该进发布包：boot.log 里有账号、课程名这些
    "app/boot.log",
    "app/live.log",
    "app/app.log",
    "my.ini",
    "mysql57/console.log",
    "mysql57/console.log.old",
    "mysql57/mysql-error.log",
}
SKIP_DIRS = {
    "app/quiz-dump",
    "__pycache__",
    "_update_backup_20261207_193732",
    "_update_backup_20261031_144054",
}

if os.path.exists(OUT):
    os.remove(OUT)

files = []
skipped = []
for dirpath, dirnames, filenames in os.walk(SRC):
    for fn in filenames:
        full = os.path.join(dirpath, fn)
        rel = os.path.relpath(full, os.path.dirname(SRC))
        rel = rel.replace("\\", "/")
        key = rel.split("/", 1)[1] if "/" in rel else rel
        parts = key.split("/")
        if (key in SKIP_REL
                or any(p in SKIP_DIRS for p in parts[:-1])
                or key.endswith(".pyc")
                or key.endswith(".db") or key.endswith(".db-wal")
                or key.endswith(".db-shm") or ".bak" in fn
                or fn.startswith("data.db")):
            skipped.append(key)
            continue
        files.append((full, rel))
files.sort(key=lambda x: x[1])
if skipped:
    print("已排除 %d 个不该发布的文件: %s" % (len(skipped), ", ".join(sorted(skipped)[:5])),
          flush=True)

t0 = time.time()
n_stored = n_defl = 0
with zipfile.ZipFile(OUT, "w", allowZip64=True) as z:
    for full, rel in files:
        ext = os.path.splitext(rel)[1].lower()
        if ext in STORED_EXT:
            z.write(full, rel, compress_type=zipfile.ZIP_STORED)
            n_stored += 1
        else:
            z.write(full, rel, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            n_defl += 1
        if (n_stored + n_defl) % 300 == 0:
            print("  ...%d files, %.0fs" % (n_stored + n_defl, time.time() - t0), flush=True)

print("added %d files (stored=%d deflated=%d) in %.0fs"
      % (n_stored + n_defl, n_stored, n_defl, time.time() - t0), flush=True)

# 校验
with zipfile.ZipFile(OUT) as z:
    bad = z.testzip()
    print("testzip bad =", bad, flush=True)
    names = z.namelist()
print("entries =", len(names))
tops = sorted({n.split("/")[0] for n in names})
print("top-level =", tops)
print("size = %.1f MB" % (os.path.getsize(OUT) / 1024.0 / 1024.0))
