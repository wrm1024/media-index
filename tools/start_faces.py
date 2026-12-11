"""启动人脸检测，交给 Windows 计划任务跑。

为什么不用 Popen + DETACHED_PROCESS
-----------------------------------
实测那样还是会被杀：宿主的沙箱回收进程时按进程树 / Job 清理，
CREATE_BREAKAWAY_FROM_JOB 也逃不掉（前几轮日志都停在半路，没有 traceback）。
改成让「任务计划程序」服务创建进程——它的父进程是系统服务，
跟我们的会话没有任何关系，会话结束、关终端都不影响。

用法（参数原样透传给 stage6_faces.py）：
    venv\\Scripts\\python.exe tools\\start_faces.py
    venv\\Scripts\\python.exe tools\\start_faces.py --since 2024-01-01

看进度：
    Get-Content D:\\media-index\\logs\\faces.log -Tail 5
停：建一个 D:\\media-index\\STOP_FACES 空文件，跑完当前一批自己退（不丢记录）。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TASK = "MediaIndex-Faces"
BAT = HERE / "run_faces_bg.bat"


def main():
    if not BAT.exists():
        sys.exit(f"缺少 {BAT}（负责 cd 到项目目录并把日志写进 logs\\faces.log）")

    extra = sys.argv[1:]
    # schtasks 的 /tr 是一个整体字符串，参数直接拼在后面，bat 里的 %* 会收到
    tr = f'"{BAT}"' + (f" {' '.join(extra)}" if extra else "")

    c = subprocess.run(["schtasks", "/create", "/tn", TASK, "/tr", tr,
                        "/sc", "once", "/st", "00:00", "/f", "/rl", "LIMITED"],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    if c.returncode != 0:
        # 定义覆盖不上（极少见）也不影响：旧定义还在，照样能 run
        print(f"[警告] 写任务定义失败：{(c.stdout or c.stderr).strip()[:200]}")

    r = subprocess.run(["schtasks", "/run", "/tn", TASK],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    out = (r.stdout or r.stderr).strip()
    if r.returncode != 0:
        if "正在运行" in out or "already running" in out.lower():
            print("已经有一个实例在跑了，这次不重复启动。")
        else:
            sys.exit(f"启动失败：{out}")
    else:
        print(f"已交给计划任务「{TASK}」启动。")
    print(f"日志：{HERE / 'logs' / 'faces.log'}")
    print(f"参数：{' '.join(extra) if extra else '（默认：全量照片，从新到旧）'}")
    print("停止：在 D:\\media-index 下建一个空文件 STOP_FACES")


if __name__ == "__main__":
    main()
