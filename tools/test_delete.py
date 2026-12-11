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


def clear_hidden(aid=None):
    def _do():
        c = sqlite3.connect(app.DB, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            app.ensure_hidden_table(c)
            if aid is None:
                c.execute("DELETE FROM hidden_asset")
            else:
                c.execute("DELETE FROM hidden_asset WHERE asset_id=?", (aid,))
            c.commit()
            return c.execute("SELECT COUNT(*) FROM hidden_asset").fetchone()[0]
        finally:
            c.close()

    return app.write_with_retry(_do)


def main():
    con = sqlite3.connect(app.DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    row = con.execute("""
        SELECT id, name, full_path FROM assets
        WHERE status='ok' AND kind='photo'
        ORDER BY id LIMIT 1""").fetchone()
    con.close()
    if not row:
        sys.exit("库里没有照片，没法测")
    aid, name, full_path = row
    print(f"测试素材 id={aid}　{name}")
    print(f"           {full_path}")

    clear_hidden()          # 上次跑挂了可能留残留
    if count_rows() != 0:
        sys.exit("清不掉 hidden_asset 里的残留，先手动处理再跑测试")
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
        boxes = [c for c in at.checkbox if c.label == "选入素材篮"]
        edits = [b for b in at.button if b.label == "✏️"]
        dels = [b for b in at.button if b.label == "🗑"]
        print("\n【卡片按钮】")
        print(f"  {'✓' if len(edits) == len(boxes) else '✗'} 卡片 {len(boxes)} 张，"
              f"✏️ 修改 {len(edits)} 个")
        print(f"  {'✓' if len(dels) == len(boxes) else '✗'} 🗑 删除 {len(dels)} 个")
        ok &= len(edits) == len(boxes) and len(dels) == len(boxes)

        # 2) 点第一张卡片的 🗑 → 确认框出现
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
        print(f"  点 🗑 到弹窗出现 {t_open:.2f} 秒　点「确认删除」到完成 {t_del:.2f} 秒")

        con = sqlite3.connect(app.DB, timeout=30)
        con.execute("PRAGMA busy_timeout=30000")
        hidden = [r[0] for r in con.execute("SELECT asset_id FROM hidden_asset")]
        con.close()
        if len(hidden) != 1:
            print(f"  ✗ 应该刚好标记 1 条，实际 {len(hidden)} 条")
            ok = False
        aid = hidden[0]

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

        # 4) 素材篮里也不该留着它（弹窗里顺手清掉的）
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
        print(f"  {'✓' if n == 1 and back else '✗'} 恢复 {n} 条，load() 里又出现了：{back}")
        ok &= n == 1 and back
    finally:
        left = clear_hidden()
        print(f"\n  ✓ 已清理测试数据，库里剩余已删除 {left} 条")

    print(f"\n{'[通过]' if ok else '[失败]'} 删除链路")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
