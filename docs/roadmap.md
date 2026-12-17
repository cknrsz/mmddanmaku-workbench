# 分阶段开发与验收

每阶段提交可独立验证的增量，记录测试命令、环境、通过数和未验证项。自动测试使用合成字幕、脱敏弹幕样本、假时钟和可注入的网络响应。阶段 0 评审通过后进入阶段 1。

|阶段|交付内容|验收标准|
|---|---|---|
|0 · 架构与骨架|目录、模块端口设计、数据模型、REST/SSE 契约、任务状态机；健康检查、连接状态页与测试入口|Python 3.12 下 pytest 通过；Vitest 通过；TypeScript 检查与 Vite 构建成功；本机代理能访问 /api/v1/health|
|1 · 本地存储与调度|SQLAlchemy 表、schema_version、会话与项目授权、凭据存储接口、任务队列和 SSE；以合成任务贯通 UI|重复创建只生成一条任务；并发状态更新只能提交一次；关闭页面后任务继续；重启后状态符合转换表；断线重连能补事件；验证跨项目读取和 CSRF 拒绝|
|2 · 输入与预处理|ASS/SRT 上传、解析、视频分 P 选择、下载端口与 B站适配可用性验证、源快照|用中文 SRT、带标签和重叠台词的 ASS、坏编码和越界时间验证；中断重试不重复入库；源库无发送者与日期；下载覆盖范围可查。真实接入单列验证版本、权限、可取范围；不可用时报告原因，由用户审核是否接受本地文件导入方案|
|3 · LLM 分析|模型配置、一次提交日中双语字幕和全部弹幕、翻译与其他二分类、分析版本、暂停与恢复|固定样例覆盖意译、引用台词的讨论、混合用途和证据不足；完整结果逐 ID 校验；超限、坏响应、429、断网和凭据错误可诊断；切换模型生成独立运行|
|4 · 人工审核|桌面表格、同期字幕、筛选、单选与批量修改；展示分类依据与来源|万条合成记录可在同一列表中从头滚动到尾；每次只保留当前选择，刷新后保持；整批提交不产生部分修改；重新分类后旧 run 和已审核选择可追溯|
|5 · Mock 投递（已退役）|冻结勾选集合；默认模拟发送，任务监控、退避、暂停恢复、逐项账本与核对|用假发送器记录准确的目标、毫秒位置、字号、颜色、模式；未勾选条目零发送；模拟成功、明确失败、429、超时、回执前崩溃；检查重新启动不会自动重发 unknown；Mock 完成不阻挡未来 live|
|6 · 真实投递与 Windows 交付|核实平台接入能力后接入真实发送器，能力矩阵、发送前确认、静态资源本地服务|真实发送需用户指定账号和目标视频并主动发起；在允许的小样本上核对时间与效果、可见回执和失败类型，分别记录已验证和不可用能力；打包环境验证本机启动、暂停和重启恢复|
|7 · 远程部署（后续）|Linux Docker、持久卷、HTTPS 代理、身份提供方、数据库升级与备份恢复|验证证书和 Secure Cookie，跨用户授权、密钥隔离、代理下 SSE 重连；容器重建后保留任务、字幕与历史；用旧版本数据完成升级及备份恢复演练|

## 阶段 1 验收记录

以下为阶段 1 交付时的验证结果。

环境为 Windows（构建 26200）、Python 3.12.13、SQLAlchemy 2.0.48、Node.js 24.14.0、Vite 6.4.1、Vitest 4.0.18 和 Chrome 157.0.8103.79。

|验证|结果|
|---|---|
|根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`|12 项通过。覆盖并发幂等提交、暂停只提交一次、旧版本冲突、事件写入失败时整笔回滚、重启从已提交批次恢复、退避时限、SSE 历史回放、跨项目拒绝和 CSRF 拒绝|
|`frontend` 运行 `npm.cmd test`|6 项通过。覆盖健康检查、任务请求头与版本、SSE 去重、断线轮询及会话过期|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查和 Vite 生产构建通过|
|Chrome 无头端到端冒烟|经 Vite 代理确认健康检查，完成本地配对、建项目、启动和暂停恢复合成任务。主动断开 SSE 后，浏览器携带 `Last-Event-ID` 重连并恢复实时进度。运行中关闭标签页，重开后查到 50/50 条已完成|

凭据接口使用内存 Mock 验证。系统凭据库、真实 B 站、真实模型服务与投递尚待对应阶段验证。

## 阶段 2 验收记录

阶段 2 开发完成，待用户审核。自动验收通过，真实 B 站接入仍待联网环境复验。

测试环境为 Windows（构建 26200）、Python 3.12.13、SQLAlchemy 2.0.48、pysubs2 1.8.0、Node.js 24.14.0、Vitest 4.0.18、Vite 6.4.1。

|验证|结果|
|---|---|
|根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`|22 项通过。覆盖分 P 选择及越界检查、中文多行 SRT、ASS 标签和重叠对白、坏编码后重传、时间越界及行号、上传大小和权限、相同字幕重传复用、SQLite v1 备份与升级、默认合成快照、固定 CID 断点恢复、分段去重、字段白名单与 SDK 错误映射|
|`frontend` 运行 `npm.cmd test`|7 项通过。覆盖真实模式任务请求、字幕原字节与编码传参、现有会话与任务控制|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查和 Vite 生产构建通过|

### 真实 B 站接入

- 使用本机已安装的 bilibili-api-python 17.4.2，在 Python 3.11 下对公开样例进行匿名只读探测。HTTPX 0.27.2 在 `get_pages()` 抛出 `ConnectError`，默认 curl_cffi 客户端探测报 `ConnectionError`（7）。两次都未取得平台分 P 响应。项目 Python 3.12 环境从 PyPI 安装可选依赖也被出站限制拒绝（WinError 10013）。[SDK 发布版本](https://pypi.org/project/bilibili-api-python/17.4.2/)
- 按 17.4.2 源码与模拟响应核对了分页字段、固定 CID、零基且含两端的 `from_seg` / `to_seg` 和秒到毫秒的转换。实际匿名访问权限、当前分段数据与覆盖范围仍待联网确认。上游按日期的历史接口要求 SESSDATA，本次未使用真实凭据，也未验证历史权限和可取日期范围。采用现有 SDK，保留当前分段快照流程。

### 实现调整

字幕上传使用原文件字节流，格式和编码通过查询参数传递。字幕原件和解析结果写入同一 SQLite 事务，配套客户端和 HTTP 契约已同步。旧项目可继续使用原有记录，缺少经解析的片长时仅校验字幕时间格式及顺序。

## 阶段 3 验收记录

阶段 3 开发与自动验收完成，待用户审核。交付包括离线 Mock 与 OpenAI 兼容服务适配器、版本化模型配置、短片全片字幕和长片分段摘要两种上下文、可选有害内容分析、可查询的运行与分类结果、任务暂停和断点恢复。本次交付止于阶段 3。

测试环境为 Windows（构建 26200）、Python 3.12.13、pytest 9.0.2、SQLAlchemy 2.0.48、HTTPX 0.28.1、Node.js 24.14.0、Vitest 4.0.18、Vite 6.4.1、Chrome 157.0.8103.79。

|验证|结果|
|---|---|
|根目录运行 `..venvScriptspython.exe -m pytest backend	ests`|38 项通过，其中阶段 3 新增 16 项。覆盖近义表达、引用对白的讨论、混合用途、证据不足、模型切换与运行隔离。有害内容分析关闭时零调用，开启后只处理 `other`。7 条短片样例与 8 小时合成时间轴的 122 条记录均可按 ID 查回。验证上下文超限拆批、坏响应、429 退避、断网、凭据错误、跨项目访问、暂停、重启和 SQLite v2 升级|
|`frontend` 运行 `npm.cmd test`|8 项通过。覆盖新增的模型配置写入、固定输入版本、分析任务幂等请求头、运行读取及分类游标|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查和 Vite 生产构建通过|
|Chrome 无头端到端冒烟|经 Vite 同源代理完成配对、创建项目、上传 SRT、下载 50 条合成弹幕，并在切换模型配置后完成两次独立分析。首轮关闭有害内容分析，次轮开启。测试在临时浏览器配置中运行|

人工标注集有 7 条合成弹幕，其中 3 条翻译、4 条其他。内置离线 Mock 将 **0 条其他弹幕误判为翻译**，将 **2 条翻译误判为其他**，分别是近义表达和以翻译为主的混合表达。另用脚本化服务商响应验证了这两类输入按翻译接收、引用台词的讨论按其他接收，以及证据不足时保留 `needs_review`。以上为合成样例上的流程与 Mock 结果。

真实模型调用、服务商兼容性和真实模型的分类质量待有凭据的联网环境验证。HTTP 调用用模拟传输验证了请求格式和响应映射。在当前 Windows 执行会话用合成值探测系统凭据库时，`CredWriteW` 返回 1312（`ERROR_NO_SUCH_LOGON_SESSION`），实际写入和跨重启读取待在交互式 Windows 用户会话复验。内存凭据适配器通过端点隔离、换密钥和恢复测试。[Windows 凭据库状态码](https://learn.microsoft.com/en-us/windows/win32/api/wincred/nf-wincred-credwritew)

## 阶段 4 验收记录

阶段 4 开发完成，待用户审核。桌面工作台可按分析运行审核弹幕、查看同期字幕与模型引用、筛选、单条勾选和跨页批量勾选。每条弹幕按运行只保留一份当前人工选择，重置时恢复默认建议；同一后台只允许一个工作台窗口操作，修改审核会取消尚未提交的发送确认。失败的运行也可审核，证据不足、有害内容标记或判断失败、缺少分类的条目默认取消勾选。

验证环境为 Windows、Python 3.12.13、pytest 9.0.2、Node.js 24.14.0、Vitest 4.0.18 和 Vite 6.4.1。使用合成弹幕和字幕，分析使用 Mock。

|验证|结果|
|---|---|
|根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`|定向测试覆盖稳定排序、并列时间、筛选游标、跨页选择重启后保留、单条最新状态覆盖与重置、新旧运行隔离、窗口接手及旧请求拒绝、分类及字幕依据、CSRF 和跨项目拒绝|
|`frontend` 运行 `npm.cmd test`|审核契约覆盖筛选、当前页查询、显式 ID、单窗口请求标识、窗口接手提示和 CSRF|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查与 Vite 生产构建通过|
|Chrome 157.0.8103.79 无头端到端冒烟|经 Vite 同源代理完成配对，打开 10,000 条记录的运行。DOM 每页仅渲染 50 行，展示同期字幕区域。第一页批量取消、第二页单条取消，刷新后两页选择均保留。浏览器使用临时配置，数据为合成样本|

审核列表改为连续滚动后的复验使用 Windows、Python 3.12.13、Node.js 24.14.0 和无头 Chrome。后端 pytest 73 项通过。前端 Vitest 15 项通过，TypeScript 检查与 Vite 生产构建通过。浏览器使用模拟 API 和 10,001 条合成弹幕，验证可在同一列表中滚到最后一条、单条勾选后保留滚动位置、批量操作仅提交可见条目，以及搜索后回到列表顶部。

## 阶段 5 验收记录（历史）

模拟投递已退役。SQLite v34 将历史模拟投递记录留在升级前的备份中。当前应用提供真实投递。

阶段 5 开发与验收完成，待用户审核。人工审核页可预览目标分 P、片长、字幕和已选弹幕。创建模拟投递时冻结整个运行的已选集合及显示属性。任务页可通过 SSE 监控进度、查看限流倒计时、暂停恢复、查询逐项账本并核对未知回执。

验证环境为 Windows（构建 26200）、Python 3.12.13、pytest 9.0.2、SQLAlchemy 2.0.48、Node.js 24.14.0、Vitest 4.0.18、Vite 6.4.1 和 Chrome 157.0.8103.79。验证使用临时 SQLite 数据库、合成弹幕与字幕、假时钟和脚本化模拟发送器。

|验证|结果|
|---|---|
|根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`|定向测试覆盖目标 CID、毫秒位置、字号、RGB、模式、未选零发送、效果跳过、越界和空选集拒绝、审核修改取消发送确认、幂等、明确拒绝、429 冷却及重试预算、在途暂停、超时、回执提交前中断与重启、人工核对、SSE 回放、项目授权、CSRF 和 SQLite 升级|
|`frontend` 运行 `npm.cmd test`|11 项通过，其中阶段 5 新增 2 项。覆盖预览、模拟任务提交、投递账本的状态及游标、带期望版本的核对，以及投递进度更新与暂停操作并发时的客户端重试|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查和 Vite 生产构建通过|
|Chrome 无头端到端冒烟|通过 Vite 同源代理配对。从人工审核页预览并创建模拟批次，查看限流倒计时，暂停后恢复，核对未知回执后继续投递。任务达到 2/2，刷新后可再次查看冻结目标和回执|

模拟器保留模式 1、4、5、6 与普通 RGB。其他模式或特殊颜色逐项记录并跳过。模拟批次使用独立账本，重复模拟验证通过。真实投递去重、账号权限及平台效果能力留待阶段 6 验证。

## 阶段 6 验收记录

阶段 6 已实现 B 站真实投递、能力矩阵、Windows 发布包与免配对码本机会话。当前工作台直接打开真实投递预览，任务页提供 B 站当前弹幕下载。真实投递需要先绑定账号、开启权限，再确认 UID 与目标 BV、分 P 并主动发起。真实账本跨快照和运行去重，重启后须人工恢复，未知回执须先核对。

自动验收环境为 Windows（构建 26200）、Python 3.12.13、pytest 9.0.2、SQLAlchemy 2.0.48、HTTPX 0.28.1、Node.js 24.14.0、Vitest 4.0.18 和 Vite 6.4.1。使用合成文本、虚构标识、模拟 B 站响应和临时 SQLite。

|验证|结果|
|---|---|
|根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`|66 项通过，其中新增 15 项。覆盖目标和账号确认、请求字段、模式及字号差异、模拟与真实账本隔离、同目标并发和跨快照去重、账号变更和凭据缺失后的暂停、HTTP 失败映射、限流共享冷却、排队和退避任务的重启恢复、未知回执核对和 SQLite v5 升级。免码会话测试覆盖回环地址、Host、Origin、CSRF、过期和重启|
|`frontend` 运行 `npm.cmd test`|13 项通过，其中新增 2 项，覆盖免码会话、只写凭据请求、真实预览及发起投递的确认字段|
|`frontend` 运行 `npm.cmd run build`|TypeScript 检查和 Vite 生产构建通过|
|Windows 发布包和 Vite 开发代理冒烟|从解压目录用独立 Python 3.12 虚拟环境安装后端，通过 `launch-windows.cmd` 启动。Chrome 157.0.8103.79 自动进入 UI，加载投递能力矩阵。暂停合成下载后重启，刷新无需配对码，恢复后完成 50 条。通过审核页勾选并提交模拟投递，检查账本回执。Vite 代理下也验证了免码进入|

### B 站接入与效果边界

请求字段与 bilibili-api-python 17.4.2 的发送定义核对，使用模拟响应验证毫秒位置、模式、字号、RGB、回执及失败类型。真实适配器接受模式 1、4、5、7，字号 18、25、36 和普通 RGB。高级弹幕（模式 7）保留完整的原始数组，Mock 验证覆盖发送请求与回执。反向滚动（模式 6）和特殊颜色逐项记为预检失败，其他字号回退为 25。播放器能否显示这些属性、账号权限和实际回执仍待小样本实发核对。[SDK 17.4.2](https://pypi.org/project/bilibili-api-python/17.4.2/)

当前执行环境对 B 站的匿名只读连通性探测返回连接失败（curl 7）。本次未使用真实账号或目标，也未执行真实发送。Windows 凭据库写入合成探针返回 1312（`ERROR_NO_SUCH_LOGON_SESSION`）。凭据持久化和真实发送需在可联网的 Windows 桌面用户会话验收。

### 真实投递限速回归验证

Windows 上复跑 `pytest backend\tests` 通过 71 项，前端 `npm.cmd test` 通过 13 项，`npm.cmd run build` 通过 TypeScript 检查和生产构建。限速专项使用假时钟和模拟平台响应，验证 5–7 秒间隔、跨批次和重启共享、第三次限流后继续等待、较长的服务端等待、连续拒绝后的账号冷却，以及 SQLite v6 升级保留旧冷却期限。本次验证使用合成数据。

### 撤销发送与重新发送验证

专项回归通过后端 8 项、前端 8 项及 TypeScript 检查和生产构建。后端使用临时 SQLite 和模拟发送器验证撤销后的批次完成与项目对勾、持久化、并发重发和批次间隔。Chromium 使用模拟 API 验证右侧按钮、取消或接受重发确认，以及刷新明细时卡片保持在原分类直至动画结束。

## 单次双语弹幕分析回归验证

后端完整测试 73 项通过。前端 13 项测试、TypeScript 检查和 Vite 生产构建均通过。合成测试验证 345 条弹幕与完整双语字幕只提交一次、响应 ID 覆盖、证据不足默认不勾选、超限及坏响应不写入部分结果、暂停恢复，以及官方 DeepSeek 请求以 `high` 强度开启思考。测试使用离线模型或模拟 HTTP 传输，真实调用的耗时、费用和分类质量尚未测量。

启动凭据检查在 Windows 26200、Python 3.12.13、Node.js 24.14.0 和 Chrome 157.0.8103.79 上复验。`pytest backend\tests` 通过 74 项，`npm.cmd test` 通过 16 项，`npm.cmd run build` 完成 TypeScript 检查与生产构建。无头 Chrome 用模拟 API 验证每次打开只检查一次、有效或未绑定时不弹出提示、验证不可用时提示出错，以及失效提示在保存新凭据后消失。B 站网络响应由模拟传输提供，本次验证未使用真实凭据。

### 项目删除验收

Windows、Python 3.12.13 和临时 SQLite 环境下，`.\.venv\Scripts\python.exe -m pytest backend\tests` 通过 75 项。新增测试使用合成数据和模拟发送器，覆盖活动任务冲突、CSRF、跨用户删除、关联记录清理和重复请求。字幕写入并发校验调整后，输入与投递专项复跑通过 21 项。前端 `npm.cmd test` 通过 17 项，`npm.cmd run build` 通过 TypeScript 检查和生产构建。浏览器交互尚未实测。

### B 站快照替换回归验证

后端完整测试通过 80 项，前端通过 17 项测试，TypeScript 检查与 Vite 生产构建通过。模拟下载验证失败后仍可使用上一份完整快照、成功后清理未引用的旧快照、历史分析继续可读、幂等提交复用原任务，以及旧任务恢复后晚于新任务完成时仍使用新快照。

### 字幕删除回归验证

后端 82 项测试、前端 18 项测试均通过，TypeScript 检查与 Vite 生产构建通过。使用合成字幕验证项目归属和 CSRF 校验、原文件与对白清理、重复删除、重新上传同一文件，以及分析对日中两种字幕引用的保护。

### 单语字幕分析回归验证

Windows 下，根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests` 通过 87 项，前端运行 `npm.cmd test` 通过 21 项，`npm.cmd run build` 通过 TypeScript 检查和 Vite 生产构建。用合成字幕和模拟模型覆盖仅中文、仅日语、无字幕校验、幂等提交、审核证据、投递预览、字幕引用保护及暂停恢复。模型分类质量未通过真实服务验证。

### B 站弹幕发送频率限制回归验证

根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`，89 项通过。模拟 HTTP 200 / 36703 和假时钟验证 30 秒冷却、重试同一条弹幕，以及普通明确拒绝后继续下一条。

### 项目任务排序回归验证

Windows 下使用合成任务验证了创建顺序倒序、翻页期间新增任务、游标筛选范围和重复提交。根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests` 通过 90 项，前端运行 `npm.cmd test` 通过 22 项，`npm.cmd run build` 通过 TypeScript 检查和 Vite 生产构建。

### 人工审核证据标记回归验证

后端 90 项测试、前端 22 项测试及生产构建通过。用模拟模型验证纯标点被误报为翻译或证据不足时仍归“其他”并默认勾选，确实难以判断的条目保留证据标记，因缺字幕而求翻译的条目按独立原因默认取消勾选。

### 跨项目并行与投递队列验收

后端 95 项测试、前端 23 项测试及生产构建通过。使用合成任务、模拟发送器和临时 SQLite 验证跨项目下载和分析重叠执行、投递期间可继续分析、队首暂停和冷却期间后续投递等待、队列升级和重启后保留顺序，以及重试失败条目或保留失败明细并推进队列。客户端测试覆盖读取待处理批次和带版本提交决定。

### 项目任务状态回归验证

Windows、Python 3.12.13 下运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`，94 项通过。万条弹幕并发审核测试收到数据库繁忙 503，预期为版本冲突 409，单独重跑该测试通过。`frontend` 下运行 `npm.cmd test`，24 项通过，`npm.cmd run build` 通过。Chrome 无头环境使用模拟 API 验证了六种项目状态标签、完成对勾及轮询后的状态更新。

### 全局设置更新

后端相关测试 25 项通过，覆盖模型选项和额外要求随分析版本保存、密钥删除、平台限流和条目间隔、批次等待、旧库迁移及重启恢复。前端设置相关接口测试 4 项通过，TypeScript 检查与 Vite 生产构建通过。无头 Chrome 使用模拟 API 验证设置开关、密钥掩码、复制拦截、删除和间隔保存。验证使用模拟服务、合成凭据和临时 SQLite 数据库。

### 统一设置与真实投递

后端相关测试 30 项通过，覆盖设置统一提交与回滚、原有账号凭据、真实投递确认、退避与历史模拟任务的队列清理。前端相关测试 6 项通过，TypeScript 检查和 Vite 生产构建通过。无头 Chrome 使用模拟 API 验证跨栏保留草稿、恢复原值后灰化保存按钮，以及在退出提示中选择保存或丢弃。

### 四步工作区验收

工作区依次开放弹幕拉取、弹幕智能分析、人工审核和弹幕发送。新建项目只选目标分 P。原始弹幕快照保留，合并结果独立保存。SQLite v15 为现有完整快照补编号，并保存分析输入与审核确认。

验证使用临时 SQLite 数据库、合成视频标识与字幕、模拟模型及模拟发送器。

|验证|结果|
|---|---|
|后端 pytest|`.\.venv\Scripts\python.exe -m pytest backend\tests` 共 102 项通过。覆盖仅目标项目、原始快照保留、1000 ms 合并边界、分页、重复条目、分析互斥、三次重试耗尽、审核状态恢复、活动任务期间的完成标记，以及并发审核遇到 SQLite 繁忙后的版本冲突|
|前端 Vitest 与生产构建|30 项测试、TypeScript 检查和 Vite 生产构建通过|
|Chrome 无头端到端冒烟|从仅选择目标视频开始，验证四步解锁、两次下载与彩色预览、取消和确认时长差异合并、单文件上传、分析倒计时、刷新恢复发送预览、发送进度、重新上传与清除字幕、项目改名和完成菜单、删除。桌面表单保持一行，窄屏页面无横向溢出|

### 项目列表排序验证

左侧项目列表按创建顺序倒序显示。Windows、Python 3.12.13 和 Node.js 24.14.0 下，用临时 SQLite 和合成项目验证分页期间新增项目、删除游标对应项目、跨所有者游标拒绝，以及 v15 数据库备份与排序迁移。根目录运行 `.\.venv\Scripts\python.exe -m pytest backend\tests`，103 项通过。在 `frontend` 运行 `npm.cmd test`，30 项通过。`npm.cmd run build` 的 TypeScript 检查与 Vite 生产构建通过。

### 分析终端验证

Windows、Python 3.12.13 和 Node.js 24.14.0 下，使用合成输入、模拟 DeepSeek 和临时 SQLite 验证。

|验证|结果|
|---|---|
|后端 `.\.venv\Scripts\python.exe -m pytest backend\tests`|105 项通过。1 项发送测试失败，旧断言要求 `checkpoint` 仅含 `batch_id`，现有结构同时返回 `started: false`。流式解析与终端契约测试通过，覆盖 UTF-8 分块、截断、超限、按需订阅和会话隔离。|
|前端 `npm test` 和 `npm run build`|31 项测试、TypeScript 检查和 Vite 生产构建通过。|
|Chromium 无头浏览器|通过实际工作台和模拟模型验证思考先于输出显示、滚动跟随、刷新恢复、切换项目隔离，以及桌面与窄屏布局。真实 DeepSeek 接口未调用。|

### 停止分析验证

在 Windows 上仅运行相关用例。后端 `.\.venv\Scripts\python.exe -m pytest backend\tests\test_analysis.py -k 'stop_analysis or pause_and_restart_replay or analysis_console'` 通过 8 项，覆盖排队取消、活跃模型流关闭、迟到结果丢弃、重复停止和重启恢复。前端 `npm test -- tests/workbench.test.ts -t 'requests stop'` 通过 1 项，`npm run build` 通过。Chromium 使用模拟模型验证同一按钮切换、停止后保留文本、刷新恢复停止状态和重新分析。

### 跳过智能分析验证

Windows 上使用合成数据、模拟模型与临时 SQLite。后端 `.\.venv\Scripts\python.exe -m pytest backend\tests\test_review.py backend\tests\test_analysis.py backend\tests\test_scheduler.py backend\tests\test_sending.py -k 'skip_analysis or upgrade_preserves_run or analysis_with_one_subtitle or review_filters_evidence or overlap_across_projects or schema_version_wal_foreign_keys or v18_upgrade' -o cache_dir=.cache/pytest` 通过 9 项，覆盖无需字幕和模型配置、审核全选、取消勾选与重置、重启与幂等重放、发送预览及旧库升级。前端 `npm test -- tests/workbench.test.ts -t 'skips analysis|pins analysis inputs|submits analysis with one subtitle'` 通过 4 项，`npm run build` 通过。

无头 Chrome 使用模拟接口验证普通按钮样式、取消确认时不提交，以及确认后直接进入人工审核且所有条目均已勾选。

### B 站扫码登录与续期验证

后端全量测试通过 116 项。扫码登录相关用例使用 Mock 传输和合成凭据，覆盖旧式登录响应、新版跨域票据、待确认和过期状态、退出、重启复用，以及续期确认失败后从已保存的新凭据恢复。前端通过 38 项测试、TypeScript 检查和 Vite 生产构建。无头 Chrome 使用模拟 API 验证设置旁的登录入口、二维码提示、手机确认、头像菜单、退出和设置表单。本次执行环境连接 B 站 Passport 失败，实际扫码、续期和交互式 Windows 凭据库写入待联网桌面会话验证。

### 弹幕发送预览

发送预览在目标上方显示源片的 BV 号、分 P 和标题。预览、发送确认及目标不匹配提示均隐藏 CID。已启动的前端测试共 39 项通过，TypeScript 检查及 Vite 生产构建通过。

### 插队发送验证

定向后端测试通过 8 项，覆盖当前弹幕确认成功、明确失败或回执未知时的队列处理、交换后的等待位置、账号冷却、发送进度和重启恢复。前端插队接口测试通过 1 项，TypeScript 检查和生产构建通过。使用合成数据和模拟发送器。

允许暂停的队首被插队后，插队定向测试通过 6 项，覆盖已暂停时立即交换、正在暂停时等待回执，以及原批次在新位置保持暂停。前端生产构建通过。

### 取消投递和已确认去重验证

仅运行直接相关的用例。后端 14 项定向用例通过，覆盖排队和在途取消、后续批次推进、重复请求、撤销后的再次投递、已确认去重、未知回执的重启恢复，以及旧数据库升级。前端取消接口用例通过 1 项，TypeScript 检查和 Vite 生产构建通过。验证使用临时 SQLite 和模拟发送器。

### 投递期间锁定发送预览验证

后端定向测试通过 15 项，覆盖同项目并发提交、幂等重放、排队和暂停时的提交限制、取消结算及队列释放。前端投递和预览相关测试通过 7 项，TypeScript 检查和 Vite 生产构建通过。使用合成数据、临时 SQLite 和模拟发送器。

### 重启后批量恢复投递验证

后端 5 项定向测试通过，覆盖队列顺序、冷却期限、已确认进度、主动暂停、未知回执与重复提交。前端接口测试 1 项及生产构建通过。无头 Chrome 使用模拟接口验证按钮的显示门槛、位置、日夜配色和恢复后隐藏。

### CID 弹幕拉取验证

后端 6 项定向测试通过。模拟 SDK 请求验证 CID 保持字符串精度、直接获取分段数和分段弹幕、空段推进、快照持久化和幂等提交。前端 BV 与 CID 提交契约测试共 2 项通过，`npm run build` 成功。真实 B 站接口尚未联测。

针对第 2 段返回 HTTP 304 的问题复跑后端定向测试，7 项通过。模拟响应覆盖空 304 后继续下载、后续弹幕入库和快照完成。当前环境无法连接 B 站复测截图中的 CID。

### 次账号登录与设置验证

后端 41 项定向测试通过，涉及扫码与凭据隔离、开关持久化、数据库升级和现有投递流程。前端 56 项测试通过，`npm run build` 成功。无头 Chrome 使用模拟接口验证了次账号扫码界面、头像重叠、注销菜单，以及关闭开关并刷新后仍保留次账号登录。

### 双账号投递验证

后端全量 151 项测试通过，另跑了 16 项定向测试，覆盖等级读取、分配规则、预览分页、账号冷却、统一暂停和恢复、取消及重启后的未知回执。前端 66 项测试通过，覆盖双账号状态同栏展示、发送账号标签及条目动画重叠。`npm run build` 通过。验证使用合成弹幕与模拟 B 站接口。

### 预装弹幕验证

后端 15 项定向测试通过，覆盖稿件和分 P、项目去重、公开时间改期、5 秒间隔和重试上限、断线期间错过计划、凭据失效、定时投递排序、插队、关闭前端后的发送，以及 SQLite v24 升级。前端 54 项定向测试和 `npm run build` 通过。无头 Chrome 使用模拟接口验证登录框先于过期确认、拒绝补发、无稿件和重复提示、已创建分 P 灰化，以及选择分 P 后打开项目工作区。真实 B 站稿件读取和投递仍待联测。

<a id="platform-a"></a>

## 平台升级阶段 A · 统一来源与基础导入

2026-12-14，按[升级方案 A1–A5](platform-upgrade.md#stage-a)实施，用户已于 2026-12-14 通过人工验收。新增本地来源、导入预览和确认、按成员合并、审核与发送来源展示。数据库由 v37 升至 v38。保留目标 BV 和分 P 要求、视频下载入口与原有发送确认流程。

### 自动验证

Windows，当前工作树 Python 虚拟环境和前端依赖。使用临时 SQLite、合成弹幕、模拟模型和假发送器。后端定向测试 85 项通过，0 项失败。前端 6 个文件共 93 项通过，0 项失败。TypeScript 检查和 Vite 生产构建通过。

```powershell
.\.venv\Scripts\python.exe scripts/check_dev_environment.py --test
.\.venv\Scripts\python.exe -m pytest -q --tb=short backend/tests/test_imports.py backend/tests/test_inputs.py backend/tests/test_worker_lifecycle.py backend/tests/test_sending.py backend/tests/test_live_sending.py backend/tests/test_review.py backend/tests/test_publication.py backend/tests/test_scheduler.py backend/tests/test_analysis.py backend/tests/test_workbench.py -p no:cacheprovider --disable-warnings -k "test_imports or test_inputs or test_worker_lifecycle or import_and_video or local_source or skip_analysis or upgrade_preserves_run or review_offsets or advanced_danmaku or cross_snapshot or dual_live_preview or project_freezes_repost or restart_after_adapter_acceptance or preload_projects_freeze or upgrade_retires or schema_version_wal or analysis_with_one_subtitle or project_tasks_paginate_newest_first or restart_preserves_progress"
Set-Location frontend
npm test -- tests/workbench.test.ts tests/importPanel.test.tsx tests/projectTasks.test.ts tests/projectCardStatus.test.tsx tests/reviewDetails.test.tsx tests/sendProgress.test.tsx
npm run build
```

- 覆盖粘贴、CSV、TSV、JSON、非法输入、并发重复提交、同文同时间保留、独立导入、重排提示、旧分析保留和删除保护。501 条在第 500 条中断，重启恢复后跨页读取全部 501 个独立标识。
- 验证 60 秒目标的 59,999 和 60,000 毫秒边界，偏移修正后可预览。假发送器第一次收到本地弹幕，与视频合并后再次发送只收到一条转载公告。回归 BV、CID、高级弹幕、双账号、预装和未知回执。
- 覆盖新建库、v1 等早期升级路径、v34 与 v37 模拟旧库迁移、注入升级失败和备份恢复到副本。单独检查了四种编码及 50,000 条解析，未做 50,000 条完整流程压测。

### 浏览器操作与人工验收

无头 Chrome 使用独立临时配置和模拟目标分 P，分别验证粘贴和 CSV 导入。预览后取消，再次预览并确认，跳过智能分析，进入审核后转到发送预览。两条均被选中，时间为 3,500 和 4,000 毫秒，缺失稳定标识为 0。CSV 的 36 号顶部粉色、18 号底部黄色属性保留。

用户可按[本地样例](development.md#local-import)复核上述路径，再重复导入、选择来源合并并核对重复提示。用户已确认验收通过。未验证真实模型调用、真实平台投递或免安装版。

<a id="platform-b"></a>

## 平台升级阶段 B · 导出与本地处理

2026-12-14，用户确认阶段 A 验收通过，批准 [B1–B4](platform-upgrade.md#stage-b)。起点为 dev 的 `d583cc6ef6c9b4e793b7581fb0be8f6c6f7030b9`。共用审核结果读取，新增四种交换文件、详细报告、来源和样式筛选、批量文字处理、重复提示与另存快照。SQLite v39 保存批量改写回执。无需新增依赖。

### 自动验证

Windows，当前工作树虚拟环境和前端依赖，临时数据库、合成数据与模拟服务。后端分批执行定向测试，去重后 99 项通过，以下为合并后的复现命令。前端 6 个文件 95 项通过，TypeScript 检查和 Vite 生产构建通过。

```powershell
.\.venv\Scripts\python.exe scripts/check_dev_environment.py --test
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider --disable-warnings backend/tests/test_processing.py backend/tests/test_review.py backend/tests/test_inputs.py backend/tests/test_imports.py backend/tests/test_send_confirmation.py backend/tests/test_live_sending.py backend/tests/test_sending.py backend/tests/test_publication.py backend/tests/test_workbench.py backend/tests/test_scheduler.py::test_schema_version_wal_foreign_keys_and_busy_rollback -k "test_processing or test_review or test_inputs or test_imports or test_send_confirmation or import_and_video or local_source or advanced_danmaku or cross_snapshot or dual_live_preview or project_freezes_repost or restart_after_adapter_acceptance or preload_projects_freeze or upgrade_retires or schema_version_wal"
Push-Location frontend
try {
    npm.cmd test -- tests/workbench.test.ts tests/reviewDetails.test.tsx tests/importPanel.test.tsx tests/projectTasks.test.ts tests/projectCardStatus.test.tsx tests/sendProgress.test.tsx
    npm.cmd run build
} finally {
    Pop-Location
}
```

- 覆盖 JSON 回导、表格安全处理、超长表格字段、50,000 与 50,001 条及 10 MiB 限制提示、选择与原文选项、负时间与目标末端、特殊字号、颜色和模式 7。旧审核预览失效时返回 409，导出保留发送确认和任务列表。
- 501 条跨页批量修改注入失败后整批回滚，另存到第 500 条中断后重启恢复。连续另存两次不叠加偏移。合并、另存、再合并后仍可按最初来源筛选。模拟发送验证普通弹幕及公告的投递身份。
- 覆盖新库、早期升级路径、v34、v37、v38、v43 升级失败与备份恢复。含旧审核历史的副本升级后只保留每条弹幕的最终选择，旧请求中的预览内容与当前结果不符时整批返回 409。
- 无头 Chrome 在独立数据目录使用模拟目标，粘贴三条并跳过分析，找到一对重复，批量替换两条，下载 JSON 核对正文。另存后再次跳过分析，第四步预览显示相同的三条弹幕，缺失稳定标识为零。未发起真实投递。

### 待人工验收

按[本地步骤](development.md#local-processing)复核，尤其用表格软件打开[合成样例](samples/review-export.csv)。未验证真实模型、真实投递、免安装版或大规模全流程。阶段 A 导入格式扩展留作独立维护。B5 等脱敏样本后单独验收，尚未进入阶段 C。

### 阶段 B 人工验收反馈

2026-12-14，用户确认其余功能验收通过。根据界面反馈，审核页改用高级筛选、独立来源列和四个工具弹窗。导出包含范围内的转载公告。去重预览后仅取消重复项的勾选，第四步恢复弹幕发送。更新后的界面待用户复核，见[验收步骤](development.md#local-processing)。本次后端 15 项、前端 96 项定向测试与生产构建通过。无头 Chrome 在 1366×768、1536×864、1600×1000 和 1920×1080 下检查展开筛选的布局，验证筛选、去重、替换、下载、另存和发送预览。

<a id="platform-c"></a>

## 平台升级阶段 C · 预设管理与通用筛选

2026-12-14，按[升级方案 C1–C5](platform-upgrade.md#stage-c)实施，起点为 dev 的 `2d45ca30e138d1e4dac7f1629a0d3e3a8649441d`，用户已于 2026-12-14 通过人工验收。新增预设版本化管理、永久删除、导入导出预览校验、通用 `process` 筛选协议、三类样本试运行及结果严格隔离，将全局设置中的「额外分析要求」移出设置界面（保留后端旧请求兼容）并将设置分类更名为「LLM模型配置」。内置仅保留「过滤翻译弹幕」，在主页右上角提供「LLM分析预设」入口，新建预设支持「自行编辑」引导表单与纯自然语言「LLM辅助填写」流程，通用筛选与默认翻译过滤在审核页自适应显示。SQLite v40 新增 `processing_presets` 与 `processing_preset_versions`，无新增依赖。

### 自动验证

Windows，当前工作树虚拟环境和前端依赖，临时数据库、合成数据与模拟模型服务。首次全套阶段 C 后端定向测试 152 项通过；后续界面与交互优化后复跑 `test_presets.py` 与 `test_analysis.py` 共 76 项通过，前端 6 个文件 84 项通过，TypeScript 检查和 Vite 生产构建通过。

```powershell
.\.venv\Scripts\python.exe scripts/check_dev_environment.py --test
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider backend/tests/test_presets.py backend/tests/test_analysis.py
Push-Location frontend
try {
    npm.cmd test -- tests/presetDialog.test.tsx tests/workbench.test.ts tests/settingsDraft.test.ts tests/googleAISettings.test.tsx tests/reviewDetails.test.tsx tests/projectCardStatus.test.tsx
    npm.cmd run build
} finally {
    Pop-Location
}
```

- 覆盖内置修改/删除保护、复制为通用预设、永久删除与跨用户 404 隔离、并发编辑乐观锁 409、导入拒绝 `api_key`/`base_url`/`tools` 及未确认令牌、无字幕/必需字幕/不使用字幕不外发、v1 暂停后更新 v2 并删除预设再重启恢复仍沿用 v1。
- 覆盖 S2 情景用旧请求与默认内置预设重放结果一致；通用筛选跳过旧版纯标点/轨迹规则；OpenAI 兼容、ChatGPT、Google AI Studio（按 `operation` 切换 `responseJsonSchema`）和 Mock 在缺失条目、重复 ID、未知 ID、额外字段、截断、超时和凭据失效下均不写入审核且保留脱敏诊断。
- 覆盖前 N 条、固定种子可重现随机抽样、时间范围抽样及空范围 422；试运行前后正式工作流、可审核列表、勾选与发送确认保持不变，直接审核试运行返回 409；通用筛选结果在审核列表、跨页勾选、导出与发送预览保持一致；覆盖 v34、v37、v39 升至 v40 及升级失败备份恢复。

### 人工验收

2026-12-14，用户确认阶段 C 人工验收通过（参照[阶段 C 本地验收步骤](development.md#local-presets)）。自动验证阶段未运行无头浏览器全流程实测，未调用真实联网模型或真实平台投递；尚未进入阶段 D，未经用户审核不推进下一阶段。

<a id="platform-e"></a>

## 平台升级阶段 E · Token 预检、分批分析与恢复

2026-12-14，经用户批准跳过阶段 D（保留操作扩展点），按[升级方案 E1–E4](platform-upgrade.md#stage-e)实施，起点为 dev 的 `fd400fd96b35534d1be26608af248bf067351188`。新增启动前输出/上下文 Token 预检（Google `:countTokens`、ChatGPT `/responses/input_tokens` 与零依赖本地校准估算）、超限告警（推荐分批送入、取消换模型及带二次弹窗确认的红色「强制开始」）、按时间顺序与输出预算的自动分批+字幕时间窗、每批原子事务提交与断点续跑、同端点分析并发信号量（上限 2）、分析终端状态左侧实时/最终 Token 展示、`analysis.usage` SSE 事件及已完成项目终端默认折叠。SQLite v41 新增 `analysis_run_batches` 表与 `analysis_console_logs.usage` 列，无新增第三方依赖。

### E1 性能与体积基线

在当前 Windows 开发机 + Python 3.12.13 环境下，使用合成模型对 1,000、10,000、50,000 条弹幕测量单次准备、首屏与全量翻页读取内存及数据库增量：

- **1,000 条**：输入 268.8 KiB、输出 121.0 KiB；导入与分类准备 1075.7 ms（峰值 4.9 MiB）；审核首屏 193.1 ms、全量翻页 360.2 ms（1000 条，峰值 10.0 MiB）；DB 增量 0.00 MiB（WAL 尚未 checkpoint）。
- **10,000 条**：输入 1024.8 KiB、输出 1219.5 KiB；导入与分类准备 10184.5 ms（峰值 22.3 MiB）；审核首屏 241.9 ms、全量翻页 4769.3 ms（10000 条，峰值 10.6 MiB）；DB 增量 10.26 MiB。
- **50,000 条**：输入 4458.7 KiB、输出 6141.5 KiB；导入与分类准备 50551.4 ms（峰值 107.5 MiB）；审核首屏 650.1 ms、全量翻页 61912.7 ms（50000 条，峰值 10.7 MiB）；DB 增量 62.37 MiB。

结论：50,000 条场景峰值后端读取内存约 10.7 MiB，主要瓶颈在单次大模型请求输出窗口上限与超长请求重试成本，与阶段 E 按输出 Token 预算分批的策略一致。

### 自动验证

Windows，当前工作树 Python 虚拟环境与前端依赖，临时 SQLite、合成弹幕与 `httpx.MockTransport` 模拟上游响应。开发环境检查通过，后端 8 个受影响测试文件共 156 项通过（0 失败），前端全部 21 个测试文件共 178 项通过（0 失败），`tsc --noEmit` 与 `vite build` 生产构建通过。

```powershell
.\.venv\Scripts\python.exe scripts/check_dev_environment.py --test
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider backend/tests/test_stage_e.py backend/tests/test_analysis.py backend/tests/test_google_ai.py backend/tests/test_chatgpt.py backend/tests/test_presets.py backend/tests/test_scheduler.py backend/tests/test_worker_lifecycle.py backend/tests/test_review.py
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
```

- **Token 预检与计费适配（`test_stage_e.py`、`test_google_ai.py`、`test_chatgpt.py`）**：覆盖 Google `:countTokens` + 模型目录 `inputTokenLimit`/`outputTokenLimit`、ChatGPT `/responses/input_tokens`、上游限流回退本地估算、流式增量 Token 估算与 `response.completed` / `usageMetadata` / DeepSeek 精确 `input_tokens`、`output_tokens`、`reasoning_tokens`、`context_tokens` 落库及 `analysis.usage` SSE 推送。
- **分批、恢复与向后兼容（`test_stage_e.py`、`test_analysis.py`）**：覆盖 2,000 条多批（12 批）在第 5 批超时后暂停，保留前 4 批提交进度、拒绝未完成审核（409），恢复时不再重放前 4 批并得到 2,000 条唯一结果；覆盖 `in_flight_batch` 重启恢复提示、中途停止保留已提交结果、强制单批（`batch_mode="single", force_single_batch=true`）与旧版单批超限回归测试（`test_long_video_is_submitted_whole_in_one_call`、`test_context_limit_does_not_split_retry_or_save_partial_results`）、同端点分析信号量并发上限 2，以及 SQLite v40（含历史 `analysis_batches` 记录）备份迁移至 v41。
- **前端交互与终端（`analysisStageE.test.tsx` 等 21 个测试文件）**：覆盖超限弹窗推荐分批、红色「强制开始」与二次警告确认弹窗、终端状态左侧 Token 显示与已完成项目默认折叠展开、试运行及排队批次展示。

### 人工验收

2026-12-14，用户确认阶段 E 人工验收通过（含分析超限弹窗、红色「强制开始」二次确认、分析终端状态左侧 Token 用量显示与已完成项目默认折叠交互）。自动验证阶段未运行无头浏览器全流程实测，未经用户审核不推进下一阶段。

## 本次审核的设计选择

1. **视频时间轴**。建议首版只支持同剪辑且分 P 明确的迁移。若重制常增删片段，应先设计分段时间映射，再确定发送数据结构。
2. **勾选策略**。确定为其他的弹幕默认勾选。翻译、证据不足和未获分类结果的条目默认不勾选。跳过智能分析时，所有条目默认勾选。分类可回看，投递会冻结实际内容；审核修改取消尚未提交的发送确认。
3. **接入风险**。指定的 bilibili-api-python 上游已停止维护。阶段 2 先确认真实下载的可用条件，阶段 6 独立确认真实发送；任何替代数据源或发送方式均另行评审。[上游仓库](https://github.com/Nemo2011/bilibili-api)
4. **部署顺序**。工作台使用单机、单进程 worker 和一个全局投递队列。双账号优先处理队首，空闲账号可按等级分担同一项目的待投递条目，或提前处理下一批已分配给自己的条目。每次空闲都可以再次分担，每个账号依序发送。事务与投递明细用于恢复。

