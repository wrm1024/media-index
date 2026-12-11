# 贡献指南

## 版本号

语义化版本 `MAJOR.MINOR.PATCH`：

- **MAJOR**：索引库结构或配置格式发生不兼容变化（老库需要重建）
- **MINOR**：新增功能，向后兼容
- **PATCH**：修 bug、调性能、改文档

当前版本在 [VERSION](VERSION) 里，改动功能时**同一个提交里**就要改它，
否则 tag 和内容会对不上。

发布流程：

```bash
# 1. 改 VERSION + 在 CHANGELOG.md 顶部补一节（未发布的改动先写进 [Unreleased]）
# 2. 提交
git add -A && git commit -m "chore(release): v1.2.0"
# 3. 打带说明的标签并推送
git tag -a v1.2.0 -m "v1.2.0: 一句话说明这次发布了什么"
git push origin main --tags
```

标签一律带 `v` 前缀、必须是 **annotated tag**（`-a`），方便 `git describe` 和发布页关联。

## 分支

- `main` 随时可跑，不合并半成品。
- 改动走短分支：`feat/face-cluster-tune`、`fix/wal-lock`，合并后删除。
- 影响索引库结构的分支，合并前必须先跑一遍全流程（见下）。

## 提交信息

`type(scope): 说明`，一行说清「为什么改」，不要只写「update」。

```
feat(stage5): 描述里行中的「文字：」也拆成 OCR
fix(app): 删除后侧栏统计错位 —— 缓存键要带上刚删的 id
perf(app): 过滤改累积掩码，热重跑 668ms → 389ms
docs(install): 补 facenet-pytorch 必须 --no-deps 的原因
chore(deps): 加入 accelerate
```

常用 type：`feat` `fix` `perf` `refactor` `docs` `test` `chore`。

## 两条必须遵守的技术约定

1. **`.bat` 文件必须 GBK 编码 + CRLF 换行。** 仓库的 `.gitattributes` 已把 `*.bat`
   标记为 `-text`（git 不做任何换行/编码转换）。手工编辑这些文件时注意别把编码改成
   UTF-8——否则 cmd 会把整份文件拼成一行执行，中文全变乱码。
2. **不要在代码里写死本机路径、NAS 地址、内网 IP。** 根目录一律从 `config.json` 的
   `roots` 读；需要对外地址的（如 Tailscale）读环境变量。写死会让仓库在别人机器上跑不起来。

## 提交前自检

```bash
python -m compileall -q .          # 语法
python test_caption_parse.py       # 解析器单测，不需要模型和数据
```

有本地索引库的话，再跑几个集成测试（它们读 `index.db`，没库会失败，属正常）：

```bash
python tools/test_guard.py         # 守护的 10 条分支，不依赖真实库
python tools/test_people.py        # 界面：按人名筛选
python tools/test_delete.py        # 界面：逻辑删除
python tools/test_edit.py          # 界面：手工修正
python tools/bench_ui.py --rounds 2   # 改界面性能时，改之前/之后各跑一次
```

## 隐私

提交前请确认 `git status` 里没有这些东西：

- `config.json`（含你的存储路径）
- `index.db` / `thumbs/` / `frames/` / `faces_out/`（索引与派生图）
- `models/`（模型权重）
- 任何包含真实文件名的 CSV / 截图 / 日志

`.gitignore` 已经覆盖上述路径，但**新加的数据文件类型记得一起补进去**。
