# -*- coding: utf-8 -*-
"""卡片工具栏「一行五项」的自测（v1.11.0）。

    venv\\Scripts\\python.exe tools/test_card_row.py

为什么要有这个测试：卡片工具栏是**纯布局**，改坏了不会报错，只会让用户看到
「五个按钮又换行了」。AppTest 量不出像素宽度，所以这里锁的是它的全部前置条件：

1. 每张卡片都有 选 / 删 / 改 / 详 四个控件，数量严格等于卡片数
   （少一个 = 某一列根本没写进去，或者 key 撞了被 Streamlit 吞了）
2. 「帧」只在 .mov 上出现，且**数量等于本页 .mov 卡片数**：逐个取按钮 key 里的
   id 回库核对 ext，其它格式出现就是越界（用户明确要求「预览仅限 mov」）
3. 顺序是 选 → 帧 → 删 → 改 → 详（2026-12-13 用户指定：帧排第二，照片少一列
   就没有空洞，若放末尾空位会夹在中间像少画一个按钮）
4. 卡片下面不再有 expander；旧标签「选入素材篮」「🎞 预览全片」必须消失
5. 点「详」能弹出详情弹窗，里面有路径 / 拍摄时间 / 各项评分
6. CARD_CSS 注入成功，且**每一条都带 st-key-cardgrid_ 前缀**——漏掉前缀就会变成
   全局规则，把侧栏和弹窗里的按钮一起压成 30px
7. 布局常量还在：有帧 5 列 / 无帧 4 列（照片不留空占位）+ gap=2
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from streamlit.testing.v1 import AppTest  # noqa: E402

APP = HERE / "app.py"
DB = HERE / "index.db"
ok_all = True


def check(cond: bool, what: str, detail: str = "") -> None:
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'✓' if cond else '✗'} {what}"
          + (f"\n      {detail}" if detail and not cond else ""))


def one(sql: str, args: tuple = ()) -> tuple | None:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchone()
    finally:
        con.close()


def aid_of(key: str | None) -> int | None:
    """从 widget key（如 'gf_12345'）里取素材 id。"""
    if not key:
        return None
    m = re.search(r"_(\d+)$", key)
    return int(m.group(1)) if m else None


def main() -> int:
    at = AppTest.from_file(str(APP), default_timeout=600)
    at.run()
    check(not at.exception, "首屏不报错", str(at.exception))
    if at.exception:
        return 1

    boxes = [c for c in at.checkbox if c.label == "选"]
    n = len(boxes)
    edits = [b for b in at.button if b.label == "改"]
    dels = [b for b in at.button if b.label == "删"]
    dets = [b for b in at.button if b.label == "详"]
    frames = [b for b in at.button if b.label == "帧"]

    print("\n【一行五项的组成】")
    check(n > 0, f"本页有 {n} 张卡片")
    check(len(edits) == n, f"「改」{len(edits)} 个 = 卡片数 {n}",
          "有卡片缺「改」，检查列是否漏写")
    check(len(dels) == n, f"「删」{len(dels)} 个 = 卡片数 {n}",
          "有卡片缺「删」，检查列是否漏写")
    check(len(dets) == n, f"「详」{len(dets)} 个 = 卡片数 {n}",
          "有卡片缺「详」，最后一列是否漏写")

    print("\n【「帧」只给 .mov，且不多不少】")
    bad = []
    for b in frames:
        aid = aid_of(b.key)
        if aid is None:
            bad.append((b.key, "key 里没有 id"))
            continue
        row = one("SELECT kind, lower(ext) FROM assets WHERE id=?", (aid,))
        if not row:
            bad.append((aid, "不在库里"))
        elif row[1] != "mov" or row[0] not in ("video", "live"):
            bad.append((aid, f"{row[0]}/{row[1]}"))
    check(not bad, "每个「帧」对应一条 .mov", f"越界 {bad[:3]}")

    page_ids = {aid_of(b.key) for b in edits}
    mov_cards = {i for i in page_ids if i and (one(
        "SELECT kind, lower(ext) FROM assets WHERE id=?", (i,)) or ("", ""))[1] == "mov"}
    frame_ids = {aid_of(b.key) for b in frames}
    check(frame_ids == mov_cards,
          f"本页 .mov 卡片 {len(mov_cards)} 张，「帧」正好 {len(frames)} 个",
          f"缺 {sorted(mov_cards - frame_ids)[:5]} / 多 {sorted(frame_ids - mov_cards)[:5]}")

    print("\n【旧的东西必须消失】")
    check(not [c for c in at.checkbox if c.label == "选入素材篮"],
          "勾选框标签已从「选入素材篮」改成「选」")
    check(not [b for b in at.button if "预览全片" in b.label],
          "旧的「🎞 预览全片」按钮已移除")
    check(len(at.main.expander) == 0,
          "卡片区没有 expander 了（详情搬进弹窗）",
          f"主区还有 {[e.label for e in at.main.expander][:3]} 个")

    print("\n【详情弹窗】")
    # 必须挑一条「没被逻辑删除」的照片：hidden_asset 里的会被 load() 剔掉，
    # 详情弹窗照 id 就找不到，只会弹一句「这条素材不在库里了」。
    row = one("SELECT id FROM assets WHERE kind='photo' AND status='ok' "
              "AND id NOT IN (SELECT asset_id FROM hidden_asset) "
              "ORDER BY id DESC LIMIT 1")
    if not row:
        check(False, "库里有照片可测详情")
    else:
        at.session_state["detail_id"] = int(row[0])
        at.run()
        check(not at.exception, "打开详情不报错", str(at.exception))
        dlg = at.get("dialog")
        check(len(dlg) == 1, f"弹出 1 个详情窗（实际 {len(dlg)}）")
        body = "\n".join(str(m.value) for m in dlg[0].markdown) if dlg else ""
        for k in ("文件路径", "拍摄时间", "各项评分"):
            check(k in body, f"详情里有「{k}」", body[:200].replace("\n", " / "))

    print("\n【样式作用域】")
    src = APP.read_text(encoding="utf-8")
    css = "\n".join(str(m.value) for m in at.markdown
                    if "st-key-cardgrid_" in str(m.value))
    check(bool(css), "CARD_CSS 真的注入了（能在 markdown 里找到）")
    rules = [ln for ln in css.splitlines() if "data-testid=" in ln]
    check(rules, f"样式里有 {len(rules)} 条 testid 规则")
    check(all("st-key-cardgrid_" in ln for ln in rules),
          "每条规则都带 st-key-cardgrid_ 前缀（不会污染侧栏/弹窗）",
          f"漏前缀：{[ln.strip()[:50] for ln in rules if 'st-key-cardgrid_' not in ln][:2]}")
    print("\n【顺序与列数】")
    a = src.index("_has_frame = _is_mov(r)")
    b = src.index('_open_dialog("detail_id", aid)', a)
    seg = src[a:b]
    marks = ['st.checkbox("选"', 'st.button("帧"', 'st.button("删"',
             'st.button("改"', 'st.button("详"']
    pos = [seg.find(k) for k in marks]
    check(all(p >= 0 for p in pos) and pos == sorted(pos),
          "顺序是 选 → 帧 → 删 → 改 → 详", f"位置 {pos}（-1 = 没找到）")

    check("[1.4, 0.6, 0.6, 0.6, 0.6]" in src
          and "else [1.4, 0.6, 0.6, 0.6]" in src,
          "有帧 5 列 / 无帧 4 列（照片不留空占位）")
    check("gap=2" in src,
          "gap=2（默认 1rem 四道要吃 64px，卡片放不下）")
    check('st.container(key=f"cardgrid_' in src,
          "卡片区包在 st-key-cardgrid_ 容器里（样式的作用域锚点）")

    print()
    print("[通过] 卡片一行五项" if ok_all else "[失败] 见上面的 ✗")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
