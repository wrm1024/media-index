"""验证「删除」：卡片上有按钮 → 弹窗确认 → 逻辑删除 → 列表里彻底消失 → 能恢复。

重点验五件事：
  1. 每张卡片都有 🗑 按钮（和「修改详情」一一对应）
  2. 点按钮弹出确认框，里面有「确认删除」和「取消」
  3. 确认后 load() 里查不到这条（不是只在界面上藏起来）
  4. 素材篮里被删的那条也自动移除了
  5. 侧栏「已删除」能把它选回来，load() 又有了

铁律：原文件只读。所以这里还要断言 full_path 指向的文件仍在原处——
"逻辑删除"不是说得好听，是真没碰过 NAS。

跑法：
    venv\\Scripts\\python.exe tools\\test_delete.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import sqlite3                                        # noqa: E402

import app                                            # noqa: E402
from streamlit.testing.v1 import AppTest              # noqa: E402


def count_rows():
    c = sqlite3.connect(app.DB, timeout=30)
    try:
        c.execute("PRAGMA busy_timeout=30000")
        return c.execute("SELECT COUNT(*) FROM hidden_asset").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        c.close()


def full_path_of(aid: int) -> str:
    c = sqlite3.connect(app.DB, timeout=30)
    try:
        c.execute("PRAGMA busy_timeout=30000")
        return c.execute("SELECT full_path FROM assets WHERE id=?", (aid,)).fetchone()[0]
    finally:
        c.close()


def hidden_rows() -> list[tuple]:
    c = sqlite3.connect(app.DB, timeout=30)
    try:
        c.execute("PRAGMA busy_timeout=30000")
        app.ensure_hidden_table(c)
        return c.execute(
            "SELECT asset_id, name, hidden_at FROM hidden_asset").fetchall()
    finally:
        c.close()


def clear_hidden(aid=None):
    """只删指定 id；aid 为 None 时什么都不删。

    **千万别再写成整表 DELETE**：这是用户真实数据。「已删除」是逻辑删除的
    唯一凭据，测试把它清空 = 用户删过的照片全部重新冒出来，而且列表里也没了。
    曾经这么干过，靠 tools/recover_hidden.py 从空闲页捞回来 15 条。
    """
    if aid is None:
        return count_rows()

    def _do():
        c = sqlite3.connect(app.DB, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            app.ensure_hidden_table(c)
            c.execute("DELETE FROM hidden_asset WHERE asset_id=?", (int(aid),))
            c.commit()
            return c.execute("SELECT COUNT(*) FROM hidden_asset").fetchone()[0]
        finally:
            c.close()

    return app.write_with_retry(_do)


def restore_hidden(snapshot: list[tuple]) -> int:
    """测试结束后把测试前的「已删除」原样恢复（幂等）。"""
    def _do():
        c = sqlite3.connect(app.DB, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            app.ensure_hidden_table(c)
            c.executemany(
                "INSERT OR REPLACE INTO hidden_asset(asset_id, name, hidden_at) "
                "VALUES (?,?,?)", snapshot)
            c.commit()
            return c.execute("SELECT COUNT(*) FROM hidden_asset").fetchone()[0]
        finally:
            c.close()

    return app.write_with_retry(_do)


def main():
    con = sqlite3.connect(app.DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    snap = [(r[0], r[1], r[2]) for r in hidden_rows()]   # 用户已有的删除记录
    row = con.execute("""
        SELECT id, name, full_path FROM assets
        WHERE status='ok' AND kind='photo'
          AND group_id IS NULL          -- v1.9.0：挑一张不属于 Live 组的，
                                        -- 否则删除会连带 .MOV，数量断言对不上
          AND id NOT IN (SELECT asset_id FROM hidden_asset)
        ORDER BY id LIMIT 1""").fetchone()
    con.close()
    if not row:
        sys.exit("库里没有照片，没法测")
    aid, name, full_path = row
    print(f"测试素材 id={aid}　{name}")
    print(f"           {full_path}")
    if snap:
        print(f"　（测试前已有 {len(snap)} 条「已删除」，全程保留，测完原样恢复）")

    n_before = count_rows()
    if any(r[0] == aid for r in snap):
        sys.exit(f"id={aid} 已经在「已删除」里，换一条测")
    app.load.clear()
    df0 = app.load(0)
    before = len(df0)
    print(f"删除前库内可检索素材：{before:,}")

    ok = True
    try:
        # 1) 卡片上三样东西齐了吗；顺手把所有素材塞进素材篮，
        #    这样后面点确认删除时能验证"被删的那条自动从篮里拿掉"
        at = AppTest.from_file(str(HERE / "app.py"), default_timeout=300)
        at.session_state["sel"] = set(int(i) for i in df0["id"])
        at.run()
        assert not at.exception, at.exception
        # v1.11.1 起卡片一行控件，全是单字标签：选 / 帧 / 删 / 改 / 详
        boxes = [c for c in at.checkbox if c.label == "选"]
        edits = [b for b in at.button if b.label == "改"]
        dels = [b for b in at.button if b.label == "删"]
        details = [b for b in at.button if b.label == "详"]
        print("\n【卡片按钮】")
        print(f"  {'✓' if len(edits) == len(boxes) else '✗'} 卡片 {len(boxes)} 张，"
              f"「改」{len(edits)} 个、「详」{len(details)} 个")
        print(f"  {'✓' if len(dels) == len(boxes) else '✗'} 「删」{len(dels)} 个")
        ok &= (len(edits) == len(boxes) and len(dels) == len(boxes)
               and len(details) == len(boxes))

        # 2) 点第一张卡片的「删」 → 确认框出现
        t_open = time.time()
        dels[0].click().run()
        t_open = time.time() - t_open
        btns = [b.label for b in at.button]
        print("\n【确认弹窗】")
        for k in ("确认删除", "取消"):
            hit = k in btns
            print(f"  {'✓' if hit else '✗'} 有「{k}」按钮")
            ok &= hit

        # 3) 真点「确认删除」（走的是用户实际会走的那条路）
        sel_before = len(at.session_state["sel"])
        t_del = time.time()
        [b for b in at.button if b.label == "确认删除"][0].click().run()
        t_del = time.time() - t_del
        assert not at.exception, at.exception
        print(f"  点「删」到弹窗出现 {t_open:.2f} 秒　点「确认删除」到完成 {t_del:.2f} 秒")

        con = sqlite3.connect(app.DB, timeout=30)
        con.execute("PRAGMA busy_timeout=30000")
        hidden = [r[0] for r in con.execute("SELECT asset_id FROM hidden_asset")]
        con.close()
        # 卡片是按评分排序的，点第一张 🗑 删掉的不一定是最小 id ——
        # 以「新增的那几条」为准，别拿预先挑的 id 硬比。
        # v1.9.0 起一张卡片可能代表一组：Live Photo = 照片 + .MOV，删一次
        # 会写两条（见 app.hide_asset），所以按「组」验，不写死 1。
        snap_ids = {r[0] for r in snap}
        new_ids = [i for i in hidden if i not in snap_ids]
        aid = new_ids[0] if new_ids else None
        n_new = len(new_ids)
        if not new_ids:
            print("  ✗ 点完确认没有新增已删除记录")
            ok = False
            return 1
        print(f"  ✓ 新增 {n_new} 条已删除"
              + ("（Live 照片，连同实况片段）" if n_new > 1 else ""))
        if len(hidden) != n_before + n_new:
            print(f"  ✗ 标记完应该 {n_before + n_new} 条，实际 {len(hidden)} 条"
                  f"（原有记录被动了？）")
            ok = False
        print(f"  {'✓' if len(hidden) == n_before + n_new else '✗'} 已有的 {len(snap)} 条"
              f"「已删除」没被影响")

        app.load.clear()
        df = app.load(0)
        gone = aid not in set(df["id"])
        print(f"\n【逻辑删除】（实际删掉的是 id={aid}）")
        print(f"  {'✓' if gone else '✗'} load() 里查不到它"
              f"（剩余 {len(df):,} 条，少了 {before - len(df)} 条）")
        ok &= gone

        src = Path(full_path_of(aid))
        print(f"  {'✓' if src.exists() else '✗'} 原文件还在 NAS 上：{src}")
        ok &= src.exists()

        # 4) 素材篮里也不该留着它（弹窗里顺手清掉的）。
        #    篮子装的是 df 的 id，被折叠的 .MOV 本来就不在里面，所以数量只减 1。
        sel_now = at.session_state["sel"]
        still = aid in set(int(i) for i in sel_now)
        print("\n【素材篮】")
        print(f"  {'✓' if not still else '✗'} 删除后已从素材篮移除"
              f"（{sel_before} → {len(sel_now)}）")
        ok &= not still and len(sel_now) == sel_before - 1

        # 5) 侧栏「已删除」里能看见，并且能恢复
        app.load_hidden.clear()
        hid = app.load_hidden(0)
        hit = aid in set(hid["asset_id"])
        print("\n【已删除列表 / 恢复】")
        print(f"  {'✓' if hit else '✗'} 侧栏列表里能看到它（共 {len(hid)} 条）")
        ok &= hit

        n = app.unhide_assets([aid])
        app.load.clear()
        df2 = app.load(0)
        back = aid in set(df2["id"])
        print(f"  {'✓' if n == n_new and back else '✗'} "
              f"恢复 {n} 条（这一组共 {n_new} 条），load() 里又出现了：{back}")
        ok &= n == n_new and back
    finally:
        # 撤掉本次测试新造的所有记录，再把测试开始前的原样写回（幂等）。
        extra = {r[0] for r in hidden_rows()} - {r[0] for r in snap}
        for i in extra:
            clear_hidden(i)
        left = restore_hidden(snap)
        same = {tuple(r) for r in snap} <= {tuple(r) for r in hidden_rows()}
        print(f"\n  {'✓' if same else '✗'} 已还原到测试前状态："
              f"「已删除」共 {left} 条（测试前 {len(snap)} 条）")
        if not same:
            ok = False

    print(f"\n{'[通过]' if ok else '[失败]'} 删除链路")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
