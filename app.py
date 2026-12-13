"""
阶段 6：素材检索界面（Streamlit）

启动：
    D:\\media-index\\run_ui.bat     （双击）
或：
    D:\\media-index\\venv\\Scripts\\streamlit run D:\\media-index\\app.py

核心不是"看照片"，而是**按分项条件筛出可用的短视频素材**：
    曝光合格 + 竖屏友好 + 时长 3-60 秒 + 分辨率 >= 1080p

三个页签：
    网格浏览   —— 缩略图墙，按分数/时间排序，点开看详情
    按地点分组 —— 同一批结果按 GPS 地点分开摆，找"那次旅行拍的"最顺手
    已选素材   —— 勾过的素材，一键复制到本机目录 + 导出 CSV 详情
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import socket
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import streamlit as st

import video_preview as VP

HERE = Path(__file__).resolve().parent
DB = HERE / "index.db"

# ---------------------------------------------------------------- 性能埋点
# 界面卡的时候要知道「卡在哪一步」，别靠猜。每次脚本运行（= 浏览器里每点一下
# 都会触发一次）把各段耗时写进 logs\ui_perf.log，一行一次运行：
#     [19:41:02] run=1234ms │ load 18 │ filter 62 │ export 240 │ cards 610 │ 60张图
# 慢于阈值的段落会单独列出。关掉：设环境变量 MEDIA_UI_PERF=0。
# 日志超过 2MB 自动滚一份 .1，不会无限长大。
PERF_ON = os.environ.get("MEDIA_UI_PERF", "1") != "0"
PERF_LOG = HERE / "logs" / "ui_perf.log"
PERF_LOG_MAX = 2 * 1024 * 1024
_PERF: dict[str, float] = {}
_RUN_T0 = time.perf_counter()


@contextmanager
def perf(label: str, warn_ms: float = 0):
    """给一段代码计时，累积到本次运行的 _PERF 里。

    warn_ms > 0 时，超过这个耗时会多打一行明细——用来盯住"本该很快却慢了"
    的段落（比如缓存命中却还要 200ms 的 load）。
    """
    if not PERF_ON:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        dt = (time.perf_counter() - t0) * 1000
        _PERF[label] = _PERF.get(label, 0.0) + dt
        if warn_ms and dt > warn_ms:
            _perf_write(f"  ! {label} 慢：{dt:.0f}ms（阈值 {warn_ms:.0f}ms）")


def _perf_write(line: str):
    try:
        PERF_LOG.parent.mkdir(exist_ok=True)
        if PERF_LOG.exists() and PERF_LOG.stat().st_size > PERF_LOG_MAX:
            shutil.move(str(PERF_LOG), str(PERF_LOG) + ".1")
        with open(PERF_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:      # noqa: BLE001  记日志失败绝不能让界面挂掉
        pass


def perf_flush(note: str = ""):
    """一次脚本运行结束时把汇总行写进日志。"""
    if not PERF_ON or not _PERF:
        return
    total = (time.perf_counter() - _RUN_T0) * 1000
    parts = " │ ".join(f"{k} {v:.0f}" for k, v in
                       sorted(_PERF.items(), key=lambda kv: -kv[1]))
    _perf_write(f"[{datetime.now():%H:%M:%S}] run={total:.0f}ms │ {parts}"
                + (f" │ {note}" if note else ""))
    _PERF.clear()



def db_conn():
    """连索引库。慢一点也要等，别直接抛 database is locked。

    库是 WAL 模式，后台跑人脸检测/建向量时一直在写；默认 5 秒的忙等
    在那种时候不够用，用户点一下"保存名字"就会看到一坨红字报错。
    读也一样走这里，省得每处单独记参数。
    """
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con

THUMBS = HERE / "thumbs"
FACES_OUT = HERE / "faces_out"
CLIP_MODEL = "OFA-Sys/chinese-clip-vit-large-patch14"
_local_clip = HERE / "models" / "chinese-clip-vit-large-patch14"
CLIP_SRC = str(_local_clip) if (_local_clip / "config.json").exists() else CLIP_MODEL

# 复制素材的默认目标。放在用户目录下比较直观，也能自己改。
DEFAULT_DEST = str(Path.home() / "Pictures" / "素材挑选")

# ---- 人物打标状态
# faces.name 有三态：有名字 / 空（检测到但没打标）/ 哨兵名 UNKNOWN_PERSON（明确「不认识」）。
# 为什么「不认识」也写进 name 而不是另开表：cluster_faces 重聚类时按 face id 把旧名字
# 继承到新簇（tools/cluster_faces.py:134），写进 name 才跟着走，另开表就会丢。
UNKNOWN_PERSON = "不认识"
# 用户手填这些词一律归一成哨兵值，免得「陌生人」「路人」各成一派、筛不出来
UNKNOWN_ALIASES = {"不认识", "不认识的人", "陌生人", "路人", "路人甲",
                   "未知", "不知道", "无关"}

# 侧栏筛选里的三个「分组」选项：不是人名，选中即按组筛（整组一键选中，不用翻页找）
GROUP_NAMED = "✅ 已打标"
GROUP_UNNAMED = "❓ 未打标"
GROUP_UNKNOWN = "⛔ 不认识"
TAG_GROUPS = (GROUP_NAMED, GROUP_UNNAMED, GROUP_UNKNOWN)

SCORE_LABELS = {
    "exposure_score": "曝光",
    "sharpness_score": "清晰度",
    "composition_score": "构图",
    "vertical_score": "竖屏友好",
    "total_score": "综合",
}

st.set_page_config(page_title="素材索引", layout="wide", page_icon="🎬")

# 卡片工具栏的紧凑样式（v1.11.0「一行五项」）。
#
# 为什么非压不可：卡片最宽约 200px，窄窗口（1280 屏 6 列）只有 150px。Streamlit
# 按钮默认 padding .25rem .75rem、min-height 2.5rem，五项（勾选 + 改/删/帧/详）
# 加起来约 250px，必然换行。压到 padding .3rem、高 1.85rem 之后约 132px，两种
# 宽度都放得下。
#
# 作用域：st.container(key="cardgrid_xxx") 会在 DOM 上生成 st-key-cardgrid_xxx
# 类名（见前端 Cf()：`st-key-` + key 里非 [a-zA-Z0-9_-] 的字符换成 `-`）。这里
# 只用属性前缀匹配，所以侧栏、三个弹窗、导出区的按钮一律不受影响。
#
# 升级 Streamlit 后要复核一次：stButton / stCheckbox 是前端内部 testid，改了名
# 这段就静默失效，表现是所有按钮忽然变高变宽、这一行又换行。
# tools/test_card_row.py 会锁住「CSS 在、作用域对、五项齐全」，但视觉只能肉眼看。
CARD_CSS = """
<style>
[class*="st-key-cardgrid_"] [data-testid="stButton"] button {
  padding: 0 .3rem;
  min-height: 1.85rem;
  line-height: 1.2;
}
[class*="st-key-cardgrid_"] [data-testid="stCheckbox"] { margin: 0; }
[class*="st-key-cardgrid_"] [data-testid="stCheckbox"] label { gap: .3rem; }
</style>
"""
st.markdown(CARD_CSS, unsafe_allow_html=True)


@st.cache_resource(show_spinner="加载语义模型……")
def get_clip():
    """语义搜索模型。没装 torch/transformers 或没建向量时返回 None，界面降级为纯筛选。"""
    try:
        import os
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        import torch
        from transformers import ChineseCLIPModel, ChineseCLIPProcessor
        device = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if device == "cuda" else torch.float32
        model = ChineseCLIPModel.from_pretrained(
            CLIP_SRC, torch_dtype=dtype,
            local_files_only=(CLIP_SRC != CLIP_MODEL)).to(device).eval()
        proc = ChineseCLIPProcessor.from_pretrained(
            CLIP_SRC, local_files_only=(CLIP_SRC != CLIP_MODEL))
        return model, proc, device, dtype, torch
    except Exception:
        return None


@st.cache_resource(show_spinner="载入向量……")
def load_vectors(_db_mtime: float):
    """全部素材的语义向量矩阵，3.9 万 × 768 float32 ≈ 120MB。

    **用 cache_resource 而不是 cache_data**：cache_data 每次命中都要把结果
    反序列化一份新的（120MB 的拷贝，实测一两百毫秒），而 cache_resource 返回
    同一个对象、零拷贝。这里之所以敢共享，是因为下游只做 `mat @ q` 只读运算，
    没有任何 write 路径——共享同一个矩阵不会互相污染。

    参数名带下划线：mtime 不参与缓存键（理由见 load()，WAL 下 mtime 乱跳）。
    """
    con = db_conn()
    rows = list(con.execute("SELECT asset_id, dim, embedding FROM vec"))
    con.close()
    if not rows:
        return None, None
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    dim = rows[0][1]
    mat = np.zeros((len(rows), dim), dtype=np.float32)
    for i, (_, d, blob) in enumerate(rows):
        v = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
        if v.shape[0] == dim:
            mat[i] = v
    # 标记为只读：万一以后有人不小心写了 mat[...] = x，这里能立刻炸出来，
    # 而不是悄悄污染所有用户共用的这份数据。
    mat.setflags(write=False)
    return ids, mat


@st.cache_data(ttl=1800, show_spinner=False)
def encode_query(query: str):
    """把查询文本编码成归一化向量（缓存）。

    用户经常反复搜同一个词（改别的筛选条件、翻页、切页签都会重新走一遍搜索），
    而 CLIP 文本编码是十几毫秒的 GPU 运算 + 分词，纯属重复。按文本缓存住。
    注意只缓存**文本向量**，不缓存相似度结果——素材库随时在变。
    """
    clip = get_clip()
    if clip is None:
        return None
    model, proc, device, dtype, torch = clip
    inputs = proc(text=[query], return_tensors="pt", padding=True,
                  truncation=True, max_length=64)
    inputs = {k: v.to(device) for k, v in inputs.items()}
    with torch.no_grad():
        f = model.get_text_features(**inputs)
    f = f / f.norm(p=2, dim=-1, keepdim=True)
    return f.cpu().to(torch.float16).numpy().astype(np.float32)[0]


def semantic_scores(query: str, ids: np.ndarray, mat: np.ndarray):
    q = encode_query(query)
    if q is None:
        return None
    # 3.9 万 × 768 的矩阵乘，几十毫秒，比重新编码查询便宜，不必缓存
    sims = mat @ q
    return pd.Series(sims, index=ids)


def data_ver() -> int:
    """数据类型缓存的手动版本号。

    缓存键原本只用 index.db 的修改时间。但库是 WAL 模式：写操作先落进
    index.db-wal，主库文件可能好几分钟不变。所以给人物填完名字、
    重新读库的时候，键没变，界面还是老数据——用户会觉得"名字没保存上"。
    保存类操作完成后把这个数 +1，强制重读。
    """
    return st.session_state.get("data_ver", 0)


def hidden_ver() -> int:
    """「已删除」列表单独一个版本号。

    删除/恢复只能让侧栏那个小列表作废，不该把 3.9 万行的大表也读一遍——
    确认删除要等 1 秒多重新 load()，用户感觉是按钮卡了。
    """
    return st.session_state.get("hidden_ver", 0)


@st.cache_resource(show_spinner=False)
def _sig_conn():
    """专门用来问「库变了没」的长连接（进程内只有一个，跨会话共享）。

    check_same_thread=False：Streamlit 每个会话在自己的线程里跑脚本，长连接
    必然被多线程访问。sqlite3 模块本身是串行化编译的（SQLITE_THREADSAFE=1），
    并发访问同一个连接是安全的；这里也只读一条 PRAGMA，不写。
    """
    con = sqlite3.connect(DB, timeout=30, check_same_thread=False)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _db_sig_counts() -> int:
    """退路：数不出来 data_version 时，用几个 COUNT 凑一个指纹。

    注意那条 `faces WHERE name IS NOT NULL` 是全表扫（实测 176ms），
    所以它只当退路用——正常路径是 0.02ms 的 PRAGMA。
    """
    con = db_conn()
    try:
        sig: list[int] = []
        for sql in ("SELECT COUNT(*), IFNULL(MAX(id),0) FROM assets",
                    "SELECT COUNT(*) FROM captions",
                    "SELECT COUNT(*) FROM faces WHERE name IS NOT NULL AND name <> ''",
                    "SELECT COUNT(*) FROM manual_edit",
                    "SELECT COUNT(*) FROM hidden_asset"):
            try:
                sig.extend(int(x) for x in con.execute(sql).fetchone())
            except sqlite3.OperationalError:
                sig.append(-1)          # 表还没建（没跑过那一步）
        return hash(tuple(sig))
    finally:
        con.close()


def db_sig() -> int:
    """库内容的版本号，给 load() 当缓存键。

    为什么不再靠 TTL：原来 load 是 `@st.cache_data(ttl=120)`，每过 2 分钟缓存
    自动过期，**下一次点任何东西都要重新读 3.9 万行**——日志里那几条
    `load_sql 8500ms` 就是它，用户感受到的是「筛着筛着突然卡十秒」。
    TTL 到期的时间点还不可预测，所以这个卡顿看起来很随机。

    改用 SQLite 自己的 `PRAGMA data_version`：这是一个随「别的连接提交了事务」
    而递增的计数器，读一次 0.02ms。注意它的语义正好合用——
      · 后台跑批/我们自己的写库都走别的连接 → 计数器会变 → 重读
      · 同一条连接自己写不会变 → 但我们这个长连接只读，不存在这种情况
      · WAL checkpoint 不算提交 → 不会像以前按 mtime 判断那样被误伤
    应用内的修改还会额外把 data_ver +1（双保险，立即生效，不用等计数器）。
    """
    try:
        return int(_sig_conn().execute("PRAGMA data_version").fetchone()[0])
    except Exception:                   # noqa: BLE001  连不上就退回数 COUNT
        return _db_sig_counts()


# _load_df 输出结构的版本号。**改了 _load_df 的列就把这个数 +1**。
#
# 为什么需要它：_load_state 是 cache_resource，进程不重启就一直留着旧的那份 df。
# 改了代码之后浏览器刷新只会重跑脚本，走的还是 (sig, ver) 都没变的分支，于是
# 拿到的是**改之前结构的 df**——新增的列不存在、折叠没生效，看起来「跟没改一样」。
# v1.9.0 加 live_* 四列时踩的就是这个（线上 8501 一直跑着旧进程）。
LOAD_SCHEMA = 2


@st.cache_resource(show_spinner=False)
def _load_state() -> dict:
    """进程内共享的「当前已加载数据」状态（跨会话、跨 rerun 都只一份）。

    脚本每次 rerun 都会重新执行一遍，模块级变量会被清掉，所以这份状态必须
    挂在 cache_resource 上。它同时充当缓存本身：df 就是这个 dict 里的一项。
    """
    return {"sig": None, "ver": None, "df": None, "at": 0.0, "schema": 0}


def load(sig: int = 0, ver: int = 0, gap: float = 8.0) -> pd.DataFrame:
    """拿全部素材主表（带缓存的入口，真正的读取在 _load_df 里）。

    缓存键是 (sig, ver)，**故意不用 index.db 的 mtime**：
    库是 WAL，后台人脸检测每几分钟 checkpoint 一次，主库 mtime 跟着变，
    那样每次 mtime 跳一下缓存就作废，用户随便点个按钮都要重读 1 秒。

    两层判断：
      · sig（PRAGMA data_version）和 ver 都没变 → 直接用现成的 df，0ms
      · sig 变了但 ver 没变 → 说明是**外部**写库（后台跑批每 10 条 commit 一次，
        data_version 会一直跳）。这时不立刻重读，而是同一版本内至少隔 gap 秒
        才认一次：否则跑批期间界面会一直重读 3.9 万行，比不刷新还糟。
      · ver 变了（用户自己改了东西）→ 立刻重读，不等

    返回的 df 被所有会话共享，**任何地方都不能原地改它**——本脚本只做
    「取子集/排序/新建列到副本」，不写回（gone 过滤、f = f.copy() 加 sim 都先复制）。
    """
    st_ = _load_state()
    if st_["df"] is not None and st_.get("schema") == LOAD_SCHEMA:
        # ver 只增不减（data_ver 是会话内的计数器），所以「当前 ver 不比已加载的新」
        # 就说明手上这份数据不比对方旧。用 <= 而不是 ==，是为了避免开两个标签页时
        # 两边 ver 不一样、你一轮我一轮地互相触发重读。
        if st_["sig"] == sig and ver <= (st_["ver"] or 0):
            return st_["df"]
        if st_["ver"] == ver and (time.time() - st_["at"]) < gap:
            return st_["df"]              # 后台在写库，先不追
    df = _load_df()
    st_.update(df=df, sig=sig, ver=ver, at=time.time(), schema=LOAD_SCHEMA)
    return df


def _load_clear() -> None:
    """丢掉已加载的数据，下次调用必定重读。

    以前 load 是 st.cache_data，测试里用 load.clear() 强制重读；换成
    cache_resource + 自己的状态之后没有 .clear() 了，这里补一个同名的。
    """
    _load_state().update(sig=None, ver=None, df=None, at=0.0, schema=-1)


load.clear = _load_clear          # noqa: 兼容旧调用（tools/test_*.py）


def _load_df() -> pd.DataFrame:
    """真正读库：素材 + 评分 + 描述 + 地点 + 人脸 + 手工修改，拼成一张宽表。

    这是**冷启动**才走一次的路径（实测约 1.2 秒，其中 SQL 约 0.65 秒）。
    """
    limit = 200000
    con = db_conn()
    _t_sql = time.perf_counter()
    df = pd.read_sql_query(
        """
        SELECT a.id, a.kind, a.name, a.full_path, a.bytes, a.width, a.height,
               a.duration, a.fps, a.vcodec, a.acodec, a.bitrate, a.pix_fmt,
               a.taken_at, a.gps_lat, a.gps_lon, a.gps_alt,
               a.camera_make, a.camera_model, a.lens, a.iso, a.f_number,
               a.exposure_time, a.focal_len, a.ext, a.group_id, a.root, a.rel_path,
               s.exposure_score, s.sharpness_score, s.composition_score,
               s.vertical_score, s.total_score, s.mean_luma, s.over_ratio,
               s.under_ratio, s.contrast, s.laplacian_var, s.horizon_tilt,
               s.aspect_ratio,
               c.caption, c.tags, c.ocr_text
        FROM assets a
        LEFT JOIN scores s   ON s.asset_id = a.id
        LEFT JOIN captions c ON c.asset_id = a.id
        WHERE a.status = 'ok'
        LIMIT ?
        """,
        con, params=(limit,),
    )
    # 地点是派生数据，单独一张表（能随时重算，不写进 assets 脏了原始记录）
    try:
        geo = pd.read_sql_query("SELECT lat_r, lon_r, label, prov FROM geo", con)
    except Exception:      # geo 表还没建（没跑过 tools/build_geo.py）
        geo = pd.DataFrame(columns=["lat_r", "lon_r", "label", "prov"])
    # 人脸：有人脸表就用，没有就建空列，界面统一按"没有人脸数据"处理
    # 「不认识」（哨兵名）不进 face_names：它不是一个人名，混进去会让详情里
    # 显示"人物 不认识"，也会污染按人名搜索。单独出一列 unknown_faces 供详情说明。
    try:
        faces = pd.read_sql_query(
            "SELECT asset_id, "
            "  GROUP_CONCAT(CASE WHEN name <> ? THEN name END, '、') AS people, "
            "  SUM(CASE WHEN name = ? THEN 1 ELSE 0 END) AS unknown_faces "
            "FROM faces WHERE name IS NOT NULL AND name <> '' "
            "GROUP BY asset_id", con, params=(UNKNOWN_PERSON, UNKNOWN_PERSON))
        faces = faces.rename(columns={"people": "face_names"})
    except Exception:
        faces = pd.DataFrame(columns=["asset_id", "face_names", "unknown_faces"])
    # 扫描台账：详情里要区分「没检测到人脸」和「有脸但还没起名」，
    # 否则没命名的那 756 张脸会显示成"未识别"，看着像功能没工作
    try:
        scan = pd.read_sql_query(
            "SELECT asset_id, n_faces, status FROM face_scan", con)
        scan = scan.rename(columns={"n_faces": "face_n", "status": "face_scan"})
    except Exception:
        scan = pd.DataFrame(columns=["asset_id", "face_n", "face_scan"])
    # 手工修改盖在自动结果上（见文件末尾 manual_edit 那段注释）
    try:
        manual = pd.read_sql_query(
            "SELECT asset_id, label AS m_label, gps_lat AS m_lat, "
            "gps_lon AS m_lon, face_names AS m_faces, caption AS m_caption "
            "FROM manual_edit", con)
    except Exception:          # 还没人改过，表都不存在
        manual = pd.DataFrame(columns=["asset_id", "m_label", "m_lat", "m_lon",
                                       "m_faces", "m_caption"])
    # 逻辑删除：标记过的素材整条不返回，后面所有页签、筛选、复制都自然看不到它
    try:
        hid = pd.read_sql_query("SELECT asset_id FROM hidden_asset", con)
        hid_ids = set(hid["asset_id"].astype("int64"))
    except Exception:          # 一次都没删过
        hid_ids = set()
    con.close()

    if hid_ids:
        df = df[~df["id"].isin(hid_ids)].reset_index(drop=True)

    if df.empty:
        return df

    if not geo.empty:
        df["lat_r"] = df["gps_lat"].round(2)
        df["lon_r"] = df["gps_lon"].round(2)
        df = df.merge(geo, on=["lat_r", "lon_r"], how="left")
    else:
        df["label"] = None
        df["prov"] = None
    if not faces.empty:
        df = df.merge(faces, left_on="id", right_on="asset_id", how="left")
        df = df.drop(columns=["asset_id"])
    else:
        df["face_names"] = None
        df["unknown_faces"] = 0
    if not scan.empty:
        df = df.merge(scan, left_on="id", right_on="asset_id", how="left")
        df = df.drop(columns=["asset_id"])
    else:
        df["face_n"] = None
        df["face_scan"] = None

    if not manual.empty:
        df = df.merge(manual, left_on="id", right_on="asset_id", how="left")
        df = df.drop(columns=["asset_id"])
        has_m = df["m_label"].notna()
        # 自己起的地名（"老家院子"）再挂个省份会很怪，省市一起置空
        df.loc[has_m, "prov"] = None
        # 用 where 而不是 combine_first：后者在 pandas 2.3 会为"空值合并"发
        # FutureWarning，界面上就是一片红字，用户会以为出错了。
        for src, dst in (("m_label", "label"), ("m_lat", "gps_lat"),
                         ("m_lon", "gps_lon"), ("m_faces", "face_names"),
                         ("m_caption", "caption")):
            df[dst] = df[src].where(df[src].notna(), df[dst])
        df = df.drop(columns=["m_label", "m_lat", "m_lon", "m_faces", "m_caption"])

    df["taken_at"] = pd.to_datetime(df["taken_at"], errors="coerce")
    df["size_mb"] = df["bytes"] / 1024 / 1024

    # 分辨率字符串：原来是 df.apply(axis=1) 逐行跑，3.9 万行要 0.5 秒。
    # 向量化成 numpy 布尔掩码 + 字符串相加，快一个数量级。
    has_wh = df["width"].notna() & df["height"].notna()
    w = df["width"].fillna(0).astype("int64").astype(str)
    h = df["height"].fillna(0).astype("int64").astype(str)
    df["res"] = (w + "x" + h).where(has_wh, "")

    # 缩略图路径和目录分组列**不在这里算**：
    #   · thumb 只有当前这 60 张卡片要用，整库 3.9 万条各拼一次路径 + 建 set
    #     实测 0.42 秒，全是白算（见 thumb_path()/render_cards）
    #   · p1/p2 只有侧栏「目录」分组要用，而那是按 data_ver 缓存的，
    #     放在 load 里等于每次重读库都白拼三列字符串（约 150ms）
    # 这两笔加起来是 load() 里仅次于 SQL 的开销，挪走之后冷启动快了一半。
    if PERF_ON:
        _PERF["load_sql"] = (time.perf_counter() - _t_sql) * 1000

    _t_fold = time.perf_counter()
    df = fold_live(df)
    if PERF_ON:
        _PERF["load_fold"] = (time.perf_counter() - _t_fold) * 1000
    return df


def fold_live(df: pd.DataFrame) -> pd.DataFrame:
    """Live Photo 的 .MOV 不再单独出卡片，要领并进配对照片行。

    Live Photo 在索引里是两条资产：照片（HEIC/JPG）和它前后各 1.5 秒的 .MOV，
    两条共用 `group_id = lp_<照片id>`（stage1b_pair.py 写的）。以前两条各出一张
    卡片，图还长得一样，等于同一张照片在列表里出现两次。

    折叠规则（照片行才是权威，MOV 是冗余行）：

      · 配对照片可见  → 丢掉 MOV 行，照片行记 live_n / live_sec / live_mb
      · 配对照片不可见（已删 / 不在库）→ **保留** MOV 行，卡片标「原片已删」
        理由：宁可多一张灰块，也不能让文件在界面上彻底消失——它还在 NAS 上。

    为什么敢丢 MOV 行（2026-12-13 全库核查）：
      · faces / captions / scores 挂在 live 行上的数量都是 0，没有派生数据可丢
      · 「照片无 GPS 而 MOV 有」0 条，「MOV 有而照片无」也是 0 条，地点不丢
      · 照片的 taken_at 是本地时间、MOV 存的是 UTC（全 6,825 组差 8 小时），
        照片的 GPS 是全精度、MOV 只有 4 位小数（35 组因此跨了 geo 网格）。
        折叠之后按照片算，这两个既有瑕疵顺手没了。
    """
    if df.empty or not (df["kind"] == "live").any():
        df["live_n"] = 0
        df["live_id"] = 0
        df["live_sec"] = 0.0
        df["live_mb"] = 0.0
        return df

    g = df["group_id"].fillna("").astype(str)
    is_lp = (df["kind"] == "live") & g.str.startswith("lp_")
    pid = pd.to_numeric(g.str.slice(3), errors="coerce")   # 非 lp_ 的解析成 NaN
    vis_photo = set(df.loc[df["kind"] == "photo", "id"])

    mov = df.loc[is_lp, ["id", "bytes", "duration"]].copy()
    mov["owner"] = pid[is_lp].where(pid[is_lp].isin(vis_photo))

    agg = (mov.dropna(subset=["owner"]).groupby("owner").agg(
        live_n=("id", "size"),
        live_id=("id", "min"),          # 一个组通常只有 1 段；多段时取第一个供点播
        live_sec=("duration", "sum"),
        live_mb=("bytes", lambda b: b.sum() / 1024 / 1024),
    ))
    df = df.merge(agg, left_on="id", right_index=True, how="left")
    df["live_n"] = df["live_n"].fillna(0).astype("int64")
    df["live_id"] = df["live_id"].fillna(0).astype("int64")
    df["live_sec"] = df["live_sec"].fillna(0.0)
    df["live_mb"] = df["live_mb"].fillna(0.0)

    drop = pd.Series(False, index=df.index)
    drop.loc[mov.index] = mov["owner"].notna().to_numpy()
    return df[~drop].reset_index(drop=True)


def thumb_path(asset_id: int):
    """这张素材的缩略图路径；没有就返回 None。

    只在渲染当前页的 60 张卡片时调用（而不是整库 3.9 万条）。单次
    Path.exists() 是 0.05ms 量级，60 张约 3ms；整库做就是 1.8 秒。
    """
    s = f"{asset_id:08d}"
    p = THUMBS / s[-2:] / f"{s}.webp"
    return p if p.exists() else None


@st.cache_data(ttl=1800, show_spinner=False)
def live_pair(ver: int = 0) -> dict:
    """Live Photo 的 MOV → 配对照片 id（group_id 形如 `lp_<照片id>`）。

    为什么需要这张表：`stage2_thumb_score.py` 的 SQL 写死了 `a.kind != 'live'`，
    于是 6,825 个 Live 的 .MOV 既没缩略图、也没画质分（三者是同一个循环出的，
    为了不污染评分就整类跳过了）。界面却照样把每条 live 当独立卡片渲染，
    `thumb_path()` 返回 None → 灰块「无缩略图」。

    不抽帧补图的原因：实测每个 2–3 秒的 MOV 要 3 秒（ffmpeg 启动 + 走 SMB 读
    3MB），6,825 个单线程 6 小时；而 Live 的 MOV 本来就是那张照片前后各 1.5 秒，
    画面和配对照片是同一帧。直接借配对照片的 webp，零等待、零 IO。
    """
    con = db_conn()
    try:
        rows = con.execute(
            "SELECT id, group_id FROM assets "
            "WHERE kind='live' AND group_id IS NOT NULL "
            "AND substr(group_id, 1, 3) = 'lp_'").fetchall()
    except sqlite3.OperationalError:
        return {}
    finally:
        con.close()

    out = {}
    for aid, gid in rows:
        try:
            pid = int(str(gid)[3:])
        except (TypeError, ValueError):
            continue                      # group_id 不是 lp_<数字>：老数据，当没有
        if pid != int(aid):
            out[int(aid)] = pid
    return out


# ---------------------------------------------------------------- 大图服务
# 点卡片图要看大图时，**不要在页面里全屏**：st.image 的全屏是一个覆盖整页的
# 遮罩层，盖住之后筛选、翻页全看不见，关掉还要等一次重绘。改成让浏览器
# 自己开新标签页——那是纯前端行为，不经过 Streamlit 的 rerun。
#
# 但 NAS 原图在映射盘上，浏览器访问不到；HEIC 占全库 39%，浏览器也解不了。
# 所以由 tools/img_server.py 在本进程里起一个后台线程，把 /i/<id> 现转成
# 浏览器能看的 JPEG（长边 4096，带原图 ICC），再从 st.image(link=...) 指过去。
IMG_PORT = int(os.environ.get("MEDIA_IMG_PORT", "8502"))

try:
    sys.path.insert(0, str(HERE / "tools"))
    import img_server as _img_srv            # noqa: E402
except Exception as _e:                      # noqa: BLE001
    _img_srv = None
    print(f"[警告] 大图服务模块加载失败，点图只能页面内全屏：{_e}")


@st.cache_resource(show_spinner=False)
def _ensure_img_server(port: int = IMG_PORT):
    """整个进程只起一个大图服务线程。

    为什么用 cache_resource：每次点击都会重跑 app.py，普通函数会起出几十个
    server（第二个开始抢不到端口，日志刷一片 OSError）。
    """
    if _img_srv is None:
        return None
    return _img_srv.serve_in_thread(port)


@st.cache_data(ttl=60, show_spinner=False)
def img_alive(port: int = IMG_PORT) -> bool:
    """大图服务在不在。用 socket 探测而不是看 _ensure 的返回值：端口被别的
    实例占着时 serve_in_thread 会返回 None，但服务其实是活的。"""
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:                        # noqa: BLE001
        return False
    finally:
        s.close()


def img_base() -> str:
    """浏览器访问大图该用哪个地址：跟当前页面同一个 host，端口换成 IMG_PORT。

    不能写死 127.0.0.1：从另一台机器走 Tailscale 打开界面时，127.0.0.1
    在那台机器上是它自己，链接必然打不开。
    """
    host = ""
    try:
        host = (st.context.headers.get("Host") or "").strip()
    except Exception:                        # noqa: BLE001  AppTest 下没有 headers
        host = ""
    if host.startswith("["):                 # IPv6 字面量：[::1]:8501
        host = host.split("]")[0] + "]"
    elif ":" in host:
        host = host.split(":")[0]
    if not host:
        host = os.environ.get("MEDIA_UI_HOST", "127.0.0.1")
    return f"http://{host}:{IMG_PORT}"


@st.cache_data(ttl=120, show_spinner=False)
def face_clusters(ver: int = 0):
    """读人脸聚类结果：每个簇多少人、叫什么名、用哪张脸当代表。

    没建过 faces 表时返回空列表，界面据此决定要不要显示「人物」页签。
    键同样只看 ver，不看 mtime，理由见 load()。
    """
    con = db_conn()
    try:
        clusters = list(con.execute("""
            SELECT cluster_id, COUNT(*) AS n, COUNT(DISTINCT asset_id) AS na,
                   MAX(name) AS nm
            FROM faces WHERE cluster_id > 0
            GROUP BY cluster_id ORDER BY n DESC
        """))
        rep = {r[0]: (r[1], r[2]) for r in con.execute("""
            SELECT cluster_id, asset_id, face_idx FROM faces
            WHERE cluster_id > 0 AND id IN (
                SELECT MIN(id) FROM faces WHERE cluster_id > 0 GROUP BY cluster_id)
        """)}
    except sqlite3.OperationalError:
        clusters, rep = [], {}
    con.close()
    return clusters, rep


@st.cache_data(ttl=1800, show_spinner=False)
def face_people(ver: int = 0):
    """侧栏「人物」筛选用：返回（人名 -> 素材数, 未命名簇数, 不认识簇数）。

    为什么不从 df 里拿：df 只带「已命名」的 face_names，一个名字都没填时
    df 里这一列全是空，侧栏那块筛选就整块消失了——用户会以为功能没做。
    这里直接看聚类结果，没命名也能提示「还有 N 组待命名」。

    哨兵名 UNKNOWN_PERSON（不认识）不算人名，单独计数：它是个筛选维度，不是一个人。

    按 ver 缓存：它要读 faces + manual_edit 两张表并遍历 1200 多个簇，
    以前每次 rerun 都重算，是侧栏那块转圈的主因之一；数据只在打标/改人名时变，
    而那些操作都会把 data_ver +1。
    """
    clusters, _ = face_clusters(data_ver())
    people: dict[str, int] = {}
    unnamed = unknown = 0
    for _cid, _n, na, nm in clusters:
        if nm == UNKNOWN_PERSON:
            unknown += 1
        elif nm:
            people[nm] = people.get(nm, 0) + int(na)
        else:
            unnamed += 1

    # 单张照片上手填的人名（manual_edit）也要能在这里筛到。
    # 同一张照片如果既有人脸名字又有手填名字，这里会重复计一次——
    # 数量略有偏差，但比"填了名字却在筛选项里找不到"好得多。
    con = db_conn()
    try:
        rows = con.execute(
            "SELECT face_names FROM manual_edit "
            "WHERE face_names IS NOT NULL AND face_names <> ''").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    for (s,) in rows:
        for n in str(s).replace("，", "、").replace(",", "、").split("、"):
            n = n.strip()
            if n and n not in UNKNOWN_ALIASES:
                people[n] = people.get(n, 0) + 1
    return people, unnamed, unknown


@st.cache_data(ttl=120, show_spinner=False)
def face_tag_ids(ver: int = 0):
    """三种打标状态各自对应哪些素材 id：已打标 / 未打标 / 不认识。

    按「素材」而不是「簇」算：同一张照片里既有认识的人、又有没打标的路人时，
    它同时属于「已打标」和「未打标」两个组——这符合用户直觉（这张里既有张三、
    也有没认出来的脸），比强行二分好。
    键只看 ver，理由见 load()：名字先进 -wal，主库 mtime 不变。
    """
    con = db_conn()
    try:
        # 一条查询搞定三种状态：faces 有 emb BLOB，一次全表扫 150ms 左右，
        # 分三条 SQL 就是 450ms（每次 data_ver 变都要重算一次）。
        # GROUP BY asset_id 后取 MAX(0/1) 就是「这张图有没有这类脸」。
        rows = con.execute(
            "SELECT asset_id, "
            "  MAX(CASE WHEN name IS NOT NULL AND name<>'' AND name<>? THEN 1 ELSE 0 END), "
            "  MAX(CASE WHEN name=? THEN 1 ELSE 0 END), "
            "  MAX(CASE WHEN cluster_id>0 AND (name IS NULL OR name='') THEN 1 ELSE 0 END) "
            "FROM faces GROUP BY asset_id",
            (UNKNOWN_PERSON, UNKNOWN_PERSON)).fetchall()
        named = {r[0] for r in rows if r[1]}
        unknown = {r[0] for r in rows if r[2]}
        unnamed = {r[0] for r in rows if r[3]}
    except sqlite3.OperationalError:
        named, unknown, unnamed = set(), set(), set()
    finally:
        con.close()
    # 单张手填的人名（manual_edit）也算「已打标」，否则按组筛会漏掉这些照片
    con = db_conn()
    try:
        for aid, s in con.execute(
                "SELECT asset_id, face_names FROM manual_edit "
                "WHERE face_names IS NOT NULL AND face_names <> ''"):
            if str(s).strip() not in UNKNOWN_ALIASES:
                named.add(aid)
    except sqlite3.OperationalError:
        pass
    finally:
        con.close()
    return named, unnamed, unknown


def _norm_person_name(s: str) -> str:
    """把手填的人名归一：别名（陌生人/路人…）统一成哨兵值，空串返回空串。"""
    s = (s or "").strip()
    return UNKNOWN_PERSON if s in UNKNOWN_ALIASES else s


def _has_faces() -> bool:
    con = db_conn()
    try:
        return con.execute("SELECT 1 FROM faces WHERE cluster_id > 0 LIMIT 1"
                           ).fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()


def face_crop_path(asset_id: int, idx: int) -> Path:
    """人脸小图的位置（stage6_faces.py 生成的 160x160 对齐裁切）。"""
    return FACES_OUT / f"{asset_id:08d}"[-2:] / f"{asset_id:08d}_{idx}.jpg"


def _ok(v) -> bool:
    """标量非空判断。

    不要用 pd.notna：它对标量要过一遍类型分派，60 张卡片 × 15 个字段
    就是 900 次调用，实测 0.2 秒；`v == v` 对 nan/NaT 天然为假，
    同样的量只要 0.002 秒。None 要单独判，因为 None == None 为真。
    """
    return v is not None and v == v


def _is_mov(r: dict) -> bool:
    """要不要给这张卡片「帧」按钮（12 帧看全片）。

    只认 .mov：Live Photo 折叠后的照片行 ext 是 JPEG/HEIC，不会进来；4 个孤儿
    Live 片段（照片已删）kind='live' 且 ext='mov'，给它们也留着，否则那几段
    视频既不能播也没预览入口。mp4/avi 直接点卡片图播放，播放器自己能拖进度。
    """
    if r.get("kind") not in ("video", "live"):
        return False
    return str(r.get("ext") or "").lower() == "mov"


def fmt_size(mb) -> str:
    if not _ok(mb):
        return "-"
    mb = float(mb)
    if mb >= 1024:
        return f"{mb/1024:.2f} GB"
    return f"{mb:.1f} MB"


def fmt_duration(sec) -> str:
    if not _ok(sec):
        return "-"
    sec = float(sec)
    m, s = divmod(sec, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{int(h)}:{int(m):02d}:{s:04.1f}"
    return f"{int(m)}:{s:04.1f}" if m else f"{s:.1f}s"


def detail_block(r: dict):
    """详情面板：一列竖排，每行一个字段。

    为什么接收 dict 而不是 pandas Series：
    Series 的 r.get(col) 每次都要走一遍索引解析，60 张卡片 900 次访问
    实测 0.2 秒；换成预先 to_dict('records') 出来的 dict，同样的内容
    只要 0.002 秒。卡片渲染的整体开销里图片占大头，但这一项是白送的。

    为什么不并成两列 / 不用表格：
    详情挂在卡片下的 expander 里，宽度本来就窄，两列会把长路径、长描述挤成
    一列三四个字；表格在窄屏上还会横向滚动，扫一眼根本看不清。

    也不显示图片（缩略图就在卡片上，重复占地方）和分辨率/文件格式
    （卡片标题行已经写了分辨率，格式对"挑素材"没什么用）。
    """
    lines = [f"**文件路径**　`{r['full_path']}`"]

    loc = r["label"]
    if _ok(loc) and loc:
        prov = r["prov"]
        prov = f"（{prov}）" if _ok(prov) and prov and prov != loc else ""
        gps = ""
        if _ok(r["gps_lat"]):
            gps = f"　`{r['gps_lat']:.5f}, {r['gps_lon']:.5f}`"
        lines.append(f"**GPS 地点**　📍 {loc}{prov}{gps}")
    elif _ok(r["gps_lat"]):
        lines.append(f"**GPS 地点**　未识别　`{r['gps_lat']:.5f}, "
                     f"{r['gps_lon']:.5f}`")
    else:
        lines.append("**GPS 地点**　无 GPS 信息")

    ta = r["taken_at"]
    lines.append(f"**拍摄时间**　{ta:%Y-%m-%d %H:%M:%S}" if _ok(ta)
                 else "**拍摄时间**　未知")

    if r["kind"] == "video":
        lines.append(f"**时长**　{fmt_duration(r['duration'])}")

    # Live Photo：视频片段已折叠进这张照片（见 fold_live），详情里要说清楚，
    # 否则用户看到卡片上的 ▶ LIVE 也不知道片段在哪、多大。
    _ln = int(r.get("live_n") or 0)
    if _ln:
        lines.append(f"**实况片段**　▶ LIVE {_ln} 段，共 "
                     f"{fmt_duration(float(r.get('live_sec') or 0))}"
                     f"（{fmt_size(float(r.get('live_mb') or 0))}，"
                     f"点卡片图在新标签页可播放）")
    elif r["kind"] == "live":
        lines.append("**实况片段**　▶ LIVE（配对的照片已删除，"
                     "这段视频仍在 NAS 上）")

    lines.append(f"**文件大小**　{fmt_size(r['size_mb'])}")

    cam = " ".join(str(x) for x in (r["camera_make"], r["camera_model"])
                   if _ok(x) and x)
    exif = []
    if _ok(r["f_number"]):
        exif.append(f"f/{r['f_number']:g}")
    if _ok(r["exposure_time"]):
        # 0.00102145s 这种数字没人看得懂，摄影师要的是 1/979s
        et = r["exposure_time"]
        exif.append(f"1/{round(1 / et)}s" if 0 < et < 1 else f"{et:g}s")
    if _ok(r["iso"]):
        exif.append(f"ISO {int(r['iso'])}")
    if _ok(r["focal_len"]):
        exif.append(f"{r['focal_len']:g}mm")
    if cam or exif:
        lines.append(f"**拍摄参数**　{cam or '未知设备'}"
                     + (f"　{' · '.join(exif)}" if exif else ""))

    people = r["face_names"]
    # 详情行拿到的是 dict（to_dict("records")），不是 Series：用 get 别用 index
    try:
        unk = int(r.get("unknown_faces") or 0)
    except (TypeError, ValueError):
        unk = 0
    if _ok(people) and people:
        lines.append(f"**人物**　👤 {people}")
        if unk:
            lines.append(f"**另有**　⛔ {unk} 张人脸标记为「不认识」")
    elif _ok(r["face_n"]) and r["face_n"] and unk and unk >= int(r["face_n"]):
        # 全部脸都被标成「不认识」：这是用户的判断，不是漏检，别提示去命名
        lines.append(f"**人物**　⛔ {unk} 张人脸标记为「不认识」")
    elif _ok(r["face_n"]) and r["face_n"]:
        # 有脸但还没在「人物」页签起名：说清楚，别让用户以为没检测出来
        lines.append(f"**人物**　检测到 {int(r['face_n'])} 张人脸，尚未命名"
                     f"（去「👤 人物」页签填写）")
    elif r["face_scan"] == "fail":
        lines.append("**人物**　读取失败，下次会重试")
    elif _ok(r["face_scan"]):
        lines.append("**人物**　没有检测到人脸")
    else:
        lines.append("**人物**　*尚未检测*（跑 `run_faces.bat`）")

    caption = r["caption"]
    if _ok(caption) and caption:
        lines.append(f"**中文描述**　{caption}")
    else:
        lines.append("**中文描述**　*尚未生成*（可用 `stage5_caption.py --search` 补）")

    # 评分排成一行文本，比表格省 5 行高度，在窄面板里也不会挤
    parts = []
    for col, name in SCORE_LABELS.items():
        v = r[col]
        parts.append(f"{name} {int(v)}" if _ok(v) else f"{name} -")
    lines.append("**各项评分**　" + "　｜　".join(parts))

    # 行尾两个空格 = markdown 软换行。分成多个 st.markdown 会把行距拉得很开
    st.markdown("  \n".join(lines))

    # 尖锐的补充指标：分数看不出"为什么低"时看这几项
    extra = []
    if _ok(r["over_ratio"]):
        extra.append(f"过曝像素 {r['over_ratio']*100:.1f}%")
    if _ok(r["under_ratio"]):
        extra.append(f"欠曝像素 {r['under_ratio']*100:.1f}%")
    if _ok(r["contrast"]):
        extra.append(f"对比度 {r['contrast']:.0f}")
    if _ok(r["laplacian_var"]):
        extra.append(f"锐度 {r['laplacian_var']:.0f}")
    if _ok(r["horizon_tilt"]):
        extra.append(f"地平线倾斜 {r['horizon_tilt']:.1f}°")
    if extra:
        st.caption("　｜　".join(extra))


def _open_dialog(key: str, asset_id: int) -> None:
    """打开一个弹窗，并清掉另外几个的排队状态。

    四个弹窗共用 session_state 里的「待打开」标记（edit_id / del_id / preview_id /
    detail_id）。必须互斥，否则会出现：点「帧」预览 → 点 ✕ 关掉 → 再点「删」，
    预览又自己弹回来。原因是关闭弹窗只是界面行为，标记还留在 session_state 里，
    下一次 fragment 重绘照着标记又把弹窗建了一遍。这里在「开新的」时把旧标记清掉，
    再加上 dialog 的 on_dismiss 回调（点 ✕ / 按 Esc 时清标记），两头都堵住。
    """
    for k in ("preview_id", "edit_id", "del_id", "detail_id"):
        if k != key:
            st.session_state.pop(k, None)
    st.session_state[key] = asset_id


@st.fragment
def render_cards(sub: pd.DataFrame, ncol: int, key_prefix: str):
    """缩略图墙 + 一行五项工具栏。key 必须带前缀，否则不同页签会抢同一个 widget。

    为什么整个函数包成 fragment：
    Streamlit 的 st.tabs 会把**所有**页签的内容都执行一遍——"网格浏览"60 张、
    "按地点分组"又 60 张、"人物"页再 30 张，一共 150 张卡片、366 个 widget。
    实测每次点击按钮（哪怕只是点个删除）都要整页重绘 3.3 秒，其中图片占
    46ms/张。包进 fragment 之后，点卡片上的 改/删/勾选只重绘这一片卡片区，
    侧栏筛选、另外两个页签都不动，实测 2.46 秒降到 1.45 秒。

    也因此，弹窗必须在 fragment **内部**调用：放在外面的话，fragment 重绘
    不会走到 main 末尾那一行，点了按钮弹窗根本不出来。
    """
    sel = st.session_state.setdefault("sel", set())

    # 本次会话里刚删掉的要从这里也剔掉：fragment 重绘只跑这个函数，
    # 不会回到 main() 那段 gone 过滤，sub 参数还是删除前的快照。
    gone = st.session_state.get("gone") or set()
    if gone:
        sub = sub[~sub["id"].isin(gone)]

    def toggle(aid: int):
        if st.session_state.get(f"{key_prefix}c_{aid}"):
            sel.add(aid)
        else:
            sel.discard(aid)

    # 一次 to_dict 顶 900 次 Series 索引访问。60 张卡片实测 0.2 秒 → 0.002 秒。
    recs = sub.to_dict("records")
    # 点卡片图 → 浏览器新标签页看大图（不盖住界面、不触发 rerun）。
    # 服务没起来就把 link 留空，退回原来的页内全屏——宁可贵一点也不能给个 404 的链接。
    # 视频（含 Live Photo 的 .MOV）走 /v/：那里会用 ffmpeg 重封装成 H.264+AAC 的 MP4。
    # 不能走 /raw/——原片是 QuickTime 容器（ftyp=qt）+ lpcm 音轨，Chrome/Edge
    # 两个都不认，打开就变成下载（实测，见 img_server.py 顶部注释）。
    _base = img_base() if img_alive() else ""
    _big = f"{_base}/i/" if _base else ""
    _vid = f"{_base}/v/" if _base else ""
    # /raw/<id> 仍然由 img_server 提供（下原片用），但界面上的播放链接一律不指向它
    # Live Photo 的 .MOV 已被折叠掉（见 fold_live），df 里只剩 4 个「照片已删」
    # 的孤儿 MOV 还会走到这条回退路径。做成惰性：常态一次都不查库。
    _lp = None
    _t_img = 0.0
    _n_img = 0
    _kb_img = 0
    # 整片卡片区包在一个带 key 的容器里，唯一目的是给上面的 CARD_CSS 一个作用域
    # （前端会生成 st-key-cardgrid_xxx 类名）。不用 with 而用 grid.columns()，
    # 是为了不动下面那一大段缩进。
    grid = st.container(key=f"cardgrid_{key_prefix}")
    for i in range(0, len(recs), ncol):
        chunk = recs[i:i + ncol]
        cols = grid.columns(ncol)
        for c, r in zip(cols, chunk):
            with c:
                aid0 = int(r["id"])
                tp = thumb_path(aid0)
                if tp is None and r.get("kind") == "live":
                    if _lp is None:
                        _lp = live_pair(data_ver())
                    pid = _lp.get(aid0)
                    if pid:
                        tp = thumb_path(pid)
                if tp:
                    _t1 = time.perf_counter()
                    if _big:
                        _link = (f"{_vid}{aid0}" if r.get("kind") in ("video", "live")
                                 else f"{_big}{aid0}")
                    else:
                        _link = None
                    st.image(str(tp), width="stretch", link=_link)
                    _t_img += time.perf_counter() - _t1
                    _n_img += 1
                    _kb_img += tp.stat().st_size // 1024
                else:
                    st.markdown(
                        "<div style='height:110px;background:#eee;border-radius:6px;"
                        "display:flex;align-items:center;justify-content:center;"
                        "color:#888;font-size:12px'>无缩略图</div>",
                        unsafe_allow_html=True)
                # Live Photo 的角标。折叠之后一张照片只出一张卡片，而它的画面
                # 和普通照片完全一样（Live 的 MOV 就是这张照片前后各 1.5 秒），
                # 不打标就分不出哪张能播那 2–3 秒视频。橙色块，别改成灰色
                # 或纯文字——卡片只有 200px 宽，弱化的标记在这个尺寸上等于没有。
                # 徽章本身就是 /raw/ 的链接：点图看照片大图（/i/），点徽章播视频，
                # 两个动作分开，不会互相抢。用 <a> 而不是 st.link_button 是为了
                # 不多占一行高度、也不触发一次 rerun。
                _ln = int(r.get("live_n") or 0)
                _badge_css = ("display:inline-block;font-size:11px;font-weight:600;"
                              "padding:1px 6px;border-radius:4px;margin:2px 0 2px;"
                              "letter-spacing:.3px")
                if _ln:
                    _lid = int(r.get("live_id") or 0)
                    _txt = f"▶ LIVE {fmt_duration(float(r.get('live_sec') or 0))}"
                    if _vid and _lid:
                        st.markdown(
                            f"<a href='{_vid}{_lid}' target='_blank' "
                            f"title='点这里在新标签页播放这段实况视频' "
                            f"style='{_badge_css};background:#ff6a00;color:#fff;"
                            f"text-decoration:none'>{_txt}</a>",
                            unsafe_allow_html=True)
                    else:
                        st.markdown(
                            f"<div style='{_badge_css};background:#ff6a00;"
                            f"color:#fff'>{_txt}</div>", unsafe_allow_html=True)
                elif r.get("kind") == "live":
                    # 孤儿：配对照片已被删除，但 MOV 还在 NAS 上，不能让它消失
                    st.markdown(
                        f"<div style='{_badge_css};background:#b3b3b3;color:#fff'>"
                        "▶ LIVE · 原片已删</div>", unsafe_allow_html=True)
                # 播放不再占控件位：LIVE 点橙色徽章播、视频/MOV 点卡片图播（/v/）、
                # 照片点图看大图（/i/）。这里只放「看全片抽帧」的入口。
                scores = " ".join(
                    f"{tag}{int(r[col])}" if _ok(r[col]) else f"{tag}-"
                    for tag, col in (("E", "exposure_score"), ("S", "sharpness_score"),
                                     ("C", "composition_score"), ("V", "vertical_score")))
                st.markdown(f"**{scores}**　`{r['res']}`")
                if _ok(r["label"]):
                    st.caption(f"📍{r['label']}　{str(r['name'])[:18]}")
                else:
                    st.caption(str(r["name"])[:26])

                # 一行五项：选 / 帧 / 删 / 改 / 详。
                #
                # 为什么全是单字：卡片 200px（窄窗口 150px），五个控件按默认尺寸
                # 要 250px，必然换行。配合 CARD_CSS 压缩后约 132px，两种宽度都
                # 放得下。双字（修改/删除/预览/详情）要 188px，200px 刚好卡满、
                # 150px 会被裁掉，所以不用。
                # gap=2：默认 1rem，四道间隙就吃掉 64px。
                #
                # 「帧」排在第二位（2026-12-13 用户指定）：照片没有这一格，
                # **直接少一列**而不是留空列。留空列的话照片卡片中间会缺一格，
                # 看起来像少画了一个按钮；少一列则是四格连续排开，没有空洞。
                # 代价是照片卡片和实况卡片之间，删/改/详 的横向位置差一格
                # （约 8px），单看每张卡片都是齐的，肉眼几乎看不出来。
                aid = int(r["id"])
                _has_frame = _is_mov(r)
                row_cols = st.columns(
                    [1.4, 0.6, 0.6, 0.6, 0.6] if _has_frame
                    else [1.4, 0.6, 0.6, 0.6], gap=2)
                _it = iter(row_cols)
                with next(_it):
                    st.checkbox("选", key=f"{key_prefix}c_{aid}",
                                value=aid in sel, on_change=toggle, args=(aid,),
                                help="选入素材篮（左侧「导出 / 复制」用这一批）")
                if _has_frame:
                    # 只有 .mov 给「帧」：12 张覆盖全片的抽帧图。mp4/avi 点卡片图
                    # 就能直接播、播放器能拖进度，不需要抽帧（用户 2026-12-13 明确
                    # 要求「预览仅限 mov」）。
                    with next(_it):
                        if st.button("帧", key=f"{key_prefix}f_{aid}",
                                     help="12 张覆盖全片的抽帧预览（首次要等 2–6 秒）"):
                            _open_dialog("preview_id", aid)
                with next(_it):
                    if st.button("删", key=f"{key_prefix}d_{aid}",
                                 help="删除这个素材（逻辑删除，之后可在左侧「已删除」恢复）"):
                        _open_dialog("del_id", aid)
                with next(_it):
                    if st.button("改", key=f"{key_prefix}m_{aid}",
                                 help="修改详情：地名、经纬度、人物、中文描述"):
                        _open_dialog("edit_id", aid)
                with next(_it):
                    if st.button("详", key=f"{key_prefix}i_{aid}",
                                 help="详情：路径、地点、拍摄参数、人物、描述、评分"):
                        _open_dialog("detail_id", aid)

    if PERF_ON and _n_img:
        # st.image 是这台机器上最大的一笔单项开销（读文件 + 生成 image proto +
        # 交给 MediaFileManager），60 张能到两三秒。单独记，别和别的混在一起。
        # 同时记体积：如果 ms/张 高而 KB 也大，瓶颈就是往浏览器传字节（远程访问
        # 走 Tailscale 时尤其明显），该减张数/减尺寸；KB 很小却是 20ms/张，
        # 那才是 Streamlit 自己的开销。
        dt = _t_img * 1000
        _PERF["cards_img"] = _PERF.get("cards_img", 0.0) + dt
        _PERF["cards_n"] = _n_img
        _PERF["cards_kb"] = _PERF.get("cards_kb", 0.0) + _kb_img
        # 卡片区自己也写一行：fragment 单独重绘（点 ✏️/🗑/勾选）时走不到 main()
        # 末尾的 perf_flush，不写就查不到这类交互到底花了多久。
        _perf_write(f"[{datetime.now():%H:%M:%S}] 卡片区（{key_prefix}）"
                    f" │ {_n_img} 张图共 {dt:.0f}ms（{dt/max(_n_img,1):.0f}ms/张）"
                    f" {_kb_img}KB │ 卡片 {len(recs)} 个")

    # 弹窗放在 fragment 内部末尾。放进循环里会导致每张卡片各调一次 st.dialog
    # （同一个弹窗叠 60 层），放在 fragment 外面则根本不会被触发。
    #
    # 四个 key 互斥：只允许一个弹窗在排队。不加这条会出现「关了预览，再点删除，
    # 预览又自己弹回来」——因为点 ✕ 只是关掉了界面，session_state 里的
    # preview_id 还在，下一次 fragment 重绘又照着它把弹窗建了一遍。
    if st.session_state.get("edit_id"):
        edit_dialog(int(st.session_state["edit_id"]))
    if st.session_state.get("del_id"):
        delete_dialog(int(st.session_state["del_id"]))
    if st.session_state.get("preview_id"):
        video_preview_dialog(int(st.session_state["preview_id"]))
    if st.session_state.get("detail_id"):
        detail_dialog(int(st.session_state["detail_id"]))


def live_extras(ids) -> dict:
    """{照片 id: [(片段路径, 片段名)]}，给复制用。

    折叠之后一张卡片代表「一组」（Live Photo = 照片 + 前后各 1.5 秒的 .MOV），
    只拷照片会得到「半张 Live」。按 group_id 找同组里除自己以外的文件。
    """
    ids = [int(i) for i in ids]
    if not ids:
        return {}
    con = db_conn()
    try:
        out = {}
        for cs in range(0, len(ids), 500):
            part = ids[cs:cs + 500]
            ph = ", ".join("?" * len(part))
            for pid, fp, nm in con.execute(
                    "SELECT a.id, b.full_path, b.name "
                    "FROM assets a JOIN assets b ON b.group_id = a.group_id "
                    f"WHERE a.id IN ({ph}) AND a.group_id IS NOT NULL "
                    "AND b.id <> a.id", part):
                out.setdefault(int(pid), []).append((fp, nm))
        return out
    finally:
        con.close()


def copy_files(df_sel: pd.DataFrame, dest: Path, on_progress=None,
               extras: dict | None = None):
    """把选中的素材复制到本机目录，返回 (成功, 跳过, 失败) 三个列表。

    源文件只读，不做任何改动。重名时加 _1/_2 后缀，不覆盖已有文件
    （宁可留垃圾，也不能覆盖用户已有的东西）。
    和 Streamlit 分开是为了能单独测——界面里点按钮没法写断言。

    `extras` 是 live_extras() 的结果：Live Photo 的配对片段跟着照片一起走。
    """
    dest.mkdir(parents=True, exist_ok=True)
    ok, skipped, failed = [], [], []
    extras = extras or {}

    def place(src: Path):
        if not src.exists():
            failed.append((str(src), "源文件不存在"))
            return
        target = dest / src.name
        stem, suf = target.stem, target.suffix
        k = 1
        while target.exists():
            # 已经复制过同一份（大小一致）就直接跳过，重复点按钮不会堆一堆副本
            if target.stat().st_size == src.stat().st_size:
                skipped.append(str(src))
                return
            target = dest / f"{stem}_{k}{suf}"
            k += 1
        try:
            shutil.copy2(src, target)
            ok.append(str(target))
        except Exception as e:                       # noqa: BLE001
            failed.append((str(src), str(e)[:120]))

    flat = df_sel.to_dict("records")
    n = max(1, len(flat))
    for i, r in enumerate(flat, 1):
        if on_progress:
            on_progress(i / n, f"[{i}/{n}] {r['name']}")
        place(Path(r["full_path"]))
        for fp, _nm in extras.get(int(r["id"]), []):
            place(Path(fp))
    return ok, skipped, failed


def copy_to_dest(df_sel: pd.DataFrame, dest: Path, write_csv: bool):
    bar = st.progress(0.0, text="准备复制……")
    extras = live_extras(df_sel["id"].tolist())
    ok, skipped, failed = copy_files(df_sel, dest, bar.progress, extras)
    bar.empty()

    csv_path = None
    if write_csv:
        csv_path = dest / f"选片详情_{datetime.now():%Y%m%d_%H%M%S}.csv"
        # na_rep="": 不写 nan，Excel 里看到的是空格子，不是一串 nan
        export_cols(df_sel).to_csv(csv_path, index=False, encoding="utf-8-sig",
                                   na_rep="")
    return ok, skipped, failed, csv_path


def export_cols(df: pd.DataFrame) -> pd.DataFrame:
    """给人看的导出表：列名中文，顺序按"从路径找到这条素材"的思路排。"""
    mapping = {
        "full_path": "文件路径",
        "label": "GPS地点",
        "prov": "省份",
        "gps_lat": "纬度",
        "gps_lon": "经度",
        "ext": "格式",
        "vcodec": "视频编码",
        "pix_fmt": "像素格式",
        "res": "分辨率",
        "duration": "时长秒",
        "live_n": "实况片段数",
        "live_sec": "实况时长秒",
        "live_mb": "实况大小MB",
        "taken_at": "拍摄时间",
        "size_mb": "大小MB",
        "exposure_score": "曝光分",
        "sharpness_score": "清晰度分",
        "composition_score": "构图分",
        "vertical_score": "竖屏友好分",
        "total_score": "综合分",
        "camera_model": "相机型号",
        "caption": "中文描述",
        "face_names": "人物",
        "name": "文件名",
    }
    cols = [c for c in mapping if c in df.columns]
    out = df[cols].rename(columns=mapping)
    if "拍摄时间" in out.columns:
        out["拍摄时间"] = pd.to_datetime(out["拍摄时间"], errors="coerce").dt.strftime(
            "%Y-%m-%d %H:%M:%S")
    if "格式" in out.columns:
        out["格式"] = out["格式"].astype(str).str.upper()
    if "视频编码" in out.columns:
        out["视频编码"] = out["视频编码"].fillna("").astype(str).str.upper()
    # 原始值是 2.53333333333333 这种，导到 Excel 里一列全是小数尾巴，看着难受
    for c in ("时长秒", "大小MB", "纬度", "经度", "实况时长秒", "实况大小MB"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").round(2)
    return out


@st.cache_data(ttl=600, max_entries=8, show_spinner=False)
def build_csv(fingerprint: str, _f: pd.DataFrame, stamp: str) -> bytes:
    """把当前筛选结果编成 CSV 字节串，按指纹缓存。

    为什么需要：`st.download_button` 的 data 参数是**渲染时求值**的——每次
    rerun 都会把几千行 × 17 列整份 to_csv + UTF-8 编码一遍，哪怕用户根本没打算
    下载。实测这一笔 30–250ms（结果集越大越贵），是每次点按钮的固定开销。

    `fingerprint` 由「行数 + id 序列哈希 + 数据版本号」组成：
      · id 序列覆盖了「筛出哪些行、什么顺序」
      · 数据版本号覆盖了「行没变但内容变了」（比如刚保存了手工修改的描述）
    `_f` 前加下划线，Streamlit 不会拿它参与缓存键（只按指纹命中）。

    `stamp` 是当天的日期，进键里是为了让文件名里的日期和内容对得上。
    """
    return export_cols(_f).to_csv(index=False, na_rep="").encode("utf-8-sig")


def csv_fingerprint(f: pd.DataFrame, ver: int) -> str:
    h = hashlib.blake2b(b"", digest_size=8)
    h.update(str(ver).encode())
    h.update(str(len(f)).encode())
    h.update(np.asarray(f["id"].to_numpy(), dtype="int64").tobytes())
    return h.hexdigest()


@st.cache_data(ttl=120, show_spinner=False)
def score_quantiles(ver: int, gone_key: tuple, _df: pd.DataFrame) -> dict:
    """每项评分的全库 50/75/90 分位，给侧栏滑条的 help 文案用。

    只依赖全库数据（不依赖筛选），所以按 ver 缓存即可。`gone_key` 是本次会话
    刚删掉的 id 列表——它已经让 df 少了几行，必须进键，否则删完素材后会拿到
    按旧行数算的统计量。`_df` 是下划线参数，不参与缓存键，否则每次 rerun
    都要对 3.9 万行 × 43 列做一次 DataFrame 哈希，比省下来的计算还慢。
    """
    out = {}
    for col in SCORE_LABELS:
        if col not in _df:
            continue
        s = _df[col].dropna()
        out[col] = tuple(float(x) for x in s.quantile([0.5, 0.75, 0.9])) if len(s) else None
    return out


@st.cache_data(ttl=3600, show_spinner=False)
def dir_grouping(ver: int, gone_key: tuple, depth: int, _df: pd.DataFrame):
    """目录分组列 + 各目录素材数。depth=1/2/3 对应路径的层级。

    返回 (gcol, counts)：gcol 是与 df 同索引的 Series（过滤时按索引对齐用），
    counts 是 value_counts 的降序结果（喂给侧栏多选）。

    p1/p2 在这里现拼，不再让 load() 预先把这两列挂到 3.9 万行的主表上：
    只有这一个功能用得到，而它是按 (ver, gone, depth) 缓存的，拼一次能用很久。
    """
    # 相对目录（rel_path 去掉文件名）；根目录下直接放的文件没有目录，给空串
    rd = _df["rel_path"].str.rsplit("/", n=1)
    rel_dir = rd.str[0].where(rd.str.len() > 1, "").fillna("")
    if depth == 1:
        seg = rel_dir.str.split("/").str[0]
    elif depth == 2:
        seg = rel_dir.str.split("/").str[1:3].str.join("/")
    else:
        seg = rel_dir
    # 目录名拼上 root，避免 PHOTOS/Pictures 和 MACBOOK/Pictures 混在一起
    gcol = _df["root"] + "\\" + seg.str.replace("/", "\\")
    gcol = gcol.where(gcol.str.count("\\\\") > 0, _df["root"])
    return gcol, gcol.value_counts()


def write_with_retry(fn, tries: int = 10, wait: float = 0.6):
    """写库失败就重试几次。

    为什么 busy_timeout=30s 还不够：后台在跑人脸检测/建向量，WAL 超过 1000 页
    会自动 checkpoint，那一刻要拿排他锁——这种情况下 SQLite 是**立即**返回
    SQLITE_BUSY 的，不受 busy_timeout 保护。用户点一下「保存」就吃一坨红字。
    """
    for i in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" not in msg and "busy" not in msg) or i == tries - 1:
                raise
            time.sleep(wait)
    return None


# ---------------------------------------------------------------- 逻辑删除
# 单独一张表，不碰 assets。理由和 manual_edit 一样：assets 是采集脚本的地盘，
# 每天 update_daily.bat 都会重写它。而且用户想恢复的时候，只要把这行删掉就行，
# NAS 上的原文件从头到尾没被动过一次（这是本项目的铁律）。
def ensure_hidden_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS hidden_asset (
        asset_id INTEGER PRIMARY KEY,
        name TEXT,
        hidden_at TEXT)""")
    con.commit()


def hidden_ids() -> set[int]:
    """被标记删除的素材 id。读不出来（表还没建）就当没有。"""
    con = db_conn()
    try:
        rows = con.execute("SELECT asset_id FROM hidden_asset").fetchall()
        return {int(r[0]) for r in rows}
    except sqlite3.OperationalError:
        return set()
    finally:
        con.close()


def hide_asset(asset_id: int):
    """标记为已删除。只写 hidden_asset，不动索引记录、不动文件。

    Live Photo 连同配对的 .MOV 一起删。折叠之后一张卡片代表「一组」，
    只删照片会在列表里留下一个没人配对得上的孤儿片段（库里已有 38 个这种
    历史遗留）。返回实际写入的 [(id, name)]，让提示能说清删了几个文件。
    """
    def _do():
        con = db_conn()
        try:
            ensure_hidden_table(con)
            row = con.execute("SELECT group_id FROM assets WHERE id=?",
                              (asset_id,)).fetchone()
            gid = row[0] if row else None
            if gid:
                rows = con.execute("SELECT id, name FROM assets WHERE group_id=?",
                                   (gid,)).fetchall()
            else:
                rows = con.execute("SELECT id, name FROM assets WHERE id=?",
                                   (asset_id,)).fetchall()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            out = []
            for aid, nm in rows:
                con.execute(
                    "INSERT OR REPLACE INTO hidden_asset(asset_id, name, hidden_at) "
                    "VALUES (?,?,?)", (int(aid), nm, now))
                out.append((int(aid), nm))
            con.commit()
            return out
        finally:
            con.close()

    return write_with_retry(_do) or []


def unhide_assets(ids) -> int:
    """恢复。同样按组展开：恢复一张 Live 照片时把它的 .MOV 一起撤出隐藏，
    否则照片回来了、片段还藏着，卡片上的 ▶ LIVE 会凭空消失。"""
    ids = [int(i) for i in ids]
    if not ids:
        return 0

    def _do():
        con = db_conn()
        try:
            ensure_hidden_table(con)
            all_ids = set(ids)
            for chunk_start in range(0, len(ids), 500):
                part = ids[chunk_start:chunk_start + 500]
                gids = [r[0] for r in con.execute(
                    "SELECT DISTINCT group_id FROM assets WHERE id IN "
                    f"({', '.join('?' * len(part))}) AND group_id IS NOT NULL", part)]
                if gids:
                    all_ids |= {int(r[0]) for r in con.execute(
                        "SELECT id FROM assets WHERE group_id IN "
                        f"({', '.join('?' * len(gids))})", gids)}
            final = sorted(all_ids)
            n = 0
            for chunk_start in range(0, len(final), 500):
                part = final[chunk_start:chunk_start + 500]
                n += con.execute(
                    "DELETE FROM hidden_asset WHERE asset_id IN "
                    f"({', '.join('?' * len(part))})", part).rowcount
            con.commit()
            return n
        finally:
            con.close()

    return write_with_retry(_do)


@st.cache_data(ttl=120, show_spinner=False)
def load_hidden(ver: int = 0) -> pd.DataFrame:
    """侧栏「已删除」列表。ver 就是 hidden_ver()，删除/恢复后把它 +1 强制重读。"""
    con = db_conn()
    try:
        return pd.read_sql_query(
            """SELECT h.asset_id, h.hidden_at,
                      COALESCE(a.name, h.name) AS name, a.full_path
               FROM hidden_asset h LEFT JOIN assets a ON a.id = h.asset_id
               ORDER BY h.hidden_at DESC""", con)
    except sqlite3.OperationalError:
        return pd.DataFrame(columns=["asset_id", "hidden_at", "name", "full_path"])
    finally:
        con.close()


# ---------------------------------------------------------------- 手工修改
# 为什么不直接 UPDATE assets / geo：
# 这三张表都是「能重算」的派生数据（geo 每次跑 build_geo.py 重建，
# caption 会被 stage5 覆盖，faces 每次聚类重写）。用户手工填的东西一旦写进
# 这些表，下次跑批就被冲掉了。所以单独存一张 manual_edit，读的时候盖在上面。
MANUAL_COLS = ("label", "gps_lat", "gps_lon", "face_names", "caption")


def ensure_manual_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS manual_edit (
        asset_id INTEGER PRIMARY KEY,
        label TEXT, gps_lat REAL, gps_lon REAL,
        face_names TEXT, caption TEXT,
        updated_at TEXT)""")
    con.commit()


def current_values(asset_id: int) -> dict:
    """弹窗的初始值：手工改过的优先，其次是自动算出来的。"""
    con = db_conn()
    try:
        ensure_manual_table(con)
        a = con.execute("SELECT gps_lat, gps_lon FROM assets WHERE id=?",
                        (asset_id,)).fetchone() or (None, None)
        lat, lon = a
        # 描述在 captions 表（c.caption），不在 assets 里；没跑过 stage5 时表可能不存在
        try:
            caption = con.execute("SELECT caption FROM captions WHERE asset_id=?",
                                  (asset_id,)).fetchone()
            caption = caption[0] if caption else None
        except sqlite3.OperationalError:
            caption = None
        g = con.execute("""
            SELECT g.label FROM geo g JOIN assets a
              ON ROUND(a.gps_lat, 2) = g.lat_r AND ROUND(a.gps_lon, 2) = g.lon_r
            WHERE a.id = ?""", (asset_id,)).fetchone()
        names = con.execute(
            "SELECT GROUP_CONCAT(name, '、') FROM faces "
            "WHERE asset_id=? AND name IS NOT NULL AND name <> ''",
            (asset_id,)).fetchone()[0]
        m = con.execute("SELECT label, gps_lat, gps_lon, face_names, caption "
                        "FROM manual_edit WHERE asset_id=?", (asset_id,)).fetchone()
    finally:
        con.close()

    cur = {"label": g[0] if g else None, "gps_lat": lat, "gps_lon": lon,
           "face_names": names, "caption": caption}
    # 手工表里非空的字段覆盖上去
    if m:
        for k, v in zip(MANUAL_COLS, m):
            if v is not None and v != "":
                cur[k] = v
    return cur


def diff_fields(cur: dict, new: dict) -> dict:
    """只有真的变了才记下来。

    如果没变化的字段也写进 manual_edit，这张照片以后就永久"锁死"了——
    重跑地名解析、重新生成描述都改不动它。所以只记差异。
    空值（没填）一律跳过，对应需求里的"填写了哪些就更新哪些"。
    """
    out = {}
    for k in MANUAL_COLS:
        nv = new.get(k)
        if nv is None:
            continue
        if isinstance(nv, str):
            nv = nv.strip()
            if not nv:
                continue
        cv = cur.get(k)
        if k in ("gps_lat", "gps_lon"):
            if cv is None or abs(float(nv) - float(cv)) > 1e-6:
                out[k] = float(nv)
        elif str(nv) != str(cv or "").strip():
            out[k] = str(nv)
    return out


def save_manual(asset_id: int, values: dict) -> dict:
    """把改动写进 manual_edit（只写传进来的那些列），返回实际写入的字段。"""
    cur = current_values(asset_id)
    changes = diff_fields(cur, values)
    if not changes:
        return {}
    cols = list(changes)
    sql = (f"INSERT INTO manual_edit (asset_id, {', '.join(cols)}, updated_at) "
           f"VALUES (?, {', '.join('?' * len(cols))}, ?) "
           f"ON CONFLICT(asset_id) DO UPDATE SET "
           + ", ".join(f"{c}=excluded.{c}" for c in cols)
           + ", updated_at=excluded.updated_at")
    args = [asset_id, *[changes[c] for c in cols],
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")]

    def _do():
        con = db_conn()
        try:
            ensure_manual_table(con)
            con.execute(sql, args)
            con.commit()
        finally:
            con.close()

    write_with_retry(_do)
    return changes


def _dismiss(key: str):
    """弹窗被 ✕ / Esc 关掉时清标记（on_dismiss 回调）。

    不加这个回调的话，关掉只是关掉了界面：session_state 里的 preview_id 还在，
    用户接着点删除/改详情（触发 fragment 重绘），旧预览会照着标记再弹一次，
    内容还是上次那条素材——这就是「莫名其妙又打开刚才的预览」的成因。
    """
    st.session_state.pop(key, None)


@st.dialog("🎞 视频预览 · 12 帧看全片", width="large",
           on_dismiss=lambda: _dismiss("preview_id"))
def video_preview_dialog(asset_id: int):
    """点卡片上「🎞 预览全片」弹出：12 张覆盖全片的抽帧图，4×3 网格。

    帧按视频时长均匀取样（ffmpeg fps=12/duration），存 previews/ 供下次秒开。
    首次打开要等几秒抽帧（SDR 约 2s / HDR 约 5s），有 spinner 提示。
    HDR 视频复用 stage2 的 tone mapping，颜色和缩略图一致，不会这里彩色那里发灰。
    """
    con = db_conn()
    try:
        row = con.execute(
            "SELECT name, full_path, duration, vcodec FROM assets WHERE id=?",
            (asset_id,)).fetchone()
    finally:
        con.close()
    if not row:
        st.error("这条素材不在库里了")
        return
    name, full_path, duration, vcodec = row

    st.markdown(f"**{name}**")
    st.caption(f"{float(duration or 0):.1f} 秒 · 12 帧覆盖全片 · 点开后缓存，下次秒开")

    cached = VP.preview_frames(asset_id)
    if cached:
        frames = cached
    else:
        with st.spinner("首次生成预览：正在抽取 12 帧（约 2–6 秒）…"):
            frames = VP.ensure_preview(asset_id, full_path, float(duration or 0), vcodec)
        if frames is None:
            st.error("抽帧失败：原文件读不到，或视频编码无法解码。"
                     "（可先确认 NAS 映射是否正常）")
            if st.button("关闭", key=f"prevfail_{asset_id}"):
                _dismiss("preview_id")
                st.rerun()
            return

    # 4 列 × 3 行，每张下面标时间点
    dur = float(duration or 0)
    cols = st.columns(4)
    for i, fp in enumerate(frames):
        with cols[i % 4]:
            st.image(str(fp), width="stretch")
            st.caption(f"{dur * (i + 0.5) / len(frames):.1f}s")

    st.caption("看完直接点右上角 ✕ 关闭：那是浏览器端关的，不用等页面重算。"
               "下面的按钮要触发一次重绘，会多等一会儿。")
    if st.button("关闭预览", key=f"prevclose_{asset_id}", use_container_width=True):
        _dismiss("preview_id")
        st.rerun()


def _row_of(asset_id: int) -> dict | None:
    """按 id 从共享 df 里捞一行 dict，给详情弹窗用。

    不另写一份 SQL：detail_block 要 30 来个字段，重写一遍 SELECT 迟早和
    _load_df 走岔（v1.9.0 加 live_* 四列时就漏过）。这里直接复用进程内那份
    df，过滤 3.9 万行约 1ms。
    """
    st_ = _load_state()
    if st_["df"] is not None and st_.get("schema") == LOAD_SCHEMA:
        df = st_["df"]
    else:
        df = load(db_sig(), data_ver())
    hit = df.loc[df["id"] == asset_id]
    if hit.empty:
        return None
    return hit.iloc[0].to_dict()


@st.dialog("详情", width="large", on_dismiss=lambda: _dismiss("detail_id"))
def detail_dialog(asset_id: int):
    """卡片上的「详」：原来挂在卡片下面的折叠面板，现在改成弹窗。

    为什么非搬不可：st.expander 一定占满整个容器宽度，塞进 1/5 列（约 30px）
    既放不下也没法跟「改 / 删 / 帧」排成一行。搬进弹窗另有一个好处——每张
    卡片矮 36px，同屏能多放约 20% 的卡片，fragment 重绘也少 60 个节点。
    """
    rec = _row_of(asset_id)
    if rec is None:
        st.error("这条素材不在库里了（可能刚被删掉）")
        return
    detail_block(rec)
    st.caption("只读详情。要改地名、经纬度、人物、中文描述，点卡片上的「改」。")


@st.dialog("确认删除", on_dismiss=lambda: _dismiss("del_id"))
def delete_dialog(asset_id: int):
    """点卡片上的 🗑 弹出来的确认框。

    删了之后就再也搜不到、筛不出、复制不到了，所以必须先看一眼文件名和路径
    再点确认——卡片上的缩略图很小，很容易点错行。
    """
    con = db_conn()
    try:
        row = con.execute(
            "SELECT a.name, a.full_path, a.group_id, "
            "  (SELECT count(*) FROM assets b WHERE b.group_id = a.group_id) "
            "FROM assets a WHERE a.id=?", (asset_id,)).fetchone()
    finally:
        con.close()
    if not row:
        st.error("这条素材不在库里了")
        return
    name, full_path, gid, n_group = row

    st.markdown(f"**{name}**")
    st.caption(full_path)
    if gid and (n_group or 0) > 1:
        st.info(f"这是 Live Photo：会连同配对的 {n_group - 1} 个视频片段一起删除，"
                "否则列表里会留下一个配不上照片的孤儿片段。", icon="▶")
    st.warning("删除后这条素材不会再出现在任何检索结果里。", icon="🗑")
    st.caption("只是逻辑删除：NAS 上的原文件和索引记录都不动，"
               "之后可以在左侧「🗑 已删除」里选回来。")

    c1, c2 = st.columns(2)
    if c1.button("确认删除", type="primary", use_container_width=True,
                 key=f"delok_{asset_id}"):
        names = hide_asset(asset_id)
        for aid, _ in names:
            st.session_state["sel"].discard(aid)
        # 只顶「已删除」列表的缓存，不动 data_ver：
        # 动了就要重读 3.9 万行（约 1 秒），点确认到卡片消失得等一秒多。
        # 大表的缓存留着，用 gone 这个内存集合把这一条剔掉即可。
        st.session_state["hidden_ver"] = hidden_ver() + 1
        st.session_state.setdefault("gone", set()).update(aid for aid, _ in names)
        st.session_state.pop("del_id", None)
        extra = len(names) - 1
        st.session_state["edit_toast"] = (
            f"已删除：{name}" + (f"（连同 {extra} 个实况片段）" if extra > 0 else ""))
        st.rerun()
    if c2.button("取消", use_container_width=True, key=f"delno_{asset_id}"):
        st.session_state.pop("del_id", None)
        st.rerun()


@st.dialog("修改详情", width="large", on_dismiss=lambda: _dismiss("edit_id"))
def edit_dialog(asset_id: int):
    """点卡片上的「修改详情」弹出来的窗口。

    留空的项不会改。全部留空直接保存 = 什么都不做（不会把当前值固化下来）。
    """
    cur = current_values(asset_id)
    con = db_conn()
    try:
        row = con.execute("SELECT name, full_path FROM assets WHERE id=?",
                          (asset_id,)).fetchone()
    finally:
        con.close()
    if not row:
        st.error("这条素材不在库里了")
        return
    name, full_path = row

    st.caption(f"{name}　·　{full_path}")

    with st.form(f"edit_form_{asset_id}"):
        label = st.text_input(
            "位置（只填地名，省市会自动丢掉）", value=cur.get("label") or "",
            placeholder="例如：老家院子 / 北京 / 西湖",
            help="填了就会显示这个地名，不再用 GPS 反查出来的城市名。")
        c1, c2 = st.columns(2)
        lat = c1.number_input(
            "纬度", min_value=-90.0, max_value=90.0,
            value=None if cur.get("gps_lat") is None else float(cur["gps_lat"]),
            format="%.5f",
            help="改坐标时建议把上面的地名也填上，否则地名还是按原坐标算的。")
        lon = c2.number_input(
            "经度", min_value=-180.0, max_value=180.0,
            value=None if cur.get("gps_lon") is None else float(cur["gps_lon"]),
            format="%.5f")
        who = st.text_input(
            "人物", value=cur.get("face_names") or "",
            placeholder="多个人用、隔开，例如：张伟、李娜",
            help="只改这一张。整组人都改请用「👤 人物」页签。")
        cap = st.text_area(
            "中文描述", value=cur.get("caption") or "", height=130,
            placeholder="这张照片/视频里是什么")

        st.caption("只保存你改动过的项；留空等于不改。")
        b1, b2 = st.columns([1, 1])
        ok = b1.form_submit_button("保存", type="primary", use_container_width=True)
        cancel = b2.form_submit_button("取消", use_container_width=True)

    if cancel:
        st.session_state.pop("edit_id", None)
        st.rerun()
    if ok:
        changes = save_manual(asset_id, {
            "label": label, "gps_lat": lat, "gps_lon": lon,
            "face_names": who, "caption": cap})
        if not changes:
            st.warning("没有改动，什么都没保存。")
            return
        # WAL 模式下主库 mtime 不一定变，手动顶一格缓存版本，否则列表还是旧值
        st.session_state["data_ver"] = data_ver() + 1
        st.session_state.pop("edit_id", None)
        cn = {"label": "位置", "gps_lat": "纬度", "gps_lon": "经度",
              "face_names": "人物", "caption": "描述"}
        st.session_state["edit_toast"] = "已保存：" + "、".join(
            cn.get(c, c) for c in changes)
        st.rerun()


# ---- 筛选控件的 session_state key（统一登记，供「重置全部筛选」一次清空）
# 每个 key 对应侧栏一个筛选控件；重置时只删这些，不动 sel/gone/data_ver 等
# 业务状态，也不碰 NAS 上的任何文件。
FILTER_KEYS = (
    "f_kinds", "f_sem", "f_topk", "f_kw",
    "f_who_mode", "f_who",
    "f_prov", "f_gps",   # f_loc_* 是动态 key，由 _reset_filters 单独清理
    "f_depth", "f_dir", "f_path",
    "f_exp", "f_sharp", "f_comp", "f_vert", "f_blowout", "f_side", "f_rated",
    "f_date", "f_dmin", "f_dmax",
    "f_sort", "f_desc",
)


def _reset_filters():
    """把所有筛选控件 key 从会话里删掉，下次渲染回落到各自的 default。

    除了固定 key，还要清掉两类动态 key：
    - f_loc_*：地点控件 key 带省份指纹，换省会新建，重置时也要一起删
    - page_*：页码 key 带筛选指纹，不清的话重置后可能停在旧页
    """
    for k in FILTER_KEYS:
        st.session_state.pop(k, None)
    for k in list(st.session_state):
        if k.startswith("f_loc_") or k.startswith("page_"):
            st.session_state.pop(k, None)


def main():
    if not DB.exists():
        st.error("索引库不存在，请先运行 stage1_collect.py")
        return
    # 大图服务：起在本进程的后台线程里（cache_resource 保证只起一次）。
    # 放在最前面，卡片区（fragment，点 ✏️/🗑 时单独重绘，不走 main）才一定能拿到 link。
    with perf("img_srv", warn_ms=200):
        _ensure_img_server()
    # 注意这条计时的含义：load 有 @st.cache_data，缓存命中时函数体**不执行**，
    # 但 st.cache_data 命中后还要把结果反序列化一份新的 DataFrame（3.9 万行 × 43 列），
    # 这笔拷贝是每个 rerun 的固定成本。所以这里量的是"拿数据"的真实代价，
    # 不是 SQL 的代价——想分开看就对照日志里 load_sql 那条。
    with perf("sig", warn_ms=60):
        sig = db_sig()
    with perf("load", warn_ms=150):
        df = load(sig, data_ver())
    # 本次会话里刚删掉的（缓存还没过期，库里那条还在），从内存里剔掉
    gone = st.session_state.get("gone") or set()
    if gone:
        df = df[~df["id"].isin(gone)].reset_index(drop=True)
    if df.empty:
        # 区分"库里真没数据"和"被自己删光了"，不然会误以为索引坏了
        if hidden_ids():
            st.info("所有素材都已被标记为删除。左侧「🗑 已删除」里可以恢复。")
        else:
            st.warning("索引库为空，请先运行阶段 1 采集")
        return
    st.session_state.setdefault("sel", set())

    st.sidebar.title("🎬 素材筛选")
    # 重置放在所有控件之前：删掉 key 后本轮 rerun，下面的控件会因 key 消失
    # 而回落到 default（与首次打开一致）。只清筛选，不动素材篮/已删除等状态。
    if st.sidebar.button("↺ 重置全部筛选", use_container_width=True,
                         key="reset_filters"):
        _reset_filters()
        st.rerun()

    # 侧栏的这些统计量（分位数、省份/目录的计数）每次 rerun 都在全库 3.9 万行上
    # 重算一遍，但它们**只依赖全库数据、和筛选条件无关**。拖滑条、翻页、切页签
    # 时这些数字根本不会变，纯属重复劳动。按 data_ver 缓存起来。
    # 参数用 _df（下划线开头，Streamlit 不拿它算缓存键），避免每次都对
    # 3.9 万行 × 43 列的 DataFrame 做哈希——那比省下的计算还贵。
    # 缓存键里必须带上 gone：用户刚删掉的素材已经从 df 里剔出去了（行数变少），
    # 只按 data_ver 缓存的话，删完这一下会拿到「按旧行数算出来的」目录列，
    # 长度对不上，后面的索引对齐就全错位了。gone 一般只有个位数，很便宜。
    gone_key = tuple(sorted(gone))
    quantiles = score_quantiles(data_ver(), gone_key, df)

    def ref(col: str) -> str:
        """把分位数翻成人话，让滑条上的数字有意义（否则用户不知道 60 分算严还是松）。"""
        q = quantiles.get(col)
        if not q:
            return "暂无评分数据"
        q50, q75, q90 = q
        return (f"全库参考：中位数 {q50:.0f} 分"
                f" ｜ 前 25% 需 ≥{q75:.0f} 分 ｜ 前 10% 需 ≥{q90:.0f} 分")

    with st.sidebar.expander("内容", expanded=True):
        # 默认全选：以前只选 photo/video，把 6,825 条 live 悄悄排除了。
        # 现在 live 已折叠进照片（见 fold_live），这里的语义变成「带实况的照片」。
        kinds = st.multiselect(
            "类型", ["photo", "raw", "live", "video"],
            default=["photo", "raw", "live", "video"], key="f_kinds",
            help="live = Live Photo（实况照片）。它的视频片段不单独出卡片，"
                 "已经并进配对的那张照片里，卡片上标橙色的 ▶ LIVE；"
                 "勾 live 就是「只看带实况片段的照片」。")
        sem = st.text_input("语义搜索（用中文描述画面）", "",
                            placeholder="例如：海边日落 逆光 沙滩",
                            help="这里走向量比对，搜的是画面内容。"
                                 "要按人名找照片请用下面的「人物」筛选。",
                            key="f_sem")
        sem_topk = st.slider("语义搜索取前 N 条", 50, 2000, 300, step=50,
                             help="先按其他筛选条件过滤，再在结果里取相似度前 N 条。",
                             key="f_topk")
        kw = st.text_input("关键词（文件名/描述/人名）", "",
                           placeholder="例如：2024 或 张伟",
                           help="在文件名、中文描述、OCR 文字、人物名字里做字面匹配。"
                                "按路径找请用「文件路径 → 路径包含」。",
                           key="f_kw")

    # 「人物」独立成块：名字没填之前也显示，否则用户根本不知道有这个筛选
    with st.sidebar.expander("人物", expanded=True):
        people, unnamed, unknown = face_people(data_ver())
        named_ids, unnamed_ids, unknown_ids = face_tag_ids(data_ver())
        # 多人匹配方式：默认 AND（同框）。原来固定用正则 | 拼接 = OR（任一），
        # 用户明确要求改成可选，且默认 AND。
        who_mode = st.radio(
            "多个人名的关系", ["全部（AND·同框）", "任一（OR）"],
            horizontal=True, index=0,
            help="选了多个名字时：全部=必须同时出现（同框）；任一=出现任意一个即可。"
                 "分组选项（已打标/未打标/不认识）与名字之间永远是「并且」。",
            key="f_who_mode")
        who_and = who_mode.startswith("全部")

        # 分组选项排在最前面：它们是三个「维度」，点一下整组就选中，
        # 不用在几百个簇里翻页；人名排在后面（已打标的人才会有）。
        group_n = {GROUP_NAMED: len(named_ids),
                   GROUP_UNNAMED: len(unnamed_ids),
                   GROUP_UNKNOWN: len(unknown_ids)}
        options = [g for g in TAG_GROUPS if group_n[g]] + list(people)

        def _who_label(p: str) -> str:
            if p in group_n:
                return f"{p}（{group_n[p]:,}）"
            return f"{p}（{people[p]:,}）"

        if options:
            who = st.multiselect(
                "按人物 / 打标状态筛选", options,
                format_func=_who_label,
                help="已打标=簇里填过名字；未打标=检测到人脸但还没填名字（每组都要人工确认）；"
                     "不认识=明确标记为不需要认识的人。"
                     "名字在「👤 人物」页签里填，填完这里就能选。",
                key="f_who")
        else:
            who = []
        # 分组不是人名，后面过滤要分开处理；先拆开，避免「不认识」被当成人名去匹配
        who_names = [w for w in who if w not in group_n]
        who_groups = [w for w in who if w in group_n]

        if unnamed or unknown:
            st.caption(
                f"已打标 {len(people):,} 人 ｜ 未打标 {unnamed:,} 组"
                f"（{len(unnamed_ids):,} 个素材）｜ 不认识 {unknown:,} 组"
                f"（{len(unknown_ids):,} 个素材）")
            st.caption("打标在「👤 人物」页签：填名字=已打标，勾「不认识」=排除掉")
        elif not people:
            st.caption("还没有人脸数据。跑一次 `run_faces.bat` 就有了。")

    with st.sidebar.expander("地理信息", expanded=True):
        has_label = df["label"].notna()
        if has_label.any():
            provs = (df.loc[has_label, "prov"].value_counts())
            pick_prov = st.multiselect(
                "省份 / 地区", list(provs.index),
                format_func=lambda p: f"{p}（{int(provs[p]):,}）",
                key="f_prov")
            sub = df[has_label & df["prov"].isin(pick_prov)] if pick_prov else df
            locs = sub.loc[sub["label"].notna(), "label"].value_counts()
            # 地点 key 带省份指纹：省份一变，旧 key 作废、列表重建、已选地点清空。
            # 否则 Streamlit 保留旧选中值，和新省份 AND 后必为空集。
            pick_loc = st.multiselect(
                "地点", list(locs.index),
                format_func=lambda p: f"{p}（{int(locs[p]):,}）",
                help="只按城市归并（约 10 公里精度）。先选省再选地点；换省会自动清空已选地点。",
                key=f"f_loc_{hash(tuple(pick_prov))}")
            st.caption(f"共 {len(locs):,} 个地点有照片")
        else:
            pick_prov, pick_loc = [], []
            st.caption("还没有 GPS 数据")
        # 三选单选替代原来的两个独立勾选（同时勾上必为空集）
        gps_choice = st.radio(
            "GPS", ["不限", "只看有 GPS", "只看没有 GPS"],
            horizontal=True, index=0, key="f_gps")
        has_gps = gps_choice == "只看有 GPS"
        no_gps = gps_choice == "只看没有 GPS"

    with st.sidebar.expander("文件路径", expanded=False):
        depth = st.radio("层级", [1, 2, 3], horizontal=True, index=0,
                         format_func=lambda d: f"{d} 级", key="f_depth")
        # 目录分组列在 3.9 万行上做字符串拼接 + 计数，每次 rerun 要几十毫秒，
        # 但它只依赖全库和「层级」这一个选项，跟筛选条件无关 → 缓存。
        gcol, counts = dir_grouping(data_ver(), gone_key, depth, df)
        pick_dir = st.multiselect(
            "目录", list(counts.index),
            format_func=lambda d: f"{d}（{int(counts[d]):,}）",
            help="选择后只显示这些目录下的文件，可多选。", key="f_dir")
        path_like = st.text_input("路径包含", "", placeholder="例如 2024\\06",
                                  key="f_path")

    with st.sidebar.expander("画质门槛", expanded=False):
        # 默认全 0 = 不过滤。以前曝光 40 / 清晰 30 / 短边 720 是隐形门槛，
        # 一进来就悄悄砍掉 1/4 素材；想要高质量时自己拖滑条。
        min_exp = st.slider("曝光最低分", 0, 100, 0, help=ref("exposure_score"),
                            key="f_exp")
        min_sharp = st.slider("清晰度最低分", 0, 100, 0, help=ref("sharpness_score"),
                              key="f_sharp")
        min_comp = st.slider("构图最低分", 0, 100, 0, help=ref("composition_score"),
                             key="f_comp")
        min_vert = st.slider("竖屏友好最低分", 0, 100, 0, help=ref("vertical_score"),
                             key="f_vert")
        no_blowout = st.checkbox("排除大面积过曝（>8% 像素）", value=False,
                                 key="f_blowout")
        min_side = st.selectbox("最小短边", [0, 720, 1080, 1440, 2160],
                                index=0,
                                format_func=lambda v: "不限" if v == 0 else f"{v}p",
                                key="f_side")
        # 未评分素材（如全部 6,825 条 live）默认豁免门槛，否则 fillna(0) 会
        # 把它们误判成 0 分、无论门槛多低都滤掉。勾上才要求必须有评分。
        only_rated = st.checkbox(
            "只看已评分的素材", value=False,
            help="不勾时：没有评分的素材（刚进库、还没跑完 stage2 评分的）"
                 "不受上面的分数门槛限制。Live Photo 的照片本身有评分，"
                 "折叠掉的视频片段不参与评分。",
            key="f_rated")

    with st.sidebar.expander("时间与时长", expanded=False):
        tmin, tmax = df["taken_at"].dropna().min(), df["taken_at"].dropna().max()
        if pd.notna(tmin) and pd.notna(tmax):
            dr = st.date_input("拍摄日期区间",
                               value=(tmin.date(), tmax.date()),
                               min_value=tmin.date(), max_value=tmax.date(),
                               key="f_date")
        else:
            dr = None
        dmin = st.number_input("最短时长（秒）", 0.0, 7200.0, 0.0, step=1.0,
                               key="f_dmin")
        dmax = st.number_input("最长时长（秒）", 0.0, 72000.0, 0.0, step=10.0,
                               key="f_dmax")

    with st.sidebar.expander("排序", expanded=False):
        sort_by = st.selectbox("排序字段",
                               ["total_score", "exposure_score", "sharpness_score",
                                "composition_score", "vertical_score", "taken_at", "bytes"],
                               index=0, key="f_sort")
        desc = st.radio("方向", ["降序", "升序"], horizontal=True, key="f_desc") == "降序"

    # 已删除（逻辑删除）：平时收起，点错删了要能改回来
    hid = load_hidden(hidden_ver())
    with st.sidebar.expander(f"🗑 已删除（{len(hid)}）", expanded=False):
        if hid.empty:
            st.caption("还没删过素材。删除只是标记隐藏，NAS 上的原文件一个字节都不动。")
        else:
            st.caption("这里只标记隐藏，原文件和索引记录都还在。选回来就能恢复。")
            hlabels = {int(r.asset_id): f"{r.name}　{str(r.hidden_at)[:16]}"
                       for r in hid.itertuples()}
            pick_hid = st.multiselect("选择要恢复的素材", list(hlabels),
                                      format_func=lambda i: hlabels.get(i, str(i)))
            b1, b2 = st.columns(2)
            if b1.button("恢复选中的", use_container_width=True,
                         disabled=not pick_hid,
                         key="unhide_pick"):
                n = unhide_assets(pick_hid)
                st.session_state["hidden_ver"] = hidden_ver() + 1
                st.session_state.setdefault("gone", set()).difference_update(
                    int(i) for i in pick_hid)
                _ex = n - len(pick_hid)
                st.session_state["edit_toast"] = (
                    f"已恢复 {len(pick_hid)} 个素材"
                    + (f"（连同 {_ex} 个实况片段）" if _ex > 0 else ""))
                st.rerun()
            if b2.button("全部恢复", use_container_width=True,
                         key="unhide_all"):
                n = unhide_assets(list(hlabels))
                st.session_state["hidden_ver"] = hidden_ver() + 1
                st.session_state["gone"] = set()
                st.session_state["edit_toast"] = (
                    f"已恢复 {len(hlabels)} 个素材"
                    + (f"（连同 {n - len(hlabels)} 个实况片段）"
                       if n > len(hlabels) else ""))
                st.rerun()

    # 大图服务的状态。不显示的话，用户只会看到「点图怎么盖住界面了」，
    # 完全不知道是后台那个 8502 端口没起来。
    if img_alive():
        st.sidebar.caption("🖼 点卡片图 → 新标签页看大图"
                           "（首次约 1 秒转码，之后走缓存）")
    else:
        st.sidebar.warning("大图服务没启动，点图只能页面内全屏。"
                           "重启界面（run_ui.bat）可恢复。")

    # ---- 语义搜索：先算出全库相似度，但**不在这里截断**。
    # 以前在这里 nlargest(sem_topk)，再和其他条件 AND，等于"全局前 N 里挑符合条件的"，
    # 叠加省份/画质后经常剩几条甚至空。现在改成过滤完再截断（见下方 f 的处理）。
    sims = None
    if sem.strip():
        vids, vmat = load_vectors(DB.stat().st_mtime)
        if vids is None:
            st.sidebar.warning("向量索引还没建好（阶段 4 未完成），当前按关键词筛。")
        else:
            sims = semantic_scores(sem.strip(), vids, vmat)
            if sims is None:
                st.sidebar.warning("语义模型未就绪，当前按关键词筛。")

    # ---- 过滤
    # 关键点：**累积一个布尔掩码，最后只切一次**。
    # 原来写法是 `f = f[mask]` 十来次，每次都在 3.9 万行 × 43 列上复制一份新
    # DataFrame，实测 87–106ms，其中绝大部分是这些无谓的复制。改成对**列**
    # 做布尔运算（只产生一个 3.9 万长度的 bool Series），最后 `df[mask]` 一次成型。
    # 条件本身没有变，只是把"逐个缩小表"换成"先算集合再取子集"。
    _t_filter = time.perf_counter()
    mask = pd.Series(True, index=df.index)

    if kinds:
        _mk = df["kind"].isin(kinds)
        if "live" in kinds:
            # 折叠之后 df 里几乎没有 kind='live' 了（只有 4 个孤儿）。
            # 「live」这个选项的含义改成「含实况片段的照片」，否则永远是空结果。
            _mk |= df["live_n"] > 0
        mask &= _mk
    if kw:
        k = kw.strip()
        hit = df["name"].str.contains(k, case=False, na=False, regex=False)
        for col in ("caption", "tags", "ocr_text", "face_names"):
            if col in df:
                hit |= df[col].fillna("").str.contains(
                    k, case=False, na=False, regex=False)
        # full_path 不再并入关键词：已移交给「路径包含」输入框。否则输个年份
        # 能把整个目录都命中，和路径筛选功能重复、结果又多又不准。
        mask &= hit
    if who_names:
        # face_names 自动来源用顿号连接，但手工修改（manual_edit）可能填成
        # 逗号/空格/斜杠分隔。边界用字符类兼容这几种，同时仍保证「张三」
        # 不误命中「张三丰」（边界必须是分隔符或字符串首尾）。
        # AND = 每个名字都要命中（逐个 mask &=）；OR = 用 | 拼成一个模式。
        sep = r"[、,，/;；\s]"
        fn = df["face_names"].fillna("")
        if who_and:
            for w in who_names:
                pat = rf"(?:^|{sep}){re.escape(w)}(?:{sep}|$)"
                mask &= fn.str.contains(pat, regex=True, na=False)
        else:
            pat = "|".join(rf"(?:^|{sep}){re.escape(w)}(?:{sep}|$)"
                           for w in who_names)
            mask &= fn.str.contains(pat, regex=True, na=False)
    # 打标状态分组：按素材取集合，和名字条件之间是「并且」。
    # 同一张照片可以同时命中「已打标」和「未打标」（认识的人 + 没认出的路人），
    # 这是有意的：两个组本来就是不同问题，不该互斥。
    if who_groups:
        if GROUP_NAMED in who_groups:
            mask &= df["id"].isin(named_ids)
        if GROUP_UNNAMED in who_groups:
            mask &= df["id"].isin(unnamed_ids)
        if GROUP_UNKNOWN in who_groups:
            mask &= df["id"].isin(unknown_ids)
    if pick_prov:
        mask &= df["prov"].isin(pick_prov)
    if pick_loc:
        mask &= df["label"].isin(pick_loc)
    if has_gps:
        mask &= df["gps_lat"].notna()
    if no_gps:
        mask &= df["gps_lat"].isna()
    if pick_dir:
        mask &= gcol.reindex(df.index).isin(pick_dir).fillna(False)
    if path_like.strip():
        mask &= df["full_path"].str.contains(path_like.strip(), case=False,
                                             na=False, regex=False)
    # 评分门槛：未评分素材默认豁免（fillna(0) 会把 live 等无评分素材当成 0 分
    # 一律滤掉）。只有勾了「只看已评分」才强制要求有分数。
    for col, mn in (("exposure_score", min_exp), ("sharpness_score", min_sharp),
                    ("composition_score", min_comp), ("vertical_score", min_vert)):
        s = df[col]
        if only_rated:
            mask &= s.notna() & (s >= mn)
        elif mn > 0:
            mask &= s.isna() | (s >= mn)
    if no_blowout:
        mask &= df["over_ratio"].fillna(0) <= 0.08
    if min_side:
        # 短边 = 宽高取小；用短边而不是宽度，是因为竖拍视频的 width 反而更小
        side = df[["width", "height"]].fillna(0).min(axis=1)
        mask &= side >= min_side
    if dr and isinstance(dr, tuple) and len(dr) == 2:
        mask &= (df["taken_at"].dt.date >= dr[0]) & (df["taken_at"].dt.date <= dr[1])
    if dmin:
        mask &= df["duration"].fillna(0) >= dmin
    if dmax:
        mask &= df["duration"].fillna(1e9) <= dmax

    f = df[mask]
    if sims is not None:
        # 语义搜索：先过滤、再按相似度排序、最后取前 N（不是先截断再过滤）。
        f = f.copy()
        f["sim"] = f["id"].map(sims)
        f = f.sort_values("sim", ascending=False, na_position="last").head(sem_topk)

    if PERF_ON:
        _PERF["filter"] = (time.perf_counter() - _t_filter) * 1000

    _t_sort = time.perf_counter()
    if sims is None:
        # 语义分支已经在上面排好序了，这里只处理非语义的情况
        f = f.sort_values(sort_by, ascending=not desc, na_position="last")
    if PERF_ON:
        _PERF["sort"] = (time.perf_counter() - _t_sort) * 1000

    # ---- 概览
    # 「最新素材」看的是**全库**（不受当前筛选影响），用来回答「我的库是不是最新的」。
    # 值取 EXIF 拍摄时间最大值，delta 是距今多少天：超过一两天标红，提醒跑一次
    # update_daily.bat（手机新照片还没进库）。
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("筛选结果", f"{len(f):,}",
              help="一张 Live Photo 只算一条（视频片段已并进照片，不单独计数）。")
    c2.metric("占全库", f"{len(f)/max(1,len(df))*100:.1f}%")
    # 体积要把折叠掉的实况片段一起算上，否则筛选里含 Live 时，用户会发现
    # 「勾了 60 张怎么才 200MB」——片段是真的占 NAS 空间，只是不出卡片。
    _mb_own = float(f["size_mb"].sum())
    _mb_live = float(f["live_mb"].sum()) if "live_mb" in f else 0.0
    c3.metric("总体积", f"{(_mb_own + _mb_live)/1024:.1f} GB",
              help=(f"照片/视频 {_mb_own/1024:.1f} GB"
                    + (f" ＋ 实况片段 {_mb_live/1024:.1f} GB" if _mb_live else "")
                    + "。实况片段已折叠进照片、不单独出卡片，但文件仍在 NAS 上。"))
    c4.metric("涉及地点", f"{f['label'].nunique():,}")
    _latest = df["taken_at"].max()
    if pd.isna(_latest):
        c5.metric("最新素材", "—", help="库里没有任何拍摄时间")
    else:
        _days = int((pd.Timestamp.now().normalize()
                     - _latest.normalize()).days)
        c5.metric(
            "最新素材",
            _latest.strftime("%Y-%m-%d"),
            delta="今天" if _days <= 0 else f"{_days} 天前",
            # 今天是正常（灰），超过 1 天标红：说明有新照片还没进库
            delta_color="off" if _days <= 1 else "inverse",
            help="全库最新拍摄时间（EXIF）。比今天早很多就是库没更新，"
                 "跑一次 update_daily.bat 把手机里的新照片索引进来。")
    c6.metric("已选", f"{len(st.session_state['sel']):,}")
    # 条件摘要：只列「非默认」的筛选条件，结果少时一眼看出是谁在收窄。
    # 默认值（全选/0/不限/全区间）不算条件，否则每次都一长串反而没用。
    active = []
    if set(kinds) != {"photo", "raw", "live", "video"}:
        active.append("类型=" + ("/".join(kinds) if kinds else "无"))
    if sims is not None:
        active.append(f"语义『{sem.strip()}』前{sem_topk}")
    if kw.strip():
        active.append(f"关键词『{kw.strip()}』")
    if who:
        who_join = " AND " if who_and else " OR "
        # 名字之间用选定的关系，分组用「+」（都是并且），别让人误以为分组也参与 OR
        parts = []
        if who_names:
            parts.append(who_join.join(who_names))
        parts.extend(who_groups)
        active.append("人物=" + " + ".join(parts))
    if pick_prov:
        active.append("省=" + "/".join(pick_prov))
    if pick_loc:
        active.append("地点=" + "/".join(pick_loc))
    if gps_choice != "不限":
        active.append(gps_choice)
    if pick_dir:
        active.append(f"目录×{len(pick_dir)}")
    if path_like.strip():
        active.append(f"路径含『{path_like.strip()}』")
    for label, val in (("曝光", min_exp), ("清晰", min_sharp),
                       ("构图", min_comp), ("竖屏", min_vert)):
        if val > 0:
            active.append(f"{label}≥{val}")
    if min_side:
        active.append(f"短边≥{min_side}")
    if only_rated:
        active.append("仅已评分")
    if no_blowout:
        active.append("排除过曝")
    if dmin:
        active.append(f"时长≥{dmin:g}s")
    if dmax:
        active.append(f"时长≤{dmax:g}s")
    if active:
        st.caption("**当前条件：** " + " ｜ ".join(active) +
                   f" → {len(f):,} 条")
    elif sims is not None:
        st.caption(f"语义搜索：『{sem.strip()}』 · 在筛选结果里取前 {sem_topk} 条 · "
                   f"其中 {(f['label'].notna()).sum():,} 条有 GPS 地点")
    else:
        st.caption("当前条件：无（显示全部）· 卡片下方 E=曝光 S=清晰 C=构图 V=竖屏友好")

    # 有人脸数据时才显示「人物」页签，否则摆一个空页签只会让人以为坏了
    has_faces = _has_faces()
    tab_names = ["🖼 网格浏览", "📍 按地点分组", "🧺 已选素材"] + (
        ["👤 人物"] if has_faces else [])

    # 不用 st.tabs：它会把每个页签的内容都执行一遍（150 张卡片、366 个 widget，
    # 实测 5 秒），哪怕用户只看第一个。改用 segmented_control 做页签条，
    # 下面只渲染选中的那一个——首屏 5.2 秒 → 约 1.5 秒。
    # 代价是页签条样式和真 tabs 略有差别，但换来的响应速度值这个价。
    cur_tab = st.segmented_control(
        "页签", tab_names, default=tab_names[0],
        key="main_tab", label_visibility="collapsed")
    cur_tab = cur_tab or tab_names[0]

    page_size = 60
    if cur_tab == tab_names[0]:
        total_pages = max(1, (len(f) + page_size - 1) // page_size)
        if total_pages > 1:
            # 页码 key 带筛选指纹：条件一变，旧 key 作废、 widget 重建、页码回 1。
            # 否则 Streamlit 会保留旧 value，筛选后停在第 8 页看到空白卡片。
            filt_fp = (tuple(kinds), sem.strip(), sem_topk, kw.strip(),
                       tuple(who), who_and, tuple(pick_prov), tuple(pick_loc),
                       has_gps, no_gps, depth, tuple(pick_dir), path_like.strip(),
                       min_exp, min_sharp, min_comp, min_vert, no_blowout,
                       only_rated, min_side, dr, dmin, dmax, sort_by, desc)
            page = st.number_input(f"页码（共 {total_pages} 页）", 1, total_pages, 1,
                                   key=f"page_{hash(filt_fp)}")
        else:
            page = 1
        show = f.iloc[(page - 1) * page_size: page * page_size]
        # download_button 的 data 参数是**在渲染时求值**的：每次 rerun 都会把
        # 当前筛选结果整份 to_csv + 编码成 bytes，哪怕用户根本不点下载。
        # 结果上万行时这一笔 1.6–1.8 秒（日志里的 `export 1773`），而它挂在
        # 每一次筛选、翻页上。改成两段式：先点「准备导出」才编，编完再点下载。
        _t_exp = time.perf_counter()
        _fp = csv_fingerprint(f, data_ver())
        if st.button("⬇ 准备导出 CSV", key="csv_make",
                     help="把当前筛选结果编成 CSV。点一下才编，这样平时筛选不用为它等待。"):
            st.session_state["csv_fp"] = _fp
            with st.spinner("正在生成 CSV…"):
                st.session_state["csv_bytes"] = build_csv(
                    _fp, f, date.today().isoformat())
        if (st.session_state.get("csv_fp") == _fp
                and st.session_state.get("csv_bytes")):
            st.download_button(
                f"💾 下载 选片清单_{date.today()}.csv",
                st.session_state["csv_bytes"],
                file_name=f"选片清单_{date.today()}.csv", mime="text/csv")
        if PERF_ON:
            _PERF["export"] = (time.perf_counter() - _t_exp) * 1000
        render_cards(show, 5, "g")

    elif cur_tab == tab_names[1]:
        if f["label"].isna().all():
            st.info("当前结果里没有带 GPS 地点的素材。")
        else:
            grp = (f.dropna(subset=["label"])
                    .groupby("label", sort=False)
                    .agg(n=("id", "size"), mb=("size_mb", "sum"))
                    .sort_values("n", ascending=False))
            st.markdown(f"**按地点分类：{len(grp)} 个地点，"
                        f"{int(grp['n'].sum()):,} 个素材**")
            summary = pd.DataFrame({
                "地点": grp.index,
                "素材数": grp["n"].astype(int).values,
                "体积GB": (grp["mb"] / 1024).round(2).values,
            })
            st.dataframe(summary, width="stretch", height=210)
            # 只渲染选中的那个地点：把所有地点的卡片都渲染出来会让页面卡死
            # （expander 里的内容即使折叠着也会被执行）
            lab_pick = st.selectbox("选择地点查看素材", list(grp.index),
                                    format_func=lambda p: f"📍 {p}（{int(grp.loc[p,'n']):,}）")
            g = f[f["label"] == lab_pick]
            st.caption(f"📍 {lab_pick} · {len(g):,} 个（按当前排序显示前 60 个）")
            render_cards(g.head(60), 6, f"geo{lab_pick}")

    elif cur_tab == tab_names[2]:
        sel = st.session_state["sel"]
        if not sel:
            st.info("还没选素材。在「网格浏览」里勾选卡片下方的「选入素材篮」。")
        else:
            dfs = df[df["id"].isin(sel)].copy()
            dfs["_order"] = dfs["id"].map({v: i for i, v in enumerate(sorted(sel))})
            dfs = dfs.sort_values("_order")
            _mb = float(dfs["size_mb"].sum()) + (
                float(dfs["live_mb"].sum()) if "live_mb" in dfs else 0.0)
            _n_live = int((dfs["live_n"] > 0).sum()) if "live_n" in dfs else 0
            st.markdown(f"**已选 {len(dfs):,} 个 · 合计 {_mb:,.1f} MB**"
                        + (f"　其中 {_n_live} 个是 Live Photo，"
                           f"复制时会连同视频片段一起带走" if _n_live else ""))
            st.dataframe(export_cols(dfs), width="stretch", height=280)

            cc1, cc2 = st.columns([2, 1])
            with cc1:
                dest = st.text_input("复制到本机目录", DEFAULT_DEST,
                                     help="可以填任何本机路径或网络路径。目录不存在会自动创建。")
                write_csv = st.checkbox("同时导出 CSV 详情到该目录", value=True)
            with cc2:
                st.write("　")
                if st.button("📥 复制选中的素材", type="primary"):
                    try:
                        ok, skipped, failed, csvp = copy_to_dest(
                            dfs, Path(dest).expanduser(), write_csv)
                    except Exception as e:          # noqa: BLE001
                        st.error(f"复制失败：{e}")
                    else:
                        st.success(f"完成：复制 {len(ok)} 个文件（含实况片段），"
                                   f"跳过已存在 {len(skipped)} 个，"
                                   f"失败 {len(failed)} 个 → `{dest}`")
                        if csvp:
                            st.caption(f"详情清单：`{csvp.name}`")
                        if failed:
                            st.warning("失败清单：\n" + "\n".join(
                                f"- `{p}` — {err}" for p, err in failed[:10]))
            if st.button("清空素材篮"):
                st.session_state["sel"] = set()
                # 光清 set 不够：checkbox 自己的 widget state 还是勾着的，
                # 下次渲染会把它当成"仍然选中"。必须把 c_ 开头的 widget 键一起删掉。
                for k in [k for k in st.session_state if "c_" in str(k)]:
                    del st.session_state[k]
                st.rerun()

    if has_faces and cur_tab == tab_names[3]:
        if True:
            clusters, reps = face_clusters(data_ver())
            n_named = sum(1 for c in clusters if c[3] and c[3] != UNKNOWN_PERSON)
            n_unk = sum(1 for c in clusters if c[3] == UNKNOWN_PERSON)
            n_todo = len(clusters) - n_named - n_unk
            st.markdown(
                f"**识别出 {len(clusters):,} 组人脸**："
                f"已打标 {n_named:,} 组 · 待打标 {n_todo:,} 组 · 不认识 {n_unk:,} 组。"
                f"　填名字 → 保存，之后左侧「人物」里能按名字或按打标状态筛照片。")
            st.caption("待打标＝检测到脸但还没判断是谁（每组都要看一眼）；"
                       "不认识＝明确不是要找的人（路人、店员），打上后不再出现在待办里。")

            # 分组 + 搜索：1200 多组按 24/页要翻 50 页，先分组缩小再翻，
            # 不然找一个名字要一页页翻，纯浪费。
            c1, c2 = st.columns([3, 4])
            with c1:
                grp = st.segmented_control(
                    "显示", ["待打标", "已打标", "不认识", "全部"],
                    default="待打标", key="people_group",
                    help="默认只显示待打标的组，一页页确认完就清空了；"
                         "改错了在「已打标 / 不认识」里找回来。")
            with c2:
                q = st.text_input(
                    "按名字搜索", "", key="people_q",
                    placeholder="名字的一部分，例如：王；也可输簇号",
                    help="搜索会**忽略上面的分组**，在全部簇里找：同一个人常常散在"
                         "几十上百个簇里（换个发型、侧脸就成新簇），只有全局搜才能"
                         "一次看全、逐组改名。")
            grp = grp or "待打标"
            qs = q.strip()
            if qs:
                # 搜索时忽略分组。原先是「先按分组筛、再在结果里搜」，默认分组是
                # 「待打标」，而待打标的组本来就没名字 —— 输什么都是空，看着像没反应。
                sel = [c for c in clusters
                       if (str(c[0]) == qs if qs.isdigit()
                           else qs.casefold() in (c[3] or "").casefold())]
                # 排序：精确同名 → 名字前缀 → 其他包含，再按脸数倒序。
                # 输入「王若梦」时，真叫王若梦的 124 组排在最前面，不会被
                # 「王若梦的朋友」之类的组挤到后面。
                sel.sort(key=lambda c: (0 if (c[3] or "") == qs else
                                        1 if (c[3] or "").startswith(qs) else 2,
                                        c[3] or "～", -c[1]))
                n_named_hit = sum(1 for c in sel if c[3] and c[3] != UNKNOWN_PERSON)
                n_unk_hit = sum(1 for c in sel if c[3] == UNKNOWN_PERSON)
                n_todo_hit = len(sel) - n_named_hit - n_unk_hit
                exact = [c for c in sel if (c[3] or "") == qs]
                exact_faces = sum(c[1] for c in exact)
                extra = (f"　其中精确叫「{qs}」的有 {len(exact):,} 组 / "
                         f"{exact_faces:,} 张脸" if exact else "")
                if sel:
                    st.caption(
                        f"在全部 {len(clusters):,} 组里搜到 {len(sel):,} 组："
                        f"已打标 {n_named_hit:,} · 未打标 {n_todo_hit:,} · "
                        f"不认识 {n_unk_hit:,}（搜索已忽略分组）{extra}。"
                        f"同名的组都在下面，逐组改名、勾「不认识」即可。")
            elif grp == "待打标":
                sel = [c for c in clusters if not c[3]]
            elif grp == "已打标":
                sel = [c for c in clusters if c[3] and c[3] != UNKNOWN_PERSON]
                sel.sort(key=lambda c: (c[3], -c[1]))
            elif grp == "不认识":
                sel = [c for c in clusters if c[3] == UNKNOWN_PERSON]
            else:
                sel = list(clusters)

            if not sel:
                if qs:
                    st.info(f"没有名字含「{qs}」的簇，也没有簇号等于 {qs} 的组。"
                            f"换个片段试试（只填一个字更容易命中）。")
                else:
                    st.info({"待打标": "🎉 这一组都确认完了，没有待打标的簇。",
                             "已打标": "还没有填过名字的组。",
                             "不认识": "还没有标记为「不认识」的组。"}.get(
                                 grp, "没有符合条件的人脸簇。"))

            per_page = 24
            n_pages = max(1, (len(sel) + per_page - 1) // per_page)
            # 搜索时页码单独记：不搜 24 组/页、搜了 3 组，共用同一个页码键会越界
            pk = f"people_page_{grp}" + (f"_q{abs(hash(qs)) % 100000}" if qs else "")
            # 换分组 / 搜索后总页数会缩，旧页码若越界 number_input 会直接报错
            if int(st.session_state.get(pk, 1)) > n_pages:
                st.session_state[pk] = n_pages
            pg = 1
            if n_pages > 1:
                pg = st.number_input(f"页码（共 {n_pages} 页 / {len(sel):,} 组）",
                                     1, n_pages, 1, key=pk)
            chunk = sel[(pg - 1) * per_page: pg * per_page]

            with st.form("name_faces", clear_on_submit=False):
                for cid, n, na, nm in chunk:
                    c1, c2, c3 = st.columns([1, 6, 2])
                    aid, fidx = reps.get(cid, (None, None))
                    crop = (face_crop_path(aid, fidx) if aid is not None else None)
                    if crop and crop.exists():
                        c1.image(str(crop), width=76)
                    else:
                        c1.caption("无图")
                    c2.text_input(
                        # 搜索时标出这组属于哪个状态：同一个名字散在几十个簇里，
                        # 一眼能看出哪几组已经是这个名字、哪几组还标着「不认识」
                        f"人 {cid} · {n} 张脸 / {na} 个素材"
                        + ("" if not qs else
                           ("　⛔ 不认识" if nm == UNKNOWN_PERSON else "　✅ 已打标")
                           if nm else "　❓ 未打标"),
                        # 已标「不认识」的组不要把它当名字显示在框里，否则用户
                        # 取消勾选时看不出该清空——框里的「不认识」会被当成真名
                        value="" if nm == UNKNOWN_PERSON else (nm or ""),
                        key=f"nm_{cid}",
                        placeholder="填名字（例如：妈妈 / 老王）；留空＝还没判断")
                    c3.write("　")
                    c3.checkbox("⛔ 不认识", value=(nm == UNKNOWN_PERSON),
                                key=f"unk_{cid}",
                                help="路人、店员、照片里无关的人。"
                                     "打上后这组不再进待打标清单，"
                                     "左侧「人物」里可用「不认识」分组单独筛。")
                submitted = st.form_submit_button("💾 保存打标", type="primary")

            if submitted:
                # 写库一律走 write_with_retry：描述/检测任务在跑时，WAL 自动
                # checkpoint 会抢排他锁，那一刻 busy_timeout 不生效，SQLite
                # 立即返回 BUSY。起名字时撞上就是"点保存没反应"。
                todo, dirty = [], []
                for cid, n, na, nm in chunk:
                    raw = (st.session_state.get(f"nm_{cid}") or "").strip()
                    if st.session_state.get(f"unk_{cid}"):
                        # 勾了「不认识」就以勾为准：它是个明确的否定判断，
                        # 不该被框里残留的名字（或误填）盖掉
                        txt = UNKNOWN_PERSON
                    else:
                        txt = _norm_person_name(raw)
                        # 名字里带 、，/； 会把多选拆成两个名字，静默去掉并告警
                        if txt and txt != UNKNOWN_PERSON and re.search(r"[、,，/;；]", txt):
                            clean = re.sub(r"[、,，/;；\s]+", "", txt)
                            dirty.append(f"人 {cid}『{txt}』→『{clean}』")
                            txt = clean
                    new = txt or None
                    if new != (nm or None):
                        todo.append((new, cid))

                def _save():
                    con = db_conn()
                    try:
                        con.executemany(
                            "UPDATE faces SET name=? WHERE cluster_id=?", todo)
                        con.commit()
                    finally:
                        con.close()

                changed = len(todo)
                if changed:
                    write_with_retry(_save)
                if dirty:
                    st.warning("名字里的分隔符已去掉（会被当成两个人名）："
                               + "；".join(dirty))
                if changed:
                    # 名字存在 wal 里，主库 mtime 未必变；手动把缓存版本顶一格，
                    # 否则 rerun 之后侧栏「人物」还是空的，像是没保存成功。
                    # face_tag_ids 按 ver 缓存，ver 变了自然重算，不用手动清。
                    st.session_state["data_ver"] = data_ver() + 1
                    st.success(f"已保存 {changed} 组打标。左侧「人物」里可以直接筛了。")
                    st.rerun()
                else:
                    st.info("打标没有变化。")

            # 点人名看这个人的照片
            named_list = [c for c in clusters if c[3] and c[3] != UNKNOWN_PERSON]
            if named_list:
                st.markdown("---")
                pick_person = st.selectbox(
                    "看某个人出现在哪些素材里",
                    sorted({c[3] for c in named_list}), key="who_view")
                if pick_person:
                    st.caption("在下面按这个人筛：把「关键词」留空、点左侧人物多选即可。"
                               "这里直接给出命中数量：")
                    sub = df[df["face_names"].fillna("").str.contains(
                        pick_person, regex=False)]
                    st.metric(f"「{pick_person}」出现的素材数", f"{len(sub):,}")
                    n_unk_here = len(unknown_ids & set(sub["id"]))
                    if n_unk_here:
                        st.caption(f"其中 {n_unk_here:,} 个素材里还有标了「不认识」的脸")
                    render_cards(sub.head(30), 6, f"who_{pick_person}")

    # 弹窗已经移进 render_cards（fragment）内部：这里再调一次会导致
    # 同一个弹窗叠两层。fragment 重绘时也走不到这一段。

    toast = st.session_state.pop("edit_toast", None)
    if toast:
        st.toast(toast, icon="✅")


if __name__ == "__main__":
    try:
        main()
    finally:
        # 每次脚本运行结束写一行汇总。用 try/finally 是为了 main() 里提前
        # return（库为空、被删光）时也能留下痕迹——那种情况恰恰最该看日志。
        perf_flush()
