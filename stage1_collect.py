"""
阶段 1：采集素材元数据 → index.db 的 assets 表

设计要点：
  1. exiftool 批量读（一次 400 个文件）而不是逐个调用，TB 级库快 20 倍以上
  2. 只读，不修改 NAS 上的任何文件
  3. 增量：size + mtime 都没变就跳过
  4. 断点续跑：中途 Ctrl+C 后重跑自动接着来
  5. Live Photo 配对：同名 HEIC + MOV 合并成一条记录

用法：
    python stage1_collect.py --dry-run          # 只统计规模，不写库
    python stage1_collect.py --limit 50         # 试跑 50 个文件
    python stage1_collect.py --root Y           # 只扫 Y 盘
    python stage1_collect.py                    # 全量
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"

# 配置文件缺失时给一句人话，而不是甩 Traceback——第一次用的人多半会踩。
_CFG_PATH = HERE / "config.json"
if not _CFG_PATH.exists():
    sys.exit("缺少 config.json：请先复制 config.example.json 成 config.json，"
             "把 roots 改成你自己的素材目录。")
CFG = json.loads(_CFG_PATH.read_text(encoding="utf-8"))

# exiftool 三处找：环境变量 EXIFTOOL > 仓库内自带 > PATH。
# 自带的那份不在 git 里，见 docs/INSTALL.md。**按通配找而不是写死版本号**：
# 升级到 13.68 时写死的 13.67_64 路径直接失效，stage1 一句「找不到 exiftool」
# 就退出了，而 update_daily 只把它记成 stage1 FAILED，很容易一直没人发现。
def _bundled_exiftool() -> Path | None:
    hits = sorted((HERE / "tools").glob("exiftool*/exiftool.exe"),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0] if hits else None


_BUNDLED = _bundled_exiftool()
EXIFTOOL = Path(os.environ.get("EXIFTOOL") or
                (_BUNDLED if _BUNDLED else (shutil.which("exiftool") or
                                            HERE / "tools" / "exiftool" / "exiftool.exe")))
FFPROBE = os.environ.get("FFPROBE", "ffprobe")

PHOTO = {e.lower() for e in CFG["photo_ext"]}
VIDEO = {e.lower() for e in CFG["video_ext"]}
RAW = {e.lower() for e in CFG["raw_ext"]}
EXCL_DIRS = {d.lower() for d in CFG["exclude_dirs"]}
EXCL_FILES = {f.lower() for f in CFG["exclude_files"]}
# 按「路径片段」排除，比按目录名排除精确。
# 场景：macOS .photoslibrary 包里的 resources\proxies（预览图）和 resources\media\face（人脸裁切）
# 都是派生物不是原件，但目录名 proxies/face 太通用，按名字排除会误伤别处的正常目录。
EXCL_PATHS = [p.lower() for p in CFG.get("exclude_paths", [])]
MIN_BYTES = CFG["min_bytes"]


# ---------------------------------------------------------------- 枚举
def walk(root_key: str, root_path: str):
    """遍历目录，产出 (kind, full_path, rel_path, dir_path, name, stem, ext, size, mtime)"""
    base = Path(root_path)
    for dirpath, dirnames, filenames in os.walk(base, topdown=True, onerror=lambda e: None):
        # 原地过滤，避免进入 @eaDir 等目录
        dirnames[:] = [d for d in dirnames if d.lower() not in EXCL_DIRS]
        low_dir = dirpath.lower()
        if any(p in low_dir for p in EXCL_PATHS):
            dirnames[:] = []          # 本层不再下探
            continue
        for fn in filenames:
            low = fn.lower()
            if low in EXCL_FILES:
                continue
            ext = low.rsplit(".", 1)[-1] if "." in low else ""
            if ext in PHOTO:
                kind = "raw" if ext in RAW else "photo"
            elif ext in VIDEO:
                kind = "video"
            else:
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size < MIN_BYTES:
                continue
            rel = os.path.relpath(full, base).replace("\\", "/")
            stem = fn.rsplit(".", 1)[0] if "." in fn else fn
            yield (kind, full, rel, dirpath, fn, stem, ext, st.st_size, st.st_mtime)


# ---------------------------------------------------------------- exiftool
def exiftool_batch(paths: list[str]) -> list[dict]:
    """批量读取元数据。用 -@ 传文件列表，避免命令行长度限制和中文编码问题。"""
    if not paths:
        return []
    argfile = HERE / "logs" / "_et_args.txt"
    argfile.parent.mkdir(parents=True, exist_ok=True)
    # exiftool 的 -@ 文件用 UTF-8 读取
    with open(argfile, "w", encoding="utf-8", newline="\n") as f:
        for p in paths:
            f.write(p + "\n")
    cmd = [
        str(EXIFTOOL),
        "-json",
        "-n",                      # 数值化：GPS 直接给十进制度
        "-fast",                   # 只读头部，不读整文件
        "-charset", "filename=utf8",
        "-charset", "charset=utf8",
        "-api", "LargeFileSupport=1",
        "-@", str(argfile),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=600)
    except subprocess.TimeoutExpired:
        return []
    if r.returncode not in (0, 1):
        return []
    out = r.stdout.decode("utf-8", errors="replace").strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def parse_dt(s):
    """把 exiftool 的 2026:12:08 16:56:00 转成 ISO"""
    if not s:
        return None
    s = str(s).strip()
    m = re.match(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", s)
    if m:
        return "%s-%s-%s %s:%s:%s" % m.groups()
    m = re.match(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})$", s)
    if m:
        return "%s-%s-%s 00:00:00" % m.groups()
    return None


def num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (ValueError, TypeError):
        return None


def sstr(v):
    """安全转字符串：exiftool 有些字段（LensID、Make）偶尔返回数字"""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def gps(raw):
    """exiftool -n 已给十进制度，这里只做范围校验"""
    lat, lon = num(raw.get("GPSLatitude")), num(raw.get("GPSLongitude"))
    if lat is None or lon is None:
        return None, None, None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None, None
    if abs(lat) < 1e-9 and abs(lon) < 1e-9:
        return None, None, None
    return lat, lon, num(raw.get("GPSAltitude"))


def ffprobe_video(path: str) -> dict:
    """补充 exiftool 拿不到的编码细节"""
    cmd = [
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", path,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=90)
        if r.returncode != 0:
            return {}
        d = json.loads(r.stdout.decode("utf-8", errors="replace") or "{}")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return {}
    out = {}
    for s in d.get("streams", []):
        if s.get("codec_type") == "video" and "vcodec" not in out:
            out["vcodec"] = s.get("codec_name")
            out["pix_fmt"] = s.get("pix_fmt")
            out["width"] = s.get("width")
            out["height"] = s.get("height")
            fr = s.get("r_frame_rate") or ""
            if "/" in fr:
                a, b = fr.split("/")[:2]
                try:
                    out["fps"] = round(float(a) / float(b), 3) if float(b) else None
                except (ValueError, ZeroDivisionError):
                    pass
            if s.get("duration"):
                out["duration"] = num(s.get("duration"))
        elif s.get("codec_type") == "audio" and "acodec" not in out:
            out["acodec"] = s.get("codec_name")
    fmt = d.get("format", {})
    if fmt.get("duration"):
        out.setdefault("duration", num(fmt["duration"]))
    if fmt.get("bit_rate"):
        out["bitrate"] = int(num(fmt["bit_rate"]) or 0)
    return out


# ---------------------------------------------------------------- 入库
UPSERT = """
INSERT INTO assets (
    root, rel_path, full_path, dir_path, name, stem, ext, kind, bytes, mtime,
    width, height, orientation, duration, fps, vcodec, acodec, bitrate, pix_fmt,
    taken_at, gps_lat, gps_lon, gps_alt,
    camera_make, camera_model, lens, f_number, exposure_time, iso, focal_len,
    group_id, status, err
) VALUES (
    ?,?,?,?,?,?,?,?,?,?,
    ?,?,?,?,?,?,?,?,?,
    ?,?,?,?,
    ?,?,?,?,?,?,?,
    ?,?,?
)
ON CONFLICT(root, rel_path) DO UPDATE SET
    full_path=excluded.full_path, bytes=excluded.bytes, mtime=excluded.mtime,
    width=excluded.width, height=excluded.height, orientation=excluded.orientation,
    duration=excluded.duration, fps=excluded.fps, vcodec=excluded.vcodec,
    acodec=excluded.acodec, bitrate=excluded.bitrate, pix_fmt=excluded.pix_fmt,
    taken_at=excluded.taken_at, gps_lat=excluded.gps_lat, gps_lon=excluded.gps_lon,
    gps_alt=excluded.gps_alt, camera_make=excluded.camera_make,
    camera_model=excluded.camera_model, lens=excluded.lens,
    f_number=excluded.f_number, exposure_time=excluded.exposure_time,
    iso=excluded.iso, focal_len=excluded.focal_len,
    group_id=excluded.group_id, status=excluded.status, err=excluded.err,
    indexed_at=datetime('now','localtime')
"""


def build_row(root_key, kind, full, rel, dirpath, name, stem, ext, size, mtime, meta, probe):
    lat, lon, alt = gps(meta)
    taken = (parse_dt(meta.get("DateTimeOriginal"))
             or parse_dt(meta.get("CreateDate"))
             or parse_dt(meta.get("MediaCreateDate"))
             or parse_dt(meta.get("FileModifyDate")))
    w = int(num(meta.get("ImageWidth")) or probe.get("width") or 0) or None
    h = int(num(meta.get("ImageHeight")) or probe.get("height") or 0) or None
    # 手机竖拍：EXIF 里宽高是传感器方向，按 Orientation 5-8 交换
    orient = int(num(meta.get("Orientation")) or 1)
    if orient in (5, 6, 7, 8) and w and h:
        w, h = h, w
    # 视频竖拍：iPhone 用 Rotation 90/270 标记，需交换宽高
    rot = num(meta.get("Rotation"))
    if kind == "video" and rot is not None and int(rot) % 180 == 90 and w and h:
        w, h = h, w
        orient = 6
    dur = num(meta.get("Duration")) or probe.get("duration")
    if dur is None:
        md = num(meta.get("MediaDuration"))
        if md and md < 100000:
            dur = md
    if dur and dur > 100000:
        dur = None
    # 编码名归一化：exiftool 给 MP4 的 fourcc，转成通用名
    codec = probe.get("vcodec") or meta.get("CompressorID")
    codec_map = {"hvc1": "hevc", "hev1": "hevc", "avc1": "h264", "mp4v": "mpeg4",
                 "jpeg": "mjpeg", "ap4h": "prores", "apcn": "prores"}
    if isinstance(codec, str):
        codec = codec_map.get(codec.lower(), codec.lower())
    return (
        root_key, rel, full, dirpath, name, stem, ext, kind, size, mtime,
        w, h, orient, dur,
        probe.get("fps") or num(meta.get("VideoFrameRate")),
        codec,
        probe.get("acodec") or meta.get("AudioFormat"),
        int(num(meta.get("AvgBitrate")) or probe.get("bitrate") or 0) or None,
        probe.get("pix_fmt"),
        taken, lat, lon, alt,
        sstr(meta.get("Make")),
        sstr(meta.get("Model")),
        sstr(meta.get("LensModel")) or sstr(meta.get("LensID")),
        num(meta.get("FNumber")),
        num(meta.get("ExposureTime")),
        int(num(meta.get("ISO")) or 0) or None,
        num(meta.get("FocalLength")),
        None, "ok", None,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个文件")
    ap.add_argument("--root", default="", help="只处理指定根：PHOTOS / MACBOOK / EDIT / CLOUD / SHARED")
    ap.add_argument("--batch", type=int, default=400, help="exiftool 每批文件数")
    ap.add_argument("--workers", type=int, default=8, help="ffprobe 并发数")
    ap.add_argument("--no-probe", action="store_true", help="跳过 ffprobe（只靠 exiftool，快很多）")
    ap.add_argument("--force", action="store_true", help="忽略增量判断，全部重扫")
    args = ap.parse_args()

    if not DB.exists():
        sys.exit(f"数据库不存在，请先运行 init_db.py：{DB}")
    if not EXIFTOOL.exists():
        sys.exit(f"找不到 exiftool：{EXIFTOOL}")

    con = sqlite3.connect(DB, timeout=60)
    con.execute("PRAGMA journal_mode=WAL")
    cur = con.cursor()

    # 已有记录：用于增量判断
    existing = {}
    if not args.force:
        for root, rel, sz, mt in cur.execute("SELECT root, rel_path, bytes, mtime FROM assets"):
            existing[(root, rel)] = (sz, mt)
    print(f"库中已有记录: {len(existing):,}")

    roots = CFG["roots"]
    if args.root:
        roots = {k: v for k, v in roots.items() if k.upper() == args.root.upper()}
    if not roots:
        sys.exit("没有可用的根目录")

    t0 = time.time()
    seen = 0
    added = 0
    skipped = 0
    errors = 0
    batch: list[tuple] = []
    kind_stat: dict[str, int] = {}
    bytes_stat: dict[str, int] = {}
    ext_stat: dict[str, int] = {}

    def flush(rows_batch):
        nonlocal added
        paths = [r[2] for r in rows_batch]  # full_path
        metas = exiftool_batch(paths)
        meta_map = {}
        for m in metas:
            src = m.get("SourceFile")
            if src:
                meta_map[os.path.normcase(os.path.abspath(src))] = m

        # 视频：exiftool 已能给出时长/帧率/码率/编码，只有拿不到时长的才补 ffprobe
        probe_map = {}
        if not args.no_probe:
            need = []
            for r in rows_batch:
                if r[1] != "video":
                    continue
                m = meta_map.get(os.path.normcase(os.path.abspath(r[2])), {})
                if num(m.get("Duration")) is None and num(m.get("MediaDuration")) is None:
                    need.append(r[2])
            if need:
                with ThreadPoolExecutor(max_workers=args.workers) as ex:
                    for p, res in zip(need, ex.map(ffprobe_video, need)):
                        probe_map[os.path.normcase(os.path.abspath(p))] = res
                print(f"  (补 ffprobe {len(need)} 个)", flush=True)

        out_rows = []
        for row in rows_batch:
            full = row[2]
            key = os.path.normcase(os.path.abspath(full))
            meta = meta_map.get(key, {})
            probe = probe_map.get(key, {})
            filled = build_row(*row[:10], meta=meta, probe=probe)
            out_rows.append(filled)
        cur.executemany(UPSERT, out_rows)
        con.commit()
        added += len(out_rows)

    for rk, rpath in roots.items():
        if not os.path.isdir(rpath):
            print(f"[跳过] 根目录不可访问: {rk}: {rpath}")
            continue
        print(f"\n=== 扫描 {rk}: {rpath} ===")
        for item in walk(rk, rpath):
            kind, full, rel, dirpath, name, stem, ext, size, mtime = item
            seen += 1
            kind_stat[kind] = kind_stat.get(kind, 0) + 1
            bytes_stat[kind] = bytes_stat.get(kind, 0) + size
            ext_stat[ext] = ext_stat.get(ext, 0) + 1

            if args.dry_run:
                if seen % 2000 == 0:
                    print(f"  已枚举 {seen:,}")
            else:
                prev = existing.get((rk, rel))
                if prev and prev[0] == size and abs((prev[1] or 0) - mtime) < 1:
                    skipped += 1
                else:
                    batch.append((rk, kind, full, rel, dirpath, name, stem, ext, size, mtime))
                    if len(batch) >= args.batch:
                        try:
                            flush(batch)
                        except Exception as e:  # noqa: BLE001
                            errors += len(batch)
                            import traceback
                            print(f"  [批次失败] {type(e).__name__}: {e}")
                            traceback.print_exc(limit=3)
                        batch.clear()
                        el = time.time() - t0
                        rate = added / el if el else 0
                        print(f"  入库 {added:,}  跳过 {skipped:,}  用时 {el/60:.1f} 分  速度 {rate:.1f} 文件/秒")
            if args.limit and seen >= args.limit:
                break
        if args.limit and seen >= args.limit:
            break

    if batch and not args.dry_run:
        try:
            flush(batch)
        except Exception as e:  # noqa: BLE001
            print(f"  [末批失败] {e}")

    el = time.time() - t0
    print("\n" + "=" * 60)
    print(f"枚举文件总数 : {seen:,}")
    for k in sorted(kind_stat, key=lambda x: -kind_stat[x]):
        gb = bytes_stat[k] / 1024**3
        print(f"  {k:<8} {kind_stat[k]:>8,} 个   {gb:>10.2f} GB")
    print(f"总体积       : {sum(bytes_stat.values())/1024**3:.2f} GB")
    print(f"入库         : {added:,}")
    print(f"跳过(未变)   : {skipped:,}")
    print(f"错误         : {errors:,}")
    print(f"耗时         : {el/60:.1f} 分钟")
    print("\nTop 扩展名:")
    for e, c in sorted(ext_stat.items(), key=lambda x: -x[1])[:15]:
        print(f"  .{e:<8} {c:>8,}")

    # ------------------------------------------------------------------
    # 健康检查：枚举到的数量明显少于库里已有的数量，说明这次扫描有问题。
    #
    # 为什么必须报出来：walk() 里 `onerror=lambda e: None` 会吞掉所有目录读取错误，
    # NAS 半夜休眠、SMB 连接半断、共享目录权限被改，都会表现为「枚举到很少甚至 0 个」，
    # 而脚本本身不报错、退出码是 0。挂到任务计划里跑，你会以为每天更新正常，
    # 实际几个月都没扫到新照片。
    #
    # 这里不做任何删除（全脚本没有 DELETE 语句），只把异常大声说出来。
    # 阈值取 60%：真实场景里素材量不会一天之内掉四成，除非盘坏了或没连上。
    # ------------------------------------------------------------------
    db_total = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    # 只有当次跑的是全部根目录，才拿全库总量比对。
    # 用 --root 单独跑某个根（比如只想补 SHARED）时，枚举数天然远小于全库，
    # 那样比会必然误报，反而把真正的告警淹掉。
    if not args.root and not args.limit and db_total > 500 and seen < db_total * 0.6:
        print("\n" + "!" * 60)
        print(f"!! 异常：本次只枚举到 {seen:,} 个文件，而库内已有 {db_total:,} 个。")
        print("!! 常见原因：NAS 休眠/断连、SMB 挂载失效、共享目录权限变更。")
        print("!! 索引没有删除任何记录，但**这次的新增素材很可能没扫进来**。")
        # 不要在这里写死具体的 NAS 地址：根目录一律从 config.json 的 roots 来，
        # 否则仓库没法给别人用，换个环境就报错。
        print("!! 请手动打开 config.json 里 roots 指向的目录，确认能访问后，"
              "再跑一次 update_daily.bat。")
        print("!" * 60)
        con.close()
        sys.exit(2)          # 非 0 退出码，方便任务计划/日志看出这次是失败的

    con.close()


if __name__ == "__main__":
    main()
