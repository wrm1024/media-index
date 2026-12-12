# 安装细节

只装「仓库里没有、但跑起来必须有」的东西：Python 依赖、模型权重、exiftool、ffmpeg。

## 1. Python 依赖

Python **3.10**（3.11/3.12 理论上也能跑，但 `requirements.txt` 里的版本是按 3.10 钉的）。

```bash
python -m venv venv
# Windows
venv\Scripts\python.exe -m pip install -r requirements.txt
# Linux / macOS
venv/bin/python -m pip install -r requirements.txt
```

两个容易踩的点：

- **torch 要单独装**，且必须指定 CUDA 版本，否则 pip 会给你 CPU 版（不报错，只是慢十倍）：

  ```bash
  venv\Scripts\python.exe -m pip install torch==2.6.0+cu124 torchvision==0.21.0+cu124 --index-url https://download.pytorch.org/whl/cu124
  ```

  没有 NVIDIA 显卡就用 CPU 版：`pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cpu`。
  人脸与描述仍能跑，只是慢。

- **`facenet-pytorch` 要用 `--no-deps` 装**。它的 `setup.py` 把依赖写死成
  `torch<2.3` / `numpy<2`，正常装会把整个环境降级；代码本身在 torch 2.6 + numpy 2.2 下没问题：

  ```bash
  venv\Scripts\python.exe -m pip install --no-deps facenet-pytorch==2.6.0
  ```

- 描述阶段用了 `low_cpu_mem_usage=True`。**没有 `accelerate` 的话** transformers 会先在 CPU
  上把整个模型建好再搬 GPU，16 GB 内存的机器会被挤到换页，吞吐掉到原来的 1/7。
  `requirements.txt` 已包含 `accelerate`，别删。

## 2. 模型权重

两个模型,**都不在仓库里**（体积太大，且模型有自己的许可证）。放到下面这个结构里，
程序会自动优先用本地目录：

```
models/
├─ chinese-clip-vit-large-patch14/   # 语义搜索，约 1.7 GB
└─ Qwen2-VL-2B-Instruct/             # 画面描述，约 4.4 GB（bf16）
```

下载（需要先 `pip install "huggingface_hub[cli]"`）：

```bash
huggingface-cli download OFA-Sys/chinese-clip-vit-large-patch14 \
    --local-dir models/chinese-clip-vit-large-patch14

huggingface-cli download Qwen/Qwen2-VL-2B-Instruct \
    --local-dir models/Qwen2-VL-2B-Instruct
```

国内网络慢的话先设镜像（只影响下载，运行期不联网）：

```bash
set HF_ENDPOINT=https://hf-mirror.com          # Windows
export HF_ENDPOINT=https://hf-mirror.com       # bash
```

**想省 4.4 GB？** 只用语义搜索与评分、不需要自动描述的话，可以不下载 Qwen2-VL，
跳过 `stage5_caption.py` 即可——其余功能不受影响。

**判定「放对了」的标准**：目录里能直接看到 `config.json`（不是再多套一层同名目录）。
程序就是靠 `models/chinese-clip-vit-large-patch14/config.json` 是否存在来判断用本地权重的。

人脸模型（InceptionResnetV1 vggface2）由 `facenet-pytorch` 在**第一次运行时自动下载**
（约 100 MB），缓存在 `%USERPROFILE%\.cache\torch\checkpoints\`
（Linux: `~/.cache/torch/checkpoints/`）。注意是 `get_torch_home()/checkpoints`，
**不是** `hub/checkpoints`。

## 3. exiftool

读拍摄时间、GPS、相机型号、镜头、ISO 等。批处理调用（一次几百个文件），
所以必须是可执行文件而不是 Python 库。

**Windows**

1. 从 <https://exiftool.org> 下载 Windows 可执行版（`exiftool-XX.XX_64.zip`，
   实际下载链接跳到 SourceForge，国内能直连）。
2. 解压到 `tools/exiftool-<版本>_64/`，把压缩包里的 `exiftool(-k).exe`
   **改名成 `exiftool.exe`**（这一步容易漏，不改名等于没装）。
   `stage1_collect.py` 按 `tools/exiftool*/exiftool.exe` 通配查找、取最新的一份，
   所以目录名带什么版本号都行（这个目录已在 `.gitignore` 里）。
3. 或者装在别处，用环境变量指过去：`set EXIFTOOL=D:\tools\exiftool.exe`。

> 找不到 exiftool 时 stage1 会直接退出，而 `update_daily.bat` 只把它记成
> `stage1 FAILED or ABNORMAL` 写进 `logs/daily.log`，界面那边只是「怎么没新照片」。
> 怀疑库不更新时，先看 `logs/daily_s1.log` 第一行。

**Linux**

```bash
sudo apt install libimage-exiftool-perl     # Debian/Ubuntu
```

装在 `PATH` 里就会被自动找到（查找顺序：`EXIFTOOL` 环境变量 → 仓库内自带 → `PATH`）。

## 4. ffmpeg / ffprobe

读视频时长/编码信息、抽关键帧。

```bash
winget install Gyan.FFmpeg        # Windows
sudo apt install ffmpeg           # Debian/Ubuntu
brew install ffmpeg               # macOS
```

装在 `PATH` 里即可，或用 `FFPROBE` 环境变量指定。

## 5. 装完自检

```bash
venv\Scripts\python.exe -c "import numpy,pandas,torch,cv2,streamlit;print('torch',torch.__version__,'cuda',torch.cuda.is_available())"
venv\Scripts\python.exe test_caption_parse.py      # 解析器单测，不需要模型，全过说明环境基本可用
```

再确认：

- `ffprobe -version` 有输出
- `tools\exiftool*\exiftool.exe -ver`（按通配找最新一份）有输出
- `models/` 下两个目录各有一份 `config.json`（只用语义搜索的话第二个可以没有）

## 6. 每天自动更新（Windows 计划任务）

```bat
venv\Scripts\python.exe tools\install_daily_task.py --install --time 21:30
```

它注册计划任务 `MediaIndex-Daily`，动作用 `pythonw.exe`（无控制台，**不弹黑窗口**）
跑 `tools\daily_runner.py`：主链 `update_daily.bat` → 补素材描述 → 补视频预览帧。

- 查状态 / 立刻跑一次 / 拆掉：`--status` / `--run` / `--uninstall`
- 改时间：重跑 `--install --time HH:MM`（覆盖，不用先删）
- 日志：`logs\daily_run.log`（整轮汇总）、`logs\daily.log`（主链各阶段）
- 到点时机器关着 → 开机后自动补跑（`StartWhenAvailable`）
- 任务用**当前登录用户**身份运行。素材根目录若是 UNC 个人空间（`\\NAS\home\...`，
  `home` 是会话相关的别名），换成 SYSTEM 身份会没有网络凭据、第一阶段直接判
  `ROOT UNREACHABLE`。

Linux/macOS 用 cron 同理：`30 21 * * * cd /path/to/media-index && ./venv/bin/python tools/daily_runner.py --with-caption --with-previews`。

## 7. 常见报错

| 现象 | 原因与处理 |
|---|---|
| `缺少 config.json` | 没复制模板：`copy config.example.json config.json` |
| 元数据全空、`taken_at` 全是 NULL | exiftool 没找到。`EXIFTOOL` 环境变量指过去，或放到 `tools/exiftool-13.67_64/` |
| `CUDA out of memory` | 8 GB 卡够用；先关掉别的占显存的程序。两个模型不要同时驻留 |
| 描述速度只有 0.2 个/秒 | 大概率没装 `accelerate`，模型加载时主机内存被换出 |
| HEIC 全部失败 | `requirements.txt` 里的 `pillow-heif` 没装上；读图脚本需要 `register_heif_opener()` |
| `database is locked` | 长任务在写库；等它提交完。本项目写库每 10 条 commit 一次就是为了缩短这个窗口 |
