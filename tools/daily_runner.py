# -*- coding: utf-8 -*-
"""每日更新定时任务的入口：静默跑完 update_daily.bat，再把它的缺口补齐。

为什么不让计划任务直接指向 update_daily.bat
------------------------------------------
bat 是控制台程序，以交互身份被任务计划启动时会弹一个黑窗口，而且整个更新
期间一直挂着（几分钟到半小时）。用户对黑窗口很敏感（2026-12-11 那次每 5
分钟闪一次窗口就是踩的这个坑）。pythonw.exe 属于 GUI 子系统、本身没有控制台，
这个脚本再用 CREATE_NO_WINDOW 起 cmd，全程不出现任何窗口。

它做四件事
----------
1. **互斥**：同一时刻只允许一个实例（定时触发和手工双击撞上时不分头抢库）。
   用文件锁，进程退出/被杀时由系统释放，不会留下「僵尸锁」把自己永久锁死。
2. **跑主链**：cmd /c update_daily.bat → 采集 / 地名 / Live 配对 / 缩略图评分 /
   向量 / 人脸 / 聚类。按它的退出码判断成败（bat 里任何阶段失败都会累加 RC）。
3. **补描述**（--with-caption）：新素材没有描述，语义搜索就搜不到，
   而 update_daily.bat 不管这一步（以前是 pipeline_guard 托管，守护已卸载）。
4. **补视频预览帧**（--with-previews）：新视频补齐 12 帧，点「预览」才是秒开。

用法
----
    venv\\Scripts\\python.exe tools\\daily_runner.py --dry-run      # 只打印计划，不动手
    venv\\Scripts\\python.exe tools\\daily_runner.py                # 只跑主链
    venv\\Scripts\\python.exe tools\\daily_runner.py --with-caption --with-previews
    venv\\Scripts\\python.exe tools\\daily_runner.py --skip-index --with-previews

    # 定时任务（不弹窗）：
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --time 21:30

日志：logs\\daily_run.log（本脚本）、logs\\daily.log（主链各阶段）
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"
LOGS = HERE / "logs"
RUN_LOG = LOGS / "daily_run.log"
LAST_JSON = LOGS / "daily_last.json"
LOCK = LOGS / "daily_run.lock"
BAT = HERE / "update_daily.bat"
PY = HERE / "venv" / "Scripts" / "python.exe"

CREATE_NO_WINDOW = 0x08000000   # 不弹控制台窗口（pythonw 下必须显式给）
TIMEOUT_SEC = 3 * 3600          # 与计划任务的 ExecutionTimeLimit 保持一致

# pythonw 下 sys.stdout / sys.stderr 是 None，直接 print 会抛 AttributeError。
# 这里先把两个流接到文件，脚本里就能照常 print。
if sys.stdout is None or sys.stderr is None:
    LOGS.mkdir(exist_ok=True)
    _sink = open(LOGS / "daily_runner_console.log", "a",
                 buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stdout or _sink
    sys.stderr = sys.stderr or _sink


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        LOGS.mkdir(exist_ok=True)
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except (AttributeError, ValueError):
        pass


# ------------------------------------------------------------------ 互斥锁
MUTEX_NAME = r"Local\MediaIndex-Daily"
ERROR_ALREADY_EXISTS = 183
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateMutexW.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def acquire_lock(name: str = MUTEX_NAME):
    """拿到锁返回句柄（要一直拿着直到进程结束），拿不到返回 None。

    **用命名互斥体，不用文件锁。** 踩过：msvcrt.locking 在 Windows 上对
    「另一个进程用 open("a+b") 打开的同一文件」并不互斥（实测 B 进程照样
    拿到锁），拿它当互斥量等于没有。命名互斥体是内核对象：进程无论怎么死
    （Ctrl+C、任务管理器结束、断电重启）系统都会释放，不会留下僵尸锁。

    name 可传：自测用独立名字，免得和真实运行的实例撞名，出现「测试失败但
    其实系统没毛病」的假警报（真实互斥还是要用默认名）。
    """
    ctypes.set_last_error(0)              # 防上一次调用残留的 183 被误判成「已存在」
    h = _k32.CreateMutexW(None, False, name)
    if not h:
        return None                       # 内核对象都建不出来，别硬跑
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _k32.CloseHandle(h)
        return None
    # 顺手把持锁者写进文件，纯给人看（--status / 撞车时提示是谁在跑）
    if name != MUTEX_NAME:
        return h
    try:
        LOGS.mkdir(exist_ok=True)
        LOCK.write_text(f"pid={os.getpid()} {datetime.now():%Y-%m-%d %H:%M:%S}\n",
                        encoding="utf-8")
    except OSError:
        pass
    return h


def release_lock(h) -> None:
    if h:
        _k32.CloseHandle(h)


def lock_holder() -> str:
    try:
        return LOCK.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "(读不到)"


# ------------------------------------------------------------------ 待办查询
def _count(sql: str, params: tuple = ()) -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, params).fetchone()[0]
    finally:
        con.close()


def pending_captions() -> int:
    """还没描述的素材数。

    条件和 stage5_caption.py 的待办查询**必须一致**（它排除 caption_skip，
    这里也排除）。两边写岔了会互相打脸：这边认为还有活、那边一个都不剩。
    caption_skip 表还不存在时退回老条件。
    """
    base = ("SELECT COUNT(*) FROM assets a WHERE a.status='ok' AND a.kind != 'live'"
            " AND a.id NOT IN (SELECT asset_id FROM captions)")
    try:
        return _count(base + " AND a.id NOT IN (SELECT asset_id FROM caption_skip)")
    except sqlite3.OperationalError:
        return _count(base)


# 视频预览的待办判断不在这里重复实现：batch_previews.py 自己会遍历库并跳过
# 已有完整 12 帧的，无待办时几秒钟就退出。判重逻辑只留一份，免得两边算法漂移。


# ------------------------------------------------------------------ 执行
def _tail(raw: bytes, enc: str, n: int = 3) -> list[str]:
    """取子进程输出的最后 n 行。抽出来单独可测：编码选错就是一堆「瑙嗛」。"""
    return (raw or b"").decode(enc, errors="replace").strip().splitlines()[-n:]


def run_step(name: str, cmd: list[str], log_hint: str = "",
             enc: str = "utf-8") -> tuple[int, float, str]:
    """跑一个阶段，返回 (退出码, 秒数, 备注)。

    enc 要按被调程序区分，**不能统一用 gbk**：我们自己起的 Python 子进程被
    强制了 PYTHONIOENCODING=utf-8，它的中文是 UTF-8；而 `cmd /c xxx.bat` 的
    echo 走 936 代码页，是 GBK。用错编码日志里就是一串「瑙嗛」。
    """
    log(f"→ {name}  （日志 {log_hint}）" if log_hint else f"→ {name}")
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8" if enc == "utf-8" else enc
    env["PYTHONPATH"] = ""
    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=str(HERE), capture_output=True,
                           creationflags=CREATE_NO_WINDOW, timeout=TIMEOUT_SEC,
                           env=env)
        rc, out = r.returncode, (r.stdout or b"") + (r.stderr or b"")
    except subprocess.TimeoutExpired:
        return 124, time.time() - t0, f"超过 {TIMEOUT_SEC // 3600} 小时被掐断"
    except OSError as e:
        return 127, time.time() - t0, f"启动失败：{e}"
    dt = time.time() - t0
    tail = _tail(out, enc)
    for ln in tail:
        log(f"    │ {ln}")
    log(f"  {'✓' if rc == 0 else '✗'} {name} 退出码 {rc}，用时 {dt / 60:.1f} 分钟")
    return rc, dt, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="每日更新定时入口（静默，无窗口）")
    ap.add_argument("--skip-index", action="store_true", help="跳过主链，只补描述/预览")
    ap.add_argument("--with-caption", action="store_true", help="主链跑完后补素材描述")
    ap.add_argument("--with-previews", action="store_true", help="主链跑完后补视频 12 帧预览")
    ap.add_argument("--workers", type=int, default=3, help="预览抽帧并发数（NAS 带宽有限）")
    ap.add_argument("--dry-run", action="store_true", help="只打印执行计划，不真跑")
    args = ap.parse_args()

    steps: list[tuple[str, list[str], str, str]] = []
    if not args.skip_index:
        # 主链是 bat，它的 echo 走 936 代码页 → gbk
        steps.append(("主链 update_daily.bat", ["cmd", "/c", str(BAT)],
                      "logs\\daily*.log", "gbk"))
    if args.with_caption:
        n = pending_captions()
        if n > 0:
            steps.append((f"素材描述（待 {n:,} 个）",
                          [str(PY), "-u", "stage5_caption.py"], "logs\\caption.log", "utf-8"))
        else:
            log("描述：没有待描述的素材，跳过（省掉 4GB 模型加载）")
    if args.with_previews:
        steps.append(("视频预览帧补充",
                      [str(PY), "-u", "tools\\batch_previews.py", "--workers", str(args.workers)],
                      "logs\\batch_previews.log", "utf-8"))

    if args.dry_run:
        log(f"[dry-run] 将要执行 {len(steps)} 步：")
        for name, cmd, hint, _enc in steps:
            log(f"    - {name}\n      {' '.join(cmd)}")
        return 0

    hold = acquire_lock()
    if hold is None:
        log(f"已有一个实例在跑（{lock_holder()}），本次跳过。"
            f"这不是错误：手动跑和定时触发撞上了。")
        return 0
    t_all = time.time()
    log("=" * 62)
    log(f"每日更新开始，共 {len(steps)} 步")
    fails: list[str] = []
    for name, cmd, hint, enc in steps:
        rc, dt, note = run_step(name, cmd, hint, enc)
        if rc != 0:
            fails.append(f"{name}（退出码 {rc}{'，' + note if note else ''}）")

    total = time.time() - t_all
    summary = {
        "started": datetime.fromtimestamp(t_all).strftime("%Y-%m-%d %H:%M:%S"),
        "seconds": round(total, 1),
        "steps": len(steps),
        "failed": fails,
        "ok": not fails,
    }
    try:
        LAST_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                             encoding="utf-8")
    except OSError:
        pass

    if fails:
        log(f"★ 结束但有失败（{len(fails)}/{len(steps)} 步）：")
        for f in fails:
            log(f"    ✗ {f}")
        log(f"  排查顺序：先看 logs\\daily.log 最后几行，再看对应阶段的日志。")
    else:
        log(f"★ 全部完成，用时 {total / 60:.1f} 分钟")
    log("=" * 62)

    release_lock(hold)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
