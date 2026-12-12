"""验证「修改详情」：弹窗字段 → 只写改动项 → 列表里真的变了。

重点验四件事：
  1. 弹窗里四个输入框都在（位置/经纬度/人物/描述）
  2. 只填了哪些就只写哪些，没填的字段在库里保持原样
  3. 保存后 load() 出来的是新值（说明覆盖逻辑生效，不是写了个没人读的表）
  4. 全部留空 / 值没变 → 什么都不写（不会把当前值固化死）

跑法：
    venv\\Scripts\\python.exe tools\\test_edit.py
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import sqlite3                                        # noqa: E402

import app                                            # noqa: E402
from streamlit.testing.v1 import AppTest              # noqa: E402

TEST_LABEL = "测试地名甲"
TEST_CAPTION = "测试描述：一只猫趴在窗台上"
TEST_FACES = "测试人物乙"


def main():
    con = sqlite3.connect(app.DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    # 找一条有 GPS 的照片，这样能验证「只改地名、坐标不该被动」
    row = con.execute("""
        SELECT id, gps_lat, gps_lon FROM assets
        WHERE status='ok' AND kind='photo' AND gps_lat IS NOT NULL
        ORDER BY id LIMIT 1""").fetchone()
    if not row:
        sys.exit("库里没有带 GPS 的照片，没法测")
    aid, lat0, lon0 = row
    print(f"测试素材 id={aid}，原坐标 {lat0:.5f}, {lon0:.5f}")

    app.ensure_manual_table(con)

    def _clear():
        c = sqlite3.connect(app.DB, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("DELETE FROM manual_edit WHERE asset_id=?", (aid,))
            c.commit()
        finally:
            c.close()

    app.write_with_retry(_clear)     # 后台在写库，可能撞上 checkpoint，重试几次
    con.close()

    ok = True
    try:
        # 1) 弹窗字段：把 edit_id 塞进 session_state，dialog 就会渲染
        at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
        at.session_state["edit_id"] = aid
        at.run()
        assert not at.exception, at.exception
        labels = [t.label for t in at.text_input] + [t.label for t in at.text_area]
        need = ["位置（只填地名，省市会自动丢掉）", "人物", "中文描述"]
        print("\n【弹窗字段】")
        for k in need:
            hit = k in labels
            print(f"  {'✓' if hit else '✗'} {k}")
            ok &= hit
        nums = [n.label for n in at.number_input]
        for k in ("纬度", "经度"):
            hit = k in nums
            print(f"  {'✓' if hit else '✗'} {k}")
            ok &= hit

        # 2) 只改了三项，坐标没动
        changes = app.save_manual(aid, {"label": TEST_LABEL, "gps_lat": lat0,
                                        "gps_lon": lon0, "face_names": TEST_FACES,
                                        "caption": TEST_CAPTION})
        print("\n【只写改动项】")
        want = {"label", "face_names", "caption"}
        print(f"  {'✓' if set(changes) == want else '✗'} 实际写入：{sorted(changes)}"
              f"（期望 {sorted(want)}，坐标与旧值相同不该被记）")
        ok &= set(changes) == want

        # 3) load() 出来必须是新值
        #    load 是 st.cache_data 的，前面 AppTest 已经用同样的参数算过一次，
        #    不清缓存这里就会读到旧结果（表现为"改了没生效"，其实是缓存）。
        app.load.clear()
        df = app.load(0)
        r = df[df["id"] == aid].iloc[0]
        print("\n【读回来（load 的覆盖逻辑）】")
        for col, want_v in (("label", TEST_LABEL), ("caption", TEST_CAPTION),
                            ("face_names", TEST_FACES)):
            got = r[col]
            hit = str(got) == want_v
            print(f"  {'✓' if hit else '✗'} {col} = {got!r}")
            ok &= hit
        same_gps = abs(float(r["gps_lat"]) - float(lat0)) < 1e-6
        print(f"  {'✓' if same_gps else '✗'} 坐标没被改：{r['gps_lat']:.5f}")
        ok &= same_gps

        # 4) 值没变 → 一条都不写
        again = app.save_manual(aid, {"label": TEST_LABEL, "caption": TEST_CAPTION,
                                      "face_names": TEST_FACES})
        print("\n【重复保存】")
        print(f"  {'✓' if not again else '✗'} 没有改动时返回空：{again}")
        ok &= not again

        # 5) 空值不写（模拟"只改了描述，其他留空"）
        only = app.save_manual(aid, {"label": "", "face_names": "",
                                     "caption": TEST_CAPTION + "（改）"})
        print("\n【留空不改】")
        print(f"  {'✓' if list(only) == ['caption'] else '✗'} 只更新描述：{list(only)}")
        ok &= list(only) == ["caption"]

        # 6) 侧栏人物列表能出现手填的名字
        people, _, _ = app.face_people(app.data_ver())
        hit = TEST_FACES in people
        print("\n【侧栏人物】")
        print(f"  {'✓' if hit else '✗'} 手填的「{TEST_FACES}」进了筛选列表"
              f"（当前值 {people.get(TEST_FACES)}）")
        ok &= hit
    finally:
        def _cleanup():
            c = sqlite3.connect(app.DB, timeout=30)
            try:
                c.execute("PRAGMA busy_timeout=30000")
                c.execute("DELETE FROM manual_edit WHERE asset_id=?", (aid,))
                c.commit()
                return c.execute("SELECT COUNT(*) FROM manual_edit").fetchone()[0]
            finally:
                c.close()

        left = app.write_with_retry(_cleanup)
        print(f"\n  ✓ 已清理测试数据，库里剩余手工修改 {left} 条")

    print(f"\n{'[通过]' if ok else '[失败]'} 修改详情链路")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
