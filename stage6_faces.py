"""
阶段 6：人脸检测 + 特征提取（为「按人名搜索」做准备）

思路和群晖 Photos 一样：先检测每张照片里的人脸，给每张脸算一个 512 维特征，
再把"长得像的"聚成一个人，最后给人起名字。分三步：

    stage6_faces.py          检测 + 提特征   →  faces 表 + faces_out/ 人脸小图
    tools/cluster_faces.py   聚类            →  faces.cluster_id
    界面上命名（人物页签）    →  faces.name

为什么默认从 NAS 读原图，而不是用现成的 320px 缩略图
----------------------------------------------------
实测过：320px 缩略图里，原图 4032px 中 100px 的人脸只剩 8px，
MTCNN 根本检不出来。缩略图只能认出"大头照"级别的人脸，
家庭合影里站在后排的人全丢。所以要做这件事，绕不开重读原图。

    --source thumbs   快（读本地 320px），但只认大脸，用来验证流程
    --source origin   慢（要过一遍 NAS，约 474GB），但检出率正常

断点续跑
--------
每处理完一张照片（不管有没有脸）都会往 face_scan 表记一行。
没有这张表的时候，跳过条件是"没有脸的素材不在 faces 表里"，
结果每次重跑都会重新读一遍所有没人脸的照片——而读 NAS 原图恰恰是最慢的一步。
现在中断了直接重跑同一条命令就行，已扫描过的自动跳过。

用法：
    # 先跑 50 张看速度
    venv\\Scripts\\python.exe stage6_faces.py --limit 50

    # 近几年先跑（出结果最快）
    venv\\Scripts\\python.exe stage6_faces.py --since 2022-01-01

    # 全量
    venv\\Scripts\\python.exe stage6_faces.py

    # 想从头再来
    venv\\Scripts\\python.exe stage6_faces.py --redo
"""
from __future__ import annotations

import argparse
import sqlite3
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"
THUMBS = HERE / "thumbs"
FRAMES = HERE / "frames"        # 视频抽帧（--source frame 用）
FACES_OUT = HERE / "faces_out"
# 想让正在跑的循环停下来，建这个文件就行（不用去杀进程，杀进程会丢当前批次的记录）
STOP_FILE = HERE / "STOP_FACES"

# iPhone 默认存 HEIC（本库 10,817 张，占照片的 39%）。
# 不给 PIL 注册 heif 解码器，Image.open 会直接抛 UnidentifiedImageError，
# 表现为"最新几年的照片全部读取失败"——恰恰是有人脸的那一批。
try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception as _e:                                    # 没装就退化成只认 JPG
    print(f"警告：pillow-heif 未就绪（{_e}），HEIC 照片会被跳过")

# 检测时把长边压到这个值：再大也不会更准，只是白费显存和时间。
# 1600 能保住原图 100px 的脸（缩放后 40px，MTCNN 稳检）。
MAX_SIDE = 1600


def ensure_table(con):
    cols = [r[1] for r in con.execute("PRAGMA table_info(faces)")]
    if cols and ("x1" in cols or "emb" not in cols):
        con.execute("DROP TABLE faces")          # 早期试跑留下的旧结构，直接重建
    con.execute("""
        CREATE TABLE IF NOT EXISTS faces (
            id         INTEGER PRIMARY KEY,
            asset_id   INTEGER NOT NULL,
            face_idx   INTEGER NOT NULL,
            det_score  REAL,
            emb        BLOB,
            cluster_id INTEGER,
            name       TEXT,
            UNIQUE (asset_id, face_idx)
        )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_faces_asset ON faces(asset_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_faces_cluster ON faces(cluster_id)")
    # 已扫描台账：记录"这张照片我看过了，里面有 N 张脸"。
    # 和 faces 表分开，是为了让"0 张脸"也能留下痕迹，否则断点续跑等于没有。
    con.execute("""
        CREATE TABLE IF NOT EXISTS face_scan (
            asset_id INTEGER PRIMARY KEY,
            n_faces  INTEGER NOT NULL DEFAULT 0,
            status   TEXT,            -- ok / noface / fail
            ts       TEXT
        )""")
    con.commit()


def face_crop_path(asset_id: int, idx: int) -> Path:
    sub = FACES_OUT / f"{asset_id:08d}"[-2:]
    return sub / f"{asset_id:08d}_{idx}.jpg"


def load_image(path: Path, source: str):
    from PIL import Image, ImageOps

    im = Image.open(path)
    if source == "origin":
        # draft 让 libjpeg 在解码阶段就直接按 1/2、1/4、1/8 出图，
        # 4032px 的 iPhone 原图解码从 ~0.45 秒降到 ~0.10 秒，中转内存也小一大截。
        # 必须在 exif_transpose / convert 之前调用——那时像素还没真正解码。
        if im.format == "JPEG":
            im.draft("RGB", (MAX_SIDE, MAX_SIDE))
        # iPhone 的竖拍照片像素是横着存的，靠 EXIF Orientation 标记旋转。
        # 不按 EXIF 转正，人脸检测会把人脸当成侧躺的，检出率明显下降。
        im = ImageOps.exif_transpose(im)
    im = im.convert("RGB")
    if max(im.size) > MAX_SIDE:
        # draft 已经把边长压到 2016 左右了，这里只做最后一档，用 BILINEAR 就够，
        # LANCZOS 在同尺寸下要慢 3 倍，对检测结果没有区别。
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.BILINEAR)
    return im


def save_crop(tensor, path: Path):
    """把对齐后的 160x160 人脸存成 jpg，给人脸命名页面用。

    tensor 是标准化过的（(x-0.5)/0.5），要反归一化回 0-255 才像正常照片。
    """
    from PIL import Image

    arr = (tensor.permute(1, 2, 0).numpy() * 0.5 + 0.5) * 255
    img = Image.fromarray(arr.clip(0, 255).astype("uint8"))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "JPEG", quality=88)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["origin", "thumbs", "frame"], default="origin",
                    help="origin=读原图；thumbs=读320px缩略图；frame=读视频已抽好的 f0.jpg（配合 --kind video）")
    ap.add_argument("--limit", type=int, default=0, help="只处理 N 个（0=全部），用于试跑")
    ap.add_argument("--redo", action="store_true", help="重跑已经扫描过的")
    ap.add_argument("--min-face", type=int, default=16, help="最小人脸边长（像素）")
    ap.add_argument("--prob", type=float, default=0.90, help="检测置信度门槛")
    # 实测对比（同一批照片）：
    #   min16 + thr .6/.7/.7  -> 22012 检出 2 张脸
    #   min14 + thr .5/.6/.6  -> 22012 检出 3 张脸，22368 从 1 张变 2 张
    # 放宽是因为家庭照片里后排的人脸本来就小，漏检比误检代价大得多：
    # 误检出来的路人脸聚不成簇，用户不命名就行，不碍事。
    ap.add_argument("--thr", default="0.5,0.6,0.6", help="MTCNN 三级阈值，逗号分隔")
    ap.add_argument("--kind", default="photo", choices=["photo", "video", "all"],
                    help="photo=只处理照片（默认）；video=只处理视频（须配 --source frame）；all=照片+视频")
    # 实测（同一批 80 张 HEIC，RTX 4070 Laptop）：
    #   workers=6 -> 0.8 个/秒   workers=4 -> 2.6 个/秒   workers=3 -> 3.8 个/秒
    # 越并发越慢，因为 HEIC 解码是纯 CPU 的，6 个线程把核占满之后，
    # 主线程做 MTCNN 前处理和落盘反而抢不到 CPU。3 个刚好把 NAS 读盘和 GPU 计算盖住。
    ap.add_argument("--workers", type=int, default=3, help="读图线程数")
    # 按拍摄时间从新到旧处理：先出的结果就是最有用的（近几年手机拍的都是高清正脸），
    # 老照片（2006 年 30 万像素那种）跑一整天也聚不出几个人。
    ap.add_argument("--since", default="", help="只处理这个日期之后的，如 2024-01-01")
    ap.add_argument("--years", type=int, default=0,
                    help="只跑最近 N 年（按拍摄时间从新到旧），0=不限。"
                         "配合 --order taken_desc 用：先跑近几年的，"
                         "过几天再跑一次不带 --years 的把老照片补上。")
    ap.add_argument("--order", default="taken_desc",
                    choices=["taken_desc", "id", "size_desc"],
                    help="taken_desc=从新到旧（默认）；id=按 id；size_desc=先跑大文件")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    ensure_table(con)

    where = ["a.status = 'ok'", "a.kind != 'live'"]
    # 用户在界面上删掉的素材就别再花 GPU 去算了
    try:
        con.execute("SELECT asset_id FROM hidden_asset LIMIT 1")
        where.append("a.id NOT IN (SELECT asset_id FROM hidden_asset)")
    except sqlite3.OperationalError:
        pass          # 表还没建过，说明一张都没删
    if args.since:
        where.append(f"a.taken_at >= '{args.since}'")
    if args.years:
        # 拍摄时间缺失的照片（文件被改过、EXIF 丢了）按"最老"处理，
        # 这样 --years 不会把它们漏掉，只会把它们排到最后。
        cut = (datetime.now() - timedelta(days=365 * args.years)).strftime("%Y-%m-%d")
        where.append(f"(a.taken_at IS NULL OR a.taken_at >= '{cut}')")
        print(f"--years {args.years}：只跑 {cut} 之后的照片")
    if args.kind == "photo":
        # 视频要读整条原文件才能抽一帧，4,529 条视频比 27,554 张照片还慢，
        # 而视频里的人脸通常一闪而过、聚类价值低。先用照片把人物库建起来。
        where.append("a.kind = 'photo'")
    elif args.kind == "video":
        # 视频从 stage2 已抽好的 f0.jpg 检测（--source frame），不用再读整条原片。
        # 只处理有帧的视频：frame_failed / 黑帧的没有 f0，跳过后自然不进人物检索。
        where.append("a.kind = 'video'")
    if not args.redo:
        # 只跳过真正扫完的（ok / noface）。失败的（fail）下轮还要再试一次，
        # 否则 NAS 抖一下、或者缺个解码器，那批照片就被永久判定成"扫过了"。
        where.append("a.id NOT IN (SELECT asset_id FROM face_scan "
                     "WHERE status IN ('ok','noface'))")
    order = {"taken_desc": "a.taken_at DESC, a.id DESC", "id": "a.kind, a.id",
             "size_desc": "a.bytes DESC"}[args.order]
    sql = f"""
        SELECT a.id, a.full_path, a.kind, a.taken_at
        FROM assets a
        WHERE {' AND '.join(where)}
        ORDER BY {order}
    """
    todo = list(con.execute(sql))
    if args.limit:
        todo = todo[:args.limit]

    # 按年份分组，好在进度里显示"现在扫到哪一年了"。
    # 排序已经是新→旧，所以年份也是从新到旧递减；用户一眼能看出"先近后远"。
    year_of = {t[0]: (str(t[3])[:4] if t[3] else "无拍摄时间") for t in todo}
    years = [year_of[t[0]] for t in todo]
    cur_year = [years[0]] if years else [""]

    already = con.execute("SELECT COUNT(*) FROM face_scan "
                          "WHERE status IN ('ok','noface')").fetchone()[0]
    print(f"待处理 {len(todo):,} 个素材（来源：{args.source}；已扫描过 {already:,} 个）")
    if years:
        from collections import Counter
        yc = Counter(years)
        print("按年份（新→旧）：" + "　".join(
            f"{y} {n:,}" for y, n in sorted(yc.items(), reverse=True)[:12])
            + ("　…" if len(yc) > 12 else ""))
    else:
        print("没有要处理的，全部扫描过了。要重来加 --redo")
        return

    import torch
    from facenet_pytorch import MTCNN, InceptionResnetV1

    device = "cuda" if torch.cuda.is_available() else "cpu"
    # 读图是多线程的（workers 个线程），每个 torch 算子再开 20 个线程纯属互相抢核：
    # 实测 12 张 HEIC，workers=6 + torch 单线程 2.53 个/秒，比不限制还略快。
    torch.set_num_threads(1)
    print(f"设备：{device}  torch 线程 {torch.get_num_threads()}")
    # keep_all=True：一张合影里所有脸都要，不要只留最大的那张
    thr = [float(x) for x in args.thr.split(",")]
    mtcnn = MTCNN(keep_all=True, device=device, min_face_size=args.min_face,
                  thresholds=thr, factor=0.709)
    resnet = InceptionResnetV1(pretrained="vggface2").eval().to(device)
    print("模型已加载（vggface2，512 维）", flush=True)

    def path_of(full_path: str, aid: int) -> Path:
        if args.source == "thumbs":
            return THUMBS / f"{aid:08d}"[-2:] / f"{aid:08d}.webp"
        if args.source == "frame":
            # 视频不读原片（PIL 打不开 MOV/MP4），读 stage2 抽好的 f0.jpg。
            # HDR 视频的 f0 已带 tone mapping，颜色正常，不影响人脸检测。
            return FRAMES / f"{aid:08d}" / "f0.jpg"
        return Path(full_path)

    def load(item):
        aid, full_path, _kind, _taken = item
        try:
            return aid, load_image(path_of(full_path, aid), args.source)
        except Exception as e:
            return aid, e

    def prefetch(pool):
        """有界预取：同时在飞的读图任务最多 workers*2 个。

        ThreadPoolExecutor.map 会把 2.7 万个任务一次性全提交，2.7 万个 NAS 文件
        同时排队打开，而解码好的图会一直堆在结果缓冲区里等 GPU——
        消费端比读图慢，缓冲区就越积越大，内存几百 MB 上千 MB 地涨。
        """
        it = iter(todo)
        pending = deque()
        for _ in range(args.workers * 2):
            try:
                pending.append(pool.submit(load, next(it)))
            except StopIteration:
                break
        while pending:
            yield pending.popleft().result()
            try:
                pending.append(pool.submit(load, next(it)))
            except StopIteration:
                pass

    t0 = time.time()
    done = 0
    n_faces = 0
    n_noface = 0
    n_fail = 0
    n_stop = 0
    fail_msgs: list[str] = []   # 只留前几条，否则日志被刷屏

    def note_fail(aid, err):
        """记失败原因。上一版只数了个数不记原因，结果 HEIC 解码器没注册这事儿
        被"读取失败 52 个"一句带过，白跑一轮。"""
        nonlocal n_fail
        n_fail += 1
        if len(fail_msgs) < 5:
            fail_msgs.append(f"{aid}: {type(err).__name__} {err}")
    pool = ThreadPoolExecutor(max_workers=args.workers)
    stopped = False

    def record(aid, status, ts, rows=()):
        """一张照片的结果立刻写库并提交。

        为什么要逐张提交，而不是攒一批：事务是在 `faces` 那条 INSERT 上开的，
        进程里只有一个连接，攒 10 条提交一次 = 写锁连着攥 20 多秒（现在 0.4 个/秒
        更糟，能攥到 25 秒）。界面点「删除」的 INSERT 只能排队，用户就卡在
        "确认删除"上十几秒——这才是删除慢的真正原因。
        逐张提交后写锁只持几毫秒；WAL + synchronous=NORMAL 下 commit 只是往
        -wal 尾部追加，不 fsync，实测对吞吐没有影响。
        """
        if rows:
            con.executemany(
                "INSERT OR REPLACE INTO faces(asset_id,face_idx,det_score,emb) "
                "VALUES (?,?,?,?)", rows)
        con.execute("INSERT OR REPLACE INTO face_scan(asset_id,n_faces,status,ts) "
                    "VALUES (?,?,?,?)", (aid, len(rows), status, ts))
        con.commit()

    def report():
        el = max(time.time() - t0, 1e-6)
        spd = done / el
        eta = (len(todo) - done) / spd / 60 if spd else 0
        total = con.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
        # GPU 显存：memo 里"越跑越慢"的嫌疑犯之一就是 autograd 图没释放
        gpu = ""
        if device == "cuda":
            import torch as _t
            gpu = f"  显存 {_t.cuda.memory_allocated()/1048576:.0f}/" \
                  f"{_t.cuda.memory_reserved()/1048576:.0f} MB"
        # 扫到哪一年了：让"先近后远"这件事在日志里看得见
        yr = years[done - 1] if 0 < done <= len(years) else "?"
        print(f"  {done:,}/{len(todo):,}  {spd:.1f} 个/秒  扫到 {yr} 年  "
              f"本次检出 {n_faces:,} 张脸  累计 {total:,}  剩余 {eta:.0f} 分钟{gpu}",
              flush=True)

    for res in prefetch(pool):
        aid, im = res
        done += 1
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # 进度和停止检查都放在 continue 之前。
        # 以前放在循环末尾，结果"没有脸的照片不打印进度"，
        # 跑了 16 分钟日志只有三行，看起来像卡死了。
        if done % 50 == 0:
            report()
        if done % 20 == 0 and STOP_FILE.exists():
            print(" 检测到 STOP_FACES 文件，停止（已扫描进度都存好了，重跑同一条命令即可续）")
            stopped = True
            break

        if isinstance(im, Exception) or im is None:
            note_fail(aid, im if isinstance(im, Exception) else RuntimeError("打开得到空图"))
            record(aid, "fail", ts)
            continue
        try:
            # 一次调用同时完成「检测 + 关键点对齐 + 裁切」。
            # 分两步（先 detect 再 extract）会让 MTCNN 把同一张图检测两遍，
            # 实测慢近一倍——它内部 extract 会自己再 detect 一次。
            # no_grad 必须显式加：MTCNN 内部的前处理/后处理有部分不在 no_grad
            # 范围内，长跑会一直往显存里堆 autograd 图，吞吐越跑越低。
            with torch.no_grad():
                faces, probs = mtcnn(im, return_prob=True)
        except Exception as e:
            note_fail(aid, e)
            record(aid, "fail", ts)
            continue
        del im
        # 没检测到时 faces 是 None；检测到时是 (N,3,160,160) 的 Tensor。
        # 这里不能用 `if not faces` —— Tensor 的布尔值会抛 "ambiguous" 异常。
        if faces is None or len(faces) == 0:
            n_noface += 1
            record(aid, "noface", ts)
            continue
        keep = [(f, float(p)) for f, p in zip(faces, probs)
                if p is not None and float(p) >= args.prob]
        if not keep:
            n_noface += 1
            record(aid, "noface", ts)
            continue
        with torch.no_grad():
            emb = resnet(torch.stack([f for f, _ in keep]).to(device)).cpu().numpy()
        emb = emb / (np.linalg.norm(emb, axis=1, keepdims=True) + 1e-9)

        rows = []
        for idx, ((f, p), e) in enumerate(zip(keep, emb)):
            rows.append((aid, idx, float(p), e.astype(np.float16).tobytes()))
            try:
                save_crop(f, face_crop_path(aid, idx))
            except Exception:
                pass
        n_faces += len(rows)
        record(aid, "ok", ts, rows)

    pool.shutdown(wait=False, cancel_futures=True)

    el = time.time() - t0
    if done:
        report()
    total_assets = con.execute("SELECT COUNT(DISTINCT asset_id) FROM faces").fetchone()[0]
    total_faces = con.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
    scanned = con.execute("SELECT COUNT(*) FROM face_scan").fetchone()[0]
    print(f"\n{'中途停止' if stopped else '完成'}：{el/60:.1f} 分钟，累计扫描 {scanned:,} 个素材")
    print(f"  本次 {done:,} 个：检出人脸 {done - n_noface - n_fail:,} 个，"
          f"没有脸 {n_noface:,} 个，读取失败 {n_fail:,} 个")
    for m in fail_msgs:
        print(f"    失败样例 → {m}")
    print(f"faces 表累计：{total_faces:,} 张脸，来自 {total_assets:,} 个素材")
    if not stopped:
        print("下一步：venv\\Scripts\\python.exe tools\\cluster_faces.py")
    con.close()


if __name__ == "__main__":
    main()
