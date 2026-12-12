"""验证「人物」整条链路：打标（已打标 / 不认识）→ 存库 → 按人名或按组筛照片。

    venv\\Scripts\\python.exe tools\\test_people.py

覆盖三件事：
  1. 填名字 → faces.name 写库 → 左侧按人名能筛到；
  2. 勾「⛔ 不认识」→ name 变哨兵值「不认识」→ 不再出现在人名列表里；
  3. 三个分组选项（已打标 / 未打标 / 不认识）都能单独筛，且计数对得上。

测试会改真实库里的一个簇，跑完（含断言失败）一定清回 NULL。
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import app  # noqa: E402  复用同一个门牌号（DB 路径）

from streamlit.testing.v1 import AppTest  # noqa: E402

TEST_NAME = "测试甲"
WHO_LABEL = "按人物 / 打标状态筛选"


def cards(at) -> int:
    """指标卡第一个就是"命中条数"，形如 28,221。"""
    for m in at.metric:
        v = m.value.replace(",", "")
        if v.isdigit():
            return int(v)
    return -1


def panel(at):
    """切到「👤 人物」页签（segmented_control 的 options 会去掉 emoji）。"""
    seg = [s for s in at.get("segmented_control") if s.key == "main_tab"]
    assert seg, "没找到页签条"
    labels = [str(o) for o in seg[0].options]
    assert any("人物" in l for l in labels), "有聚类结果但没显示人物页签"
    seg[0].set_value("👤 人物").run()
    assert not at.exception, at.exception


def set_group(at, name: str):
    sc = [s for s in at.get("segmented_control") if s.key == "people_group"]
    assert sc, "人物页没有分组切换控件"
    sc[0].set_value(name).run()
    assert not at.exception, at.exception


def save(at):
    submit = [b for b in at.button if "保存打标" in (b.label or "")]
    assert submit, "没找到「保存打标」按钮"
    submit[0].click().run()
    assert not at.exception, at.exception


def cleanup(con, cid: int):
    """把测试簇清回未打标。WAL 被后台任务抢锁时要重试，否则库里留假名字。"""
    for attempt in range(8):
        try:
            con.execute("UPDATE faces SET name=NULL WHERE cluster_id=?", (cid,))
            con.commit()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or attempt == 7:
                raise
            time.sleep(0.6 * (attempt + 1))


def main():
    con = sqlite3.connect(app.DB, timeout=30)
    # 用「最大的未打标簇」做测试：人物页默认就停在待打标组，第一页第一个就是它。
    # 判定必须和 app.face_clusters 一致 —— 那边用 MAX(name) 当整簇的名字，
    # 所以只要簇里有任何一张脸被标过（含「不认识」），这组就不算未打标。
    row = con.execute("""
        SELECT cluster_id, COUNT(*) n, COUNT(DISTINCT asset_id) na
        FROM faces WHERE cluster_id > 0
        GROUP BY cluster_id HAVING MAX(name) IS NULL
        ORDER BY n DESC LIMIT 1""").fetchone()
    if not row:
        sys.exit("没有待打标的簇，这个测试没得测（可能全打完了）")
    cid, n, na = row
    print(f"用最大的未打标簇做测试：人 {cid}，{n} 张脸 / {na} 个素材")

    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
    at.run()
    assert not at.exception, at.exception
    before = cards(at)
    panel(at)

    try:
        # 1) 填名字 → 已打标
        ti = [t for t in at.text_input if t.key == f"nm_{cid}"]
        if not ti:
            print("  调试：seg=", [(s.key, s.value) for s in at.get("segmented_control")])
            print("  调试：text_input keys=", [t.key for t in at.text_input][:12])
            print("  调试：info=", [i.value[:60] for i in at.info][:3])
        assert ti, f"待打标页第一页里没找到 nm_{cid} 输入框"
        ti[0].set_value(TEST_NAME)
        save(at)

        saved = con.execute(
            "SELECT COUNT(*) FROM faces WHERE cluster_id=? AND name=?",
            (cid, TEST_NAME)).fetchone()[0]
        print(f"  {'✓' if saved == n else '✗'} 名字写库：{saved}/{n} 张脸有了名字")
        assert saved == n, "保存后库里名字数量不对"

        who = [m for m in at.multiselect if m.label == WHO_LABEL]
        assert who, f"侧栏没有「{WHO_LABEL}」多选"
        opts = [str(o) for o in who[0].options]
        assert any(o.startswith(TEST_NAME) for o in opts), f"人名列表里没有 {TEST_NAME}"
        assert any(o.startswith(app.GROUP_NAMED) for o in opts), "缺少「已打标」分组选项"
        assert any(o.startswith(app.GROUP_UNNAMED) for o in opts), "缺少「未打标」分组选项"
        print(f"  ✓ 侧栏选项含人名与三个分组：{opts[:3]} … {opts[-2:]}")

        # 按人名筛
        who[0].set_value([TEST_NAME]).run()
        assert not at.exception, at.exception
        after = cards(at)
        print(f"  {'✓' if 0 < after < before else '✗'} 按人名筛：{before:,} → {after:,}")
        # 差一两张正常：默认门槛/类型等条件可能挡掉个别素材
        assert abs(after - na) <= 3, f"应该大约剩下 {na} 个素材，实际 {after}"

        # 2) 勾「不认识」
        # 已打标组有 900 多组，直接翻页找不到刚命名的那个：用搜索框定位，
        # 顺便验证「按名字搜索」这条捷径（这就是为了不再一页页翻）。
        set_group(at, "已打标")
        q = [t for t in at.text_input if t.key == "people_q"]
        assert q, "人物页没有「按名字搜索」输入框"
        q[0].set_value(TEST_NAME).run()
        assert not at.exception, at.exception
        ck = [c for c in at.checkbox if c.key == f"unk_{cid}"]
        assert ck, f"搜索「{TEST_NAME}」后仍没找到 unk_{cid} 勾选框"
        unk_before = con.execute(          # 标记之前库里已有多少「不认识」素材
            "SELECT COUNT(DISTINCT asset_id) FROM faces WHERE name=?",
            (app.UNKNOWN_PERSON,)).fetchone()[0]
        ck[0].set_value(True)
        save(at)
        n_unk = con.execute("SELECT COUNT(*) FROM faces WHERE cluster_id=? AND name=?",
                            (cid, app.UNKNOWN_PERSON)).fetchone()[0]
        print(f"  {'✓' if n_unk == n else '✗'} 标不认识：{n_unk}/{n} 张脸写库")
        assert n_unk == n, "勾了不认识却没写进库"

        who = [m for m in at.multiselect if m.label == WHO_LABEL]
        opts = [str(o) for o in who[0].options]
        assert not any(o.startswith(TEST_NAME) for o in opts), \
            "标了不认识，人名列表里还有它"
        unk_opt = [o for o in opts if o.startswith(app.GROUP_UNKNOWN)]
        assert unk_opt, "缺少「不认识」分组选项"
        print(f"  ✓ 不认识已从人名列表移除，分组选项：{unk_opt[0]}")

        # 按分组筛「不认识」：命中数 = 原有的不认识素材 + 这个簇的 na 个
        # （库里可能早就有别的「不认识」，所以不能直接断言等于 na；
        #  两个集合还可能重叠——同一张照片里另有一张脸早标过不认识）
        who[0].set_value([app.GROUP_UNKNOWN]).run()
        assert not at.exception, at.exception
        got = cards(at)
        ok_unk = na <= got <= unk_before + na + 3
        print(f"  {'✓' if ok_unk else '✗'} 按「不认识」组筛：{got:,}"
              f"（原有 {unk_before:,} + 本簇最多 {na:,}）")
        assert ok_unk, "按不认识分组筛出来的数量不对"

        # 3) 「未打标」组还能筛（把测试簇摘掉后，其余未打标脸照旧在里面）
        who = [m for m in at.multiselect if m.label == WHO_LABEL]
        who[0].set_value([app.GROUP_UNNAMED]).run()
        assert not at.exception, at.exception
        got_todo = cards(at)
        print(f"  ✓ 按「未打标」组筛：{got_todo:,} 个素材")
        assert got_todo > 0, "未打标组筛不出东西"
    finally:
        cleanup(con, cid)
        left = con.execute("SELECT COUNT(*) FROM faces WHERE name IS NOT NULL").fetchone()[0]
        print(f"  ✓ 已清理测试数据，库里剩余已打标脸 {left} 张")
        con.close()
    print("\n[通过] 人物打标链路：已打标 / 不认识 → 存库 → 按人名与按组筛选")


if __name__ == "__main__":
    main()
