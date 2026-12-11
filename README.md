# media-index · 本地素材索引与选片工具

[![CI](https://github.com/wrm1024/media-index/actions/workflows/ci.yml/badge.svg)](https://github.com/wrm1024/media-index/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10](https://img.shields.io/badge/python-3.10-blue.svg)](https://www.python.org/downloads/release/python-3100/)

把散落在 NAS / 移动硬盘里的几十万张照片和视频，变成**可检索、可筛选、可打分**的本地库。

全部在**本机离线**完成：不调用任何云服务，不上传一张图片，不需要账号。
模型权重也只在你自己的磁盘上。

> 这是一个面向个人素材库（家庭照片、旅拍、Vlog 素材）的自建工具，
> 为一个约 3.9 万素材 / 475 GB 的真实库写过并跑通过。
> 代码是通用的，换一个 `config.json` 就能指向你自己的目录。

---

## 1. 它能做什么

| 能力 | 说明 |
|---|---|
| **语义搜索** | 用中文描述找图：「海边日落 逆光」「孩子在草地上跑」「火锅」。基于 Chinese-CLIP，不需要先打标签 |
| **质量分项打分** | 曝光 / 清晰度 / 构图 / 竖屏友好度，四项独立给分，不用一个总分糊掉判断 |
| **自动去重** | pHash 感知哈希 + 汉明距离，找出重复拍摄、备份副本、连拍里最差的那几张 |
| **画面描述** | 本地 Qwen2-VL-2B 给每张图写一句中文描述，并尽量抄出画面里的文字（截屏、招牌、路牌） |
| **人脸聚类** | 检测 → 特征 → 聚类，自动把人分组；你在界面里给簇起名字，之后可「按人筛选」 |
| **地理与时间** | 拍摄时间、GPS 坐标、反查地名（省/市/地点），支持按年月、按地点筛 |
| **选片工作台** | Streamlit 界面：多条件筛选、分页浏览、勾选清单、导出 CSV、手工修正、逻辑删除 |
| **增量更新** | 只处理新增/改动的文件；断点续跑；长任务可交给 Windows 计划任务，关终端不影响 |

## 2. 流水线

```
                    ┌──────────── config.json（根目录 + 排除规则）
                    │
  stage1_collect ───┤  扫描 + exiftool 批量读元数据     → assets
  stage1b_pair   ───┤  Live Photo 配对 / 连拍归组        → assets.group_id
  stage2_thumb_score┤  一次解码：缩略图 + 抽帧 + 评分     → thumbs/ + scores
  stage4_embed   ───┤  Chinese-CLIP 语义向量            → vec（768 维 float16）
  stage5_caption ───┤  Qwen2-VL 中文描述 + OCR          → captions
  stage6_faces   ───┤  人脸检测 + 512 维特征            → faces / face_scan
  tools/cluster_faces  Chinese Whispers 聚类            → faces.cluster_id
  tools/build_geo      GPS → 地名                       → geo
                    │
                index.db (SQLite)  →  app.py（Streamlit 界面） / search.py（命令行）
```

各阶段的「完成」都按库里的数据判断，不解析日志，所以任何一步中断后重跑都安全，
已经做完的部分会自动跳过。

## 3. 环境要求

- **Python 3.10**
- **Windows** 为主要目标平台（批处理 + 计划任务脚本都是 `.bat`）；核心 Python 逻辑
  不依赖 Windows，Linux/macOS 下直接用 `python stage1_collect.py` 等命令也能跑，
  只是没有那些 `.bat` 包装
- **ffmpeg / ffprobe**：读视频元数据、抽关键帧（需在 `PATH` 里）
- **exiftool**：读照片 EXIF（见 [docs/INSTALL.md](docs/INSTALL.md#3-exiftool)）
- **NVIDIA GPU**：8 GB 显存即可（人脸与描述模型都能放下）。纯 CPU 也能跑，只是慢
- 磁盘：索引库 + 缩略图约为原素材体积的 1–2%（3.9 万素材实测约 90 MB 库 + 若干 GB 缩略图）

## 4. 安装

```bash
git clone https://github.com/wrm1024/media-index.git
cd media-index
python -m venv venv

# Windows
venv\Scripts\python.exe -m pip install -r requirements.txt
# Linux / macOS
venv/bin/python -m pip install -r requirements.txt
```

**torch 必须单独装**（要指定 CUDA 版本，否则会装成 CPU 版）：

```bat
venv\Scripts\python.exe -m pip install torch==2.6.0+cu124 torchvision==0.21.0+cu124 ^
    --index-url https://download.pytorch.org/whl/cu124
```

Windows 下也可以直接双击 `install_env.bat`，它把这五步串起来了。

**模型权重不在仓库里**，需要自己下到 `models/` 下（约 5 GB，一次性）：

```
models/
  chinese-clip-vit-large-patch14/     # 语义搜索，约 1.7 GB
  Qwen2-VL-2B-Instruct/               # 画面描述，约 4.4 GB
```

具体命令见 [docs/INSTALL.md](docs/INSTALL.md#2-模型权重)。
权重放好后程序自动优先用本地目录，找不到才回退到在线名（此时需要联网）。

## 5. 配置

```bash
cp config.example.json config.json     # Windows: copy config.example.json config.json
```

改 `config.json` 里的 `roots`，一个或多个都行，键名只是给人看的标签：

```json
"roots": {
  "PHOTOS":  "\\\\nas\\photos",
  "PHONE":   "D:\\PhoneBackup",
  "LINUX":   "/mnt/usb/photos"
}
```

`config.json` 已列在 `.gitignore` 里——**它记录的是你的存储路径与排除规则，不会被提交**。

## 6. 跑起来

首次全量建库（耗时取决于素材量；3.9 万素材 / 475 GB 的实测是**十几个小时**，
主要花在读 NAS 原图上）：

```bat
build_index.bat            :: Windows
```
```bash
python stage1_collect.py && python stage1b_pair.py --write \
  && python stage2_thumb_score.py && python stage4_embed.py
```

之后每天的增量更新：

```bat
update_daily.bat           :: 只处理新增/改动的文件
```

打开界面：

```bat
run_ui.bat                 :: 本机 http://localhost:8501
```

只想先试语义搜索，不想建全量库：

```bash
python search.py "海边日落 逆光" --top 30
```

### 长任务与流水线守护

人脸检测和描述要跑很久。想让它们在关掉终端后继续跑，用计划任务包装：

```bat
venv\Scripts\python.exe tools\start_faces.py       :: 人脸检测
venv\Scripts\python.exe tools\pipeline_guard.py --install   :: 每 5 分钟自动推进流水线
venv\Scripts\python.exe tools\pipeline_guard.py --status    :: 现在到哪一步
```

守护只做「检查 + 启动下一步」，自己不留常驻进程；三个阶段全做完会写
`logs\pipeline_done.txt`。

## 7. 几个工程上的取舍（踩过坑才这么写）

1. **不引入向量数据库。** 3.9 万 × 768 维 float16 约 60 MB，读进内存做一次矩阵乘
   是毫秒级；为了这点数据上 Milvus/FAISS 只是给自己找运维负担。
2. **缩略图从 NAS 算，向量从缩略图算。** CLIP 的输入本来就是 224×224，
   没必要为了它再读一遍原图；这一条把 stage4 的 NAS 读放大到 0。
3. **派生表与手工表严格分离。** 评分、描述、向量、人脸都能重算，手工修正和
   「已删除」写在独立表里（`manual_edit` / `hidden_asset`），否则下次跑批就被覆盖。
4. **聚类绝不用连通分量。** 第一版把 3.5 万张脸聚成「一个人 = 3.3 万张」；
   链路传播是必然的，不是调阈值能解决的。改用 Chinese Whispers + 特征中心化
   + 模糊脸过滤，详见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#4-人脸聚类为什么不用连通分量)。
5. **界面慢往往不在数据库。** `st.tabs` 会把所有页签内容都执行一遍；`download_button`
   的 `data` 是渲染时求值的；侧栏统计每次重跑都在算全库分位数。逐段埋点量过才知道
   钱花在哪（`logs/ui_perf.log`）。
6. **守护的「完成」判定必须和被守护脚本的待办查询一字不差。** 两边条件不一致 =
   守护认为还有活、脚本跑完一个都不剩 = 每 5 分钟重载一次模型白烧一整夜。

## 8. 数据与隐私

- 仓库里**只有代码与文档**：没有你的照片、没有索引库、没有模型权重、
  没有素材清单 CSV、没有个人配置。
- 所有处理都在本机完成，运行期**不发起任何上传**；模型权重下载只发生在你主动
  执行下载命令时。
- 索引库、缩略图、日志都在本地生成，已被 `.gitignore` 排除。
- 把索引库或缩略图分享给别人，等于泄露你的素材内容——这两样请当作私密数据对待。

## 9. 版本管理

- 语义化版本 `MAJOR.MINOR.PATCH`，当前版本见 [VERSION](VERSION)。
- 每次发布打 annotated tag：`git tag -a v1.2.0 -m "..."`，变更记录写在 [CHANGELOG.md](CHANGELOG.md)。
- 提交信息用 `type(scope): 说明` 的形式（`feat` / `fix` / `perf` / `docs` / `refactor` / `chore`），
  详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 10. 目录结构

```
├─ app.py                  Streamlit 界面（筛选 / 浏览 / 手工修正 / 导出）
├─ search.py               命令行语义搜索
├─ stage1_collect.py       扫描 + 元数据
├─ stage1b_pair.py         Live Photo 配对 / 连拍归组
├─ stage2_thumb_score.py   缩略图 + 质量评分 + pHash
├─ stage4_embed.py         CLIP 语义向量
├─ stage5_caption.py       VLM 中文描述 + OCR
├─ stage6_faces.py         人脸检测 + 特征
├─ init_db.py              建库（表结构见 docs/ARCHITECTURE.md）
├─ config.example.json     配置模板
├─ requirements.txt
├─ tools/
│   ├─ cluster_faces.py    人脸聚类（Chinese Whispers）
│   ├─ build_geo.py        GPS → 地名
│   ├─ pipeline_guard.py   流水线守护（计划任务）
│   ├─ start_faces.py      用计划任务启动长任务
│   ├─ bench_ui.py         界面性能基准
│   ├─ probe_prompt.py     描述提示词对照实验
│   └─ test_*.py           集成测试（需要本地已建好的库）
└─ docs/
    ├─ INSTALL.md          依赖、模型、exiftool 的安装细节
    └─ ARCHITECTURE.md     表结构、评分公式、聚类与去重算法
```

## 11. 许可

MIT，见 [LICENSE](LICENSE)。
