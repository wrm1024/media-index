"""启动 Streamlit 界面，交给 Windows 计划任务跑。

和 tools/start_faces.py 同一个原因：后台 Popen 起的进程会跟着会话被收掉，
表现为"用着好好的忽然打不开了"。走任务计划程序服务启动，关终端、断会话都不影响。

启动后不会自动弹浏览器（显式 headless），需要时自己开：
    http://localhost:8501

要跨机访问，先设环境变量再启动（不要写死在代码里）：
    set MEDIA_UI_REMOTE_HOST=100.x.y.z
并以管理员运行一次 allow_tailscale_access.bat（只放行 Tailscale 网段与本地回环）。

想停：schtasks /end /tn MediaIndex-UI
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TASK = "MediaIndex-UI"
BAT = HERE / "run_ui_bg.bat"


def main():
    if not BAT.exists():
        sys.exit(f"缺少 {BAT}（负责 cd 到项目目录并把日志写进 logs\\ui.log）")

    c = subprocess.run(["schtasks", "/create", "/tn", TASK, "/tr", f'"{BAT}"',
                        "/sc", "once", "/st", "00:00", "/f", "/rl", "LIMITED"],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    if c.returncode != 0:
        print(f"[警告] 写任务定义失败：{(c.stdout or c.stderr).strip()[:200]}")

    r = subprocess.run(["schtasks", "/run", "/tn", TASK],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    out = (r.stdout or r.stderr).strip()
    if r.returncode != 0:
        if "正在运行" in out or "already running" in out.lower():
            print("界面已经在跑了，这次不重复启动。")
        else:
            sys.exit(f"启动失败：{out}")
    else:
        print(f"已交给计划任务「{TASK}」启动。")
    print("本机：            http://localhost:8501")
    # 对外地址不写死：每台机器的 Tailscale/VPN 地址都不一样。
    remote = os.environ.get("MEDIA_UI_REMOTE_HOST", "").strip()
    if remote:
        print(f"远程：            http://{remote}:8501")
    print(f"日志：{HERE / 'logs' / 'ui.log'}")


if __name__ == "__main__":
    main()
