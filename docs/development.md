# 本地开发

在当前 Git 工作树使用 Python 3.12 或更高版本、Node.js 和 npm。以下命令在仓库根目录的 PowerShell 执行。发布构建的固定版本见[免安装版构建与验收](../scripts/portable/maintainer.md)。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e "./backend[bilibili,test]"
.\.venv\Scripts\python.exe scripts/check_dev_environment.py --test
npm.cmd --prefix frontend ci
```

在两个终端分别启动后端和前端，然后打开 Vite 输出的地址。

```powershell
.\.venv\Scripts\python.exe -m danmaku --api-only
```

```powershell
npm.cmd --prefix frontend run dev
```

也可以运行 `npm.cmd --prefix frontend run build`，然后用根目录的 `launch-windows.cmd` 启动后端来提供构建后的页面。根目录的 `首次安装.cmd` 可用于准备源码运行所需的 Python 环境。

多个工作树并行启动时，为每个会话设置独立的 `DANMAKU_DATA_DIR`、`DANMAKU_BACKEND_PORT` 和 `DANMAKU_FRONTEND_PORT`。两个终端使用相同的端口配置，使 Vite 代理指向本会话的后端。

如需在源码开发模式下预览油库里素材，将自行取得的两份 PSD 放入 `frontend/public/yukkuri`，执行该目录下的 `setup-yukkuri-assets.cmd`。脚本首次准备临时依赖时需要联网。
