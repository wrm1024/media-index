"""
阶段 1：初始化索引数据库 index.db
- assets     素材主表（定位 + 技术 + 拍摄）
- scores     质量分项（阶段 3 写入）
- captions   内容描述 / OCR / 语音（阶段 5 写入）
- vec        语义向量（阶段 4 写入）
- jobs       断点续跑状态
"""
import sqlite3
import sys
from pathlib import Path

# 不要把库路径写死成本机绝对路径：仓库给别人用时要能就地跑起来。
DB = Path(__file__).resolve().parent / "index.db"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-200000;

CREATE TABLE IF NOT EXISTS assets (
    id            INTEGER PRIMARY KEY,
    -- 定位
    root          TEXT NOT NULL,              -- Y / Z
    rel_path      TEXT NOT NULL,              -- 相对根的路径，正斜杠
    full_path     TEXT NOT NULL,              -- 绝对路径（含盘符）
    dir_path      TEXT,
    name          TEXT NOT NULL,
    stem          TEXT,
    ext           TEXT,
    kind          TEXT,                       -- photo / video / live / other
    bytes         INTEGER,
    mtime         REAL,
    -- 技术
    width         INTEGER,
    height        INTEGER,
    orientation   INTEGER,
    duration      REAL,
    fps           REAL,
    vcodec        TEXT,
    acodec        TEXT,
    bitrate       INTEGER,
    pix_fmt       TEXT,
    -- 拍摄
    taken_at      TEXT,
    gps_lat       REAL,
    gps_lon       REAL,
    gps_alt       REAL,
    camera_make   TEXT,
    camera_model  TEXT,
    lens          TEXT,
    f_number      REAL,
    exposure_time REAL,
    iso           INTEGER,
    focal_len     REAL,
    -- 派生
    phash         TEXT,
    group_id      TEXT,                       -- Live Photo / 连拍归组
    status        TEXT DEFAULT 'new',         -- new / ok / error
    err           TEXT,
    indexed_at    TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(root, rel_path)
);

CREATE INDEX IF NOT EXISTS idx_assets_taken  ON assets(taken_at);
CREATE INDEX IF NOT EXISTS idx_assets_kind   ON assets(kind);
CREATE INDEX IF NOT EXISTS idx_assets_size   ON assets(bytes);
CREATE INDEX IF NOT EXISTS idx_assets_group  ON assets(group_id);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status);

CREATE TABLE IF NOT EXISTS scores (
    asset_id        INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
    -- 曝光
    mean_luma       REAL,
    over_ratio      REAL,      -- 过曝像素占比
    under_ratio     REAL,      -- 欠曝像素占比
    contrast        REAL,      -- 动态范围（std / p95-p5）
    exposure_score  REAL,      -- 0-100
    -- 清晰度
    laplacian_var   REAL,
    sharpness_score REAL,
    -- 构图
    rule_of_thirds  REAL,
    horizon_tilt    REAL,
    subject_center  REAL,
    composition_score REAL,
    -- 短视频友好度
    aspect_ratio    REAL,
    vertical_score  REAL,
    -- 综合（仅供参考，筛选请用分项）
    total_score     REAL,
    scored_at       TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS captions (
    asset_id   INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
    caption    TEXT,      -- 中文一句话描述
    tags       TEXT,      -- 逗号分隔标签
    ocr_text   TEXT,      -- 画面文字
    asr_text   TEXT,      -- 语音转写
    vlm_model  TEXT,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS vec (
    asset_id INTEGER PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
    model    TEXT,
    dim      INTEGER,
    embedding BLOB,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS jobs (
    key        TEXT PRIMARY KEY,
    last_value TEXT,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);

-- 全文检索（搜索描述、标签、OCR、路径）
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    caption, tags, ocr_text, name,
    content='',
    tokenize='unicode61 remove_diacritics 2'
);
"""


def main():
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    con.commit()
    tables = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') ORDER BY name")]
    print(f"数据库: {DB}")
    print(f"大小: {DB.stat().st_size} bytes")
    print("表:", ", ".join(tables))
    con.close()


if __name__ == "__main__":
    sys.exit(main())
