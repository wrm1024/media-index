# -*- coding: utf-8 -*-
"""Live Photo 折叠后的界面表现（卡片图 + ▶ LIVE 徽章）。

    venv\\Scripts\\python.exe tools\\test_live_thumb.py

历史：
    2026-12-13 用户报 IMG_5291.MOV 卡片「无缩略图」。原因是
    stage2_thumb_score.py 的 SQL 写死 `a.kind != 'live'`，6,825 个 Live 的 MOV
    从没生成过缩略图。当时的修法是「借配对照片的 webp」，MOV 仍单独出卡片。

    后来（v1.9.0）改成把 MOV 折叠进照片（见 app.fold_live），一张 Live Photo
    只出一张卡片。于是本文件的断言跟着改：

        · 卡片图是**照片**，所以 link 走 /i/（不是 /raw/）
        · 每张 Live 卡片带一个橙色 ▶ LIVE 徽章，徽章本身链到 /raw/ 可点播
        · 仍然不该出现「无缩略图」灰块

断言：
1. 只筛 live 时结果数 = 照片数 + 孤儿数
2. 首屏 60 张卡片全部有图，没有灰块
3. 每张卡片恰好一个 ▶ LIVE 徽章，且徽章 href 走 /raw/
4. 卡片图 link 全部走 /i/
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest  # noqa: E402

results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = ""):
    results.append((bool(ok), name))
    print(f"{'✅' if ok else '❌'} {name}" + (f"　{detail}" if detail else ""))


def main() -> int:
    import app

    df = app._load_df()
    n_live_photo = int((df["live_n"] > 0).sum())
    n_orphan = int((df["kind"] == "live").sum())
    print(f"库内：带实况的照片 {n_live_photo:,}，孤儿片段 {n_orphan}")

    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=240).run()
    check(not at.exception, "首屏不报错",
          "" if not at.exception else str(at.exception[0].value)[:120])

    print("\n— 1. 只筛 live —")
    box = next((ms for ms in at.get("multiselect") if ms.label == "类型"), None)
    check(box is not None, "找到侧栏「类型」多选")
    if box is None:
        return 1
    at = box.set_value(["live"]).run()
    check(not at.exception, "只看 live 时不报错",
          "" if not at.exception else str(at.exception[0].value)[:120])

    got = next((m.value for m in at.metric if "筛选" in str(m.label)), "")
    want = f"{n_live_photo + n_orphan:,}"
    check(got == want, f"筛选结果 = {want}", f"实际「{got}」")

    print("\n— 2. 卡片图 —")
    gray = [md.value for md in at.markdown if "无缩略图" in md.value]
    imgs = at.get("image")
    check(not gray, "没有「无缩略图」灰块", f"{len(gray)} 个" if gray else "")
    check(len(imgs) >= 20, "卡片都有图", f"{len(imgs)} 张")

    print("\n— 3. ▶ LIVE 徽章 —")
    badges = [md.value for md in at.markdown if "▶ LIVE" in md.value
              and "href=" in md.value]
    check(len(badges) == len(imgs),
          f"每张卡片一个徽章（{len(badges)}/{len(imgs)}）",
          "" if len(badges) == len(imgs) else "数量对不上")
    hrefs = [re.search(r"href='([^']+)'", b).group(1) for b in badges]
    segs = [urlparse(h).path.strip("/").split("/") for h in hrefs]
    bad = [s for s in segs if len(s) != 2 or s[0] != "raw"]
    check(not bad, "徽章全部链到 /raw/", f"例外 {bad[:3]}")
    texts = [re.findall(r"▶ LIVE[^<]*", b)[0].strip() for b in badges]
    check(all(re.fullmatch(r"▶ LIVE [\d:.]+s", t) for t in texts),
          "徽章带时长（如 ▶ LIVE 3.2s）", str(texts[:3]))

    print("\n— 4. 卡片图 link 走 /i/ —")
    links = [el.proto.link or "" for el in imgs]
    segs = [urlparse(ln).path.strip("/").split("/") for ln in links if ln]
    check(segs and all(len(s) == 2 and s[0] == "i" for s in segs),
          "折叠后的卡片图都走 /i/",
          f"例外 {[s for s in segs if s[0] != 'i'][:3]}")

    bad_n = [n for ok, n in results if not ok]
    print()
    print(f"{len(results) - len(bad_n)}/{len(results)} 通过")
    if bad_n:
        print("失败：" + "；".join(bad_n))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
