"""快速统计目录规模（只做枚举 + stat，不读元数据）"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

EXCL = {"@eadir", "#recycle", "@tmp", ".git", "system volume information", "$recycle.bin",
        ".temporaryitems", ".trashes", "@recently-snapshot"}
PHOTO = {"jpg", "jpeg", "png", "heic", "heif", "webp", "bmp", "tif", "tiff",
         "dng", "cr2", "cr3", "nef", "arw", "raf", "orf", "rw2", "srw", "pef", "gpr"}
VIDEO = {"mp4", "mov", "m4v", "avi", "mkv", "wmv", "flv", "webm", "mpg", "mpeg",
         "3gp", "mts", "m2ts", "ts", "insv", "lrv", "mp2"}


def count_sub(p):
    n = sz = 0
    ph = vd = 0
    for dp, dn, fn in os.walk(p):
        dn[:] = [d for d in dn if d.lower() not in EXCL]
        for f in fn:
            low = f.lower()
            ext = low.rsplit(".", 1)[-1] if "." in low else ""
            if ext not in PHOTO and ext not in VIDEO:
                continue
            try:
                sz += os.stat(os.path.join(dp, f)).st_size
            except OSError:
                continue
            n += 1
            if ext in PHOTO:
                ph += 1
            else:
                vd += 1
    return n, sz, ph, vd


def main():
    base = sys.argv[1]
    t0 = time.time()
    subs = []
    for d in sorted(os.listdir(base)):
        p = os.path.join(base, d)
        if os.path.isdir(p) and d.lower() not in EXCL:
            subs.append(p)
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(zip(subs, ex.map(count_sub, subs)))
    tn = ts = tp = tv = 0
    print(f"{'目录':<44} {'素材数':>9} {'照片':>8} {'视频':>7} {'体积GB':>9}")
    print("-" * 84)
    for p, (n, sz, ph, vd) in sorted(res, key=lambda x: -x[1][1]):
        if not n:
            continue
        print(f"{os.path.basename(p)[:42]:<44} {n:>9,} {ph:>8,} {vd:>7,} {sz/1024**3:>9.2f}")
        tn += n
        ts += sz
        tp += ph
        tv += vd
    print("-" * 84)
    print(f"{'合计 ' + os.path.basename(base):<44} {tn:>9,} {tp:>8,} {tv:>7,} {ts/1024**3:>9.2f}")
    print(f"用时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
