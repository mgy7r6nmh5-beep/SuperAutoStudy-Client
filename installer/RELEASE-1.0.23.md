# SuperAutoStudy v1.0.23

发布日期：2026-12-07

这一版把底层整个换掉了：**去掉 MySQL / Java / RabbitMQ，改成纯 Python 单体**，
打开客户端就能直接刷课；顺手重做了界面，把视频、文档、阅读、答题都接了进来。

---

## 一、去掉 MySQL 和 Java

### 现象

以前每次打开都要先起 MySQL(3306) 和 Java 后端(3030)，三个进程缺一不可，
重装 / 换电脑时 `my.ini` 路径、InnoDB 日志文件大小动不动就报错。

### 根因

架构是 Python 客户端 + Java 后端 + MySQL 三层，全靠本地端口串起来，
任何一层起不来刷课就停摆。

### 改动

- 刷课逻辑全部搬进 `client/engine.py` + `engine_v2.py`，数据存 SQLite（`client/data.db`）
- `server.py` 完全重写成 Python 单体，只监听 3080
- 章节测验由 `client/quiz_service.py` 接管，不再代理到 Java 3030
- `launch.cmd` 精简：不再重写 `my.ini`，只启动客户端
- 全代码库搜不到 MySQL / Java 的功能性引用（仅注释里提到）

后端 jar、MySQL 数据目录、JDK 都保留在硬盘上没删，方便回滚。

### 验证

- 启动后只有 3080 一个端口在监听，3030 / 3306 都不起
- 35 项端到端审计全通过（登录、课程、任务点、答题、更新、设置、防休眠等）

---

## 二、全新仪表盘界面

### 现象

旧界面顶栏堆了 5 个按钮，页签横排，看不到当前在刷什么。

### 改动

- 左侧固定侧边栏（导航 + 引擎状态 + 账号 + 快捷操作），删掉「打开网页 / 启动服务」等老按钮
- 总览改成大卡片：课程名、视频名、播放位置、剩余时间、进度环
- 播放进度**逐秒插值**：后端 60 秒上报一次，前端按时间戳本地推算，不再一格一格跳
- 课程进度修正：重刷失败章节时不再显示假的 100%

### 验证

- 逐秒模拟测试跑 130 秒，进度全程单调递增无回退
- UI 结构、事件绑定、CSS 类逐项校验通过

---

## 三、任务点：文档 / 阅读 / 超链接

### 改动

- `document` → `ananas/job/document`
- `read` → `ananas/job/readv2`
- `hyperlink` → `ananas/job/hyperlink`
- 带齐 jobid / knowledgeid / courseid / clazzid / jtoken，占位页重试 6 次
- **作业（workid）硬拦截**：绝不上报、绝不提交
- 章节测验：自动抓题 + 复用现有 AI 配置出建议 + 人工确认后提交

### 验证

- 用假 jobid 实测接口返回 `{"msg":"无效的请求参数","status":false}`（链路通）
- workid 调用直接返回 blocked，不会发出任何请求

---

## 四、修掉的一批问题

### 现象 / 改动

- **更新模块**：新版一度把检查更新写成假接口，现已接回原有 `updater.py`，能从 GitHub Releases 拉真实版本
- **登录失败**：AES 模式从 ECB 改回 CBC（key = iv = aesKey），与 Java `AESCipher` 一致
- **登录态**：cookie 正确落 SQLite，重启后保持登录
- **防休眠**：线程原来只在 `main()` 启动，桌面入口不走 `main()`，现已修
- **API Key 隐私**：接口返回掩码（`sk-****xxxx`）；浏览器草稿从 localStorage 改为内存存储，关窗即清
- **任务点扫描慢**：实际是前后端协议不匹配（前端要 `code/data`，返回的是 `ok/chapters`），已统一并加 5 分钟缓存，二次查看 0.01 秒秒开
- **任务点弹窗关不掉**：点 SVG 图标时 `e.target` 是 path，改用 `closest('#modal-close')`
- **任务卡死**：进程被强杀后任务停在 PROCESSING(1) 没人认领，引擎启动时加崩溃恢复统一退回 PENDING
- **打开就自动刷课**：`desktop.py` 里有一句 `ENGINE.start()`，窗口一开引擎就跑。已删掉，改成手动点「开始」
- **切课没反应**：目标课重试次数已到 5 次上限被引擎跳过，且切换指令排在当前任务后面。改成强制切课 + 重试计数清零，点了立刻生效
- **登录态丢**：cookie 落库时写成 `;` 分隔，读回来按 `, ` 切，1 KB 的 cookie 被截成 83 字节。统一成 Java 那套 `k=v, k=v` 格式
- **任务点抓取慢**：每个请求都重新 TLS 握手，77 章要几十秒。加连接复用后 3.5 秒，二次打开走缓存 0.01 秒
- **答题乱码**：超星同一站点混发 UTF-8 和 GBK，`decode("utf-8","replace")` 把 GBK 页面变成一堆 `\ufffd`。加编码嗅探回退 GB18030，迁移导入时也过滤掉历史乱码行
- **仪表盘状态滞后**：前端 2 秒轮询但状态标签用了 `idle`，后端发的是 `pending`，对不上就一直显示旧状态。已统一
- **「已完成」里混着没刷完的课**：判完成只看 `status=4`，旧版/Java 时代迁过来的行游标还停在 0、甚至记着失败章节，照样算完成。现在要求「日志完成态 + 断点游标走过 + 无失败章节」三条同时成立；不满足的退回「待复核（无进度记录）」，本机实测 8 门虚标课程被移出已完成

---

## 五、验证码识别：单独下载，不占主包

### 为什么要拆出去

刷课时偶尔会撞上超星的图片验证码（9010 风控）。自动过验证码需要 OCR：
`onnxruntime` + `numpy` + `PIL` + 13 MB 识别模型，压完 42 MB。
不是每个人都会遇到验证码，为它把主包撑大三倍不划算。

### 怎么做的

- 主包里只留一个下载器 `client/ocr_installer.py`，**不含**任何 OCR 运行时和模型
- 设置页「验证码自动识别」一行显示当前状态，没装时是一个「下载组件」按钮
- 点一下后台下载 → SHA256 校验 → 解压到 `python/Lib/site-packages/` 和 `client/`
- 三个下载源依次尝试：`ghfast.top` → `gh-proxy.com` → GitHub 官方，哪个通用哪个
  （镜像排前面，国内直连 GitHub 拉 release 资产基本都会读超时）
- 没装组件时不影响刷课：碰到验证码就走原来的退避等待，不会报错崩掉

### 体积对比

| | 1.0.23（拆分后） | 拆分前 |
|---|---|---|
| 便携包 | 11.9 MB | 55.8 MB |
| 安装包 | 10.1 MB | 38.6 MB |
| 验证码组件（可选） | 42.4 MB | — |

### 验证

- 未安装时 `/api/ocr/status` 返回 `available: false`，界面按钮可点
- 安装后 `available: true`，识别链路 `ocr_mini.get_ocr()` 正常加载模型
- 组件包 1508 个文件，SHA256 与下载器里写死的常量一致
- 实测走通：官方源读超时 → 自动换 `ghfast.top` → 42 MB 下完 → 校验通过 → 解压 → 模型可推理

### 不想联网也能装

直接下 `SuperAutoStudy-ocr-1.0.23.zip`，解压到安装目录：

- 根目录的 `ocr_mini.py` / `_ocr_charset.py` / `_ocr_model.onnx` → `client\`
- `site-packages\` 里的东西 → `python\Lib\site-packages\`

重启客户端即可，设置页会显示「已安装 · 可用」。

---

## 升级方式

新装用户用安装包或便携包；老用户可用客户端补丁增量升级，数据库、AI 配置、章节测验记录都不用动。

| 文件 | 说明 |
|---|---|
| `SuperAutoStudy-client-1.0.23.zip` | 客户端补丁，22 个文件，带 manifest.json 逐文件 sha256 校验 |
| `SuperAutoStudy-ocr-1.0.23.zip` | 验证码识别组件，按需下载，不进主包 |

在程序设置页点「检查更新」→「更新客户端」即可。更新会自动备份旧 `client/` 到
`_update_backup_*`，校验通过后替换文件并重启。

> 注意：本版去掉了 MySQL / Java，但旧运行时目录（`mysql57/`、`jdk8/`、`app/`）
> 没有删除，保留用于回滚。确认新版稳定后可手动清理。

---

## 校验

| 文件 | 大小 | SHA256 |
|---|---|---|
| `SuperAutoStudy-Setup-1.0.23.exe` | 10.1 MB | `945b1dc73ded41a9ce507a97372fb769c52a288aa28969db1c9ea1aaa91ec72f` |
| `SuperAutoStudy-portable-1.0.23.zip` | 11.9 MB | `213aaee36625c934c22f6c1f5bb5b6687524cabc427cd8e29e70355ebd680056` |
| `SuperAutoStudy-client-1.0.23.zip` | 813.4 KB | `db098abd8c04dfaca9d40742ff7842bf4e4adb1822f65160d9880d452f17f6ab` |
| `SuperAutoStudy-ocr-1.0.23.zip` | 42.4 MB | `098a0d349936c85bc9e5261bb0ef4029c318e53988d0762fa59fa1db0717027e` |

便携包与安装包内容一致（自带 Python 3.13 运行时，846 个文件），
**不再包含 JDK 8 / MySQL 5.7，也不含 OCR 组件**。两个包均经过脱敏检查，
不含账号数据库、API Key 或日志。

客户端补丁内含 `manifest.json`，逐文件记录 22 个文件的 SHA256；客户端更新时会逐个校验，
任何一个文件对不上都会拒绝替换。

验证码组件包的 SHA256 同时写死在 `client/ocr_installer.py` 里，下载完先校验再解压，
校验不过直接删掉重试下一个源。

