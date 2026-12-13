# -*- coding: utf-8 -*-
"""Live Photo 折叠（fold_live）与同组联动的自测。

    venv\\Scripts\\python.exe tools\\test_live_fold.py

背景（v1.9.0）：
    Live Photo 在库里是两条资产——照片 + 前后各 1.5 秒的 .MOV，共用
    `group_id = lp_<照片id>`。以前两条各出一张卡片，画面还一样。
    fold_live 把 MOV 并进照片行，一张 Live Photo 只出一张卡片。

折叠之后「一张卡片 = 一组文件」，所以删除/恢复/复制都必须按组联动，
只处理半组会留下「孤儿片段」：卡片还在、点开只有 2 秒视频、照片没了。

本测试用**临时库**，不碰 D:\\media-index\\index.db。
断言分四组：折叠 / 删除恢复 / 复制 / 导出列。
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import app  # noqa: E402

results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = ""):
    results.append((bool(ok), name))
    print(f"{'✅' if ok else '❌'} {name}" + (f"　{detail}" if detail else ""))


def make_df(rows) -> pd.DataFrame:
    """最小列集：fold_live 只读这五列。"""
    return pd.DataFrame(rows, columns=["id", "kind", "group_id", "bytes", "duration"])


def make_db(path: Path, rows):
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE assets (
        id INTEGER PRIMARY KEY, name TEXT, full_path TEXT, kind TEXT,
        group_id TEXT, status TEXT)""")
    con.executemany("INSERT INTO assets VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def test_fold():
    print("— 1. fold_live 折叠 —")

    df = make_df([
        (1, "photo", "lp_1", 4_000_000, None),
        (2, "live", "lp_1", 3_000_000, 3.2),
        (3, "video", None, 90_000_000, 44.0),
    ])
    out = app.fold_live(df)
    check(len(out) == 2, "照片+MOV 合成一行（3 → 2）", f"实际 {len(out)} 行")
    r = out[out["id"] == 1].iloc[0]
    check(int(r["live_n"]) == 1 and int(r["live_id"]) == 2,
          "live_n / live_id 指向配对的 MOV",
          f"live_n={r['live_n']} live_id={r['live_id']}")
    check(abs(float(r["live_sec"]) - 3.2) < 1e-6, "时长并入照片行", f"{r['live_sec']}")
    check(abs(float(r["live_mb"]) - 3_000_000 / 1024 / 1024) < 1e-6, "体积并入照片行")
    check(not (out["kind"] == "live").any(), "MOV 行已消失")
    check(int((out["kind"] == "video").sum()) == 1, "视频不受影响")

    # 孤儿：配对照片不在 df（已删 / 不在库）
    df = make_df([
        (1, "photo", "lp_1", 4_000_000, None),
        (9, "live", "lp_99", 3_000_000, 2.0),
    ])
    out = app.fold_live(df)
    check(len(out) == 2 and (out["kind"] == "live").sum() == 1,
          "孤儿 MOV 保留（配对照片不在 df）", f"{len(out)} 行")
    check(int(out[out["kind"] == "live"].iloc[0]["live_n"]) == 0,
          "孤儿行的 live_n 是 0（渲染时据此标「原片已删」）")

    # group_id 畸形
    df = make_df([(5, "live", "weird_id", 1_000_000, 2.0)])
    out = app.fold_live(df)
    check(len(out) == 1, "group_id 不合规的 MOV 保留")

    # 同组多段（现实中不该有，但要健壮）
    df = make_df([
        (1, "photo", "lp_1", 4_000_000, None),
        (2, "live", "lp_1", 1_000_000, 1.5),
        (3, "live", "lp_1", 2_000_000, 2.5),
    ])
    out = app.fold_live(df)
    r = out.iloc[0]
    check(len(out) == 1 and int(r["live_n"]) == 2 and abs(float(r["live_sec"]) - 4.0) < 1e-6,
          "同组多段合并计数与时长",
          f"live_n={r['live_n']} sec={r['live_sec']}")

    # 空表 / 没有 live
    empty = pd.DataFrame(columns=["id", "kind", "group_id", "bytes", "duration"])
    out = app.fold_live(empty)
    check(len(out) == 0 and {"live_n", "live_id", "live_sec", "live_mb"} <= set(out.columns),
          "空表也补出四个 live_ 列")
    out = app.fold_live(make_df([(1, "photo", None, 1, None)]))
    check(int(out.iloc[0]["live_n"]) == 0, "从没有 live 的库也补列")


def test_hide_unhide(tmp: Path):
    print("\n— 2. 删除 / 恢复按组联动 —")
    db = tmp / "t.db"
    make_db(db, [
        (100, "IMG_1.HEIC", r"\\nas\a\IMG_1.HEIC", "photo", "lp_100", "ok"),
        (101, "IMG_1.MOV", r"\\nas\a\IMG_1.MOV", "live", "lp_100", "ok"),
        (200, "IMG_2.JPG", r"\\nas\a\IMG_2.JPG", "photo", None, "ok"),
    ])
    old = app.DB
    app.DB = db
    try:
        got = app.hide_asset(100)
        ids = {i for i, _ in got}
        check(ids == {100, 101}, "删 Live 照片时 MOV 一起删", f"{sorted(ids)}")
        con = sqlite3.connect(db)
        h1 = {r[0] for r in con.execute("SELECT asset_id FROM hidden_asset")}
        con.close()
        check(h1 == {100, 101}, "hidden_asset 里是两条", f"{sorted(h1)}")

        got = app.hide_asset(101)
        con = sqlite3.connect(db)
        h2 = {r[0] for r in con.execute("SELECT asset_id FROM hidden_asset")}
        con.close()
        check(h2 == {100, 101} and len(got) == 2,
              "直接删 MOV 也会带上照片（幂等）", f"{sorted(h2)}")

        got = app.hide_asset(200)
        check({i for i, _ in got} == {200}, "普通照片只删自己", f"{got}")

        n = app.unhide_assets([100])
        con = sqlite3.connect(db)
        h3 = {r[0] for r in con.execute("SELECT asset_id FROM hidden_asset")}
        con.close()
        check(h3 == {200}, "恢复照片时 MOV 一起回来", f"剩 {sorted(h3)}")
        check(n == 2, "返回值包含联动的片段数", f"n={n}")
    finally:
        app.DB = old


def test_extras_copy(tmp: Path):
    print("\n— 3. 复制带上实况片段 —")
    db = tmp / "c.db"
    src = tmp / "src"
    src.mkdir()
    (src / "P.JPG").write_bytes(b"photo-bytes-1234")
    (src / "P.MOV").write_bytes(b"movie-bytes-5678")
    (src / "S.JPG").write_bytes(b"solo-bytes")
    make_db(db, [
        (1, "P.JPG", str(src / "P.JPG"), "photo", "lp_1", "ok"),
        (2, "P.MOV", str(src / "P.MOV"), "live", "lp_1", "ok"),
        (3, "S.JPG", str(src / "S.JPG"), "photo", None, "ok"),
    ])
    old = app.DB
    app.DB = db
    try:
        ex = app.live_extras([1, 3])
        check(set(ex) == {1} and len(ex[1]) == 1,
              "live_extras 只给成组的照片配片段", f"{ {k: len(v) for k, v in ex.items()} }")
        check(Path(ex[1][0][0]).name == "P.MOV", "片段路径正确")

        df = pd.DataFrame([{"id": 1, "name": "P.JPG",
                            "full_path": str(src / "P.JPG")}])
        dest = tmp / "out"
        ok, skipped, failed = app.copy_files(df, dest, None, ex)
        names = sorted(Path(p).name for p in ok)
        check(names == ["P.JPG", "P.MOV"], "照片和片段都拷过去", f"{names}")
        check(not failed, "没有失败项")

        ok2, skipped2, failed2 = app.copy_files(df, dest, None, ex)
        check(not ok2 and len(skipped2) == 2,
              "重复复制全部跳过（不堆 _1 副本）", f"ok={len(ok2)} skip={len(skipped2)}")

        df3 = pd.DataFrame([{"id": 3, "name": "S.JPG",
                             "full_path": str(src / "S.JPG")}])
        ok3, _, _ = app.copy_files(df3, dest, None, ex)
        check([Path(p).name for p in ok3] == ["S.JPG"], "不在组里的照片只拷自己")
    finally:
        app.DB = old


def test_export():
    print("\n— 4. 导出列 —")
    df = make_df([(1, "photo", "lp_1", 1, None)])
    df["live_n"], df["live_sec"], df["live_mb"] = 1, 3.234, 2.345
    out = app.export_cols(df)
    for c in ("实况片段数", "实况时长秒", "实况大小MB"):
        check(c in out.columns, f"导出含「{c}」")
    check(float(out.iloc[0]["实况时长秒"]) == 3.23, "实况时长四舍五入到两位")


def main() -> int:
    test_fold()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_hide_unhide(tmp)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_extras_copy(tmp)
    test_export()

    bad = [n for ok, n in results if not ok]
    print()
    print(f"{len(results) - len(bad)}/{len(results)} 通过")
    if bad:
        print("失败：" + "；".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
