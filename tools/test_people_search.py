# -*- coding: utf-8 -*-
"""人物页「按名字搜索」+ 顶部「最新素材」指标的回归测试。

要锁住的两个行为：
  1. **搜索必须忽略分组**。曾经是「先按分组筛、再在结果里搜」，而默认分组是
     「待打标」（这些组本来就没名字）——用户输名字永远是空结果，看着像输入框坏了。
  2. **精确同名优先**。同一个名字常散在几十上百个簇里（侧脸、换发型就成新簇），
     搜「王若梦」时真叫这名字的组要排在「王若梦的朋友」前面。

注意 AppTest 的一个坑：**一次 run 里把结果集改小**（比如从有结果改成搜不到），
框架在收集 widget 状态时会去拿上一棵树里已经消失的 ``nm_*`` 控件，抛
``KeyError: st.session_state has no key "nm_13"``。这是测试框架的毛病，不是应用的
bug，所以每个场景都用一个全新的 AppTest 实例，从「空搜索」开始。

跑法：
    venv\\Scripts\\python.exe tools\\test_people_search.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import app                                              # noqa: E402
from streamlit.testing.v1 import AppTest                 # noqa: E402


def people_page() -> AppTest:
    """开一个干净的会话并切到「👤 人物」页签。"""
    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
    at.run()
    assert not at.exception, at.exception
    seg = [s for s in at.get("segmented_control") if s.key == "main_tab"][0]
    seg.set_value("👤 人物").run()
    assert not at.exception, at.exception
    return at


def search(at: AppTest, query: str) -> None:
    q = [t for t in at.text_input if t.key == "people_q"][0]
    q.set_value(query).run()
    assert not at.exception, at.exception


def rows(at: AppTest) -> int:
    return len([t for t in at.text_input if t.key.startswith("nm_")])


def caps(at: AppTest, key: str) -> list[str]:
    return [str(c.value) for c in at.caption if key in str(c.value)]


def cluster_names() -> dict[str, int]:
    con = sqlite3.connect(f"file:{app.DB}?mode=ro", uri=True)
    try:
        return {n: c for n, c in con.execute(
            "SELECT MAX(name), COUNT(DISTINCT cluster_id) FROM faces "
            "WHERE cluster_id > 0 AND name IS NOT NULL AND name <> '' "
            "GROUP BY name") if n and n != app.UNKNOWN_PERSON}
    finally:
        con.close()


def main() -> int:
    ok = True

    # ---- 顶部指标：最新素材
    at = people_page()
    metric = {m.label: m for m in at.metric}
    latest = metric.get("最新素材")
    print("【顶部指标】")
    if latest is None:
        print("  ✗ 没有「最新素材」指标")
        ok = False
    else:
        print(f"  {'✓' if latest.value and latest.value != '—' else '✗'} "
              f"最新素材 = {latest.value}（{latest.delta}）")
        ok &= bool(latest.value and latest.value != "—")

    # ---- 搜有结果的名字
    names = cluster_names()
    if not names:
        print("  库里还没有任何人名，跳过搜索断言")
        return 0 if ok else 1
    target = max(names, key=lambda n: names[n])       # 簇数最多的那个名字

    at = people_page()
    search(at, target)
    n = rows(at)
    c = caps(at, "搜到")
    print(f"\n【按名字搜索】样本「{target}」共 {names[target]:,} 组")
    print(f"  {'✓' if n else '✗'} 本页列出 {n} 组；摘要：{c[0][:64] if c else '无'}")
    ok &= bool(n)
    print(f"  {'✓' if c and '精确叫' in c[0] else '✗'} 摘要给出了精确同名组数量")
    ok &= bool(c) and "精确叫" in c[0]

    # ---- 搜不到：要有明确提示（新实例，避免结果集缩小触发 AppTest 的 KeyError）
    at = people_page()
    search(at, "绝对不存在的名字zzz")
    infos = [str(i.value) for i in at.info]
    print(f"  {'✓' if rows(at) == 0 and any('没有名字含' in s for s in infos) else '✗'}"
          f" 搜不到时给了提示")
    ok &= rows(at) == 0 and any("没有名字含" in s for s in infos)

    # ---- 搜索生效时切分组：结果集不变，所以这条不会踩上面的坑
    at = people_page()
    search(at, target)
    grp = [s for s in at.get("segmented_control") if s.key == "people_group"][0]
    grp.set_value("不认识").run()
    assert not at.exception, at.exception
    c2 = caps(at, "搜到")
    print(f"  {'✓' if c2 and '忽略分组' in c2[0] else '✗'} "
          f"切到「不认识」组后搜索仍跨组：{c2[0][:48] if c2 else '无'}")
    ok &= bool(c2) and "忽略分组" in c2[0]

    print(f"\n{'[通过]' if ok else '[失败]'} 人物搜索 / 最新素材指标")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
