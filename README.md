# 电话录音批量转写

<div align="center">
<img src="docs/assets/banner.svg" alt="电话录音批量转写 - Docker + FunASR" width="100%">
</div>

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white) ![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white) ![FunASR](https://img.shields.io/badge/ASR-FunASR-0F6E56) ![Platform](https://img.shields.io/badge/platform-linux%2Famd64-informational) ![Image](https://img.shields.io/badge/image-3.2%20GB-informational)

[![Docs](https://img.shields.io/badge/docs-MANUAL-0F6E56)](docs/MANUAL.md) [![Changelog](https://img.shields.io/badge/changelog-20261218-blue)](CHANGELOG.md) [![Last commit](https://img.shields.io/github/last-commit/qia4849/asr-transcribe)](https://github.com/qia4849/asr-transcribe/commits/main) [![Stars](https://img.shields.io/github/stars/qia4849/asr-transcribe)](https://github.com/qia4849/asr-transcribe/stargazers) [![GHCR](https://img.shields.io/badge/ghcr.io-asr--transcribe-2496ED?logo=github&logoColor=white)](https://github.com/qia4849/asr-transcribe/pkgs/container/asr-transcribe)

把电话录音批量转成文本，全自动、可常驻、可补历史。

> [!NOTE]
> 这是一个**批量流水线**，不是流式服务。一条录音从写入完成到出结果约 90 秒
> （`MIN_AGE_SEC` + 一个轮询周期，可调），适合「沉淀下来做检索或分析」，
> 不适合要求秒级上屏的实时场景。

> [!TIP]
> 只想要现成镜像、不想 build 3GB？直接拉 GHCR 上的：
> `docker pull ghcr.io/qia4849/asr-transcribe:latest` —— 详见[说明书 6.2](docs/MANUAL.md#62-从-ghcr-拉取推荐用于生产部署)。

| | |
|---|---|
| **输入** | `<日期>/<编号>/*.wav`，8kHz 电话录音，PCM 或 A-law 都行 |
| **输出** | 同结构 `.txt`，目录层级和文件名主体一个字符都不改，只换扩展名 |
| **引擎** | FunASR：paraformer-zh + fsmn-vad + ct-punc + cam++ 说话人分离，纯 CPU 可跑 |
| **特性** | SQLite 幂等去重 · 三层增量扫描 · 断点续扫 · 失败证据落盘 · 超长录音跳过 |

> **详细说明书 → [`docs/MANUAL.md`](docs/MANUAL.md)**
>
> 本文是概览。环境变量逐个解释（改了会怎样）、五个挂载点放什么、四种运行模式、
> 时间参数之间的叠加关系、任务状态机、失败补跑、运维与看门狗、排错手册，都在说明书里。

## 快速开始

```bash
git clone <repo> asr-project && cd asr-project

cp docker/.env.example docker/.env      # 全部用默认值就能跑，路径都在项目内
bash scripts/init-dirs.sh               # 建目录，并打印清单
docker compose -f docker/docker-compose.yml build
bash scripts/preflight.sh               # 上线前自检
docker compose -f docker/docker-compose.yml up -d
docker logs -f asr-transcribe
```

自测不需要真实录音：往 `data/in/20260101/000/` 丢几个 wav 就行，文件名要符合下面的规则。
首次启动会下载约 2GB 模型，停在「加载模型」是正常的。

## 数据流

```mermaid
flowchart LR
    A["输入目录<br/>日期/编号/*.wav"] --> B["ffprobe<br/>探时长"]
    B --> C["ffmpeg<br/>16k 16bit 单声道"]
    C --> D["FunASR<br/>VAD 识别 标点 说话人"]
    D --> E["对话稿<br/>00:12 A：…"]
    E --> F["输出目录<br/>同结构 .txt"]
    B --> G[("tasks.db<br/>幂等与重试")]
    G -.-> B
```

每一步都落状态到 `tasks.db`：`ffprobe` 前记 `RUNNING`，成功后记 `DONE` 并带上文件大小，
异常记 `FAILED` 并累加 `attempts`。所以进程随时被杀，重启后都能接着跑。

## 前置条件

> [!WARNING]
> **文件名必须匹配下面两种格式之一**，不符合的会被跳过——
> 不入库、不转写、不产生输出，只在日志里打一条 WARNING。
>
> ```
> 标准  ^(\d{14,20})--([^-]*)-(Out|In)-(\d+)\.wav$
> 旧式  ^(\d{14,20})_(\d{1,4})(Out|In)\.wav$
> ```
>
> 这条 WARNING 每个扫描周期都会重复（默认 30 秒一次）。目录里长期躺着几十个
> 不合规文件，能把 `10MB×3` 的日志轮替空间慢慢刷满，真实报错反而被挤掉。

| 文件名 | 是否接受 | 说明 |
|---|---|---|
| `20260101120000000--13800138000-Out-000.wav` | ✅ | 标准：时间戳 + 号码 + 方向 + 分机 |
| `20260101120000000---Out-000.wav` | ✅ | 号码段为空（外呼未接通常见） |
| `20260101120000000--13800138000-out-000.WAV` | ✅ | 方向小写、扩展名大写都接受 |
| `2026121703520000---Out-003.wav` | ✅ | 时间戳 16 位，补零成 17 位后参与排序 |
| `20231214161739969_000Out.wav` | ✅ | 旧式下划线：无号码段，分机与方向粘连 |
| `20260101120000000_000Out.wav` | ✅ | 旧式下划线，17 位时间戳 |
| `recording.wav` | ❌ | 没有时间戳 |
| `20260101_120000.wav` | ❌ | 时间戳太短（不足 14 位） |

其他前置条件：

- 容器内路径固定（`/data/in` 等），宿主路径全部由 `.env` 决定
- 原生 Linux Docker 可以直接 bind mount 网络盘；Docker Desktop（Win/macOS）
  挂网络驱动器会得到空目录且**不报错**，那种情况要用 `scripts/sync-in.sh` 先落地

## 目录

```
asr-project/
├── app/
│   ├── config.py              环境变量 -> 配置
│   ├── scanner.py             三层增量扫描 + 文件名解析
│   ├── store.py               SQLite 任务表（幂等 + 重试）
│   ├── preprocess.py          ffprobe / ffmpeg
│   ├── writer.py              对话稿排版 + 原子落盘
│   ├── evidence.py            失败证据落盘
│   ├── main.py                主循环
│   └── engine/
│       ├── base.py            ASR 接口（换引擎只改这里）
│       └── funasr_engine.py   FunASR 实现
├── docker/
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── .env                   路径与参数（按机器改）
│   └── .env.example           带注释的完整模板
├── scripts/
│   ├── init-dirs.sh           按 .env 创建所有需要的目录
│   ├── preflight.sh           上线前自检（路径 / 容器可见性 / 权限）
│   ├── sync-in.sh             远端 -> 本地 增量同步（备选）
│   └── install-systemd.sh     一键安装 systemd 托管
├── systemd/
│   ├── asr-worker.service.in  常驻转写容器（模板）
│   ├── asr-restart.service.in 定时重启任务（模板）
│   ├── asr-restart.timer.in   每天定时触发重启
│   ├── asr-sync.service.in    同步任务（模板）
│   └── asr-sync.timer         每 5 分钟触发同步
├── data/                      运行时数据（不入库）
│   ├── in/                    默认输入目录
│   ├── out/                   默认输出目录
│   ├── work/                  默认工作区（tasks.db）
│   └── evidence/              默认失败证据
└── models/                    模型缓存（不入库，首次运行自动下载）
```

## 配置

全部在 `docker/.env`，模板见 `docker/.env.example`（每项都有注释）。
五个 `*_HOST` 是宿主机路径，相对路径以 `docker/` 为基准解析。

**最常改的五个：**

| 变量 | 默认 | 改了会怎样 |
|---|---|---|
| `IN_DIR_HOST` | `../data/in` | 录音根目录，只读挂进容器。接网络盘就指过去 |
| `OUT_DIR_HOST` | `../data/out` | 结果根目录，结构与输入严格对应 |
| `MIN_AGE_SEC` | 60 | 调大更稳（少概率读到半截），代价是延迟变高 |
| `MAX_DURATION` | 1800 | 单条时长上限，超过直接出空文件。**0 = 不限，危险** |
| `SPK_MODEL` | cam++ | 置空关闭说话人分离，速度约快 6 倍，输出退化为纯文本 |

<details>
<summary><b>展开完整配置表（29 项）</b></summary>

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | Asia/Shanghai | 时区，影响日志时间戳和按日期归档 |
| `IN_DIR_HOST` | `../data/in` | 录音根目录（只读挂进容器） |
| `OUT_DIR_HOST` | `../data/out` | 转写结果根目录 |
| `WORK_HOST` | `../data/work` | 任务库 `tasks.db` 所在目录 |
| `MODELS_HOST` | `../models` | 模型缓存，空目录会自动下载 |
| `EVIDENCE_DIR_HOST` | `../data/evidence` | 失败证据目录（只存文本） |
| `EVIDENCE_UID` / `GID` | 1000 | 证据文件的属主，方便宿主上直接查看 |
| `DATE_WINDOW` | 3 | 只扫最近 N 个日期目录 |
| `MIN_AGE_SEC` | 60 | 文件静置多少秒才处理 |
| `SCAN_MODE` | incremental | `incremental`=目录 mtime 快筛；`full`=每轮全量 stat |
| `FULL_SCAN_HOURS` | 24 | 增量模式下每隔多少小时强制全量兜底一次 |
| `SORT_MODE` | time | `time` 按录音时间排序；`batch` 按日期/编号分批 |
| `ONLY_DATE` | 空 | 只跑指定日期（`YYYYMMDD`） |
| `FROM_DATE` / `TO_DATE` | 空 | 补历史用闭区间，优先于窗口和断点续扫 |
| `MIN_DURATION` | 1.0 | 短于这个秒数直接输出空文件 |
| `MAX_DURATION` | 1800 | 长于这个秒数直接输出空文件（0=不限） |
| `MAX_RETRY` | 3 | 单条失败重试上限 |
| `SKIP_EMPTY_NUMBER` | 0 | 1=跳过号码段为空的录音 |
| `ASR_MODEL` / `VAD_MODEL` / `PUNC_MODEL` | paraformer-zh / fsmn-vad / ct-punc | 模型名 |
| `SPK_MODEL` | cam++ | 说话人分离，留空关闭（快约 6 倍） |
| `DEVICE` | cpu | 有 GPU 时改 `cuda` |
| `NUM_THREADS` | 4 | 推理线程数，建议不超过物理核数一半 |
| `POLL_INTERVAL` | 30 | 空闲时重新扫描的间隔（秒） |
| `WAIT_LOG_INTERVAL` | 60 | 输入目录不可见时的心跳日志间隔 |
| `GC_EVERY` | 500 | 每处理多少条 `gc.collect()` 一次，0=关闭 |
| `HOTWORDS` | 空 | 热词，逗号分隔 |
| `RUN_ONCE` | 0 | 1=跑完一轮就退出（补历史、测试用） |

</details>

> 每个变量「为什么默认是这个值、调大调小分别影响什么、和别的参数怎么叠加」，
> 见说明书 **§4 环境变量详解** 和 **§5 时间与频率**。

## 自动判定规则

全自动，无需人工干预。每条任务在 `tasks.db` 里只有四个状态：

```mermaid
stateDiagram-v2
    [*] --> PENDING: 扫描发现
    PENDING --> RUNNING: 开始处理
    RUNNING --> DONE: 成功且期间大小未变
    RUNNING --> PENDING: 期间又增长，不写输出
    RUNNING --> FAILED: 抛异常
    FAILED --> PENDING: attempts 未达上限
    FAILED --> [*]: 达到上限，写失败证据
    DONE --> [*]
```

所有判定都围绕「文件大小」和「静置时间」两个信号：

| 场景 | 行为 |
|---|---|
| 新文件 | 入队处理 |
| 文件生成不足 `MIN_AGE_SEC` 秒 | 视为还在写入，本轮跳过，不消耗重试 |
| 转写期间文件大小又变了 | 标 `PENDING` 延后，**不写输出、不消耗重试** |
| 已 `DONE` 且 size 未变 | 跳过 |
| 已 `DONE` 但 size 变了（内容更新） | 重跑 |
| 已 `DONE` 但输出文件被删 | 下一轮 L3 全量扫到时重跑那一条 |
| 失败达到 `MAX_RETRY` | 放弃，并把失败日志写进证据目录 |
| 时长 < `MIN_DURATION` | 输出空文件，不送模型 |
| 时长 > `MAX_DURATION` | 输出空文件，不送模型（防止超长空录音吃穿内存） |
| 输出目录不存在 | 按 `日期/编号` 自动创建 |

## 三层扫描

`SCAN_MODE=incremental` 时，每轮只做三件便宜的事：

1. **L1**：只 `stat` 日期目录下的编号目录（N 天 × M 通道次），目录 mtime 没变就整目录跳过
2. **L2**：只对 mtime 变了的目录列文件名，跟内存快照 diff，**只对新文件 `stat`**
3. **L3**：每 `FULL_SCAN_HOURS` 小时（以及进程启动时）全量扫一遍，修正 L1 漏检

实测 88 天 × 12 通道 × 27 文件（28,512 个）的规模：全量每轮 28,512 次 `stat`，
三层降到 1,056 次，**降 27 倍**。走 CIFS 时这个差距是量级的（本地 100ms vs 4ms，
网络盘按每次 1.5ms 估是 43 秒 vs 1.6 秒）。

前提：文件系统会在「目录内增删文件」时更新目录 mtime。绝大多数本地文件系统和
SMB/CIFS 都满足。如果实测不满足（某些 NAS、某些 SMB 实现），把 `SCAN_MODE` 改成
`full`，功能不受影响，只是回到全量扫描。验证方法是：

```bash
D=<输入目录>/20260101/000
b=$(stat -c %Y $D); touch $D/__probe.wav; sleep 3; a=$(stat -c %Y $D)
echo "$b -> $a"; rm -f $D/__probe.wav
```

两个数不同 → `incremental` 可用。

## 输出格式

路径与输入一一对应，只换扩展名：

```
<输入>/20260101/000/20260101120000000--13800138000-Out-000.wav
<输出>/20260101/000/20260101120000000--13800138000-Out-000.txt
```

纯 UTF-8 无 BOM，先写临时文件再 rename，不会出现半截文件被下游读到。
空结果写 **0 字节文件**（不是跳过不写），保证下游能拿到完整文件清单。

开启说话人分离（`SPK_MODEL=cam++`，默认开）时输出对话稿：

```
【00:12】A：喂，您好，我这边是售后客服，想确认一下昨天的订单。
【00:23】B：好的，你说。
【00:28】A：订单号是 20260101 那一单，地址需要改一下。
```

- 说话人按**首次开口顺序**编号 `A/B/C`，**不是**固定的“坐席/客户”，跨录音之间也没有对应关系
- 同一人连续发言且间隔 ≤2 秒会合并成一段（逐句一行会把一句完整的话拆成七八行）
- 关掉分离则退回纯文本，速度约快 6 倍

## 失败证据

重试到 `MAX_RETRY` 仍失败的任务会被放弃，同时把现场写成 txt 存到 `EVIDENCE_DIR_HOST`：

- 文件名与源文件同名、目录层级一致：`20260918/004/x.wav` → `20260918/004/x.txt`
- 内容：时间、源文件、文件大小、重试次数、错误摘要、完整 traceback
- 只存文本，不存音频（音频动辄几百 MB，没必要复制）
- 目录与文件属主是 `EVIDENCE_UID:EVIDENCE_GID`，宿主上普通用户可直接查看清理

补跑已放弃的记录：新起一次性容器挂同一个 `WORK_HOST`，`FROM_DATE`/`TO_DATE` 指到那天，
`RUN_ONCE=1`。注意 `attempts` 已达上限的记录不会被重试，需要先在 `tasks.db` 里清零：

```sql
UPDATE tasks SET status='PENDING', attempts=0 WHERE status='FAILED';
```

## 常驻运维

**systemd 托管**

```bash
bash scripts/install-systemd.sh            # 默认 direct：容器直读输入目录
systemctl status asr-worker
```

这个脚本会装两样东西：

| 单元 | 作用 |
|---|---|
| `asr-worker.service` | 开机时 `docker compose up -d`，`systemctl stop` 时 `compose down` |
| `asr-restart.timer` | 每天定时重启容器，释放长跑累积的内存（默认 05:00） |

**定时重启的时段可以改：**

```bash
RESTART_AT=04:30 bash scripts/install-systemd.sh    # 改到 04:30
WITH_RESTART=0 bash scripts/install-systemd.sh      # 不要定时重启
```

**为什么用 `docker restart` 而不是 `kill` / `stop`**

`restart: unless-stopped` 的语义是「除非手动停过，否则自动拉起」——`kill` 和 `stop`
都算手动停止，容器会一直躺着。`restart` 是原子的 stop+start，立刻回来。

重启会触发一次 L3 全量扫描，顺便做一致性校验。模型冷启动约 30 秒，这期间不扫描，
新录音只是晚处理，不会丢。

**如果不装 systemd，用 cron 也行**

```bash
sudo tee /etc/cron.d/asr-restart > /dev/null <<'EOF'
SHELL=/bin/sh
PATH=/usr/bin:/bin:/usr/local/bin
0 5 * * * root /usr/bin/docker restart asr-transcribe >> /var/log/asr-restart.log 2>&1
EOF
sudo chmod 644 /etc/cron.d/asr-restart
```

差别：cron 看不到下次执行时间、日志要自己管大小、关机错过后不会补跑。
systemd timer 有 `Persistent=true`，错过的会在开机后补一次。

**外部看门狗**（可选）

Docker 的 `restart` 策略只能覆盖「进程退出了」，覆盖不了「进程活着但卡死」。
如果要监控，判断依据是日志里有没有新行：

```bash
# 超过 20 分钟没有日志输出就重启（阈值要大于最长单文件处理时间）
if [ -z "$(docker logs --since 20m asr-transcribe 2>&1)" ]; then
    docker restart asr-transcribe
fi
```

应用在输入目录不可见时每 `WAIT_LOG_INTERVAL` 秒打一条心跳，看门狗据此区分
「在等外部恢复」和「卡死」，不会被网络盘掉线误导成反复重启。

## 性能参考

实测（8 核 CPU、4 线程、说话人分离开启）：

| 指标 | 数值 |
|---|---|
| 单文件耗时 | 1.8 ~ 2.0 秒（10 秒左右的短录音） |
| RTF | 0.02 ~ 0.05（IVR 短音频）～ 0.1（真人对话） |
| 吞吐 | 约 2,000 条/小时/容器 |
| 内存 | 常驻 3.3 GB（模型）+ 单条峰值 |
| 镜像 | 3.2 GB（大头是 torch CPU 版） |
| 模型 | 2.3 GB（首次运行下载） |

两核并行（两个容器配不同日期区间）比单容器开更多线程划算——推理基本是 CPU 密集型，
8 核机器跑两个 4 线程容器吃满 95%，再加容器不会更快。

## 排错

**自检报「容器看不到输入目录」**
Docker Desktop 不支持 bind mount 网络驱动器；或者宿主路径在容器视角下不是同一位置。
换原生 Linux Docker，或改用「先同步再转写」。

**日志一直「无待处理任务」但确实有新文件**
① `MIN_AGE_SEC` 还没到；② 文件名不符合规则（日志有 WARNING）；③ 输入目录在容器里是空的。

**卡在加载模型**
在下载 2.3 GB 模型，看 `docker logs -f`。

**文件名不符合规则**
支持两种格式：
- 标准 `<时间戳>--<号码>-<Out|In>-<分机>.wav`，号码段可为空，时间戳 14~20 位
- 旧式 `<时间戳>_<分机><Out|In>.wav`（无号码段）

不符合的文件不入库、不转写，每个扫描周期都会打一条 WARNING。

**想重跑某天**
`ONLY_DATE=20260101`，并删掉 `tasks.db` 里对应记录（`DONE` 且 size 未变会被跳过）。

**某条录音转出来明显短于实际时长**
说明处理时文件还在增长，看日志有没有 `[延后] 转写期间文件仍在增长`——有就说明机制在工作。

**某些录音长达几小时、转出来是空的**
典型是线路没挂断（呼叫未接通，录音器一直写）。`MAX_DURATION` 会跳过它们，
这是设计行为。根因在上游录音系统，不在转写侧。

## 备选：先同步再转写

只在容器挂不了网络盘时使用。

```bash
# 手动跑一次
SRC=/mnt/recordings bash scripts/sync-in.sh

# 或者装成定时任务（.env 里 IN_DIR_HOST 要指向落地目录）
MODE=sync bash scripts/install-systemd.sh
docker compose -f docker/docker-compose.yml up -d
```

同步脚本只搬 `mtime` 超过 1 分钟的文件，正在录的不会被搬走；已存在文件跳过，
补历史用 `DATE=20260101`。

## 开发

```bash
# 只跑 Python 语法检查
python -m py_compile app/*.py app/engine/*.py

# 改完代码重建（缓存命中时几秒）
docker compose -f docker/docker-compose.yml build
```

换 ASR 引擎只需实现 `app/engine/base.py` 的接口，然后改 `main.py` 里的实例化。
