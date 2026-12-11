"""流水线守护：盯着人脸检测 → 聚类 → 素材描述，完成了就自动接下一步。

为什么需要它
------------
人脸检测要跑几小时（2 万多张 HEIC，0.9 个/秒），聚类几分钟，素材描述
（Qwen2-VL 生成一句话）全量 3.2 万张又要十几小时。三个任务都得人盯着，
中间任何一步完成都得手动敲下一条命令——夜里跑完就白等一晚上。

这个脚本由 Windows 计划任务**每 5 分钟**调一次，每次只做一件事：
看当前阶段完没完，完了就启动下一个。它自己不干活、也不常驻，
所以不存在"守护进程自己被杀掉"的问题（长任务的进程树回收坑见 MEMORY）。

三个阶段的"完成"怎么判断（都不靠解析日志）
------------------------------------------
日志会被覆盖、会因为异常停在半路，所以全部用**库里的数据**判断：

1. 人脸检测完成 = 没有照片待检了
   `assets(kind=photo) NOT IN face_scan(status in ok/noface)`
   进程还在跑 → 什么都不做。进程没了但还有待检 → 说明它异常退出/被人停了，
   **自动重启**（stage6 天然幂等：已扫过的会跳过）。
2. 聚类完成 = faces 表里没有 cluster_id IS NULL 的行
   聚类只写 cluster_id，几分钟的事，进程没了+没有 NULL 就算成功。
3. 素材描述完成 = 没有素材待描述了
   `assets NOT IN captions`。进程没了但还有待描述 → 自动重启续跑。

全部完成 → 写 DONE 标记，之后每次调用直接返回，不再打扰。

用法
----
    venv\\Scripts\\python.exe tools\\pipeline_guard.py --install   # 建计划任务并启动
    venv\\Scripts\\python.exe tools\\pipeline_guard.py --status    # 看当前到哪一步
    venv\\Scripts\\python.exe tools\\pipeline_guard.py --once      # 手动跑一次检查
    venv\\Scripts\\python.exe tools\\pipeline_guard.py --uninstall # 拆掉计划任务
    venv\\Scripts\\python.exe tools\\pipeline_guard.py --reset     # 清掉 DONE 标记重来

日志：logs\\guard.log
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"
LOGS = HERE / "logs"
GUARD_LOG = LOGS / "guard.log"
DONE_MARK = LOGS / "pipeline_done.txt"
STATE_FILE = LOGS / "guard_state.json"

TASK = "MediaIndex-Guard"
INTERVAL_MIN = 5

# 计划任务用 venv\Scripts\pythonw.exe 启动本脚本：pythonw 是 GUI 子系统，
# 本身没有控制台，所以每 5 分钟不会闪出一个黑窗口（用 python.exe 跑 .bat
# 会闪，用户看得心慌）。代价是 pythonw 下 sys.stdout / sys.stderr 为 None，
# 任何 print 都会抛 AttributeError —— log() 里就有 print，所以这里先兜住，
# 把两个流接到日志文件。cwd 也可能不是项目目录，但下面的路径全是绝对路径。
if sys.stdout is None or sys.stderr is None:
    _sink = open(LOGS / "guard_run.log", "a", buffering=1,
                 encoding="utf-8", errors="replace")
    sys.stdout = sys.stdout or _sink
    sys.stderr = sys.stderr or _sink

# 三个阶段各自的后台 bat（都是计划任务托管，理由见 tools/start_faces.py 顶部）
STAGE_BAT = {
    "faces": HERE / "run_faces_bg.bat",
    "cluster": HERE / "run_cluster_bg.bat",
    "caption": HERE / "run_caption_bg.bat",
}
# 各自的任务名。faces 复用已有的 MediaIndex-Faces。
STAGE_TASK = {
    "faces": "MediaIndex-Faces",
    "cluster": "MediaIndex-Cluster",
    "caption": "MediaIndex-Caption",
}
STAGE_NAME = {
    "faces": "人脸检测",
    "cluster": "人脸聚类",
    "caption": "素材描述",
}


# ------------------------------------------------------------------ 日志
def log(msg: str, also_print: bool = True):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    if also_print:
        print(line, flush=True)
    try:
        LOGS.mkdir(exist_ok=True)
        with open(GUARD_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:          # noqa: BLE001  日志写不进去不该让守护挂掉
        pass


# ------------------------------------------------------------------ 库查询
def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def pending_faces(con) -> int:
    """还有多少照片没扫过脸（fail 的算待检，下轮会重试）。"""
    return con.execute("""
        SELECT COUNT(*) FROM assets a
        WHERE a.status='ok' AND a.kind='photo'
          AND a.id NOT IN (SELECT asset_id FROM face_scan
                           WHERE status IN ('ok','noface'))
    """).fetchone()[0]


def unclustered(con) -> int:
    """faces 表里还没分配 cluster_id 的行数。"""
    return con.execute(
        "SELECT COUNT(*) FROM faces WHERE cluster_id IS NULL").fetchone()[0]


def faces_with_emb(con) -> int:
    return con.execute(
        "SELECT COUNT(*) FROM faces WHERE emb IS NOT NULL").fetchone()[0]


def pending_captions(con) -> int:
    """还没生成描述的素材数（live 图不算，视频算）。

    必须和 stage5_caption.py 的待办查询**保持同一套条件**，否则会出现
    「守护认为还有活、stage5 跑完一个都不剩」的死循环——2026-12-10 就踩过：
    有 10 个窄长截图（宽或高不足 28）Qwen2-VL 永远描述不了，它们不进
    captions 表，守护每 5 分钟把 4GB 模型重载一遍、全失败、再退出。
    现在这些素材被记进 caption_skip 表，两边都排除。
    """
    try:
        return con.execute("""
            SELECT COUNT(*) FROM assets a
            WHERE a.status='ok' AND a.kind != 'live'
              AND a.id NOT IN (SELECT asset_id FROM captions)
              AND a.id NOT IN (SELECT asset_id FROM caption_skip)
        """).fetchone()[0]
    except sqlite3.OperationalError:
        # caption_skip 表还没建（stage5 第一次跑会建）。退回到老条件，
        # 最多让守护多启动一次 stage5，由它自己把表建起来。
        return con.execute("""
            SELECT COUNT(*) FROM assets a
            WHERE a.status='ok' AND a.kind != 'live'
              AND a.id NOT IN (SELECT asset_id FROM captions)
        """).fetchone()[0]


# ------------------------------------------------------------------ 进程判断
def stage_running(stage: str) -> bool:
    """该阶段的后台进程是否还活着。

    不用 PID 文件：PID 会被系统回收复用，存下来过几小时可能指向别的进程。
    直接按命令行匹配——venv 启动器（xxx.exe -u stage6_faces.py）和真正的
    python 进程是两层，两个都要认，只认一层会出现"以为跑完了其实还在跑"。
    """
    pat = {"faces": "stage6_faces.py",
           "cluster": "cluster_faces.py",
           "caption": "stage5_caption.py"}[stage]
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
             f"Where-Object {{ $_.CommandLine -like '*{pat}*' }} | "
             f"Measure-Object | Select-Object -ExpandProperty Count"],
            capture_output=True, text=True, timeout=60)
        return int((r.stdout or "0").strip() or 0) > 0
    except Exception as e:      # noqa: BLE001
        # 查不到就当它在跑：宁可不启动（下一轮再判断），也不要重复起一个抢库
        log(f"  [警告] 查 {stage} 进程失败（{e}），本轮保守处理：不启动")
        return True


def start_stage(stage: str) -> bool:
    """把阶段任务交给计划任务启动。已在跑则跳过。"""
    bat = STAGE_BAT[stage]
    if not bat.exists():
        log(f"  [错误] 缺少 {bat.name}，无法启动{STAGE_NAME[stage]}")
        return False
    task = STAGE_TASK[stage]
    tr = f'"{bat}"'
    # faces 的任务已经存在（用户之前建的），别覆盖它——覆盖会把正在跑的
    # 实例定义改掉。cluster / caption 才需要建。
    if stage != "faces":
        subprocess.run(["schtasks", "/create", "/tn", task, "/tr", tr,
                        "/sc", "once", "/st", "00:00", "/f", "/rl", "LIMITED"],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    r = subprocess.run(["schtasks", "/run", "/tn", task],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    out = (r.stdout or r.stderr).strip()
    if r.returncode != 0:
        if "正在运行" in out or "already running" in out.lower():
            log(f"  {STAGE_NAME[stage]}已经在跑，跳过")
            return False
        log(f"  [错误] 启动{STAGE_NAME[stage]}失败：{out[:200]}")
        return False
    log(f"  ✓ 已启动{STAGE_NAME[stage]} → 日志 logs\\{stage}.log")
    return True


# ------------------------------------------------------------------ 状态
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:      # noqa: BLE001
            pass
    return {}


def save_state(st: dict):
    try:
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    except Exception:          # noqa: BLE001
        pass


# ------------------------------------------------------------------ 主逻辑
def inspect() -> dict:
    """看一眼当前状况，返回各阶段进度。"""
    con = db()
    try:
        info = {
            "pending_faces": pending_faces(con),
            "unclustered": unclustered(con),
            "faces_emb": faces_with_emb(con),
            "pending_captions": pending_captions(con),
            "captions": con.execute("SELECT COUNT(*) FROM captions").fetchone()[0],
        }
        try:
            info["caption_skipped"] = con.execute(
                "SELECT COUNT(*) FROM caption_skip").fetchone()[0]
        except sqlite3.OperationalError:
            info["caption_skipped"] = 0
    finally:
        con.close()
    for s in ("faces", "cluster", "caption"):
        info[f"{s}_running"] = stage_running(s)
    return info


def guard_once() -> int:
    """跑一次检查。返回 0=正常，1=全部完成。"""
    if DONE_MARK.exists():
        return 1

    info = inspect()
    st = load_state()

    # 阶段一：人脸检测
    if info["pending_faces"] > 0:
        if info["faces_running"]:
            log(f"人脸检测进行中：还剩 {info['pending_faces']:,} 张照片", False)
            return 0
        # 进程没了但还有活 → 异常退出或被手动停掉，自动续上
        log(f"人脸检测进程不在了，但还有 {info['pending_faces']:,} 张没扫 → 重启续跑")
        start_stage("faces")
        return 0

    # 阶段二：聚类（只有检测全跑完才做）
    # 判断依据只用「faces 表里还有没有 cluster_id IS NULL 的行」。
    # **不要**再加一个 cluster_done 标记文件：聚类跑完后 unclustered 变成 0，
    # 如果还要求标记存在，而标记又没人写，就会每 5 分钟重复启动一次聚类，
    # 永远走不到阶段三。
    # faces_emb == 0 也归到这里：一张脸都没有时 unclustered 天然是 0，
    # 不能误判成"聚类完成"。
    if info["unclustered"] > 0 or info["faces_emb"] == 0:
        if info["cluster_running"]:
            log(f"人脸聚类进行中：{info['unclustered']:,} 张脸待分配", False)
            return 0
        if info["faces_emb"] == 0:
            log("[错误] faces 表是空的，没法聚类。检查 stage6_faces.py 的输出")
            return 0
        n_try = int(st.get("cluster_tries", 0))
        if n_try >= 5:
            log("[错误] 聚类连续启动 5 次都没成功，放弃。看 logs\\cluster.log")
            return 0
        log(f"人脸检测已完成（{info['faces_emb']:,} 张脸）→ 启动聚类"
            f"（第 {n_try + 1} 次）")
        st["cluster_tries"] = n_try + 1
        save_state(st)
        start_stage("cluster")
        return 0

    # 阶段三：素材描述
    if info["pending_captions"] > 0:
        if info["caption_running"]:
            log(f"素材描述进行中：已 {info['captions']:,} 条，"
                f"还剩 {info['pending_captions']:,}", False)
            return 0
        # 保险：启动前先看上一轮有没有进展。如果 captions 数量一点没涨、
        # 待描述也没少，说明这批素材根本描述不出来（或者 stage5 一起步就挂），
        # 再重试也只是每 5 分钟白加载一次 4GB 模型。连续 5 轮没进展就停手。
        last = st.get("caption_last")            # [captions, pending]
        now = [info["captions"], info["pending_captions"]]
        stall = int(st.get("caption_stall", 0))
        if last == now:
            stall += 1
        else:
            stall = 0
        st["caption_last"] = now
        st["caption_stall"] = stall
        save_state(st)
        if stall >= 5:
            log(f"[错误] 素材描述连续 {stall} 轮毫无进展"
                f"（captions {now[0]:,} 条、待描述 {now[1]:,} 个都没变），"
                f"停止自动重启。看 logs\\caption.log 找原因。")
            return 0
        if stall:
            log(f"  上轮没进展（待描述仍是 {now[1]:,} 个），"
                f"第 {stall + 1} 次重试")
        log(f"人脸聚类已完成 → 启动素材描述（待描述 {info['pending_captions']:,} 个）")
        start_stage("caption")
        return 0

    # 全部完成
    log("★ 全部完成：人脸检测 + 聚类 + 素材描述都已跑完")
    st.pop("caption_last", None)
    st.pop("caption_stall", None)
    save_state(st)
    DONE_MARK.write_text(
        f"{datetime.now():%Y-%m-%d %H:%M:%S}\n"
        f"captions {info['captions']:,} 条\n"
        f"faces {info['faces_emb']:,} 张\n", encoding="utf-8")
    log("下一步：打开界面给人物起名字（http://127.0.0.1:8501）")
    return 1


def sync_cluster_flag():
    """聚类跑完后把 cluster_done 记进状态文件。

    只给 --status 的显示用，**守护的阶段判断不依赖它**（理由见 guard_once
    里阶段二那段注释：靠标记文件会死循环）。这里顺手也清掉 cluster_tries，
    免得下次重装时沿用旧的重试计数。
    """
    con = db()
    try:
        n = unclustered(con)
    finally:
        con.close()
    st = load_state()
    changed = False
    if n == 0 and not st.get("cluster_done"):
        st["cluster_done"] = True
        st.pop("cluster_tries", None)
        changed = True
    if changed:
        save_state(st)


# ------------------------------------------------------------------ 安装
def install():
    """建计划任务，每 INTERVAL_MIN 分钟检查一次。

    **动作用 pythonw.exe，不用 run_guard.bat。** bat 是控制台程序，任务计划
    以交互身份启动它时每 5 分钟会闪一次黑窗口（2026-12-11 用户报「老是出来
    一个黑窗口」就是它）。pythonw 是 GUI 子系统，没有控制台；脚本顶部已把
    stdout/stderr 接到 logs\\guard_run.log，所以输出照样能查。
    """
    script = HERE / "tools" / "pipeline_guard.py"
    pyw = HERE / "venv" / "Scripts" / "pythonw.exe"
    bat = HERE / "run_guard.bat"
    if pyw.exists():
        tr = f'"{pyw}" -u "{script}" --once'
    elif bat.exists():
        tr = f'"{bat}"'          # 老办法，会闪窗口
    else:
        sys.exit(f"缺少 {pyw}（也没找到 {bat}）")
    c = subprocess.run(["schtasks", "/create", "/tn", TASK, "/tr", tr,
                        "/sc", "minute", "/mo", str(INTERVAL_MIN),
                        "/f", "/rl", "LIMITED"],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    out = (c.stdout or c.stderr).strip()
    if c.returncode != 0:
        sys.exit(f"建计划任务失败：{out[:300]}")
    print(f"✓ 已建计划任务「{TASK}」，每 {INTERVAL_MIN} 分钟检查一次。")
    print(f"  日志：{GUARD_LOG}")
    print("  拆掉：python tools\\pipeline_guard.py --uninstall")
    # 立刻跑一次，别等第一个 5 分钟
    print("\n立即执行一次检查：")
    guard_once()
    sync_cluster_flag()


def task_installed() -> bool:
    """计划任务还在不在。--status 要用它说实话——任务早拆了还写「每 5 分钟一次」
    会让人以为有东西在后台跑。"""
    c = subprocess.run(["schtasks", "/query", "/tn", TASK],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    return c.returncode == 0


def uninstall():
    c = subprocess.run(["schtasks", "/delete", "/tn", TASK, "/f"],
                       capture_output=True, text=True,
                       encoding="gbk", errors="replace")
    out = (c.stdout or c.stderr).strip()
    print(out or f"已删除「{TASK}」")
    print("注意：只拆了守护任务，正在跑的检测/描述进程不受影响。")


def status():
    info = inspect()
    sync_cluster_flag()
    st = load_state()
    print("=" * 58)
    print(f"  时间 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"  守护任务 {'已完成（DONE）' if DONE_MARK.exists() else '运行中'}"
          f"　{f'每 {INTERVAL_MIN} 分钟一次' if task_installed() else '（任务已卸载，不会再自动运行）'}")
    print("=" * 58)

    def mark(done, running):
        if done:
            return "✓ 完成"
        return "▶ 运行中" if running else "○ 待启动"

    print(f"  1. 人脸检测  {mark(info['pending_faces'] == 0, info['faces_running'])}"
          f"　待检 {info['pending_faces']:,} 张　已检出 {info['faces_emb']:,} 张脸")
    print(f"  2. 人脸聚类  {mark(info['unclustered'] == 0 and info['faces_emb'] > 0, info['cluster_running'])}"
          f"　待分配 {info['unclustered']:,} 张")
    print(f"  3. 素材描述  {mark(info['pending_captions'] == 0, info['caption_running'])}"
          f"　待描述 {info['pending_captions']:,} 个　已有 {info['captions']:,} 条"
          f"　永久跳过 {info.get('caption_skipped', 0):,} 个")
    print("=" * 58)
    if DONE_MARK.exists():
        print(DONE_MARK.read_text(encoding="utf-8").strip())


def main():
    a = sys.argv[1:]
    if "--install" in a:
        install()
    elif "--uninstall" in a:
        uninstall()
    elif "--status" in a:
        status()
    elif "--reset" in a:
        if DONE_MARK.exists():
            DONE_MARK.unlink()
            print("已清掉 DONE 标记，守护会重新开始检查。")
        else:
            print("本来就没有 DONE 标记。")
        if STATE_FILE.exists():
            STATE_FILE.unlink()
    else:                        # --once 或什么都不带
        rc = guard_once()
        sync_cluster_flag()
        sys.exit(rc)


if __name__ == "__main__":
    main()
