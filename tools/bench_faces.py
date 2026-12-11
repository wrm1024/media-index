"""量一下人脸检测到底慢在哪：读 NAS / 解码 / MTCNN / ResNet 各占多少。

用法（要先停掉后台的 stage6，否则 CPU 被抢，测出来全是假的）：
    venv\\Scripts\\python.exe tools\\bench_faces.py --n 6
"""
import argparse
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DB = ROOT / "index.db"

import numpy as np
import torch
from facenet_pytorch import MTCNN, InceptionResnetV1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=6)
    ap.add_argument("--sides", default="1600,1024",
                    help="要对比的缩放边长，逗号分隔")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        """SELECT a.id, a.full_path, a.ext
           FROM assets a
           WHERE a.status='ok' AND a.kind='photo'
             AND a.id NOT IN (SELECT asset_id FROM face_scan)
           ORDER BY a.taken_at DESC LIMIT ?""", (args.n,)).fetchall()
    con.close()
    sides = [int(s) for s in args.sides.split(",")]

    device = "cuda" if torch.cuda.is_available() else "cpu"
    print(f"设备 {device}  torch 线程 {torch.get_num_threads()}  "
          f"CPU {torch.get_num_threads()}核可见")
    print(f"样本 {len(rows)} 张，格式分布 "
          f"{ {r[2]: sum(1 for x in rows if x[2] == r[2]) for r in rows} }")

    from PIL import Image, ImageOps
    import pillow_heif
    pillow_heif.register_heif_opener()

    mtcnn = MTCNN(keep_all=True, device=device, min_face_size=16,
                  thresholds=[0.5, 0.6, 0.6], factor=0.709)
    resnet = InceptionResnetV1(pretrained="vggface2").eval().to(device)

    for side in sides:
        t_read = t_dec = t_det = t_emb = 0.0
        n_face = 0
        for _aid, fp, _ext in rows:
            p = Path(fp)
            t0 = time.time()
            raw = p.read_bytes()                 # 纯 NAS 读取，不含解码
            t1 = time.time()
            im = Image.open(p)
            if im.format == "JPEG":
                im.draft("RGB", (side, side))
            im = ImageOps.exif_transpose(im).convert("RGB")
            if max(im.size) > side:
                im.thumbnail((side, side), Image.BILINEAR)
            t2 = time.time()
            faces, probs = mtcnn(im, return_prob=True)
            t3 = time.time()
            if faces is not None and len(faces):
                keep = [f for f, pr in zip(faces, probs) if pr and pr >= 0.9]
                if keep:
                    with torch.no_grad():
                        e = resnet(torch.stack(keep).to(device)).cpu().numpy()
                    e / (np.linalg.norm(e, axis=1, keepdims=True) + 1e-9)
                    n_face += len(keep)
                t4 = time.time()
            else:
                t4 = time.time()
            t_read += t1 - t0
            t_dec += t2 - t1
            t_det += t3 - t2
            t_emb += t4 - t3
            del raw, im
        n = len(rows)
        print(f"\n边长 {side}:  单张平均 {1000*(t_read+t_dec+t_det+t_emb)/n:.0f} ms"
              f"  → {n/(t_read+t_dec+t_det+t_emb):.2f} 个/秒（单线程）  检出 {n_face} 张脸")
        print(f"   读 NAS {1000*t_read/n:6.0f} ms   解码 {1000*t_dec/n:6.0f} ms   "
              f"MTCNN {1000*t_det/n:6.0f} ms   ResNet {1000*t_emb/n:6.0f} ms")


if __name__ == "__main__":
    main()
