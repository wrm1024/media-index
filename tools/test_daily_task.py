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
CHILD_CODE = ("import sys,time; sys.path.insert(0,'tools'); import daily_runner as d;"
              "h=d.acquire_lock(sys.argv[1]);"
              "print('L' if h else 'X', flush=True); time.sleep(3)")


def _child_verdict(name: str):
    """起个子进程让它抢同名互斥体，返回 (子进程的结论 'L'/'X', 子进程对象)。"""
    import subprocess
    p = subprocess.Popen([sys.executable, "-c", CHILD_CODE, name],
                         cwd=str(HERE), stdout=subprocess.PIPE, text=True)
    return p.stdout.readline().strip(), p


def test_lock() -> None:
    print("\n[1] 互斥锁（命名互斥体）")
    # 用测试专用的名字：真实名字被任何残留的 runner 占着时，这里会假失败，
    # 而「测试偶尔红一下」比不测还糟——人久了就不看结果了。
    import os
    base = f"Local\\MediaIndex-DailyTest-{os.getpid()}"

    # 同一进程内：拿得到、挡得住、放得掉
    h = dr.acquire_lock(base)
    check(h is not None, "第一次能拿到锁")
    check(dr.acquire_lock(base) is None, "持锁期间第二次拿不到",
          "同名互斥体没起作用，两个实例会同时跑")
    dr.release_lock(h)
    h2 = dr.acquire_lock(base)
    check(h2 is not None, "释放后能再次拿到")
    dr.release_lock(h2)

    # 方向 A：本进程持锁 → 子进程必须被挡
    name_a = base + "-a"
    h = dr.acquire_lock(name_a)
    got, p = _child_verdict(name_a)
    dr.release_lock(h)
    p.wait(timeout=20)
    check(got == "X", "本进程持锁时子进程拿不到", f"子进程说 {got!r}")

    # 方向 B：子进程持锁 → 本进程必须被挡
    # 这里**必须**用本进程没碰过的新名字。踩过：同一个名字 CloseHandle 之后
    # 紧接着再创建，内核可能仍处于「已删除、名字还没消失」的短暂状态，创建方
    # 会拿到 ERROR_ALREADY_EXISTS(183)——看着像「锁没释放」，其实是竞态。
    # 换成新名字，测的就是「互斥本身」，不会被这个竞态搞成随机红。
    name_b = base + "-b"
    got, p = _child_verdict(name_b)
    blocked = dr.acquire_lock(name_b) is None
    p.wait(timeout=20)
    check(got == "L" and blocked, "子进程持锁时本进程被挡住",
          f"子进程说 {got!r}，本进程 blocked={blocked}")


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

    # 2026-12-12 踩过：RestartOnFailure/Count=0 被 schtasks 拒（0x80041318
    # 「格式不正确或超出范围的值」，且不说是哪个元素）。schema 里 Count 最小值是 1。
    check("RestartOnFailure" not in xml, "不写 RestartOnFailure（Count 最小 1，写 0 整份作废）")
    check(not inst.check_xml(xml), "生成物通过 check_xml 的 schema 自检",
          str(inst.check_xml(xml)))
    bad = xml.replace("</Settings>",
                      "    <RestartOnFailure><Interval>PT30M</Interval><Count>0</Count>"
                      "</RestartOnFailure>\n  </Settings>")
    check(any("Count" in p for p in inst.check_xml(bad)),
          "自检能拦下 Count=0", str(inst.check_xml(bad)))
    bad2 = xml.replace("</Settings>", "    <Foo>1</Foo>\n  </Settings>")
    check(any("Foo" in p for p in inst.check_xml(bad2)),
          "自检能拦下自创元素", str(inst.check_xml(bad2)))
    check('"D:\\media-index\\tools\\daily_runner.py"' in xml
          or '"-u "' in xml, "解释器与脚本路径带引号（防空格路径）")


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
