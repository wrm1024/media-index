# -*- coding: utf-8 -*-
"""从 hidden_asset 的空闲页里捞回被误删的记录。

**为什么会有这个工具**：`tools/test_delete.py` 早先的清理逻辑是整表
`DELETE FROM hidden_asset`，跑一次测试就把用户真实标记「已删除」的记录一起抹掉。
SQLite 删行后底层页被挂进 freelist，页面内容通常原样留着（直到被新数据覆盖），
所以还能捞回来。

页面结构（表叶子页 type=0x0d）：
    cell = varint(载荷长度) + varint(rowid) + record
    record = varint(头长度) + 串接的 serial type + 串接的字段值
asset_id 是 INTEGER PRIMARY KEY（rowid 别名），记录里存的是 NULL + rowid，
所以 rowid 就是 asset_id。表空之后 page header 的 ncell 已经是 0、cell 指针数组
也是残留值，**不能靠指针数组遍历**，只能逐字节试解 —— 解出来的 (rowid, name)
拿去和 assets 表比对，同名才算命中（这条校验让误报几乎不可能）。

跑法：
    venv\\Scripts\\python.exe tools/recover_hidden.py --scan     # 只读
    venv\\Scripts\\python.exe tools/recover_hidden.py --apply    # 写回库
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DB = HERE / "index.db"
PAGE_SIZE = 4096
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def varint(buf: bytes, i: int) -> tuple[int, int]:
    v = 0
    for k in range(9):
        b = buf[i + k]
        if k == 8:
            return (v << 8) | b, i + 9
        v = (v << 7) | (b & 0x7F)
        if not b & 0x80:
            return v, i + k + 1
    raise ValueError("varint 过长")


def serial_len(t: int) -> int:
    if t == 0:
        return 0
    if 1 <= t <= 4:
        return t
    if t == 5:
        return 6
    if t in (6, 7):
        return 8
    if t in (8, 9):
        return 0
    if t >= 12 and t % 2 == 0:
        return (t - 12) // 2
    if t >= 13:
        return (t - 13) // 2
    raise ValueError(f"未知 serial type {t}")


def parse_record(payload: bytes) -> list:
    hlen, i = varint(payload, 0)
    types, j = [], i
    while j < hlen:
        t, j = varint(payload, j)
        types.append(t)
    vals, k = [], hlen
    for t in types:
        n = serial_len(t)
        raw = payload[k:k + n]
        k += n
        if t == 0:
            vals.append(None)
        elif 1 <= t <= 6:
            vals.append(int.from_bytes(raw, "big", signed=t in (2, 3, 6)))
        elif t in (8, 9):
            vals.append(t - 8)
        elif t >= 13 and t % 2 == 1:
            vals.append(raw.decode("utf-8"))
        else:
            vals.append(raw)
    return vals


def scan(db_path: Path) -> tuple[list[dict], list[str]]:
    """返回 (捞到的记录, 只能靠名字猜的提示)。"""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='hidden_asset'").fetchone()
        names = dict(con.execute("SELECT id, name FROM assets"))
    finally:
        con.close()
    if not row:
        return [], ["库里没有 hidden_asset 表，没什么可捞"]
    root = row[0]

    data = db_path.read_bytes()
    raw = data[(root - 1) * PAGE_SIZE: root * PAGE_SIZE]
    if not raw or raw[0] != 0x0D:
        return [], [f"页 {root} 不是表叶子页（type={raw[0]:#x}），已被别的表占用"]

    by_name: dict[str, list[int]] = {}
    for i, n in names.items():
        by_name.setdefault(n, []).append(i)

    hits: dict[int, dict] = {}
    notes: list[str] = []
    for off in range(8, PAGE_SIZE - 8):
        try:
            plen, i = varint(raw, off)
            rid, i = varint(raw, i)
            if plen <= 0 or plen > PAGE_SIZE:
                continue
            payload = raw[i:i + plen]
            if len(payload) != plen:
                continue
            vals = parse_record(payload)
        except (IndexError, ValueError):
            continue
        if len(vals) != 3:
            continue
        name, ts = vals[1], vals[2]
        if not isinstance(name, str) or not isinstance(ts, str):
            continue
        # 最后一个 cell 的秒位有时被后写入的记录覆盖，只剩 18 字符
        if len(ts) not in (18, 19) or ts[4] != "-" or ts[13] != ":":
            continue
        if names.get(rid) != name:      # 交叉验证：库里这个 id 的文件名必须一致
            continue
        if len(ts) == 19 and not ts[-1].isdigit():
            ts = ts[:-1] + "0"          # 秒位被覆盖成空白/垃圾，按 0 记
        hits[rid] = {"asset_id": rid, "name": name,
                     "hidden_at": ts if len(ts) == 19 else ts + "0"}

    # 页尾那条的 cell 头可能被覆盖（页面被重新写过），只剩「文件名 + 时间」落在残留区。
    # 这时按名字反查 assets：唯一命中才敢用，同名多个就跳过。
    # 注意候选名要取**最长**的：名字前面常粘着 serial type 字节，短后缀可能撞上
    # 库里真的存在的矮名字（0.jpg / 4.jpg），取短的就会张冠李戴。
    ts_re = re.compile(rb"20\d\d-\d\d-\d\d \d\d:\d\d:\d\d?")
    for m in ts_re.finditer(raw):
        t = m.start()
        ts = m.group().decode()
        cands = []
        for L in range(3, 61):
            if t - L < 0:
                break
            try:
                cand = raw[t - L:t].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if cand in by_name:
                cands.append(cand)
        if not cands:
            continue
        cand = max(cands, key=len)
        if len(cand) < 6:
            continue
        if any(h["name"] == cand and h["hidden_at"].startswith(ts) for h in hits.values()):
            continue            # 已经由上面的 cell 解析拿到了（含秒位被截的）
        ids = by_name[cand]
        if len(ids) > 1:
            notes.append(f"{cand} @ {ts}：库里有 {len(ids)} 个同名文件，无法确定是哪个，跳过")
        elif ids[0] not in hits:
            hits[ids[0]] = {"asset_id": ids[0], "name": cand,
                            "hidden_at": ts if len(ts) == 19 else ts + "0"}
    return sorted(hits.values(), key=lambda r: r["hidden_at"]), notes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="只读扫描")
    ap.add_argument("--apply", action="store_true", help="写回 hidden_asset")
    ap.add_argument("--db", default=str(DB), help="库路径（默认项目根 index.db）")
    a = ap.parse_args()
    if not (a.scan or a.apply):
        ap.print_help()
        return 0

    rows, notes = scan(Path(a.db))
    print(f"从空闲页捞到 {len(rows)} 条（已与 assets 文件名交叉验证）：")
    for r in rows:
        print(f"  id={r['asset_id']:<7} {r['name']:30s} {r['hidden_at']}")
    for n in notes:
        print(f"  [跳过] {n}")
    if not rows:
        return 0
    if not a.apply:
        print("\n（只读模式，没写库；加 --apply 才写回）")
        return 0

    con = sqlite3.connect(a.db, timeout=60)
    try:
        con.execute("PRAGMA busy_timeout=60000")
        con.execute("""CREATE TABLE IF NOT EXISTS hidden_asset (
            asset_id INTEGER PRIMARY KEY, name TEXT, hidden_at TEXT)""")
        con.executemany(
            "INSERT OR REPLACE INTO hidden_asset(asset_id, name, hidden_at) VALUES (?,?,?)",
            [(r["asset_id"], r["name"], r["hidden_at"]) for r in rows])
        con.commit()
        left = con.execute("SELECT COUNT(*) FROM hidden_asset").fetchone()[0]
    finally:
        con.close()
    print(f"\n已写回 {len(rows)} 条；hidden_asset 现在共 {left} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
