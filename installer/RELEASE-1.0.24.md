# SuperAutoStudy v1.0.24

发布日期：2026-12-17

这一版是**稳定性与安全加固**：修掉了审查报告里的 13 个问题——
Windows 下 GBK 编码会把刷课任务直接打挂、中文路径迁移失败、3080 端口串到旧版本、
HTTPS 证书不校验、本地接口没鉴权、明文存密码等。

> 建议所有 1.0.23 用户升级。升级方式见文末，数据（课程队列、答题记录、AI 配置）全部保留。

---

## 一、致命问题修复

### 1. Windows 编码把任务打挂（BUG-001）

**现象**：刷课日志里反复出现
`任务异常退回队列: ... ('gbk' codec can't encode character '\u2022' ...)`，
任务重试 5 次后被标成「异常」。

**原因**：日志里出现 `•` 这类 GBK 没有的字符，控制台输出直接抛 `UnicodeEncodeError`，
异常顺着日志回调一路把任务打断。

**改动**：
- `server.py` / `desktop.py` 启动时把 stdout/stderr 重设为 UTF-8（`errors="replace"`）
- 所有日志函数（服务、迁移、引擎）自己包 try/except，写日志永不再抛
- `launch.cmd` 增加 `PYTHONIOENCODING=utf-8`
- 编码类错误单独分类，**不再消耗 5 次重试**（见第 4 条）

### 2. 中文安装路径下数据迁移必失败（BUG-002）

**现象**：装在 `D:\学习通\SuperAutoStudy` 这类目录时，启动日志报
`'ascii' codec can't encode characters`。

**改动**：迁移脚本用 Windows 8.3 短路径把中文目录转成 ASCII，my.ini 按
ascii → gbk → utf-8 回退写入。

### 3. 3080 端口串到另一个版本（BUG-003）

**现象**：新目录启动后，请求实际被另一个安装目录的旧进程处理。

**改动**：`/api/state`、`/api/where` 返回实例的 `root / version / pid`；
桌面端复用已有服务前校验根目录一致，不一致直接弹框退出并提示关闭旧实例。

### 4. 错误不再一刀切重试（BUG-005）

- 编码错误、登录失效：直接标异常并写明原因，不再空转 5 次
- 网络超时 / 连接重置：不计重试，退避 30 秒
- 风控（9010）、其他错误：才计 `MAX_AUTO_RETRY`

---

## 二、安全加固

### 5. 恢复 HTTPS 证书校验（BUG-011）

1.0.23 里 `ssl.CERT_NONE` 全局关掉了证书校验，Cookie 和密码有被中间人截取的风险。
现在默认校验证书（`engine.make_ssl_context()`）；只有显式设置环境变量
`SAT_INSECURE_TLS=1` 才退回不校验（给内网代理自签证书用）。

### 6. 本地接口加令牌（BUG-006）

- 启动时生成随机令牌，持久化在 `client/.local_token`
- 所有写接口（POST/PATCH/DELETE，含 OCR 安装）必须带 `X-Local-Token` 头或 `sat_token` cookie
- 带 `Origin` 的请求必须同源，挡住浏览器跨站 CSRF
- 桌面端用 `/?t=<token>` 打开页面，服务端下发 HttpOnly、SameSite=Strict cookie

### 7. 不再保存明文密码（BUG-007）

账号只存会话 Cookie。登录、入队都不再写密码，启动和迁移后会自动清空历史遗留的明文密码。

### 8. 迁移不再用固定 root 密码、不再一上来强杀（BUG-008）

改用 `skip-grant-tables` 启动临时 mysqld（迁移期间不校验密码）；
退出时先 `mysqladmin shutdown` 等 15 秒，超时才 `taskkill`。

---

## 三、可靠性

### 9. 后台线程异常不再静默（BUG-004 / BUG-013）

- 所有后台线程统一走 `_spawn()`，异常带完整堆栈写日志
- 接口错误统一返回 `error_type` / `stage`，同时把 traceback 写进 `engine.log`
- 引擎主循环异常带 traceback；课程解析、cookie 落库、取题干图失败都会记日志

### 10. 优雅退出（BUG-012 / BUG-009）

- 新增 `shutdown_all()`：停引擎（等 8 秒）→ 停自愈线程 → 停自动检查更新 → join 其余线程 → 清防休眠
- 刷课线程改为非守护线程，必须正常收尾，避免 SQLite 写一半
- 浏览器回退模式不再只能去任务管理器杀进程：设置页新增「退出程序」按钮（`/api/exit`）

### 11. OTA 更新可回滚（BUG-010）

- 替换文件前写 `_update_journal.json`（记录备份目录）
- 新版本启动时若模块导入失败，自动回滚 `client/`（保留 `data.db`、`settings.json`、令牌）
- 服务正常起来后清掉日志
- 顺带补上：桌面入口以前没启动「自动检查更新」，现在会正常检查

---

## 四、顺带带的答题改进（1.0.23 之后累计）

- 章节测验提交打通：提交前现抓最终作答页拿一次性 token，接口用 `addStudentWorkNew`
  （表单里写的 `addStudentWorkNewWeb` 已是 404），`answerwqbid` 自动拼
- 多小问/多空答案标出题号，保留「一1. 二1.」大题号 + 小题号
- 识图超时放宽到 240 秒，避免读 5 小问长图时超时重试

---

## 升级方式

新装用户用安装包或便携包；老用户在设置页点「检查更新」→「更新客户端」即可。
数据（`client/data.db`）、AI 配置、设置、登录态都不用动。

| 文件 | 说明 |
|---|---|
| `SuperAutoStudy-Setup-1.0.24.exe` | 完整安装包（推荐） |
| `SuperAutoStudy-portable-1.0.24.zip` | 便携包（解压即用） |
| `SuperAutoStudy-client-1.0.24.zip` | 客户端补丁，22 个文件，manifest 逐文件 sha256 |
| `SuperAutoStudy-ocr-1.0.24.zip` | 验证码识别组件（按需下载，不进主包，内容同 1.0.23） |

---

## 校验

| 文件 | 大小 | SHA256 |
|---|---|---|
| `SuperAutoStudy-Setup-1.0.24.exe` | 10.1 MB | `33c3fb4d5d071b25700e73806e89c1963edcaa5fb923c3cb8c7d9dcba940bff1` |
| `SuperAutoStudy-portable-1.0.24.zip` | 11.9 MB | `320eedc2116fda47f68cf2ead6c927f72ae4feb1cb05e7c1562efc39f8777229` |
| `SuperAutoStudy-client-1.0.24.zip` | 828.4 KB | `efe375516ad5de3f52707d7105d5c284ff945e79b821b5e085e12cb1fa376b14` |
| `SuperAutoStudy-ocr-1.0.24.zip` | 42.4 MB | `098a0d349936c85bc9e5261bb0ef4029c318e53988d0762fa59fa1db0717027e` |

便携包与安装包内容一致（自带 Python 3.13 运行时，847 个文件），
不含 `data.db` / AI Key / 日志 / OCR 组件。

---

## 验证

- 沙箱测试 29/29 通过：编码、错误分类、TLS 校验、迁移 ini、密码清理、
  更新日志回滚、同/异目录复用、令牌 403/200、跨源 403、退出信号、线程收尾
- 默认证书上下文实测连通 `mooc1.chaoxing.com`、`passport2.chaoxing.com`、`api.github.com`
