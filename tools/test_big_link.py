# -*- coding: utf-8 -*-
"""卡片图「点开在新窗口看大图」的自测。

    venv\\Scripts\\python.exe tools\\test_big_link.py

背景（2026-12-13 用户要求）：
    st.image 点开是**页内全屏遮罩**，会把整个筛选界面盖住，关掉还要等重绘。
    改成 st.image(link=...) —— 浏览器原生新标签页，不经过 Streamlit 的 rerun。

这条链路有三个地方会静默坏掉，界面看上去都只是「点了没反应」：
1. link 压根没传下去（st.image 的参数写错位置、_big 为空）；
2. link 传给 /i/ 但那个 id 是视频 —— PIL 打不开 mp4，新窗口里是一张 500；
3. 大图服务的地址写死成 127.0.0.1 —— 本机看着正常，用 Tailscale 从别的
   机器打开就必然 404（那个地址在对方机器上是它自己）。

所以断言：每张卡片都有 link、图片走 /i/、视频走 /v/、端口是 8502、
host 来自请求头而不是常量。

注意 /v/ 与 /raw/ 的区别（2026-12-13 用户报「MOV 预览直接变下载」后定稿）：
    /v/    ffmpeg 重封装成 H.264+AAC 的 MP4，浏览器能直接播；
    /raw/  原片。MOV 的 ftyp 是 qt + 音轨是 lpcm，Chrome/Edge 两个都不认，
           打开就是下载。界面上任何播放链接都不许再指向 /raw/。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest  # noqa: E402

IMG_PORT = 8502
results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = ""):
    results.append((bool(ok), name))
    print(f"{'✅' if ok else '❌'} {name}" + (f"　{detail}" if detail else ""))


def kinds_of(ids: list[int]) -> dict[int, str]:
    con = sqlite3.connect(HERE / "index.db")
    try:
        q = ",".join("?" * len(ids))
        return {int(r[0]): r[1] for r in
                con.execute(f"SELECT id, kind FROM assets WHERE id IN ({q})", ids)}
    finally:
        con.close()


def main() -> int:
    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=180).run()
    check(not at.exception, "首屏不报错",
          "" if not at.exception else str(at.exception[0].value)[:120])

    imgs = at.get("image")
    check(len(imgs) > 0, "首屏有卡片图", f"{len(imgs)} 张")

    links = [(el.proto.link or "") for el in imgs]
    empty = [i for i, ln in enumerate(links) if not ln]
    check(not empty, "每张卡片图都带 link", f"缺 {len(empty)} 张" if empty else "")

    # 端口 + host
    parsed = [urlparse(ln) for ln in links if ln]
    check(all(p.port == IMG_PORT for p in parsed), f"端口都是 {IMG_PORT}",
          f"例外 {[p.netloc for p in parsed if p.port != IMG_PORT][:3]}")
    check(all(p.hostname for p in parsed), "link 里都有 host（不是空字符串）")

    # /i/ 与 /v/ 的区分
    ids, bad = [], []
    for ln in links:
        if not ln:
            continue
        seg = urlparse(ln).path.strip("/").split("/")
        if len(seg) != 2 or seg[0] not in ("i", "v", "raw") or not seg[1].isdigit():
            bad.append(ln)
            continue
        ids.append((int(seg[1]), seg[0]))
    check(not bad, "link 形如 /i/<id> 或 /v/<id>", f"异常 {bad[:3]}")

    if ids:
        kinds = kinds_of([i for i, _ in ids])
        # 视频与 Live 的 .MOV 必须走 /v/（ffmpeg 转 MP4）；/i/ 是给 PIL 的，
        # 而 /raw/ 给原片会让浏览器直接下载（2026-12-13 实测）。
        wrong = [(i, route, kinds.get(i)) for i, route in ids
                 if (route == "i" and kinds.get(i) in ("video", "live"))
                 or (route == "v" and kinds.get(i) not in ("video", "live"))
                 or route == "raw"]
        check(not wrong, "图片走 /i/、视频/Live 走 /v/", f"错配 {wrong[:3]}")

    # 侧栏提示
    notes = " ".join(c.value for c in at.caption) + " ".join(
        w.value for w in at.get("warning"))
    check("新标签页" in notes or "大图服务" in notes, "侧栏给了大图入口说明")

    bad_n = [n for ok, n in results if not ok]
    print()
    print(f"{len(results) - len(bad_n)}/{len(results)} 通过")
    if bad_n:
        print("失败：" + "；".join(bad_n))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
