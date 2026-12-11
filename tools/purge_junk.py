# -*- coding: utf-8 -*-
"""
清掉误收进索引的"派生物"记录（macOS 照片库里的预览图、人脸裁切）。

背景
----
config.json 收的是 MACBOOK 整个目录，其中 `Pictures\ .photoslibrary` 是 macOS「照片」
App 的库包，内部结构是：

    .photoslibrary\Masters\...                      ← 原件，要留
    .photoslibrary\resources\media\master\...       ← 原件，要留
    .photoslibrary\resources\proxies\derivatives\   ← 100px 级预览图，垃圾（3,914 个）
    .photoslibrary\resources\media\face\            ← 人脸裁切小图，垃圾（1,128 个）

这些派生物是 App 自己生成的缓存，清掉后照片 App 会重新生成，不是数据损失。
但如果留在索引里，它们会以"低清晰度小图"的身份混进搜索结果、拉低评分统计。

用法
----
    python tools/purge_junk.py --dry-run    # 先看要删什么
    python tools/purge_junk.py              # 真删（同时删缩略图/抽帧缓存）
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
DB = HERE / "index.db"


def junk_patterns():
    """
    排除规则**只从 config.json 读一份**，不在这里另抄一遍。

    这个工具最初把路径写死在代码里，结果 config 后加的
    `iPhoto 图库.migratedphotolibrary\\Thumbnails` 没被清，
    留下 77 条「枚举扫不到、purge 也匹配不到」的僵尸记录（靠增量跑出来才发现）。
    现在改成从 config 的 exclude_paths 派生，两处永远一致。
    """
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    paths = cfg.get("exclude_paths", [])
    if not paths:
        sys.exit("config.json 里没有 exclude_paths，无需清理")
    # `\\resources\\proxies` -> LIKE '%\\resources\\proxies\\%'
    return [f"%{p}%\\%" for p in paths]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(str(DB))
    con.execute("PRAGMA journal_mode=WAL")

    JUNK_PATHS = junk_patterns()
    print("按 config.json 的 exclude_paths 匹配：")
    for p in JUNK_PATHS:
        print("   ", p)

    where = " OR ".join(["full_path LIKE ?"] * len(JUNK_PATHS))
    params = tuple(JUNK_PATHS)

    ids = [r[0] for r in con.execute(
        f"SELECT id FROM assets WHERE {where}", params)]
    print(f"命中派生物记录：{len(ids)} 条")

    if ids:
        kinds = con.execute(
            f"SELECT kind, count(*) FROM assets WHERE {where} GROUP BY kind",
            params).fetchall()
        print("  按类型：", kinds)
        b = con.execute(f"SELECT sum(bytes) FROM assets WHERE {where}", params).fetchone()[0]
        print(f"  体积：{(b or 0)/1024/1024/1024:.2f} GB")

    # FTS 是 contentless 表，只能按 rowid 删；先看这些 id 有没有进去过
    have_fts = con.execute(
        f"SELECT count(*) FROM assets_fts WHERE rowid IN ({','.join('?'*len(ids))})",
        ids).fetchone()[0] if ids else 0
    print(f"  其中已写入全文索引的：{have_fts} 条")

    if args.dry_run:
        sample = con.execute(
            f"SELECT id, name, full_path FROM assets WHERE {where} LIMIT 5", params).fetchall()
        print("\n样例：")
        for s in sample:
            print("  ", s)
        print("\n[dry-run] 未删除。")
        return

    # 1) 删缩略图与抽帧缓存
    removed_files = 0
    for aid in ids:
        s = f"{aid:08d}"
        for p in (HERE / "thumbs" / s[-2:] / f"{s}.webp",
                  HERE / "frames" / s):
            try:
                if p.is_file():
                    p.unlink()
                    removed_files += 1
                elif p.is_dir():
                    for f in p.iterdir():
                        f.unlink()
                        removed_files += 1
                    p.rmdir()
            except OSError as e:
                print(f"  [warn] 删不掉 {p}: {e}")
    print(f"已删缓存文件：{removed_files} 个")

    # 2) 删库内关联记录（SQLite 默认不开外键，必须显式删）
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        for tbl in ("scores", "captions", "vec"):
            con.execute(f"DELETE FROM {tbl} WHERE asset_id IN ({ph})", chunk)
        con.execute(f"DELETE FROM assets WHERE id IN ({ph})", chunk)
    con.commit()

    print(f"已从索引删除：{len(ids)} 条")
    left = con.execute("SELECT count(*) FROM assets").fetchone()[0]
    print(f"剩余素材总数：{left}")
    con.execute("VACUUM")
    print("已 VACUUM 压缩数据库")


if __name__ == "__main__":
    main()
