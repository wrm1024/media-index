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

注意 <Settings> 里**不要**写 RestartOnFailure/Count=0
----------------------------------------------------
官方 schema 里 restartType 的 Count 是 `unsignedByte` 且 `minInclusive=1`，
写 0 会被判定「任务 XML 包含格式不正确或超出范围的值」（0x80041318），
整个注册直接失败。想不重启就别写这个元素（默认就是 0 次）。
元素名也别自创：settingsType 只认 AllowStartOnDemand / RestartOnFailure /
MultipleInstancesPolicy / DisallowStartIfOnBatteries / StopIfGoingOnBatteries /
AllowHardTerminate / StartWhenAvailable / RunOnlyIfNetworkAvailable /
RunOnlyIfIdle / WakeToRun / ExecutionTimeLimit / Priority / Enabled / Hidden /
DeleteExpiredTaskAfter / IdleSettings / MaintenanceSettings / Volatile 这 18 个。

用法
----
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install           # 默认 21:30
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --time 22:00
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --no-caption --no-previews
    venv\\Scripts\\python.exe tools\\install_daily_task.py --status
    venv\\Scripts\\python.exe tools\\install_daily_task.py --run               # 立刻跑一次
    venv\\Scripts\\python.exe tools\\install_daily_task.py --uninstall
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --dry-run # 只打印 XML
    venv\\Scripts\\python.exe tools\\install_daily_task.py --install --simple  # XML 注册失败时的退路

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
    return XML_TPL.format(
        author=escape(whoami()),
        user=escape(whoami()),
        start=start.strftime("%Y-%m-%dT%H:%M:%S"),
        command=escape(str(PYW)),
        args=escape(action_args(with_caption, with_previews)),
        cwd=escape(str(HERE)),
    )


SETTINGS_ALLOWED = {
    "AllowStartOnDemand", "RestartOnFailure", "MultipleInstancesPolicy",
    "DisallowStartIfOnBatteries", "StopIfGoingOnBatteries", "AllowHardTerminate",
    "StartWhenAvailable", "NetworkProfileName", "RunOnlyIfNetworkAvailable",
    "RunOnlyIfIdle", "WakeToRun", "ExecutionTimeLimit", "Priority", "Enabled",
    "Hidden", "DeleteExpiredTaskAfter", "IdleSettings", "MaintenanceSettings",
    "Volatile",
}


def check_xml(xml: str) -> list[str]:
    """注册前先自己按 schema 挑一遍毛病。

    为什么值得做：schtasks 只会甩一句「任务 XML 包含格式不正确或超出范围的值」
    （0x80041318），既不说哪个元素、也不说哪条规则。这类错误全部来自 schema 的
    取值范围，所以本地先查一遍，报错就能指名道姓。查的都是踩过的：
      * RestartOnFailure/Count 是 unsignedByte 且 minInclusive=1（写 0 直接失败）
      * RestartOnFailure/Interval 必须落在 PT1M ~ P31D
      * Priority 是 0~10，DaysInterval 是 1~365
      * Settings 下不能有自创元素（多一个就整份作废）
    """
    import xml.etree.ElementTree as ET
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    problems: list[str] = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        return [f"XML 结构本身不合法：{e}"]

    st = root.find(f"{ns}Settings")
    if st is None:
        problems.append("缺少 <Settings>")
    else:
        for el in st:
            tag = el.tag.replace(ns, "")
            if tag not in SETTINGS_ALLOWED:
                problems.append(f"<Settings> 下的 <{tag}> 不是 schema 里的元素，整份 XML 会被判非法")
        rf = st.find(f"{ns}RestartOnFailure")
        if rf is not None:
            cnt = (rf.findtext(f"{ns}Count") or "").strip()
            if not cnt.isdigit() or int(cnt) < 1:
                problems.append(f"RestartOnFailure/Count={cnt or '空'} 非法：schema 要求 ≥1（不想重启就别写这个元素）")
            iv = (rf.findtext(f"{ns}Interval") or "").strip()
            if iv:
                m = __import__("re").fullmatch(r"PT(\d+)M", iv)
                if m:
                    if not (1 <= int(m.group(1)) <= 44640):
                        problems.append(f"RestartOnFailure/Interval={iv} 超出 PT1M~P31D")
                elif not iv.startswith("P"):
                    problems.append(f"RestartOnFailure/Interval={iv} 不是 duration 格式")
        pri = (st.findtext(f"{ns}Priority") or "").strip()
        if pri and (not pri.lstrip("-").isdigit() or not 0 <= int(pri) <= 10):
            problems.append(f"Priority={pri} 超出 0~10")

    trg = root.find(f"{ns}Triggers")
    if trg is None or len(trg) == 0:
        problems.append("缺少 <Triggers>，任务装上了也不会自己跑")
    else:
        di = trg.find(f".//{ns}DaysInterval")
        if di is not None and di.text and not 1 <= int(di.text) <= 365:
            problems.append(f"DaysInterval={di.text} 超出 1~365")
        sb = trg.find(f".//{ns}StartBoundary")
        if sb is None or not sb.text:
            problems.append("缺少 <StartBoundary>")
        else:
            try:
                datetime.fromisoformat(sb.text)
            except ValueError:
                problems.append(f"StartBoundary={sb.text} 不是 ISO 时间")

    pr = root.find(f"{ns}Principals/{ns}Principal")
    if pr is None or not (pr.findtext(f"{ns}UserId") or "").strip():
        problems.append("<Principal> 缺 UserId（InteractiveToken 必须有）")
    return problems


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


def action_args(with_caption: bool, with_previews: bool) -> str:
    """动作用到的参数部分（XML 和命令行两种注册方式共用）。"""
    argv = f'-u "{RUNNER}"'
    if with_caption:
        argv += " --with-caption"
    if with_previews:
        argv += " --with-previews"
    return argv


def install(start_time: str, with_caption: bool, with_previews: bool, dry: bool,
            simple: bool = False) -> int:
    for p in (PYW, RUNNER):
        if not p.exists():
            sys.exit(f"缺少 {p}，先把环境装好（install_env.bat）")
    xml = build_xml(start_time, with_caption, with_previews)
    problems = check_xml(xml)
    if problems:
        print("✗ 生成的 XML 本身不合 schema，先修掉再注册（schtasks 只会给一句含糊的报错）：")
        for p in problems:
            print(f"  - {p}")
        return 1
    XML_PATH.parent.mkdir(parents=True, exist_ok=True)
    XML_PATH.write_text(xml, encoding="utf-16")   # 任务计划程序对 XML 官方只认 UTF-16

    steps = "主链" + ("+描述" if with_caption else "") + ("+预览" if with_previews else "")
    if dry:
        print(f"[dry-run] 会注册任务「{TASK}」，每天 {start_time}（{steps}），动作：")
        print(f"  {PYW} {action_args(with_caption, with_previews)}")
        print(f"  XML 已写到 {XML_PATH}")
        print(f"  注册方式：{'命令行（--simple）' if simple else 'XML（可设 StartWhenAvailable/电池策略）'}")
        return 0

    if simple:
        # 退路：万一策略/版本把 XML 判非法，命令行至少能把任务装上。
        # 代价是设不了 StartWhenAvailable（错过不补跑）和电池策略（默认电池上不跑）。
        # 工作目录不用给：daily_runner.py 用 __file__ 定位项目根，run_step 里显式
        # 传了 cwd，所以 pythonw 从 System32 起来也不影响。
        rc, out = schtasks("/create", "/tn", TASK, "/tr",
                           f'"{PYW}" {action_args(with_caption, with_previews)}',
                           "/sc", "daily", "/st", start_time, "/f", "/it")
    else:
        rc, out = schtasks("/create", "/tn", TASK, "/xml", str(XML_PATH), "/f")
    if rc != 0:
        print(f"✗ 建任务失败（退出码 {rc}）：\n{out}")
        print("\n常见原因：")
        print("  1. XML 里有超出 schema 范围的值（例如 RestartOnFailure/Count 必须 ≥1）；")
        print("  2. 当前用户权限不够 —— 换普通权限重试一次，一般不需要管理员；")
        print("  3. 已有同名任务被占用 —— 先 --uninstall 再装；")
        if not simple:
            print(f"  4. 还可能被策略拦住 XML 注册 —— 试命令行方式："
                  f"\n     venv\\Scripts\\python.exe tools\\install_daily_task.py --install "
                  f"--time {start_time} --simple"
                  f"\n     （少 StartWhenAvailable 与电池策略两项）")
        print(f"\n  XML 在 {XML_PATH}，也可以用「任务计划程序」手动导入。")
        return 1
    print(f"✓ 已注册计划任务「{TASK}」，每天 {start_time} 运行（{steps}）。")
    if simple:
        print("  注意：命令行方式设不了「错过后补跑」和电池策略，")
        print("        要这两项请用 XML 方式（去掉 --simple）重装一次。")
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
    ap.add_argument("--simple", action="store_true",
                    help="用命令行参数注册（绕开 XML，但设不了 StartWhenAvailable 与电池策略）")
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
        return install(f"{hh:02d}:{mm:02d}", not a.no_caption, not a.no_previews,
                       a.dry_run, a.simple)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
