"""
验证「复制素材到本机目录 + 导出 CSV 详情」这条链路。

界面里点按钮没法写断言，所以复制逻辑（app.copy_files）和 Streamlit 分开，
这里直接拿真实文件跑一遍：复制、重复复制是否跳过、CSV 内容对不对。

用法：
    venv\\Scripts\\python.exe tools\\test_copy.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import app                                     # noqa: E402


def pick_samples(limit=3, max_mb=6):
    con = sqlite3.connect(HERE / "index.db")
    rows = list(con.execute("""
        SELECT a.id, a.name, a.full_path, a.bytes, a.ext, a.width, a.height,
               a.taken_at, a.gps_lat, a.gps_lon, a.kind, a.duration, a.vcodec,
               a.pix_fmt, a.camera_model, s.exposure_score, s.sharpness_score,
               s.composition_score, s.vertical_score, s.total_score, c.caption
        FROM assets a
        LEFT JOIN scores s ON s.asset_id = a.id
        LEFT JOIN captions c ON c.asset_id = a.id
        WHERE a.status='ok' AND a.kind <> 'live' AND a.bytes < ? AND a.gps_lat IS NOT NULL
        ORDER BY a.bytes DESC LIMIT ?
    """, (max_mb * 1024 * 1024, limit)))
    geo = pd.read_sql_query("SELECT lat_r, lon_r, label, prov FROM geo", con)
    con.close()
    cols = ["id", "name", "full_path", "bytes", "ext", "width", "height", "taken_at",
            "gps_lat", "gps_lon", "kind", "duration", "vcodec", "pix_fmt",
            "camera_model", "exposure_score", "sharpness_score", "composition_score",
            "vertical_score", "total_score", "caption"]
    df = pd.DataFrame(rows, columns=cols)
    df["size_mb"] = df["bytes"] / 1024 / 1024
    df["lat_r"] = df["gps_lat"].round(2)
    df["lon_r"] = df["gps_lon"].round(2)
    df = df.merge(geo, on=["lat_r", "lon_r"], how="left")
    df["res"] = (df["width"].fillna(0).astype("int64").astype(str) + "x"
                 + df["height"].fillna(0).astype("int64").astype(str))
    return df


def main():
    df = pick_samples()
    if df.empty:
        sys.exit("没挑到样本（库里没有带 GPS 的小文件）")
    print(f"样本 {len(df)} 个：")
    for _, r in df.iterrows():
        print(f"  {r['size_mb']:.1f} MB  {r['label']}  {r['name']}")

    with tempfile.TemporaryDirectory(prefix="copytest_") as td:
        dest = Path(td) / "选片测试"
        print(f"\n目标目录：{dest}")

        ok, skipped, failed = app.copy_files(df, dest)
        print(f"\n第一次复制：成功 {len(ok)} / 跳过 {len(skipped)} / 失败 {len(failed)}")
        for p, err in failed:
            print("   失败：", p, err)
        assert len(ok) == len(df), "应该全部复制成功"
        for _, r in df.iterrows():
            t = dest / r["name"]
            assert t.exists(), f"目标文件不存在：{t}"
            assert t.stat().st_size == r["bytes"], f"大小不一致：{t}"
        print("   ✓ 文件存在且大小与源一致")

        # 再跑一次：同一批文件应该全被识别成"已存在"，不产生副本
        ok2, skip2, fail2 = app.copy_files(df, dest)
        print(f"\n第二次复制（模拟重复点按钮）：成功 {len(ok2)} / 跳过 {len(skip2)} / "
              f"失败 {len(fail2)}")
        assert len(ok2) == 0 and len(skip2) == len(df), "重复复制没有正确跳过"
        n_files = len(list(dest.iterdir()))
        assert n_files == len(df), f"目录里应该只有 {len(df)} 个文件，实际 {n_files}"
        print("   ✓ 没有产生重复副本")

        # 同名但内容不同的文件：不能覆盖，要加 _1 后缀
        fake = df.iloc[[0]].copy()
        (dest / fake.iloc[0]["name"]).write_bytes(b"x" * 10)
        ok3, skip3, fail3 = app.copy_files(fake, dest)
        stem = Path(fake.iloc[0]["name"]).stem
        assert any(f"{stem}_1" in p for p in ok3), "同名不同内容应加 _1 后缀"
        print("   ✓ 同名不同内容时加 _1 后缀，没有覆盖原文件")

        # CSV 详情
        out = app.export_cols(df)
        csv_path = dest / "选片详情.csv"
        out.to_csv(csv_path, index=False, encoding="utf-8-sig")
        back = pd.read_csv(csv_path, encoding="utf-8-sig")
        print(f"\nCSV：{len(back)} 行 × {len(back.columns)} 列")
        print("  列名：" + " | ".join(back.columns))
        assert "文件路径" in back.columns and "GPS地点" in back.columns
        assert back["文件路径"].iloc[0] == df.iloc[0]["full_path"]
        print("  ✓ 路径与地点列正确")
        print("\nCSV 第一行内容：")
        for k, v in back.iloc[0].items():
            print(f"   {k}: {v}")

    print("\n[通过] 复制 / 去重 / 不覆盖 / CSV 四项全部正常")


if __name__ == "__main__":
    main()
