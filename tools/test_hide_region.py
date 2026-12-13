#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""hide_by_region.py 的回归测试：用临时库，绝不碰真库 index.db。

覆盖 9 条：
  1. dry-run 不写库
  2. --apply 只写命中的省份
  3. 幂等：重复 --apply 不重复插入
  4. 已在 hidden_asset 的 id 不被覆盖 hidden_at
  5. 不可恢复信息：hidden_asset 之外的资产记录、NAS 路径一个字不动
  6. undo 清单生成且 id 数量对
  7. --undo 精确恢复，不多删
  8. 同组残留（GPS 缺失的配对文件）会被报出来
  9. 不存在的省份直接报错退出，不写库
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
SCRIPT = ROOT / "tools" / "hide_by_region.py"

ok = fail = 0


def check(cond, label, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {label}")
    else:
        fail += 1
        print(f"  ✗ {label}  {detail}")


def run(*args, db, bdir) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": ""}
    return subprocess.run(
        [PY, str(SCRIPT), "--db", str(db), "--batch-dir", str(bdir), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120)


def build_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE assets (
        id INTEGER PRIMARY KEY, name TEXT, kind TEXT, ext TEXT,
        gps_lat REAL, gps_lon REAL, group_id INTEGER,
        taken_at TEXT, full_path TEXT);
    CREATE TABLE geo (
        lat_r REAL, lon_r REAL, prov TEXT, admin1 TEXT, cc TEXT,
        city TEXT, label TEXT);
    """)
    # 广西：桂林 3 张（其中 1 个 group 有个 GPS 缺失的兄弟）
    con.executemany("INSERT INTO assets VALUES (?,?,?,?,?,?,?,?,?)", [
        (1, "a.jpg", "photo", "jpg", 25.2760, 110.2925, 500, "2017-12-24 10:00:00", r"\\nas\a.jpg"),
        (2, "b.mov", "live", "mov", 25.2760, 110.2925, 500, "2017-12-24 10:00:00", r"\\nas\b.mov"),
        (3, "c.jpg", "photo", "jpg", 21.0100, 109.1000, 501, "2017-12-29 08:00:00", r"\\nas\c.jpg"),
        # 同 group 501 但 GPS 缺失 —— 应该被「同组残留」报出来
        (4, "c_edit.jpg", "photo", "jpg", None, None, 501, "2017-12-29 08:05:00", r"\\nas\c_edit.jpg"),
        # 北京：不该被动
        (5, "bj.heic", "photo", "heic", 39.9042, 116.4074, None, "2020-01-01 09:00:00", r"\\nas\bj.heic"),
        (6, "bj2.jpg", "photo", "jpg", 39.9100, 116.4000, None, "2020-01-02 09:00:00", r"\\nas\bj2.jpg"),
    ])
    con.executemany("INSERT INTO geo VALUES (?,?,?,?,?,?,?)", [
        (25.28, 110.29, "广西", "Guangxi", "CN", "Guilin", "桂林"),
        (21.01, 109.10, "广西", "Guangxi", "CN", "Beihai", "北海"),
        (39.90, 116.41, "北京", "Beijing", "CN", "Beijing", "北京"),
        (39.91, 116.40, "北京", "Beijing", "CN", "Beijing", "北京"),
    ])
    con.commit()
    con.close()


def snapshot(db: Path) -> dict:
    con = sqlite3.connect(db)
    try:
        try:
            hidden = dict(con.execute("SELECT asset_id, hidden_at FROM hidden_asset"))
        except sqlite3.OperationalError:      # 表还没建，等价于「一条都没删」
            hidden = {}
        return {
            "hidden": hidden,
            "assets": con.execute("SELECT count(*) FROM assets").fetchone()[0],
            "geo": con.execute("SELECT count(*) FROM geo").fetchone()[0],
            "paths": [r[0] for r in con.execute("SELECT full_path FROM assets ORDER BY id")],
        }
    finally:
        con.close()


def hidden_table_exists(db: Path) -> bool:
    con = sqlite3.connect(db)
    try:
        return bool(con.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='hidden_asset'").fetchone()[0])
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="hideregion_"))
    db = tmp / "t.db"
    bdir = tmp / "batches"
    try:
        build_db(db)

        print("1. dry-run 不写库")
        r = run("--prov", "广西", db=db, bdir=bdir)
        check(r.returncode == 0, "退出码 0", r.stderr[-200:])
        check("共 3 项" in r.stdout, "命中 3 项（仅广西有 GPS 的）", r.stdout[:200])
        check(not hidden_table_exists(db), "hidden_asset 表都没建（一个字没写）")
        check(not bdir.exists(), "没生成 undo 目录")

        print("\n2. --apply 只写命中省份")
        r = run("--prov", "广西", "--apply", db=db, bdir=bdir)
        check(r.returncode == 0, "退出码 0", r.stderr[-200:])
        snap = snapshot(db)
        check(set(snap["hidden"]) == {1, 2, 3}, "hidden = {1,2,3}", str(snap["hidden"]))
        check(snap["assets"] == 6 and snap["geo"] == 4, "assets/geo 行数没变")

        print("\n3. 幂等")
        r = run("--prov", "广西", "--apply", db=db, bdir=bdir)
        check("待新增删除 0 项" in r.stdout, "第二次 apply 待新增 0", r.stdout[:300])
        check(snapshot(db)["hidden"].keys() == {1, 2, 3}, "hidden 没重复")

        print("\n4. 已有记录不被覆盖 hidden_at")
        con = sqlite3.connect(db)
        con.execute("UPDATE hidden_asset SET hidden_at='2020-01-01 00:00:00' WHERE asset_id=1")
        con.commit()
        con.close()
        run("--prov", "广西", "--apply", db=db, bdir=bdir)
        check(snapshot(db)["hidden"][1] == "2020-01-01 00:00:00", "asset 1 的 hidden_at 保持原值")

        print("\n5. NAS 路径与 assets 行不被改")
        check(snapshot(db)["paths"] == [r"\\nas\a.jpg", r"\\nas\b.mov", r"\\nas\c.jpg",
                                        r"\\nas\c_edit.jpg", r"\\nas\bj.heic", r"\\nas\bj2.jpg"],
              "full_path 原样")

        print("\n6. undo 清单")
        files = sorted(bdir.glob("hide_广西_*.json"))
        # 第二次 apply 没有新增，脚本会在生成清单前就退出 —— 不产生空清单是对的
        check(len(files) == 1, f"只在真正写库那次生成清单（实际 {len(files)} 个）", str(files))
        check("没有需要新增的" in r.stdout, "第二次 apply 明确说没有新增", r.stdout[-200:])
        data = json.loads(files[0].read_text(encoding="utf-8"))
        check(sorted(data["ids"]) == [1, 2, 3], "清单 ids = [1,2,3]", str(data["ids"]))
        check(data["prov"] == "广西" and data["items"][0]["name"] == "a.jpg", "清单带省份与文件名")

        print("\n7. --undo 精确恢复")
        r = run("--undo", str(files[0]), db=db, bdir=bdir)
        check(r.returncode == 0 and "恢复 3 项" in r.stdout, "恢复了 3 项", r.stdout[:200])
        check(snapshot(db)["hidden"] == {}, "hidden 清空")

        print("\n8. 同组残留会被报出来")
        r = run("--prov", "广西", db=db, bdir=bdir)
        check("同组里有 1 项没进清单" in r.stdout, "报出 GPS 缺失的 c_edit.jpg", r.stdout[:600])
        check("c_edit.jpg" in r.stdout, "残留项带文件名")

        print("\n9. 不存在的省直接退出")
        r = run("--prov", "西藏", "--apply", db=db, bdir=bdir)
        check(r.returncode == 1, "退出码 1", str(r.returncode))
        check("没有 GPS 落在" in r.stdout, "给了明确提示", r.stdout[:200])
        check(snapshot(db)["hidden"] == {}, "仍然没写库")

        print(f"\n{'=' * 46}\n通过 {ok} 项" + (f"，失败 {fail} 项" if fail else "，全部通过"))
        return 0 if fail == 0 else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
