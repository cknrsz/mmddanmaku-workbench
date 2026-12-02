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

## 发布前检查

- 在干净 Windows 11 x64 快照记录系统构建号、浏览器版本和 ZIP 哈希。确认未安装 Python、Node.js 和额外的 VC 再分发运行库，以普通桌面用户断网测试。用 Explorer 解压到含中文及空格的目录并实际双击 EXE。检查默认浏览器、WebUI 脚本样式、API、回环监听、可选挂件回退以及程序退出后数据库完整性。
- 在 Edge 和 Chrome 分别验证关闭最后一个页面、刷新重连、隐藏页面、多标签页、取消与确认离开。用合成投递覆盖全局活动识别、双账号在途、到达超时、预装等待及预装开送。模拟强制结束浏览器、关机、注销、强杀后端。使用 `后端/UI` 回执及 SQLite 检查任务暂停、已确认项不重发、未确认项待核对、预装保留和逾期恢复。
- 验证并发双击、已有旧版占锁、端口占用、进程强制结束后的残留记录。关闭期间重复启动应当重新验证实例，或在旧锁释放后接管。核对进程数、端口和投递账本。
- 用旧版和新版数据库副本验收项目、导入、分析、审核、投递预览、升级备份、高版本拒绝和回退。凭据使用 Windows 交互会话及合成值，复验系统凭据与 DPAPI。真实投递和服务登录使用单独获授权的账号。
- 放入合成 PSD，断网运行转换器。检查隐藏及透明图层、缺件、损坏文件、失败后保留已有 PNG、包内文件完整、刷新后识别。需要验证作者素材时由使用者自行准备，产物留在个人数据目录。

验收后用 `Get-FileHash -Algorithm SHA256` 核对待上传 ZIP，检查包内 `build-info.json` 的 `version`、`source_commit` 和 `release_commit`。取得相应授权后，用 `publish-source.cmd` 推送同一个公开提交，再将 Release 标签指向它。核对标签解析到的提交后，上传验收过的同一份 ZIP。发布说明指明 Windows 11 x64、完整解压后双击 EXE，以及旧版用户须先备份 `data`。GitHub 会提供标签对应的源码归档，Windows 下载入口只列 portable ZIP。

免安装版收录第三方许可文件，并在 `licenses/Workbench` 提供锁定版本的 B 站 SDK 原始源码归档。公开标签提供应用源码、构建脚本和依赖锁文件。公开上传前复核本次冻结依赖的再分发条款。
