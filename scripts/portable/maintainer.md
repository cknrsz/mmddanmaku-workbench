# 免安装版构建与验收

使用 Windows x64、CPython 3.12.13 x64、Node 24.14.0 和 npm。开发仓库的 `dev` 维护完整 portable 实现。每个版本按 [AGENTS.md 的发布约定](../../AGENTS.md#发布授权与来源)将确认的开发提交同步一次到公开仓库。

1. 在开发仓库主工作树预览并同步。按发布约定复核差异和同步结果。前端有变化时，在发布仓库的 `frontend` 使用 `npm.cmd ci` 和 `npm.cmd run build` 验证。
2. 运行 `scripts\local-release\publish-source.cmd --commit-only`，创建公开仓库的本地提交。提交中的 `Development-Commit` 记录开发来源。获取该本地提交的完整 SHA。
3. 从开发仓库主工作树运行以下命令，把版本和公开提交 SHA 换成本次拟发布的值。

```powershell
$publicSha = git -C github-release rev-parse HEAD
.\scripts\local-release\build-release.cmd --version v1.2.3 --release-commit $publicSha
```

构建从公开提交读取文件，输出 `github-release/release/danmaku-workbench-windows-portable-x64.zip`、版本、公开提交及 ZIP 的 SHA-256。如果本地已有同名标签，脚本会检查标签指向。要从公开标签重建，可以检出标签后，在公开仓库根目录运行 `python -m scripts.package_windows_portable --version <标签> --release-commit <完整公开提交SHA>`。

可重复指定 `--wheelhouse` 从本地目录读取锁定的 Python 构建依赖。使用 `--sdk-source` 指定 B 站 SDK 源码归档。有已填充的 npm 缓存时，可以设置 `npm_config_offline=true`。变更 Python 依赖时应更新受影响的锁文件。更新 B 站 SDK 时同时更新打包脚本里源码归档的版本、URL 和 SHA-256。

桌面窗口由 `pywebview 6.2.1`、`pythonnet 3.2.1` 和 `clr_loader 0.3.1` 提供，连同 `bottle`、`proxy_tools` 一并锁定在 `scripts/portable/app.lock`。源码态和发布态都从 `portable_launcher.py` 进入，本地双击壳只拉起同一个主程序，不在开发时执行 PyInstaller。打包使用 `--windowed`，收集 `webview`、`pythonnet`、`clr_loader` 的模块、WebView2 托管程序集与 `WebView2Loader.dll`，并排除 Qt、CEF 等未使用后端以控制体积。冻结后会校验 `WebView2Loader.dll`、`Microsoft.Web.WebView2.Core.dll`、`Microsoft.Web.WebView2.WinForms.dll`、`Python.Runtime.dll`、`ClrLoader.dll`、pywebview 注入脚本和应用图标均已进入包内，缺失即中止打包。第三方许可证从锁定虚拟环境逐包收集到 `licenses/Workbench`，打包还会确认 pywebview、pythonnet、clr_loader 和 bottle 的许可证已收集。WebView2 Evergreen Runtime 不随包分发，由 Windows 系统提供；缺少时应用提示安装并退出。

## 发布前检查

- 在干净 Windows 11 x64 快照记录系统构建号、WebView2 Runtime 版本和 ZIP 哈希。确认未安装 Python、Node.js 和额外的 VC 再分发运行库，以普通桌面用户断网测试。用 Explorer 解压到含中文及空格的目录并实际双击 EXE。检查原生窗口标题和图标、加载过渡、WebUI 样式、API、回环监听、可选挂件回退、窗口位置恢复以及程序退出后数据库完整性。
- 在真实 WebView2 窗口验证随机窗口令牌由 WinForms UI 线程在首次导航前写入 HttpOnly + SameSite=Strict Cookie，普通浏览器直接访问首页、静态资源和 API 均返回 403；继续检查同源会话、错误 CSRF 拒绝、SSE 和页面渲染。确认主题、油库里开关与选中项目在重启后保留，`data\webview2` 被复用；旧进程令牌在新进程启动后失效。实际检查弹幕导出的「另存为」对话框、外部链接跳出以及 ChatGPT OAuth 使用系统浏览器。
- 验证普通关窗立即退出；用合成投递覆盖活跃态关窗的「继续投递」与「暂停投递并退出」、在途回执等待、双账号、到达超时、预装等待及预装开送。通过注销、关机和强杀后端检查窗口关闭、任务暂停、已确认项不重发、未确认项待核对、预装保留和逾期恢复。
- 在未安装或临时停用 WebView2 Runtime 的验收快照中确认弹出安装提示后退出，窗口和服务都不启动，也不会打开默认浏览器。
- 验证并发双击、最小化窗口唤醒、旧版或崩溃进程留下的锁与端口记录、进程强制结束后的残留记录。相同数据目录再次启动应恢复并前置原有窗口，关闭期间重复启动应在旧锁释放后接管。核对进程数、端口和投递账本。
- 核对便携版冒烟使用内部环境开关，不暴露用户命令行参数；读取 `.portable-port` 时必须同时用本次随机令牌请求健康检查，旧端口或其他本机服务不能使冒烟误判就绪。验证无令牌关闭请求被拒绝、带令牌关闭后正常落盘退出。
- 用旧版和新版数据库副本验收项目、导入、分析、审核、投递预览、升级备份、高版本拒绝和回退。凭据使用 Windows 交互会话及合成值，复验系统凭据与 DPAPI。真实投递和服务登录使用单独获授权的账号。
- 放入合成 PSD，断网运行转换器。检查隐藏及透明图层、缺件、损坏文件、失败后保留已有 PNG、包内文件完整、刷新后识别。需要验证作者素材时由使用者自行准备，产物留在个人数据目录。

验收后用 `Get-FileHash -Algorithm SHA256` 核对待上传 ZIP，检查包内 `build-info.json` 的 `version`、`source_commit` 和 `release_commit`。取得相应授权后，用 `publish-source.cmd` 推送同一个公开提交，再将 Release 标签指向它。核对标签解析到的提交后，上传验收过的同一份 ZIP。发布说明指明 Windows 11 x64、完整解压后双击 EXE，以及旧版用户须先备份 `data`。GitHub 会提供标签对应的源码归档，Windows 下载入口只列 portable ZIP。

免安装版收录第三方许可文件，并在 `licenses/Workbench` 提供锁定版本的 B 站 SDK 原始源码归档。公开标签提供应用源码、构建脚本和依赖锁文件。公开上传前复核本次冻结依赖的再分发条款。
