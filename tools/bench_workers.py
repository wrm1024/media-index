"""对比「单线程 / 多线程」和 torch 线程数对吞吐的影响，找出真正的并发甜点。

线上现状：单线程能跑 1.29 个/秒，但 --workers 3 只有 0.4 个/秒。
也就是说加了并发反而慢 3 倍——必须查清楚是解码抢不到 GIL 还是 torch 线程超订。

用法：venv\\Scripts\\python.exe tools\\bench_workers.py --n 12
"""
import argparse
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB = ROOT / "index.db"

import numpy as np
import torch
from facenet_pytorch import MTCNN, InceptionResnetV1

from PIL import Image, ImageOps
import pillow_heif

pillow_heif.register_heif_opener()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=12)
    ap.add_argument("--side", type=int, default=1600)
    ap.add_argument("--workers", default="1,3,6")
    ap.add_argument("--torch-threads", default="0,1",
                    help="0=不干预（默认 20），1=限制成单线程")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        """SELECT a.id, a.full_path FROM assets a
           WHERE a.status='ok' AND a.kind='photo'
             AND a.id NOT IN (SELECT asset_id FROM face_scan)
           ORDER BY a.taken_at DESC LIMIT ?""", (args.n,)).fetchall()
    con.close()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    mtcnn = MTCNN(keep_all=True, device=device, min_face_size=16,
                  thresholds=[0.5, 0.6, 0.6], factor=0.709)
    resnet = InceptionResnetV1(pretrained="vggface2").eval().to(device)

    def work(item):
        _aid, fp = item
        p = Path(fp)
        im = Image.open(p)
        if im.format == "JPEG":
            im.draft("RGB", (args.side, args.side))
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.size) > args.side:
            im.thumbnail((args.side, args.side), Image.BILINEAR)
        faces, probs = mtcnn(im, return_prob=True)
        if faces is None or len(faces) == 0:
            return 0
        keep = [f for f, pr in zip(faces, probs) if pr and pr >= 0.9]
        if not keep:
            return 0
        with torch.no_grad():
            e = resnet(torch.stack(keep).to(device)).cpu().numpy()
        e / (np.linalg.norm(e, axis=1, keepdims=True) + 1e-9)
        return len(keep)

    print(f"设备 {device}  样本 {len(rows)} 张  边长 {args.side}  "
          f"torch 默认线程 {torch.get_num_threads()}")
    for tt in [int(x) for x in args.torch_threads.split(",")]:
        if tt:
            torch.set_num_threads(tt)
        for w in [int(x) for x in args.workers.split(",")]:
            for _ in range(len(rows)):          # 预热 NAS 缓存
                pass
            t = time.time()
            if w == 1:
                nf = sum(work(r) for r in rows)
            else:
                with ThreadPoolExecutor(max_workers=w) as ex:
                    nf = sum(ex.map(work, rows))
            el = time.time() - t
            print(f"  torch_threads={tt or '默认':>4}  workers={w}: "
                  f"{el:5.1f}s  {len(rows)/el:.2f} 个/秒  检出 {nf} 张脸")


if __name__ == "__main__":
    main()
