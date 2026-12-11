"""生成守护用的三个 .bat（GBK + CRLF，Windows cmd 只认这个组合）。

为什么不能直接用 Write 工具：它写出来是 LF + UTF-8，cmd 会把整份文件拼成一行，
@echo off 失效、中文全报"不是内部或外部命令"，窗口一闪而过。
"""
from pathlib import Path

HERE = Path(r"D:\media-index")

TPL = """@echo off
rem {note}
chcp 936 >nul
cd /d D:\\media-index
set PYTHONPATH=
set PYTHONIOENCODING=utf-8
venv\\Scripts\\python.exe -u {cmd} %* > logs\\{log} 2>&1
"""

files = {
    "run_cluster_bg.bat": dict(
        note="人脸聚类，由计划任务 MediaIndex-Cluster 调用（不是给人双击的）。",
        cmd="tools\\cluster_faces.py", log="cluster.log"),
    "run_caption_bg.bat": dict(
        note="素材描述，由计划任务 MediaIndex-Caption 调用（不是给人双击的）。",
        cmd="stage5_caption.py", log="caption.log"),
    "run_guard.bat": dict(
        note="流水线守护，由计划任务 MediaIndex-Guard 每 5 分钟调用一次。",
        cmd="tools\\pipeline_guard.py --once", log="guard_run.log"),
}

CRLF = b"\r\n"
LF = b"\n"
for name, kw in files.items():
    p = HERE / name
    with open(p, "w", encoding="gbk", newline="\r\n") as f:
        f.write(TPL.format(**kw))
    d = p.read_bytes()
    n_crlf = d.count(CRLF)
    n_bare = d.count(LF) - n_crlf
    print(f"{name}: CRLF={n_crlf} 裸LF={n_bare} {'OK' if n_bare == 0 else '错误'}")
