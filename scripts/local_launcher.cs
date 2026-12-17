using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

namespace DanmakuLocalLauncher
{
    internal static class Program
    {
        [STAThread]
        private static int Main(string[] args)
        {
            string root = AppDomain.CurrentDomain.BaseDirectory.TrimEnd(
                Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);

            if (args.Length != 0)
            {
                ShowError("请直接双击 launch-windows.exe 打开工作台。");
                return 2;
            }

            string pythonw = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            if (!File.Exists(pythonw) || !Directory.Exists(Path.Combine(root, "backend", "src", "danmaku")))
            {
                ShowError(
                    "找不到本地工作台环境。\n\n" +
                    "请在项目根目录运行「首次安装.cmd」准备 .venv，然后再次双击。");
                return 1;
            }

            try
            {
                var start = new ProcessStartInfo
                {
                    FileName = pythonw,
                    Arguments = "-m danmaku.portable_launcher",
                    WorkingDirectory = root,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                    ErrorDialog = false,
                };
                using (Process.Start(start))
                {
                }
                return 0;
            }
            catch (Exception error)
            {
                ShowError("无法启动弹幕迁移工作台。\n\n" + error.Message);
                return 1;
            }
        }

        private static void ShowError(string message)
        {
            MessageBox.Show(message, "弹幕迁移工作台", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }
}
