"""验证「人物」这一整条链路：命名 → 存库 → 按人名筛照片。

这是需求 (6) 的验收标准。光看页签在不在没有意义，
用户真正要的是"我填了名字，之后能按人名搜出这个人的照片"。

    venv\\Scripts\\python.exe tools\\test_people.py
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


def cards(at) -> int:
    """指标卡第一个就是"命中条数"，形如 28,221。"""
    for m in at.metric:
        v = m.value.replace(",", "")
        if v.isdigit():
            return int(v)
    return -1


def main():
    con = sqlite3.connect(app.DB, timeout=30)
    row = con.execute("""
        SELECT cluster_id, COUNT(*) n, COUNT(DISTINCT asset_id) na
        FROM faces WHERE cluster_id > 0
        GROUP BY cluster_id ORDER BY n DESC LIMIT 1""").fetchone()
    if not row:
        sys.exit("还没有聚类结果，先跑 tools/cluster_faces.py")
    cid, n, na = row
    print(f"用最大的簇做测试：人 {cid}，{n} 张脸 / {na} 个素材")

    at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
    at.run()
    assert not at.exception, at.exception
    # 页签条已从 st.tabs 换成 segmented_control（tabs 会执行所有页签内容，
    # 150 张卡片整页重绘 5 秒）。先切到「人物」页签，输入框才会渲染出来。
    seg = [s for s in at.get("segmented_control") if s.key == "main_tab"]
    assert seg, "没找到页签条"
    labels = [str(o) for o in seg[0].options]
    print("页签：", labels)
    assert any("人物" in l for l in labels), "有聚类结果但没显示人物页签"
    # AppTest 把 options 里的 emoji 去掉了，但 set_value 要传原始值（带 emoji）
    raw = [o for o in ("👤 人物", "人物")][0]
    seg[0].set_value(raw).run()
    assert not at.exception, at.exception

    before = cards(at)

    # 1) 命名
    ti = [t for t in at.text_input if t.key == f"nm_{cid}"]
    assert ti, f"人物页签里没找到 nm_{cid} 输入框"
    ti[0].set_value(TEST_NAME)
    submit = [b for b in at.button if "保存名字" in (b.label or "")]
    assert submit, "没找到保存按钮"
    submit[0].click().run()
    assert not at.exception, at.exception

    saved = con.execute("SELECT COUNT(*) FROM faces WHERE cluster_id=? AND name=?",
                        (cid, TEST_NAME)).fetchone()[0]
    print(f"  {'✓' if saved == n else '✗'} 名字写库：{saved}/{n} 张脸有了名字")
    assert saved == n, "保存后库里名字数量不对"

    # 2) 左侧「人物」筛选出现，并按名字搜
    #    整段包 try/finally：断言一失败也要把测试名字清掉，不能留假数据在库里
    try:
        who = [m for m in at.multiselect if m.label == "按人名筛选"]
        if not who:
            sys.exit("侧栏没有「按人名筛选」多选")
        # options 是 format_func 处理过的显示值，形如「测试甲（494）」，不能整串相等比较
        opts = [str(o) for o in who[0].options]
        hit = any(o.startswith(TEST_NAME) for o in opts)
        print(f"  {'✓' if hit else '✗'} 侧栏人物列表含「{TEST_NAME}」：{opts[:6]}"
              f"{' …' if len(opts) > 6 else ''}")
        assert hit

        who[0].set_value([TEST_NAME]).run()
        assert not at.exception, at.exception
        after = cards(at)
        print(f"  {'✓' if 0 < after < before else '✗'} 按人名筛：{before:,} → {after:,}")
        # 差个一两张是正常的：侧栏还有默认的画质门槛、只看有 GPS 之类的条件，
        # 这个人的个别照片可能正好被那些条件挡掉。要求"筛完只剩这个人的素材"而不是
        # 要求数字完全相等，才是真正想验证的东西。
        assert abs(after - na) <= 3, f"应该大约剩下这个人的 {na} 个素材，实际 {after}"
    finally:
        # 收尾：把测试名字清掉，别把假数据留在库里。
        # 清理本身也要重试：后台描述任务在跑时 WAL 会抢排他锁，
        # busy_timeout 那时不管用，不重试就会留一堆假名字在库里。
        for attempt in range(8):
            try:
                con.execute("UPDATE faces SET name=NULL WHERE cluster_id=?", (cid,))
                con.commit()
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == 7:
                    raise
                time.sleep(0.6 * (attempt + 1))
        left = con.execute("SELECT COUNT(*) FROM faces WHERE name IS NOT NULL").fetchone()[0]
        print(f"  ✓ 已清理测试数据，库里剩余已命名脸 {left} 张")
        con.close()
    print("\n[通过] 人物识别链路：命名 → 存库 → 按人名筛选")


if __name__ == "__main__":
    main()
