# -*- coding: utf-8 -*-
"""
把 .bat 文件改写成 Windows cmd 能正确解析的格式：GBK 编码 + CRLF 换行。

为什么需要这个工具：`Write` 工具（以及 VS Code 默认设置）产出的是 LF + UTF-8。
cmd.exe 只认 CRLF——行尾是裸 LF 时，它会把整份文件当成一行拼接执行，
`@echo off` 直接失效，于是每一行都报「不是内部或外部命令」，窗口一闪而过。
这个坑已经踩了两次（run_ui.bat、update_daily.bat、build_index.bat）。

用法：
    python tools/bat_crlf.py                 # 检查所有 .bat，只报告不修改
    python tools/bat_crlf.py --fix           # 有问题的直接原地修（GBK + CRLF）
    python tools/bat_crlf.py run_ui.bat      # 只处理指定文件

注意：转成 GBK 后，文件里不能再有 GBK 表示不了的字符（emoji、✓、部分箭头）。
本脚本遇到这种字符会报错并保留原文件不动，不会静默丢字符。
"""
from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def decode(raw: bytes) -> tuple[str, str]:
    """依次尝试几种常见编码，返回 (文本, 用到的编码)。"""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("unknown", raw[:20], 0, 1, "utf-8/gbk 都解不开")


def check(path: Path) -> tuple[bool, str]:
    raw = path.read_bytes()
    crlf = raw.count(b"\r\n")
    bare_lf = raw.count(b"\n") - crlf
    bom = raw.startswith(b"\xef\xbb\xbf")
    problems = []
    if bare_lf:
        problems.append(f"{bare_lf} 处裸 LF")
    if bom:
        problems.append("带 UTF-8 BOM")
    # 就算全是 CRLF，如果是 UTF-8 存的中文，cmd 按 GBK 读也会乱码
    if not problems:
        text, enc = decode(raw)
        if enc.startswith("utf-8") and any(ord(c) > 127 for c in text):
            problems.append("UTF-8 存的含中文（cmd 按 GBK 读会乱码）")
    return (not problems), "，".join(problems) or "OK"


def fix(path: Path) -> str:
    raw = path.read_bytes()
    text, enc = decode(raw)
    try:
        data = text.encode("gbk")
    except UnicodeEncodeError as e:
        bad = text[e.start:e.end]
        raise SystemExit(
            f"[跳过] {path.name}：第 {text[:e.start].count(chr(10)) + 1} 行有 GBK 表示不了的字符 "
            f"{bad!r}，请改成 ASCII 或 GBK 内字符后重试。原文件未改动。"
        )
    # 统一成 CRLF（先把已有的 \r\n 归一成 \n，再整体换回，避免出现 \r\r\n）
    data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    path.write_bytes(data)
    n_crlf = data.count(b"\r\n")
    return f"{enc} -> gbk，{n_crlf} 处 CRLF"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*", help="默认处理项目根目录下所有 .bat")
    ap.add_argument("--fix", action="store_true")
    args = ap.parse_args()

    targets = [Path(f) for f in args.files] or [Path(p) for p in glob.glob(str(HERE / "*.bat"))]
    targets = [p if p.is_absolute() else HERE / p for p in targets]
    if not targets:
        sys.exit("没找到 .bat 文件")

    bad = 0
    for p in sorted(targets):
        ok, msg = check(p)
        if ok:
            print(f"  OK      {p.name}")
            continue
        bad += 1
        if args.fix:
            print(f"  修复    {p.name}  ({msg})  ->  {fix(p)}")
        else:
            print(f"  !! 坏   {p.name}  ({msg})")

    if bad and not args.fix:
        print(f"\n{bad} 个文件双击会直接报错。加 --fix 修。")
    elif bad:
        print(f"\n已修 {bad} 个。修完务必实际双击一次确认。")


if __name__ == "__main__":
    main()
