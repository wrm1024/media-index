# -*- coding: utf-8 -*-
"""Live Photo 的 .MOV 借配对照片缩略图的自测。

    venv\\Scripts\\python.exe tools\\test_live_thumb.py

背景（2026-12-13 用户报的）：
    \\\\192.168.0.109\\home\\Photos\\...\\IMG_5291.MOV 卡片显示「无缩略图」。
    根因不是文件坏了，是 stage2_thumb_score.py 的 SQL 写死 `a.kind != 'live'`，
    6,825 个 Live 的 MOV 从没生成过缩略图（也没画质分、没 pHash）。

修法：Live 的 MOV 与配对照片共用同一帧画面（MOV 就是照片前后各 1.5 秒），
直接借配对照片的 webp。group_id 形如 `lp_<照片id>`。

断言四组：
1. live_pair() 的映射与库一致（抽样校验 + 配对照片确实有 webp）
2. 只筛 live 时，首屏 60 张卡片里没有「无缩略图」灰块
3. live 卡片的 link 走 /raw/（不是 /i/，否则 500）
4. 顺带确认 6,825 个 live 里配对缺失的比例（只报告，不判失败）
"""
from __future__ import annotations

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

    print("— 1. live_pair() 映射 —")
    m = app.live_pair(app.data_ver())
    con = sqlite3.connect(HERE / "index.db")
    try:
        live_n = con.execute("SELECT count(*) FROM assets WHERE kind='live'").fetchone()[0]
        rows = {int(r[0]): r[1] for r in
                con.execute("SELECT id, group_id FROM assets WHERE kind='live'")}
    finally:
        con.close()

    check(len(m) == live_n, f"映射覆盖全部 live（{len(m)}/{live_n}）")
    bad = [aid for aid, pid in list(m.items())[:400]
           if rows.get(aid) != f"lp_{pid}"]
    check(not bad, "抽样 400 条的 pid 与 group_id 一致", f"异常 {bad[:3]}")

    missing = [aid for aid, pid in list(m.items())[:400]
               if not app.thumb_path(pid)]
    check(not missing, "抽样 400 条配对照片都能找到 webp", f"缺 {len(missing)}")

    # 全量统计（只报告）
    no_thumb = sum(1 for pid in m.values() if not app.thumb_path(pid))
    print(f"   全量：{len(m)} 个 live 中配对照缺图 {no_thumb} 个")

    print("\n— 2. 只筛 live：不应再有「无缩略图」灰块 —")
    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=240).run()
    check(not at.exception, "首屏不报错",
          "" if not at.exception else str(at.exception[0].value)[:120])

    box = next((ms for ms in at.get("multiselect") if ms.label == "类型"), None)
    check(box is not None, "找到侧栏「类型」多选")
    if box is not None:
        at = box.set_value(["live"]).run()
        check(not at.exception, "只看 live 时不报错",
              "" if not at.exception else str(at.exception[0].value)[:120])

        gray = [md.value for md in at.markdown if "无缩略图" in md.value]
        imgs = at.get("image")
        check(not gray, "没有「无缩略图」灰块", f"{len(gray)} 个" if gray else "")
        check(len(imgs) >= 20, "live 卡片有图", f"{len(imgs)} 张")

        print("\n— 3. live 卡片 link 走 /raw/ —")
        links = [el.proto.link or "" for el in imgs]
        segs = [urlparse(ln).path.strip("/").split("/") for ln in links if ln]
        check(all(len(s) == 2 and s[0] == "raw" for s in segs),
              "全部走 /raw/", f"例外 {[s for s in segs if s[0] != 'raw'][:3]}")
        check(len(links) == len([ln for ln in links if ln]), "每张都带 link")

    bad_n = [n for ok, n in results if not ok]
    print()
    print(f"{len(results) - len(bad_n)}/{len(results)} 通过")
    if bad_n:
        print("失败：" + "；".join(bad_n))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
