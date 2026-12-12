# -*- coding: utf-8 -*-
"""每日定时更新这套东西的自测（不加载模型、不跑真阶段、不改库）。

    venv\\Scripts\\python.exe tools\\test_daily_task.py

锁住四条容易回归的行为：
1. 互斥：第二个实例拿不到锁，前一个释放后能拿到。
2. 编码：UTF-8 的中文用 utf-8 解、GBK 的中文用 gbk 解，都不能变成「瑙嗛」。
3. 待办口径：daily_runner.pending_captions() 必须和 stage5_caption.py 里那段
   待办查询**一字不差**（两边写岔了会互相打脸：这边认为还有活、那边一个不剩）。
4. 任务 XML：InteractiveToken / StartWhenAvailable / IgnoreNew / PT3H 必须在；
   StartBoundary 必须是「明天」——写成今天且时间已过，StartWhenAvailable 会
   让任务装完立刻补跑一次。
"""
from __future__ import annotations

import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tools"))
sys.path.insert(0, str(HERE))

import daily_runner as dr          # noqa: E402
import install_daily_task as inst  # noqa: E402

BAT = HERE / "update_daily.bat"
pas = _fail = 0


def check(cond: bool, what: str, detail: str = "") -> None:
    global pas, _fail
    if cond:
        pas += 1
        print(f"  ✓ {what}")
    else:
        _fail += 1
        print(f"  ✗ {what}" + (f"\n      {detail}" if detail else ""))


# ------------------------------------------------------------------ 1. 互斥
def test_lock() -> None:
    print("\n[1] 互斥锁（命名互斥体）")
    h = dr.acquire_lock()
    check(h is not None, "第一次能拿到锁")
    check(dr.acquire_lock() is None, "持锁期间第二次拿不到",
          "同名互斥体没起作用，两个实例会同时跑")
    dr.release_lock(h)
    h2 = dr.acquire_lock()
    check(h2 is not None, "释放后能再次拿到")
    dr.release_lock(h2)
    # 跨进程验证（同进程里 CreateMutexW 也是同名判断，但跨进程才是真实场景）
    import subprocess
    p = subprocess.Popen([sys.executable, "-c",
                          "import sys,time; sys.path.insert(0,'tools');"
                          "import daily_runner as d; h=d.acquire_lock();"
                          "print('L' if h else 'X', flush=True); time.sleep(4)"],
                         cwd=str(HERE), stdout=subprocess.PIPE, text=True)
    time.sleep(1.5)
    blocked = dr.acquire_lock() is None
    got = p.stdout.readline().strip()
    p.wait(timeout=20)
    check(got == "L" and blocked, "另一个进程持锁时本进程被挡住")


# ------------------------------------------------------------------ 2. 编码
def test_encoding() -> None:
    print("\n[2] 子进程输出解码")
    zh = "完成：成功 5 失败 0，总用时 0.7 分钟"
    check(dr._tail(zh.encode("utf-8"), "utf-8") == [zh], "UTF-8 中文按 utf-8 解正常")
    check(dr._tail(zh.encode("gbk"), "gbk") == [zh], "GBK 中文按 gbk 解正常")
    wrong = dr._tail(zh.encode("utf-8"), "gbk")[0]
    check(wrong != zh, "编码用错时能看出来（不是悄悄对）", wrong)
    import subprocess
    r = subprocess.run([str(dr.PY), "-c",
                        "import sys;sys.stdout.reconfigure(encoding='utf-8');print('中文测试')"],
                       capture_output=True, env={**__import__("os").environ,
                                                 "PYTHONIOENCODING": "utf-8"})
    check(dr._tail(r.stdout, "utf-8") == ["中文测试"], "真实子进程输出解码正确")


# ------------------------------------------------------------------ 3. 待办口径
def test_pending_captions() -> None:
    print("\n[3] 待描述口径 == stage5_caption.py")
    src = (HERE / "stage5_caption.py").read_text(encoding="utf-8")
    m = re.search(r"SELECT a\.id FROM assets a(.*?)ORDER BY[^\n]*\n", src, re.S)
    check(m is not None, "能从 stage5_caption.py 里抽到待办查询")
    if not m:
        return
    sql = ("SELECT COUNT(*) FROM assets a" + m.group(1)).rstrip()
    con = sqlite3.connect(f"file:{HERE / 'index.db'}?mode=ro", uri=True)
    try:
        expect = con.execute(sql).fetchone()[0]
    finally:
        con.close()
    got = dr.pending_captions()
    check(got == expect, f"两边都数出 {got:,} 个待描述", f"runner {got} / stage5 {expect}")


# ------------------------------------------------------------------ 4. 任务 XML
def test_task_xml() -> None:
    print("\n[4] 计划任务 XML")
    xml = inst.build_xml("21:30", True, True)
    for key, why in [
        ("<LogonType>InteractiveToken</LogonType>", "UNC home 别名要登录会话的凭据"),
        ("<StartWhenAvailable>true</StartWhenAvailable>", "关机错过要补跑"),
        ("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", "不并发"),
        ("<ExecutionTimeLimit>PT3H</ExecutionTimeLimit>", "卡死实例要被掐"),
        ("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", "电池也跑"),
    ]:
        check(key in xml, f"{why}", key)
    m = re.search(r"<StartBoundary>([^<]+)</StartBoundary>", xml)
    when = datetime.fromisoformat(m.group(1)) if m else None
    tomorrow = (datetime.now() + timedelta(days=1)).date()
    check(when is not None and when.date() == tomorrow,
          f"StartBoundary 是明天 {tomorrow}（不会装完立刻补跑）",
          f"实际 {when}")
    check("pythonw.exe" in xml, "动作用 pythonw（不弹黑窗口）")
    check("--with-caption" in xml and "--with-previews" in xml, "带了补描述/补预览参数")
    xml2 = inst.build_xml("07:05", False, False)
    check("07:05:00" in xml2 and "--with-caption" not in xml2,
          "--time 与 --no-caption 生效")


# ------------------------------------------------------------------ 5. bat 退出码
def test_bat_exit_code() -> None:
    print("\n[5] update_daily.bat 的汇总退出码")
    raw = BAT.read_bytes()
    txt = raw.decode("gbk")
    check(b"\r\n" in raw and raw.count(b"\n") == raw.count(b"\r\n"),
          "是 CRLF（cmd 只认 CRLF）")
    check("set RC=0" in txt, "初始化 RC")
    n_fail = txt.count("set RC=1")
    check(n_fail >= 6, f"各阶段失败都累加（{n_fail} 处）")
    check("exit /b %RC%" in txt, "结尾返回 RC")
    check("daily update DONE with failures" in txt, "日志能区分有没有失败")


def main() -> int:
    print("=" * 58)
    print("  每日定时更新 · 自测（不加载模型、不跑真阶段）")
    print("=" * 58)
    test_lock()
    test_encoding()
    test_pending_captions()
    test_task_xml()
    test_bat_exit_code()
    print("\n" + "=" * 58)
    print(f"  通过 {pas}，失败 {_fail}")
    print("=" * 58)
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
