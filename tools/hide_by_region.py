#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按 GPS 省份批量逻辑删除（只写 hidden_asset，不动 NAS 一个字）。

为什么不在界面里点：146 张逐张勾选不现实，而且这种东西必须能一次撤回。
所以做成命令行工具，默认 dry-run，写库时先把整批 id 落一份 undo 清单。

用法：
    # 先看清单，不写库（默认）
    venv\\Scripts\\python.exe tools\\hide_by_region.py --prov 广西

    # 确认后写入
    venv\\Scripts\\python.exe tools\\hide_by_region.py --prov 广西 --apply

    # 反悔：按 undo 清单原样恢复
    venv\\Scripts\\python.exe tools\\hide_by_region.py --undo logs\\hidden_batches\\hide_广西_20261213_154500.json

    # 看看哪些省有素材
    venv\\Scripts\\python.exe tools\\hide_by_region.py --stats

判定口径：assets.gps_lat/lon 四舍五入到 2 位小数，与 geo 表 (lat_r, lon_r)
对齐后取 geo.prov。geo 是离线反查结果（build_geo.py），一个网格一行，
所以「prov='广西'」等价于「这个坐标点落在广西」。

安全约束（与 app.py 的 hidden_asset 完全一致）：
  * 只 INSERT 到 hidden_asset；不 UPDATE assets、不 DELETE、不碰文件
  * INSERT OR REPLACE，重复执行不会产生重复行
  * 已存在的 id 会跳过并单独计数，不会覆盖原来的 hidden_at
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "index.db"
BATCH_DIR = ROOT / "logs" / "hidden_batches"

# 与 geo 对齐的口径，全脚本只有这一处，别在别处手写 round(x,2)
TARGET_SQL = """
SELECT a.id, a.name, a.kind, a.ext, a.gps_lat, a.gps_lon, a.group_id,
       a.taken_at, g.prov, g.label, g.city, a.full_path
FROM assets a
JOIN geo g ON round(a.gps_lat, 2) = g.lat_r
          AND round(a.gps_lon, 2) = g.lon_r
WHERE g.prov = ?
ORDER BY a.taken_at, a.id
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    con.row_factory = sqlite3.Row
    return con


def ensure_hidden_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS hidden_asset (
        asset_id INTEGER PRIMARY KEY,
        name TEXT,
        hidden_at TEXT)""")
    con.commit()


def write_with_retry(fn, tries: int = 10, wait: float = 0.6):
    """WAL checkpoint 抢排他锁时 SQLite 立即返回 BUSY，busy_timeout 不生效。
    与 app.py 的同名函数同一套退避策略。"""
    for i in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" not in msg and "busy" not in msg) or i == tries - 1:
                raise
            time.sleep(wait)
    return None


def fetch_target(con, prov: str) -> list[sqlite3.Row]:
    return con.execute(TARGET_SQL, (prov,)).fetchall()


def split_new(con, rows) -> tuple[list, list]:
    """分出「未删除」与「已在已删除里」两拨。已删除的不覆盖原 hidden_at。

    表可能还不存在（这个库从没删过素材），那就算空——不能让第一次使用就崩。
    """
    try:
        done = {int(r[0]) for r in con.execute("SELECT asset_id FROM hidden_asset")}
    except sqlite3.OperationalError:
        done = set()
    new = [r for r in rows if r["id"] not in done]
    old = [r for r in rows if r["id"] in done]
    return new, old


def group_siblings(con, rows) -> list[dict]:
    """同 group_id 里不在目标集的兄弟。

    Live Photo 是 JPG + MOV 两条记录，连拍的重复副本也共用 group_id。
    只删一半会在列表里留个找不到配对的残片，看着像数据坏了。
    """
    ids = {r["id"] for r in rows}
    groups = {r["group_id"] for r in rows if r["group_id"] is not None}
    out = []
    for gid in groups:
        for r in con.execute(
                "SELECT id, name, kind, ext, gps_lat, gps_lon, taken_at "
                "FROM assets WHERE group_id=?", (gid,)):
            if r["id"] not in ids:
                out.append(dict(r))
    return out


def summarize(rows) -> None:
    from collections import Counter
    print(f"  共 {len(rows)} 项")
    print("  类型:", dict(Counter(f"{r['kind']}.{r['ext']}" for r in rows)))
    print("  地点:", dict(Counter(r["label"] or "?" for r in rows)))
    days = sorted(Counter((r["taken_at"] or "")[:10] for r in rows).items())
    if len(days) <= 10:
        print("  日期:", ", ".join(f"{d}×{n}" for d, n in days))
    else:
        print(f"  日期: {days[0][0]} ~ {days[-1][0]}，共 {len(days)} 天")


def print_listing(rows, limit: int = 20) -> None:
    """清单最多打 limit 条。整省动辄上万项，全打出来既滚不完也没人看。"""
    for r in rows[:limit]:
        print(f"    {r['id']:>6}  {r['kind']:<5} {r['ext']:<4} "
              f"{r['taken_at'] or '     --     '}  {r['label'] or '?':<4}  {r['name'][:38]}")
    if len(rows) > limit:
        print(f"    …… 另有 {len(rows) - limit} 项（完整清单在 undo 文件里）")


def cmd_stats(con) -> int:
    print(f"{'省份':<8}{'素材数':>8}   城市")
    for r in con.execute("""
        SELECT g.prov, count(*) n, group_concat(DISTINCT g.label) cities
        FROM assets a
        JOIN geo g ON round(a.gps_lat,2)=g.lat_r AND round(a.gps_lon,2)=g.lon_r
        WHERE a.gps_lat IS NOT NULL AND a.gps_lon IS NOT NULL
        GROUP BY g.prov ORDER BY n DESC"""):
        print(f"  {r['prov'] or '?':<8}{r['n']:>6}   {r['cities']}")
    n = con.execute("SELECT count(*) FROM hidden_asset").fetchone()[0]
    print(f"\n已删除合计 {n} 项")
    return 0


def cmd_hide(con, prov: str, apply: bool) -> int:
    rows = fetch_target(con, prov)
    if not rows:
        print(f"✗ 没有 GPS 落在「{prov}」的素材（口径：round(lat,2)/round(lon,2) 命中 geo.prov）")
        return 1

    print(f"=== 目标：{prov} ===")
    summarize(rows)
    new, old = split_new(con, rows)

    print(f"\n  待新增删除 {len(new)} 项" + (f"，已在已删除里 {len(old)} 项（跳过）" if old else ""))

    left = group_siblings(con, rows)
    if left:
        print(f"\n  ⚠ 同组里有 {len(left)} 项没进清单（大概率是 GPS 缺失的配对文件）：")
        for s in left[:10]:
            print(f"      {s['id']:>6}  {s['kind']:<5} {s['ext']:<4} "
                  f"{s['taken_at'] or '     --     '}  {s['name'][:38]}")
        if len(left) > 10:
            print(f"      …… 另有 {len(left) - 10} 项")
        print("    这些要一起删就手工勾选，或者在 -apply 后单独处理。")

    print("\n  清单：")
    print_listing(new)

    if not apply:
        print(f"\n  这是预演，库里一个字都没动。确认后加 --apply 执行。")
        return 0
    if not new:
        print("\n  没有需要新增的，退出。")
        return 0

    BATCH_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    undo = BATCH_DIR / f"hide_{prov}_{stamp}.json"
    undo.write_text(json.dumps({
        "prov": prov,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ids": [int(r["id"]) for r in new],
        "items": [{"id": int(r["id"]), "name": r["name"],
                   "taken_at": r["taken_at"], "label": r["label"],
                   "gps": [r["gps_lat"], r["gps_lon"]]} for r in new],
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        shown = undo.relative_to(ROOT)      # 正常情况显示短路径
    except ValueError:                      # 自定义 --batch-dir 在项目外
        shown = undo
    print(f"\n  undo 清单 → {shown}")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def _do():
        ensure_hidden_table(con)
        con.executemany(
            "INSERT OR IGNORE INTO hidden_asset(asset_id, name, hidden_at) VALUES (?,?,?)",
            [(int(r["id"]), r["name"], now) for r in new])
        con.commit()
        return con.execute("SELECT changes()").fetchone()[0]

    try:
        write_with_retry(_do)
    except Exception as e:                     # noqa: BLE001
        print(f"✗ 写库失败：{e}\n  undo 清单已留下，库结构未损坏。")
        return 1

    total = con.execute("SELECT count(*) FROM hidden_asset").fetchone()[0]
    print(f"✓ 已加入「已删除」{len(new)} 项；hidden_asset 现共 {total} 项")
    print(f"  回滚：venv\\Scripts\\python.exe tools\\hide_by_region.py --undo \"{shown}\"")
    return 0


def cmd_undo(con, path: Path) -> int:
    if not path.exists():
        print(f"✗ 找不到清单 {path}")
        return 1
    ids = [int(i) for i in json.loads(path.read_text(encoding="utf-8"))["ids"]]
    if not ids:
        print("清单是空的。")
        return 0

    def _do():
        ensure_hidden_table(con)
        n = 0
        for s in range(0, len(ids), 500):
            part = ids[s:s + 500]
            n += con.execute(
                "DELETE FROM hidden_asset WHERE asset_id IN "
                f"({', '.join('?' * len(part))})", part).rowcount
        con.commit()
        return n

    n = write_with_retry(_do)
    print(f"✓ 从「已删除」恢复 {n} 项（清单里共 {len(ids)} 项）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="按 GPS 省份批量逻辑删除素材")
    ap.add_argument("--prov", default="广西", help="省份名，与 geo.prov 一致，默认 广西")
    ap.add_argument("--apply", action="store_true", help="真正写库；不加则只预演")
    ap.add_argument("--undo", type=Path, help="按 undo 清单恢复")
    ap.add_argument("--stats", action="store_true", help="列出各省素材数")
    ap.add_argument("--db", type=Path, default=None,
                    help="索引库路径，默认 ROOT/index.db（测试用临时库）")
    ap.add_argument("--batch-dir", type=Path, default=None,
                    help="undo 清单目录，默认 logs/hidden_batches")
    a = ap.parse_args()

    if a.db is not None or a.batch_dir is not None:
        global DB, BATCH_DIR
        if a.db is not None:
            DB = a.db
        if a.batch_dir is not None:
            BATCH_DIR = a.batch_dir

    if not DB.exists():
        print(f"✗ 索引库不存在：{DB}")
        return 1

    con = connect()
    try:
        if a.stats:
            return cmd_stats(con)
        if a.undo:
            return cmd_undo(con, a.undo)
        return cmd_hide(con, a.prov, a.apply)
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
