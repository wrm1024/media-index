"""
语义搜索：中文自然语言 → 图片/视频片段

用法：
    python search.py "海边日落 逆光"
    python search.py "孩子在草地上跑" --top 30
    python search.py "火锅" --min-exposure 40 --min-vertical 50

为什么不用向量数据库：
4.4 万条 × 768 维 float16 只有约 67 MB，全量载入内存做矩阵乘
在 CPU 上也是几十毫秒，比引入 sqlite-vec/qdrant 省事得多，
而且能和评分、GPS、时间放在同一条 SQL 结果里联合过滤。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"
MODEL_NAME = "OFA-Sys/chinese-clip-vit-large-patch14"
_local = HERE / "models" / "chinese-clip-vit-large-patch14"
MODEL_SRC = str(_local) if (_local / "config.json").exists() else MODEL_NAME


def load_vectors(con):
    rows = list(con.execute("SELECT asset_id, dim, embedding FROM vec"))
    if not rows:
        sys.exit("vec 表为空，请先运行 stage4_embed.py")
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    dim = rows[0][1]
    mat = np.zeros((len(rows), dim), dtype=np.float32)
    for i, (_, d, blob) in enumerate(rows):
        v = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
        if v.shape[0] == dim:
            mat[i] = v
    return ids, mat


def encode_text(query: str):
    import torch
    from transformers import ChineseCLIPModel, ChineseCLIPProcessor

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    model = ChineseCLIPModel.from_pretrained(MODEL_SRC, torch_dtype=dtype, local_files_only=(MODEL_SRC != MODEL_NAME)).to(device).eval()
    proc = ChineseCLIPProcessor.from_pretrained(MODEL_SRC, local_files_only=(MODEL_SRC != MODEL_NAME))
    inputs = proc(text=[query], return_tensors="pt", padding=True, truncation=True, max_length=64)
    inputs = {k: v.to(device) for k, v in inputs.items()}
    with torch.no_grad():
        f = model.get_text_features(**inputs)
    f = f / f.norm(p=2, dim=-1, keepdim=True)
    return f.cpu().to(torch.float16).numpy().astype(np.float32)[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--min-exposure", type=float, default=0)
    ap.add_argument("--min-vertical", type=float, default=0)
    ap.add_argument("--min-sharp", type=float, default=0)
    ap.add_argument("--kind", default="", help="photo / video")
    ap.add_argument("--ids-only", action="store_true",
                    help="只输出空格分隔的 id（按相似度降序），供 stage5_caption.py 等下游程序消费")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    ids, mat = load_vectors(con)
    if not args.ids_only:
        print(f"载入 {len(ids):,} 条向量，正在编码查询……", flush=True)
    q = encode_text(args.query)

    scores = mat @ q                      # 已归一化，内积即余弦相似度
    order = np.argsort(-scores)[:max(args.top * 20, 200)]

    conds, params = [], []
    if args.min_exposure:
        conds.append("s.exposure_score >= ?")
        params.append(args.min_exposure)
    if args.min_vertical:
        conds.append("s.vertical_score >= ?")
        params.append(args.min_vertical)
    if args.min_sharp:
        conds.append("s.sharpness_score >= ?")
        params.append(args.min_sharp)
    if args.kind:
        conds.append("a.kind = ?")
        params.append(args.kind)
    extra = (" AND " + " AND ".join(conds)) if conds else ""

    results = []
    for idx in order:
        aid = int(ids[idx])
        row = con.execute(f"""
            SELECT a.name, a.kind, a.full_path, a.width, a.height, a.duration,
                   a.taken_at, s.exposure_score, s.sharpness_score,
                   s.composition_score, s.vertical_score
            FROM assets a LEFT JOIN scores s ON s.asset_id = a.id
            WHERE a.id = ?{extra}
        """, [aid] + params).fetchone()
        if row:
            results.append((float(scores[idx]), aid, row))
        if len(results) >= args.top:
            break

    if args.ids_only:
        print(" ".join(str(aid) for _, aid, _ in results))
        con.close()
        return

    print(f"\n『{args.query}』 共 {len(results)} 条结果\n")
    for i, (sc, aid, r) in enumerate(results, 1):
        name, kind, path, w, h, dur, taken, e, sh, c, v = r
        res = f"{int(w)}x{int(h)}" if w and h else "-"
        dur_s = f" {dur:.1f}s" if dur else ""
        sc_txt = (f"E{int(e)} S{int(sh)} C{int(c)} V{int(v)}"
                  if e is not None else "未评分")
        print(f"{i:>2}. [{sc:.3f}] {name}{dur_s}  {res}  {sc_txt}")
        print(f"    {taken or '-'}  {path}")
    con.close()


if __name__ == "__main__":
    main()
