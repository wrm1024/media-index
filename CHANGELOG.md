# 变更记录

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [1.0.0] - 2026-12-11

首个公开版本：把一套在本机跑通的个人素材库工具整理成可共享的工程。

### 新增

- **索引流水线**：扫描 → 元数据（exiftool 批量）→ Live Photo 配对/连拍归组 →
  缩略图与抽帧 → 质量分项评分 → pHash → CLIP 语义向量 → VLM 中文描述 → 人脸检测。
- **质量评分**：曝光 / 清晰度 / 构图 / 竖屏友好度四个独立分项，均基于 320px 缩略图计算。
- **语义搜索**：Chinese-CLIP ViT-L/14，中文自然语言检索画面内容；命令行（`search.py`）
  与界面共用同一套向量。
- **画面描述**：本地 Qwen2-VL-2B 生成中文描述，并从描述中解析出画面文字（OCR 字段）。
- **人脸**：MTCNN 检测 + InceptionResnetV1 特征；聚类用特征中心化 + KNN +
  Chinese Whispers，并排除模糊脸（锐度阈值）避免形成垃圾簇。
- **选片界面**（Streamlit）：多条件筛选、分页卡片、勾选清单、CSV 导出、
  手工修正、逻辑删除（可恢复）、人物命名。
- **增量与断点续跑**：按 size+mtime、`face_scan` 台账、`captions` 存在性判断待办。
- **流水线守护**：计划任务每 5 分钟检查，自动衔接「检测 → 聚类 → 描述」，
  带「无进展就停手」上限；用 `pythonw` 启动，不弹控制台窗口。
- **工程化**：`.gitignore` 严格排除数据/模型/个人配置；`config.example.json` 模板；
  CI 跑语法检查与解析器单测；性能埋点（`logs/ui_perf.log`）与基准脚本（`tools/bench_ui.py`）。

### 设计决策（值得记录的坑）

- 人脸聚类不用连通分量：35,421 张脸会被链式传播聚成一个 33,376 张的巨簇。
- vggface2 特征存在公共分量，必须先中心化，否则相似度整体虚高 0.2–0.3。
- 2B 级 VLM 对格式指令很敏感，强化措辞反而降低描述质量——OCR 全空的真因是解析器
  只认行首标记，不是模型不听话。
- `st.download_button` 的 `data` 在渲染时求值；`st.tabs` 会执行所有页签；
  侧栏统计必须按数据版本缓存。这三处是界面卡顿的主要来源。
- 计划任务的动作指向 `.bat` 会每 5 分钟弹一次黑窗口，应改用 `pythonw.exe`。

[Unreleased]: https://github.com/OWNER/REPO/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/OWNER/REPO/releases/tag/v1.0.0
