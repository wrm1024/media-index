# -*- coding: utf-8 -*-
"""注册 / 查看 / 删除「素材库每日更新」计划任务（调用 daily_runner.py）。

为什么不直接用 `schtasks /create /tr update_daily.bat`
----------------------------------------------------
bat 是控制台程序，任务以交互身份启动它会弹黑窗口并挂几分钟。这里的动作是
`venv\\Scripts\\pythonw.exe -u tools\\daily_runner.py`——GUI 子系统没有控制台，
runner 再用 CREATE_NO_WINDOW 起 cmd，全程零窗口。

为什么走 XML 而不是纯命令行参数
------------------------------
命令行版 schtasks 设不了这几项，而它们对「电脑不是 7×24 开着」很重要：
  * StartWhenAvailable  → 到点时机器关着/休眠，开机后自动补跑（一天不落）
  * DisallowStartIfOnBatteries=false → 用电池也照跑，不要因为电量策略跳过
  * MultipleInstancesPolicy=IgnoreNew → 上一轮还没跑完就不再起一个抢库
  * ExecutionTimeLimit=PT3H → 卡死的实例 3 小时后被掐掉，不会永远占着锁
  * LogonType=InteractiveToken → 沿用当前登录用户的身份，**这一步是必须的**：
    素材根目录是 UNC（\\\\192.168.0.109\\home\\...），换 SYSTEM 身份没有网络
    凭据，第一阶段就会判定 ROOT UNREACHABLE 直接退出。

用法
----
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install           # 默认 21:30
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --time 22:00
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --no-caption --no-previews
    venv\\Scripts\\python.exe tools\\install_daily_task.py --status
    venv\\Scripts\\python.exe tools\\install_daily_task.py --run               # 立刻跑一次
    venv\\Scripts\\python.exe tools\\install_daily_task.py --uninstall
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --dry-run # 只打印 XML

装完后想改时间：重跑 --install --time HH:MM 即可（会覆盖，不用先删）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent.parent
TASK = "MediaIndex-Daily"
XML_PATH = HERE / "logs" / "task_daily.xml"
LAST_JSON = HERE / "logs" / "daily_last.json"
PYW = HERE / "venv" / "Scripts" / "pythonw.exe"
RUNNER = HERE / "tools" / "daily_runner.py"

XML_TPL = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>{author}</Author>
    <Description>素材库每日增量更新：采集/地名/Live配对/缩略图评分/向量/人脸/聚类/描述/视频预览。由 tools/daily_runner.py 静默执行，日志 logs\\daily_run.log。</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT3H</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT30M</Interval>
      <Count>0</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def whoami() -> str:
    domain = os.environ.get("USERDOMAIN") or ""
    user = os.environ.get("USERNAME") or ""
    return f"{domain}\\{user}" if domain else user


def build_xml(start_time: str, with_caption: bool, with_previews: bool) -> str:
    """拼任务 XML。StartBoundary 取「明天的 HH:MM」——
    写今天而时间已过的话，StartWhenAvailable 会立刻补跑一次，装完就突然
    开始扫库，容易和正在做的事撞上。
    """
    hh, mm = (int(x) for x in start_time.split(":"))
    start = (datetime.now() + timedelta(days=1)).replace(
        hour=hh, minute=mm, second=0, microsecond=0)
    argv = f'-u "{RUNNER}"'
    if with_caption:
        argv += " --with-caption"
    if with_previews:
        argv += " --with-previews"
    return XML_TPL.format(
        author=escape(whoami()),
        user=escape(whoami()),
        start=start.strftime("%Y-%m-%dT%H:%M:%S"),
        command=escape(str(PYW)),
        args=escape(argv),
        cwd=escape(str(HERE)),
    )


def schtasks(*args: str) -> tuple[int, str]:
    """调 schtasks，返回 (退出码, 输出)。

    schtasks 本身可能被安全策略/杀软拦下来（本机开发环境里就被拦过），
    这时抛的是 OSError 而不是非 0 退出码——包一层，免得看到一堆 traceback。
    """
    try:
        r = subprocess.run(["schtasks", *args], capture_output=True, text=True,
                           encoding="gbk", errors="replace")
    except OSError as e:
        return 1, (f"调用 schtasks 失败：{e}\n"
                   f"如果系统策略禁止了 schtasks，可以打开「任务计划程序」手动导入 "
                   f"{XML_PATH}")
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()


def install(start_time: str, with_caption: bool, with_previews: bool, dry: bool) -> int:
    for p in (PYW, RUNNER):
        if not p.exists():
            sys.exit(f"缺少 {p}，先把环境装好（install_env.bat）")
    xml = build_xml(start_time, with_caption, with_previews)
    XML_PATH.parent.mkdir(parents=True, exist_ok=True)
    XML_PATH.write_text(xml, encoding="utf-16")   # 任务计划程序对 XML 官方只认 UTF-16

    steps = "主链" + ("+描述" if with_caption else "") + ("+预览" if with_previews else "")
    if dry:
        print(f"[dry-run] 会注册任务「{TASK}」，每天 {start_time}（{steps}），动作：")
        print(f"  {PYW} -u {RUNNER}"
              f"{' --with-caption' if with_caption else ''}"
              f"{' --with-previews' if with_previews else ''}")
        print(f"  XML 已写到 {XML_PATH}")
        return 0

    rc, out = schtasks("/create", "/tn", TASK, "/xml", str(XML_PATH), "/f")
    if rc != 0:
        print(f"✗ 建任务失败（退出码 {rc}）：\n{out}")
        print("\n常见原因：")
        print("  1. 当前用户不是管理员 —— 一般不用管理员，用普通权限重试一次；")
        print("  2. 已经有同名任务且被锁 —— 先 --uninstall 再装；")
        print(f"  3. XML 被判非法 —— 用 --dry-run 看内容，或用「任务计划程序」手动导入 {XML_PATH}")
        return 1
    print(f"✓ 已注册计划任务「{TASK}」，每天 {start_time} 运行（{steps}）。")
    print(f"  日志：{HERE / 'logs' / 'daily_run.log'}")
    print(f"  立刻试跑一次：venv\\Scripts\\python.exe tools\\install_daily_task.py --run")
    print(f"  改时间：重跑 --install --time HH:MM；拆掉：--uninstall")
    return 0


def uninstall() -> int:
    rc, out = schtasks("/delete", "/tn", TASK, "/f")
    print(out or "已删除")
    print("注意：只拆了定时任务；正在跑的更新进程不受影响。")
    return 0 if rc == 0 else 1


def status() -> int:
    rc, out = schtasks("/query", "/tn", TASK, "/fo", "LIST", "/v")
    if rc != 0 and "调用 schtasks 失败" in out:
        print(out)                            # 连命令都调不动，别谎称「任务不存在」
    elif rc != 0:
        print(f"任务「{TASK}」不存在。装它：\n"
              f"  venv\\Scripts\\python.exe tools\\install_daily_task.py --install")
    else:
        keep = ("TaskName", "Next Run Time", "Status", "Last Run Time",
                "Last Result", "任务名", "下次运行时间", "状态", "上次运行时间", "上次结果")
        for line in out.splitlines():
            if any(k in line for k in keep):
                print("  " + line.strip())
    if LAST_JSON.exists():
        try:
            d = json.loads(LAST_JSON.read_text(encoding="utf-8"))
            print(f"\n最近一次 runner 记录：{d.get('started')}，"
                  f"{d.get('seconds', 0) / 60:.1f} 分钟，"
                  f"{'成功' if d.get('ok') else '有失败：' + '；'.join(d.get('failed') or [])}")
        except Exception:                     # noqa: BLE001
            pass
    return 0


def run_now() -> int:
    rc, out = schtasks("/run", "/tn", TASK)
    print(out or "已触发")
    if rc != 0:
        print("触发失败。若提示任务不存在，先 --install。")
    return 0 if rc == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=f"管理每日更新计划任务「{TASK}」")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--run", action="store_true", help="立刻触发一次")
    ap.add_argument("--time", default="21:30", help="每天几点跑，HH:MM（默认 21:30）")
    ap.add_argument("--no-caption", action="store_true", help="不补素材描述")
    ap.add_argument("--no-previews", action="store_true", help="不补视频预览帧")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划/写 XML，不注册")
    a = ap.parse_args()

    try:
        hh, mm = (int(x) for x in a.time.split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except Exception:                         # noqa: BLE001
        sys.exit(f"--time 要写成 HH:MM，收到 {a.time!r}")

    if a.uninstall:
        return uninstall()
    if a.status:
        return status()
    if a.run:
        return run_now()
    if a.install:
        return install(f"{hh:02d}:{mm:02d}", not a.no_caption, not a.no_previews, a.dry_run)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
