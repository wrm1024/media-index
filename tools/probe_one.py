"""只读探针：查单个素材在库里的记录与已生成产物（缩略图/预览帧/人脸帧/评分）。"""
import argparse
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("name", help="文件名或路径片段")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT * FROM assets WHERE full_path LIKE ?", (f"%{args.name}%",)
    ).fetchall()
    print(f"命中 {len(rows)} 条：{args.name}")
    for r in rows:
        d = dict(r)
        aid = d["id"]
        print("-" * 60)
        for k in ("id", "kind", "status", "width", "height", "duration",
                  "taken_at", "size", "full_path"):
            if k in d:
                print(f"  {k:10s} = {d[k]}")

        # 目录/文件名规则与 app.py 一致：f"{id:08d}" 后两位做一级目录
        stem = f"{aid:08d}"
        thumb = HERE / "thumbs" / stem[-2:] / f"{stem}.webp"
        print(f"  thumb      = {thumb} exists={thumb.exists()}"
              + (f" size={thumb.stat().st_size}" if thumb.exists() else ""))

        pdir = HERE / "previews" / stem[-2:] / stem
        n_prev = len(list(pdir.glob("*.jpg"))) if pdir.exists() else 0
        print(f"  previews   = {pdir} frames={n_prev}")

        fdir = HERE / "frames" / stem
        n_fr = len(list(fdir.iterdir())) if fdir.exists() else 0
        print(f"  frames     = {fdir} files={n_fr}")

        for tbl, col in (("scores", "asset_id"), ("captions", "asset_id")):
            try:
                row = con.execute(
                    f"SELECT * FROM {tbl} WHERE {col}=?", (aid,)
                ).fetchone()
                print(f"  {tbl:10s} = {dict(row) if row else None}")
            except sqlite3.Error as e:
                print(f"  {tbl:10s} ! {e}")
        try:
            n_face = con.execute(
                "SELECT COUNT(*) FROM faces WHERE asset_id=?", (aid,)
            ).fetchone()[0]
            print(f"  faces      = {n_face}")
        except sqlite3.Error as e:
            print(f"  faces      ! {e}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
