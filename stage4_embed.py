"""
阶段 4：中文语义向量索引（Chinese-CLIP）

关键设计：**从本机 320px 缩略图算向量，不读 NAS 原图**。
CLIP 的输入本来就是 224×224，缩略图完全够用，等于把这一阶段的
NAS 读取量降到 0，速度只取决于 GPU。

产出：vec 表里每条素材一行，768 维 float16 归一化向量。
检索时用 numpy 暴力内积即可（4.4 万条 × 768 维 ≈ 67 MB，毫秒级），
不需要引入向量数据库。

用法：
    python stage4_embed.py --limit 50        # 试跑
    python stage4_embed.py                   # 全量（自动跳过已算过的）
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
THUMB_MAX = 320

MODEL_NAME = "OFA-Sys/chinese-clip-vit-large-patch14"
# 优先用本地模型目录（离线、免符号链接权限问题），没有才回退到 hub 名称
_local = HERE / "models" / "chinese-clip-vit-large-patch14"
MODEL_SRC = str(_local) if (_local / "config.json").exists() else MODEL_NAME


def thumb_file(aid: int) -> Path:
    s = f"{aid:08d}"
    return THUMBS / s[-2:] / f"{s}.webp"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--redo", action="store_true")
    args = ap.parse_args()

    import torch
    from PIL import Image
    from transformers import ChineseCLIPModel, ChineseCLIPProcessor

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    print(f"设备: {device}  模型: {MODEL_SRC}")
    if device == "cuda":
        print(f"显存: {torch.cuda.get_device_name(0)}  "
              f"{torch.cuda.get_device_properties(0).total_memory/1024**3:.1f} GB")

    model = ChineseCLIPModel.from_pretrained(MODEL_SRC, torch_dtype=dtype, local_files_only=(MODEL_SRC != MODEL_NAME)).to(device).eval()
    proc = ChineseCLIPProcessor.from_pretrained(MODEL_SRC, local_files_only=(MODEL_SRC != MODEL_NAME))

    con = sqlite3.connect(DB, timeout=120)
    con.execute("PRAGMA journal_mode=WAL")
    cur = con.cursor()

    where = ["a.kind != 'live'"]
    if not args.redo:
        where.append("a.id NOT IN (SELECT asset_id FROM vec)")
    sql = f"""
        SELECT a.id FROM assets a
        WHERE a.status='ok' AND {' AND '.join(where)}
        ORDER BY a.id
    """
    todo = [r[0] for r in cur.execute(sql)]
    if args.limit:
        todo = todo[:args.limit]
    total = len(todo)
    print(f"待编码: {total:,}")

    t0 = time.time()
    done = miss = 0
    buf_ids, buf_imgs = [], []

    def flush_batch():
        nonlocal done
        if not buf_imgs:
            return
        inputs = proc(images=buf_imgs, return_tensors="pt")
        with torch.no_grad():
            px = inputs["pixel_values"].to(device, dtype=dtype)
            feats = model.get_image_features(pixel_values=px)
        feats = feats / feats.norm(p=2, dim=-1, keepdim=True)
        arr = feats.cpu().to(torch.float16).numpy()
        rows = [(aid, MODEL_NAME, arr.shape[1], arr[i].tobytes())
                for i, aid in enumerate(buf_ids)]
        cur.executemany(
            """INSERT INTO vec (asset_id, model, dim, embedding)
               VALUES (?,?,?,?)
               ON CONFLICT(asset_id) DO UPDATE SET
                 model=excluded.model, dim=excluded.dim,
                 embedding=excluded.embedding,
                 updated_at=datetime('now','localtime')""", rows)
        con.commit()
        done += len(rows)
        buf_ids.clear()
        buf_imgs.clear()

    for aid in todo:
        p = thumb_file(aid)
        if not p.exists():
            miss += 1
            continue
        try:
            im = Image.open(p).convert("RGB")
        except Exception:
            miss += 1
            continue
        buf_ids.append(aid)
        buf_imgs.append(im)
        if len(buf_imgs) >= args.batch:
            flush_batch()
            if done % (args.batch * 20) == 0:
                el = time.time() - t0
                rate = done / el if el else 0
                print(f"  {done:,}/{total:,}  {rate:.0f} 张/秒  "
                      f"剩余 {(total-done)/max(rate,1e-6)/60:.0f} 分", flush=True)
    flush_batch()

    el = time.time() - t0
    print(f"\n完成 {done:,} 条，缺缩略图跳过 {miss:,} 条，耗时 {el/60:.1f} 分")
    n = cur.execute("SELECT COUNT(*) FROM vec").fetchone()[0]
    print(f"vec 表累计: {n:,}")
    con.close()


if __name__ == "__main__":
    main()
