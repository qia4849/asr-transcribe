# 使用说明书

> README 是概览，本文是所有细节：每个环境变量改了会怎样、每个挂载点放什么、
> 时间参数之间的叠加关系、四种运行模式、失败怎么补、出问题怎么查。
>
> 阅读顺序建议：部署前看 §3 §4 §5，日常使用看 §7，运维看 §11，出问题直接跳 §13。

---

## 目录

1. [它做什么、不做什么](#1-它做什么不做什么)
2. [运行模型与硬约束](#2-运行模型与硬约束)
3. [目录结构与挂载](#3-目录结构与挂载)
4. [环境变量详解](#4-环境变量详解)
5. [时间与频率](#5-时间与频率)
6. [部署](#6-部署)
7. [四种运行模式](#7-四种运行模式)
8. [任务状态机与幂等](#8-任务状态机与幂等)
9. [输出规范](#9-输出规范)
10. [失败处理与证据](#10-失败处理与证据)
11. [运维](#11-运维)
12. [性能与容量](#12-性能与容量)
13. [排错手册](#13-排错手册)
14. [升级与回滚](#14-升级与回滚)
15. [FAQ](#15-faq)

---

## 1. 它做什么、不做什么

### 做

把一个目录树里的电话录音（`.wav`）批量转成文本（`.txt`），**目录层级和文件名主体完全不变**，只换扩展名。

具体包含：

- 遍历 `<输入>/<YYYYMMDD>/<编号>/*.wav`
- 用 SQLite 记住每条处理到哪一步，重复运行不会重复转写
- ffprobe 探时长 → ffmpeg 转 16kHz/16bit/单声道 → FunASR 识别 → 排成对话稿 → 原子落盘
- 说话人分离（cam++），输出带时间戳和角色标注
- 失败重试；重试到上限时把完整报错单独存一份

### 不做

| 不做的事 | 说明 |
|---|---|
| 不录音、不切割音频 | 输入必须是已经录好的完整 wav |
| 不做声纹识别 | 说话人 A/B/C 是「本条录音里第几个开口的人」，**不是**固定某个人；跨录音之间没有任何对应关系 |
| 不做语义分析、不做质检评分 | 只输出文字 |
| 不删除输入文件 | 输入永远只读挂载 |
| 不改文件名、不改目录结构 | 输出镜像输入，一个字符都不动 |
| 不做文件归档、不做去重（内容层面） | 同名文件会覆盖写 |

### 适用场景

- 录音系统按 `日期/分机号/` 自动归档的呼叫中心、外呼系统
- 需要长期沉淀、下游做关键词检索或分析的场景
- 对实时性要求不苛刻（分钟级到小时级延迟都可接受）

### 不适用

- 需要秒级实时转写的场景（这是一个批量流水线，不是流式服务）
- 音频格式不是 wav（需要先自行转码）
- 一条录音里多人混叠且需要区分谁是谁（说话人分离只能分「几个不同的人」，不能给身份）

---

## 2. 运行模型与硬约束

### 单进程模型

整个程序是一个 Python 进程，主循环在 `app/main.py`：

```
启动 → 加载模型（约 30 秒～2 分钟，取决于是否首次下载）
     → 时间自检 → 清理上次残留 → 建任务库
     ┌──────────────────────────────────────┐
     │ 扫描（拿到本轮候选）                    │
     │   ↓                                   │
     │ 与任务库比对，筛出真正要处理的           │
     │   ↓                                   │
     │ 逐条：转码 → 识别 → 落盘 → 记状态        │
     │   ↓                                   │
     │ 睡 POLL_INTERVAL 秒                    │
     └──────────────────────────────────────┘
                        ↑ 无限循环（除非 RUN_ONCE=1）
```

### 三个硬约束

**① 一个 work 目录只能跑一个进程**

转码时会写一个固定名字的临时文件 `_current.wav`。两个进程共用同一个 `WORK_DIR`
会互相覆盖这个临时文件，结果不可预测。

要并行，必须给每个容器配**独立的** `WORK_HOST`：

```
容器 1: WORK_HOST=../data/work-a   FROM_DATE=20260101  TO_DATE=20260131
容器 2: WORK_HOST=../data/work-b   FROM_DATE=20260201  TO_DATE=20260228
```

**② 两个容器不要扫同一段时间**

不会坏数据（输出是覆盖写），但同一条录音会被转两遍，纯浪费 CPU。

**③ 输入目录必须可枚举**

容器启动那一刻输入目录不可见的话，程序会**等待**而不是退出（每 `WAIT_LOG_INTERVAL`
秒打一条心跳），等挂载恢复后自动继续。这是刻意设计的，避免网络盘启动慢于 Docker
时触发重启循环。

---

## 3. 目录结构与挂载

### 3.1 输入目录要求

**结构必须两层：**

```
<IN_DIR_HOST>/
├── 20260101/
│   ├── 000/
│   │   ├── 20260101120000000--13800138000-Out-000.wav
│   │   └── 20260101120530000--13800138001-In-000.wav
│   └── 001/
│       └── 20260101121000000---Out-001.wav
└── 20260102/
    └── 000/
        └── ...
```

- **第一层**：8 位日期 `YYYYMMDD`，扫描窗口按它筛选
- **第二层**：分机号/通道号，纯数字（`0`～`999` 都行，位数不固定）
- **第三层**：wav 文件

**文件名必须匹配下面两种模式之一：**

```
标准  ^(\d{14,20})--([^-]*)-(Out|In)-(\d+)\.wav$
旧式  ^(\d{14,20})_(\d{1,4})(Out|In)\.wav$
```

标准格式是 `<时间戳>--<号码>-<方向>-<分机>.wav`；旧式是
`<时间戳>_<分机><方向>.wav`（没有号码段，分机和方向粘连）。
时间戳接受 14~20 位——实测出现过 16 位和 17 位两种，内部会补零/截断到 17 位再排序。

实例对照：

| 文件名 | 是否接受 | 说明 |
|---|---|---|
| `20260101120000000--13800138000-Out-000.wav` | ✅ | 标准格式 |
| `20260101120000000---Out-000.wav` | ✅ | 号码段为空（三个连字符），外呼未接通常见 |
| `20260101120000000--13800138000-out-000.WAV` | ✅ | 方向小写、扩展名大写都接受 |
| `2026121703520000---Out-003.wav` | ✅ | 时间戳 16 位，补零后参与排序 |
| `20231214161739969_000Out.wav` | ✅ | 旧式下划线，无号码段 |
| `20260101_120000.wav` | ❌ | 时间戳不足 14 位 |
| `recording.wav` | ❌ | 没有时间戳 |

**不符合的文件会被跳过**：不打入库、不转写、不产生输出，只在每个扫描周期打一条
`WARNING 文件名不符合规则，跳过`。

> 这条 WARNING 是**每个扫描周期都会重复**的（默认 30 秒一次）。如果一个目录里长期
> 存在几十个不合规文件，日志会被它刷满（`max-size=10m` 三轮就会把真实报错挤掉）。
> 要么把文件改名成合规格式，要么接受这个噪音。

**时间戳是排序键**，不是 mtime。网络盘上 mtime 不可信，所以排序、以及
「哪条先处理」都按文件名里的时间戳来。位数不齐时（16 位 vs 17 位）会先规范化到
17 位（`YYYYMMDDHHMMSSmmm`），否则字符串比较会错位。

**输入目录建议只放 wav。** 放了别的文件不会被处理，但会拖慢目录枚举。

### 3.2 五个挂载点

容器内路径是**固定的**，不要改。宿主路径全部由 `.env` 决定。

| 环境变量 | 容器内路径 | 方向 | 内容 | 必须预先存在 |
|---|---|---|---|---|
| `IN_DIR_HOST` | `/data/in` | **只读** `:ro` | 待转写的录音 | 是（且必须有数据） |
| `OUT_DIR_HOST` | `/data/out` | 读写 | 转写结果 `.txt` | 否，自动创建 |
| `WORK_HOST` | `/data/work` | 读写 | `tasks.db`、临时 `_current.wav` | 否，自动创建 |
| `MODELS_HOST` | `/models` | 读写 | 模型缓存 | 否，空目录会自动下载 |
| `EVIDENCE_DIR_HOST` | `/data/evidence` | 读写 | 失败证据 `.txt` | 否，自动创建 |

逐个说明：

#### `IN_DIR_HOST` → `/data/in`（只读）

- **挂载模式必须是 `:ro`**，程序只读不写。写成可写不会出错，但没必要给这个权限。
- 可以是本地目录、NFS/SMB 挂载点、任何能 `readdir` 的地方。
- **Docker Desktop（Windows/macOS）无法把网络驱动器 bind 进来**——会得到一个空目录
  且**不报任何错**。容器会一直「无待处理任务」，看起来像卡住。这种情况用
  `scripts/sync-in.sh` 先把文件同步到本地，再把 `IN_DIR_HOST` 指到落地目录。
- 网络盘上不要与其他写入程序抢同一批文件。程序用 `MIN_AGE_SEC` 规避「正在写」的
  文件，但如果写入方长期不更新 mtime，这个保护会失效（见 §5）。

#### `OUT_DIR_HOST` → `/data/out`（读写）

- 输出完全镜像输入结构：`<输入>/20260101/000/x.wav` → `<输出>/20260101/000/x.txt`
- 目录层级由程序自动创建，不用手动建
- **写入是原子的**：先写 `x.txt.tmp`，`fsync`，再 `rename`。所以下游不会读到半截文件
- 空结果写 **0 字节文件**，不是跳过不写——保证下游能拿到和输入一一对应的完整清单

#### `WORK_HOST` → `/data/work`（读写）

- 里面只有两样东西：
  - `tasks.db`（+ `-wal` / `-shm`）：任务状态库，**这是幂等的唯一依据**
  - `_current*.wav`：当前正在转码的临时副本，正常情况下处理完就删
- **删掉 `tasks.db` 不会坏数据**，但会把当前窗口内所有文件重转一遍（覆盖写，内容一致），
  纯属浪费 CPU。所以别随便删。
- 备份只需备份这一个目录（`tasks.db` 几十 KB 到几 MB）。

#### `MODELS_HOST` → `/models`（读写）

- 空目录即可。首次启动 modelscope 会下载约 2.3GB 模型进去。
- 挂在 `/models` 而不是默认的 `~/.cache`，是为了让模型留在宿主、重建镜像不用重新下载。
- **离线环境**：事先把模型放到这个目录里再启动（目录结构和 modelscope 缓存一致）。
- 模型目录建议只读挂载（`:ro`）防止意外，但首次需要下载时必须可写。

#### `EVIDENCE_DIR_HOST` → `/data/evidence`（读写）

- 只存文本（失败日志），不复制音频。
- 目录与文件属主会被改成 `EVIDENCE_UID:EVIDENCE_GID`（默认 `1000:1000`），
  宿主机上的普通用户可以直接查看和清理，不用 sudo。
- 容器以 root 创建目录后会立刻 chown，所以**不需要事先手动建目录或 chown**。

### 3.3 权限模型

容器**以 root 运行**（compose 里没有 `user:`）。后果：

| 现象 | 原因 |
|---|---|
| 输出文件属主是 `root:root`，权限 `0644` | 容器 root 写的；普通用户可读不可删 |
| 输出**目录**是 `root:root` `0755` | 同上；删除文件取决于目录写权限，所以普通用户删不掉 |
| 临时文件 `_current.wav` 属主 root | 同上 |

**影响**：只读消费（`cat`/`grep`/`find`/打包/下游读取）完全不受影响；只有「删除、
改名、往同一目录写伴生文件」才需要提权。

**处理方式（按推荐顺序）：**

1. **不改**——如果下游只读，什么都不用动
2. 需要管理时，定期 chown 最近几天的目录：
   ```bash
   sudo find /path/to/out -maxdepth 1 -type d -newermt '-2 days' -exec chown -R 1000:1000 {} +
   ```
3. 改成非 root 运行（容器 `user: "1000:1000"`）——需要同时处理 `/models` 可写性和
   `HOME` 环境变量，配置复杂度上升，只在长期需要写权限时考虑

**不要 `chmod -R 777`**：会造成权限外溢，将来接 SMB 或做备份同步时很难排查。

### 3.4 目录创建

```bash
bash scripts/init-dirs.sh          # 按 .env 创建全部需要的目录
bash scripts/init-dirs.sh --check  # 只检查，不创建
```

输出会列出每个变量的原始值、解析后的绝对路径、当前状态。相对路径一律以 `docker/`
目录为基准解析（和 `docker compose` 的规则一致）。

---

## 4. 环境变量详解

全部写在 `docker/.env`，模板见 `docker/.env.example`（每项都有注释）。

> **所有环境变量都只在进程启动时读取一次。改完必须重建容器才生效：**
> ```bash
> docker compose -f docker/docker-compose.yml up -d --force-recreate
> ```

### 4.1 路径类

| 变量 | 默认 | 说明 |
|---|---|---|
| `IN_DIR_HOST` | `../data/in` | 录音根目录。相对路径以 `docker/` 为基准 |
| `OUT_DIR_HOST` | `../data/out` | 输出根目录 |
| `WORK_HOST` | `../data/work` | 任务库目录 |
| `MODELS_HOST` | `../models` | 模型缓存 |
| `EVIDENCE_DIR_HOST` | `../data/evidence` | 失败证据目录 |

**相对路径的基准是 `docker/` 目录**，不是项目根，也不是当前工作目录。所以
`../data/in` = 项目根下的 `data/in`。写成绝对路径就按绝对路径来。

五个路径都可以指向任意位置（本地盘、挂载点、不同分区）。唯一要求是容器能访问到。

### 4.2 时区

| 变量 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 影响日志时间戳、按日期计算扫描窗口、「文件是否已静置」的判定 |

**时区错了会怎样：**

- 日志时间戳全部偏移，排查时对不上现场
- `DATE_WINDOW` 算出的日期目录可能错一天
- `MIN_AGE_SEC` 的判定用的是文件 mtime（epoch 时间，与时区无关），这部分不受影响

服务器时间本身也要准（开 NTP）。时钟漂移过大会让「按日期归档」和「静置判定」失准。

### 4.3 扫描与判定

| 变量 | 默认 | 取值范围 | 说明 |
|---|---|---|---|
| `DATE_WINDOW` | 3 | 1～30 | 只扫最近 N 个日期目录 |
| `MIN_AGE_SEC` | 60 | 0～86400 | 文件最后一次修改距今超过多少秒才处理 |
| `SORT_MODE` | time | `time` / `batch` | 排序方式 |
| `ONLY_DATE` | 空 | `YYYYMMDD` | 只处理这一天 |
| `FROM_DATE` | 空 | `YYYYMMDD` | 补历史区间起点（含） |
| `TO_DATE` | 空 | `YYYYMMDD` | 补历史区间终点（含） |
| `SCAN_MODE` | incremental | `incremental` / `full` | 扫描策略 |
| `FULL_SCAN_HOURS` | 24 | 0～720 | 增量模式下多久强制全量兜底一次 |

**`DATE_WINDOW`** —— 常驻时只看最近几天。设 3 的理由：覆盖跨零点（凌晨生成的录音在
第一层目录可能还是昨天的）、覆盖网络盘同步延迟。

- 设 1：每天都只看今天。跨零点的录音可能永远看不到。
- 设 7：更保险，但每轮多 stat 4 天 × 通道数的目录（成本仍然很低）。
- 补历史时不要调大这个值，用 `FROM_DATE`/`TO_DATE` 更精确。

**`MIN_AGE_SEC`** —— 防「读到正在写的文件」。

原理：文件的 mtime 距今超过这个秒数，认为写入方已经收手了。

- 设 0：立刻处理，可能读到半截（本地测试用）
- 设 60：默认，适合每十几秒 flush 一次的录音器
- 设 300～3600：写入方 flush 间隔很粗、或者明确知道一段通话不会超过多久时

> **重要限制**：这个机制依赖「写入时会更新 mtime」。如果录音软件只在创建时设一次
> mtime、之后追加内容不再更新，`MIN_AGE_SEC` 就完全失效，一条录了 40 小时的文件
> 在任何阈值下都会被当成「早已写完」。
>
> 这种情况下真正的保护是**文件锁**：很多录音系统在写的时候以独占方式打开文件，
> 其他进程读会拿到 `Device or resource busy`。读不到就不会有半截结果。
> 程序转写后还会再复核一次文件大小（见 §8），作为第三层保护。

**`SORT_MODE`**

- `time`：全部候选按文件名时间戳全局排序，最早的先做。适合日常（保证大体按时间推进）。
- `batch`：按 `日期/编号` 分批，一批做完再做下一批。适合补历史（IO 局部性好，
  同一个目录只打开一次）。

**`ONLY_DATE` / `FROM_DATE` / `TO_DATE`** 的优先级：

```
ONLY_DATE  >  FROM_DATE/TO_DATE  >  断点续扫（last_scan_date）  >  DATE_WINDOW
```

`ONLY_DATE` 是「只做这一天」，`FROM_DATE`+`TO_DATE` 是闭区间。两者都设时以 `ONLY_DATE` 为准。

补历史时通常配 `RUN_ONCE=1`：

```ini
FROM_DATE=20250101
TO_DATE=20250228
RUN_ONCE=1
```

**`SCAN_MODE`** —— 这是本项目性能的关键开关。

| 值 | 行为 | 何时用 |
|---|---|---|
| `incremental` | L1 目录 mtime 快筛 → L2 文件 diff → L3 定期全量 | 默认。绝大多数情况 |
| `full` | 每轮完整遍历、逐个 stat | 文件系统不更新目录 mtime 时 |

`incremental` 的三层：

- **L1**：只 `stat` 编号目录（N 天 × 通道数个），mtime 没变 → 整个目录跳过
- **L2**：只对 mtime 变了的目录列文件名，与内存快照 diff，**只给没见过的文件 `stat`**
- **L3**：每 `FULL_SCAN_HOURS` 小时、以及进程启动时，完整扫一遍并重建快照

**前提是「目录内增删文件会更新目录 mtime」。** 验证方法：

```bash
D=<输入目录>/20260101/000
b=$(stat -c %Y "$D")
touch "$D/__probe.wav"; sleep 3
a=$(stat -c %Y "$D")
echo "$b -> $a"
rm -f "$D/__probe.wav"
```

两个数不同 → `incremental` 可用。相同 → 必须改成 `full`。

> 注意：**往已有文件里追加内容不会改变父目录 mtime**，这是 POSIX 语义。所以
>「文件内容变了」这件事，L1/L2 是看不见的——靠的是任务库里记录的 size 比对（§8）。

**`FULL_SCAN_HOURS`** —— 全量兜底间隔。

- 24：每天一次，成本很低，推荐
- 0：关闭定期全量（只剩启动那次），不推荐
- 1：每小时一次，适合对漏检零容忍、且目录规模不大的场景

每天定时重启容器的做法（§11）会顺带触发一次全量，两者可以互相替代。

### 4.4 模型与性能

| 变量 | 默认 | 说明 |
|---|---|---|
| `ASR_MODEL` | `paraformer-zh` | 识别模型 |
| `VAD_MODEL` | `fsmn-vad` | 语音活动检测，切掉静音段 |
| `PUNC_MODEL` | `ct-punc` | 标点恢复 |
| `SPK_MODEL` | `cam++` | 说话人分离；**留空则关闭** |
| `DEVICE` | `cpu` | `cpu` 或 `cuda` |
| `NUM_THREADS` | 4 | 推理线程数 |
| `POLL_INTERVAL` | 30 | 空闲时重新扫描的间隔（秒） |

**`SPK_MODEL` 是最大的性能开关。** 留空关闭后速度约快 6 倍，代价是输出退化成纯文本
（没有 `【时间】角色：` 前缀）。

- 需要区分「谁在说」→ 保留 `cam++`
- 只要文字内容 → 留空，吞吐能翻好几倍

**`NUM_THREADS`** —— 不是越大越快。经验值：

- 4 核机器：2
- 8 核机器：4（开 4 线程时 CPU 约占 390%，即 4 核满载）
- 16 核以上：6～8，再往上收益递减

**推理基本是 CPU 密集型，吃满核心后加线程没有收益。** 想要更高吞吐，用多个容器
并行（配不同日期区间 + 不同 `WORK_HOST`）比单容器堆线程更有效。

**`POLL_INTERVAL`** —— 只在「手头没活」时才起作用。有任务时，程序会把本轮候选
**全部做完**才睡。所以：

- 日常（每天几百条）：30 秒扫一次，几乎感觉不到延迟
- 补历史（几万条）：第一轮就把全部候选取出来，然后连续跑几小时**中间不扫描**。
  这期间新产生的录音要等这一批做完才会被发现。

### 4.5 转写行为

| 变量 | 默认 | 说明 |
|---|---|---|
| `MIN_DURATION` | 1.0 | 短于这个秒数 → 输出空文件，不送模型 |
| `MAX_DURATION` | 1800 | 长于这个秒数 → 输出空文件，不送模型；**0 = 不限** |
| `MAX_RETRY` | 3 | 单条最多尝试几次 |
| `SKIP_EMPTY_NUMBER` | 0 | 1 = 跳过号码段为空的录音 |
| `HOTWORDS` | 空 | 热词，逗号分隔 |
| `RUN_ONCE` | 0 | 1 = 处理完一轮就退出 |

**`MAX_DURATION` 必须保持有限值。**

线路没挂断时会录出几小时甚至几十小时的文件（呼叫未接通、网关没发挂断信号）。
这种文件如果整段送模型：转码会生成十几 GB 临时文件，推理能吃掉全部内存。

- 1800（30 分钟）：覆盖正常通话的绝大多数
- 3600（1 小时）：如果确实有超长通话
- 0：**危险**，等于关掉保护

> 超长文件被跳过时，输出的是 **0 字节 txt**，和「真的没人说话」在输出上无法区分。
> 如果业务上存在真实的长通话（比如 45 分钟的客服录音），只靠 `MAX_DURATION` 会把
> 它误杀。判断依据：看文件名里的号码段——号码为空 + 超长，基本可以确定是未接通的空录音。

**`SKIP_EMPTY_NUMBER`**

某些外呼系统的未接通记录号码段为空（`---Out-000.wav`）。这类文件必然没有有效内容。
设 1 可以省掉对它们的 IO 和转码。

- 0（默认）：照常处理，输出空文件（保留文件清单的完整性）
- 1：直接跳过，不入库、不输出

**`HOTWORDS`** —— 提升专有名词的识别率。逗号分隔：

```ini
HOTWORDS=品牌名,产品型号,常见人名
```

热词太多会拖慢识别，建议控制在 20 个以内。

**`RUN_ONCE`**

- 0（默认）：常驻，处理完睡 `POLL_INTERVAL` 秒再扫
- 1：本轮没有待处理任务就退出（进程结束）

补历史时强烈建议设 1。否则跑完区间后会继续空转，每 30 秒做一次扫描——几万个文件
时这个空转成本不低（虽然 `incremental` 已经把它降到每次 1 千多次 stat）。

### 4.6 常驻相关

| 变量 | 默认 | 说明 |
|---|---|---|
| `WAIT_LOG_INTERVAL` | 60 | 输入目录不可见时的心跳日志间隔（秒） |
| `GC_EVERY` | 500 | 每处理多少条做一次 `gc.collect()`，0 = 关闭 |

**`WAIT_LOG_INTERVAL`** —— 输入目录消失时，程序每 `WAIT_LOG_INTERVAL` 秒打一条
`仍在等待输入目录（已等待 N 秒）`。

这条日志的意义不只是给人看：**外部看门狗靠「有没有新日志」判断进程死活**。
如果没有这个心跳，等待期间完全静默，看门狗会误判成卡死并反复重启容器——
而重启根本解决不了挂载问题，只会让故障变成重启风暴。

**`GC_EVERY`** —— 只是回收 Python 侧的循环引用垃圾。对 torch 的常驻内存作用有限，
压内存还是靠定期重启容器（§11）。

### 4.7 证据相关

| 变量 | 默认 | 说明 |
|---|---|---|
| `EVIDENCE_DIR` | `/data/evidence` | 容器内路径，一般不改 |
| `EVIDENCE_UID` | 1000 | 证据目录/文件的属主 UID |
| `EVIDENCE_GID` | 1000 | 属主 GID |

改成宿主上你的用户 ID 即可（`id -u` / `id -g`）。容器启动时会 chown，
所以宿主上不需要手动处理权限。

---

## 5. 时间与频率

### 4 个时间参数的分工

| 参数 | 管什么 | 典型值 |
|---|---|---|
| `POLL_INTERVAL` | 多久看一眼 | 30 秒 |
| `MIN_AGE_SEC` | 文件要静置多久才算写完 | 60 秒 |
| `FULL_SCAN_HOURS` | 多久做一次全量兜底扫描 | 24 小时 |
| `DATE_WINDOW` | 往前看几个日期目录 | 3 天 |

### 一条录音从产生到出结果，要多久

```
录音写入完成
   │
   │ ← 等待 MIN_AGE_SEC（文件静置）
   ▼
进入候选
   │
   │ ← 等待最多一个 POLL_INTERVAL（下一轮扫描）
   ▼
被扫描到 → 转码（1~3 秒）→ 推理（RTF × 时长）→ 落盘
```

**总延迟 ≈ `MIN_AGE_SEC` + 1 个 `POLL_INTERVAL` + 处理时间**

默认配置下：60 秒 + 30 秒 + 几秒 ≈ **90 秒到 2 分钟**。

### 三种典型配置

| 目标 | 配置 | 总延迟 | 代价 |
|---|---|---|---|
| **实时性优先** | `MIN_AGE_SEC=30` `POLL_INTERVAL=10` | 约 40～50 秒 | 可能读到还在写的文件（靠 size 复核兜底）；CIFS stat 频率上升 |
| **平衡（默认）** | `MIN_AGE_SEC=60` `POLL_INTERVAL=30` | 约 90～120 秒 | — |
| **稳定性优先** | `MIN_AGE_SEC=300` `POLL_INTERVAL=60` | 约 6 分钟 | 延迟大，但几乎不可能读到半截文件 |

> 这两个参数**不要同时调大**。总延迟是叠加的：`MIN_AGE_SEC=3600` + `POLL_INTERVAL=3600`
> 时，最坏情况是「文件写完 2 小时后才被处理」。如果想让文件静置 1 小时，
> 保持 `POLL_INTERVAL=300` 就够，总延迟 1 小时 5 分左右。

### 一天的时间线（默认配置）

```
00:00 ────────────────────────────────────────────────
      │ 每 30 秒：扫描一次（有活就干完再睡）
      │ 每次扫描：只 stat 最近 3 天的编号目录（约 1 千次）
      │
05:00 │ [若配了定时重启] 容器重启 → 全量扫描一次 → 快照重建
      │    模型加载约 30 秒，期间不扫描
      │
      │ 每 24 小时：增量模式自己也会触发一次全量兜底
24:00 ────────────────────────────────────────────────
```

---

## 6. 部署

### 6.1 从源码构建（推荐用于开发、需要改代码时）

```bash
git clone <仓库地址> asr-project
cd asr-project

cp docker/.env.example docker/.env      # 默认值即可跑，路径都在项目内
bash scripts/init-dirs.sh               # 建 data/{in,out,work,evidence}
docker compose -f docker/docker-compose.yml build
bash scripts/preflight.sh               # 上线前自检
docker compose -f docker/docker-compose.yml up -d
docker logs -f asr-transcribe
```

构建约 3.2GB（大头是 torch CPU 版）。首次构建要下载依赖，十几分钟；之后改代码
重建只重跑 `COPY app` 那一层，几秒完成。

**首次启动会下载约 2.3GB 模型**，日志停在「加载模型」是正常的。

### 6.2 从 GHCR 拉取（推荐用于生产部署）

```bash
docker pull ghcr.io/qia4849/asr-transcribe:latest
```

或者锁 digest（版本完全固定，tag 被覆盖也不受影响）：

```bash
# 1. 查当前 digest
docker inspect ghcr.io/qia4849/asr-transcribe:latest --format '{{index .RepoDigests 0}}'
# 输出形如 ghcr.io/qia4849/asr-transcribe@sha256:26a5bc50fe9d...

# 2. 用 digest 拉取（把上一行 @ 后面整段填进来）
docker pull ghcr.io/qia4849/asr-transcribe@sha256:<digest>
```

**用镜像直接跑（不依赖 compose 文件）：**

```bash
mkdir -p /opt/asr/{models,work,out,evidence}

docker run -d --name asr-transcribe \
  --restart=unless-stopped \
  --log-opt max-size=10m --log-opt max-file=3 \
  -v /path/to/recordings:/data/in:ro \
  -v /opt/asr/out:/data/out \
  -v /opt/asr/work:/data/work \
  -v /opt/asr/models:/models \
  -v /opt/asr/evidence:/data/evidence \
  -e IN_DIR=/data/in -e OUT_DIR=/data/out \
  -e WORK_DIR=/data/work -e MODEL_DIR=/models \
  -e EVIDENCE_DIR=/data/evidence \
  -e SCAN_MODE=incremental -e MAX_DURATION=1800 \
  -e NUM_THREADS=4 -e POLL_INTERVAL=30 \
  -e TZ=Asia/Shanghai \
  ghcr.io/qia4849/asr-transcribe:latest
```

> **`--log-opt` 别省**：json-file 驱动默认**无上限**，跑几个月日志能把盘写满。

**要改路径又不想用 compose 的话**，直接用 `-v` 指定宿主路径即可，容器内路径固定不变。

### 6.3 离线部署

目标机器没有外网时，用 `save` / `load` 带过去：

```bash
# 有网机器
docker save ghcr.io/qia4849/asr-transcribe:latest | gzip -1 > asr.tar.gz

# 目标机器
gunzip -c asr.tar.gz | docker load
```

3.16GB 的镜像压缩后约 690MB（层本身已压缩过，gzip 只再压一点）。

模型也要一起带：把 `models/` 目录打包过去。否则首次启动会尝试联网下载并失败。

### 6.4 systemd 托管

```bash
bash scripts/install-systemd.sh            # 默认 direct 模式
systemctl status asr-worker
```

安装脚本会自动把项目路径、输入目录、当前用户名、docker 路径、容器名填进模板，
换机器不用改 unit 文件。

**两种模式：**

| 模式 | 适用 | 行为 |
|---|---|---|
| `direct`（默认） | 原生 Linux Docker，能直接挂载录音目录 | 只装常驻 worker，不装同步定时器 |
| `sync` | Docker Desktop 等挂不了网络盘的情况 | 额外装一个每 5 分钟同步的定时器 |

```bash
MODE=sync bash scripts/install-systemd.sh
```

**装完会有哪些 unit：**

| 单元 | 什么时候装 | 作用 |
|---|---|---|
| `asr-worker.service` | 总是 | 开机 `docker compose up -d`；`systemctl stop` 时 `compose down` |
| `asr-restart.timer` + `.service` | `WITH_RESTART=1`（默认） | 每天定时重启容器，释放内存 |
| `asr-sync.timer` + `.service` | `MODE=sync` | 每 5 分钟把远端录音同步到本地 |

**定时重启的时段可调：**

```bash
RESTART_AT=04:30 bash scripts/install-systemd.sh   # 改到 04:30
WITH_RESTART=0 bash scripts/install-systemd.sh     # 不要定时重启
```

容器名默认从 `docker-compose.yml` 的 `container_name` 读取，改了 compose 不用改脚本。
docker 路径用 `command -v docker` 的结果，装在不同位置也能正确工作。

> 注意：`asr-worker.service` 是 `Type=oneshot` + `RemainAfterExit=yes`，它**不监控容器**。
> 容器挂了（OOM、崩溃）它仍然显示 `active`，真正的自愈靠 `restart: unless-stopped`。
> 详见 §11 开头。

### 6.5 首次启动检查清单

- [ ] `bash scripts/init-dirs.sh` 无报错，五个路径都指向预期位置
- [ ] `bash scripts/preflight.sh` 全绿，特别是「容器可见性」那一项
- [ ] 输入目录里有符合命名规则的 wav
- [ ] `docker logs` 里出现 `开始监听 /data/in | 轮询 30s | 扫描 incremental`
- [ ] 出现 `L3 全量扫描：N 个目录 / M 个文件`
- [ ] 过几分钟能看到 `[完成] xxx | 音频 12.8s | 7 字 | 1 人`
- [ ] 输出目录里出现了对应的 `.txt`

---

## 7. 四种运行模式

### 模式一：常驻（生产默认）

```ini
RUN_ONCE=0
DATE_WINDOW=3
```

一直跑，发现新录音就处理。配合 `restart: unless-stopped` 和可选的定时重启（§11）。

### 模式二：补历史区间

```ini
FROM_DATE=20250101
TO_DATE=20251231
RUN_ONCE=1
```

跑完整个区间自动退出（`RUN_ONCE=1` 的语义是「本轮没有待处理任务就退出」，
而区间模式下第一轮就能取到全部候选，所以等价于「这个区间做完就退出」）。

**并行补多段时：** 每个容器独立 `WORK_HOST`，区间不重叠。

```bash
docker run ... -e WORK_DIR=/data/work-a -e FROM_DATE=20250101 -e TO_DATE=20250630 -e RUN_ONCE=1
docker run ... -e WORK_DIR=/data/work-b -e FROM_DATE=20250701 -e TO_DATE=20251231 -e RUN_ONCE=1
```

### 模式三：单日重跑

```ini
ONLY_DATE=20260101
RUN_ONCE=1
```

注意：**已 `DONE` 且文件大小未变的记录不会被重跑。** 想强制重做，先清库：

```sql
-- 只清这一天的记录
DELETE FROM tasks WHERE key LIKE '20260101/%';
```

### 模式四：只跑一轮就退出（测试）

```ini
RUN_ONCE=1
MIN_AGE_SEC=0
DATE_WINDOW=1
```

配合项目内的 `data/in` 放几个样本，几秒到几十秒就能跑完，适合验证配置改动。

---

## 8. 任务状态机与幂等

### 状态

```
                  ┌──────────┐
     新发现 ──────→│ PENDING  │
                  └────┬─────┘
                       │ 开始处理
                  ┌────▼─────┐
                  │ RUNNING  │
                  └────┬─────┘
             成功 ┌────┴────┐ 异常
                 ▼         ▼
            ┌────────┐  ┌────────┐
            │  DONE  │  │ FAILED │
            └────────┘  └───┬────┘
                            │ attempts < MAX_RETRY
                            └──→ 下一轮重新进候选
                                 attempts ≥ MAX_RETRY
                            ──→ 放弃 + 写证据
```

### 什么情况会重跑

| 情况 | 会重跑吗 | 机制 |
|---|---|---|
| 已 `DONE`，文件大小没变 | 否 | `should_process` 比对 size |
| 已 `DONE`，文件大小变了 | **是** | size 不一致 → 视为内容更新 |
| 已 `DONE`，但输出 txt 被删了 | **是** | 下一轮全量扫描时发现输出缺失 |
| `PENDING` | 是 | 直接进候选 |
| `FAILED` 且 `attempts < MAX_RETRY` | 是 | 任务表主动交出来 |
| `FAILED` 且 `attempts ≥ MAX_RETRY` | **否** | 已放弃，需手动重置 |
| `RUNNING`（进程被打断留下的） | **否** | 见下方说明 |

### 三个容易踩的点

**① `RUNNING` 不会自动回收**

进程被 `SIGKILL`（`docker kill`、OOM）打断时，那条记录会永久停在 `RUNNING`。
之后既不会被重试，也不会被扫描发现。

手动修复：

```sql
UPDATE tasks SET status='PENDING', attempts=0 WHERE status='RUNNING';
```

**② 输出缺失只在全量扫描时才发现**

增量模式平时不检查「已 DONE 的文件输出还在不在」。所以删了 txt 之后，要等到
下一次全量扫描（进程重启，或 `FULL_SCAN_HOURS` 到期）才会补回来。

**③ `attempts` 达到上限后，改配置也不会自动重试**

比如之前因为 `ffprobe` 超时失败 3 次被放弃，后来把超时调宽了，这些记录仍然不会重跑。
必须清 `attempts`：

```sql
UPDATE tasks SET status='PENDING', attempts=0 WHERE status='FAILED';
```

### 转写期间的二次校验

哪怕 `MIN_AGE_SEC` 已经放过了，程序在转写完成、写输出**之前**还会再 stat 一次文件：

- 大小和开始时一致 → 写输出，标 `DONE`
- 大小变了 → **不写输出**，标 `PENDING` 延后，下一轮重来

这一步保证「标 `DONE` 的文件一定是转写期间没有变化的」，不会出现「转了前 16 秒就当成
全部」的半截结果。

日志里的表现：

```
[延后] 转写期间文件仍在增长: 20260101/000/x.wav (16044 -> 24044)
```

正常现象，说明机制在工作。

---

## 9. 输出规范

### 路径映射

**只替换扩展名，其他一个字符都不改。**

```
输入  <IN>/20260101/000/20260101120000000--13800138000-Out-000.wav
输出  <OUT>/20260101/000/20260101120000000--13800138000-Out-000.txt
```

目录层级由程序按需创建。

### 编码与写入

- UTF-8 无 BOM
- 换行符 `\n`
- **原子写入**：先写 `<name>.txt.tmp` → `fsync` → `rename`。下游任何时刻读到的都是完整文件
- 文件权限 `0644`

### 内容格式

关闭说话人分离（`SPK_MODEL=` 留空）→ 纯文本：

```
您好，您拨打的电话正在通话中，请稍后再拨。
```

开启说话人分离（默认 `cam++`）→ 对话稿：

```
【00:12】A：喂，您好，我这边是售后客服，想确认一下昨天的订单。
【00:23】B：好的，你说。
【00:28】A：订单号是 20260101 那一单，地址需要改一下。
```

规则：

- 时间戳 `【mm:ss】`，超过一小时自动变成 `【h:mm:ss】`
- 角色按**首次开口顺序**编号 `A`/`B`/`C`…，超过 26 人用 `S<id>`
- **A 不是「坐席」**，只是「本条录音里第一个说话的人」。不同录音之间的 A 毫无关系
- 同一人连续发言、且间隔 ≤ 2 秒，合并成一行（否则一句完整的话会被拆成七八行）

### 空结果

以下情况输出 **0 字节文件**（不是不写）：

- 音频时长 < `MIN_DURATION`
- 音频时长 > `MAX_DURATION`（且不是 0）
- 没人说话（纯静音、彩铃、纯音乐）
- 只有 WAV 头、没有实际数据

**为什么坚持写空文件**：下游按「输入有几个 wav，输出就该有几个 txt」来核对完整性。
不写会让下游误以为漏处理了。

### 已知的输出质量问题

| 现象 | 原因 | 能否改善 |
|---|---|---|
| 开头多出「我爸爸爸爸」之类的碎片 | 模型对开头噪声的幻觉 | 换模型或加 VAD 阈值，效果有限 |
| 彩铃/音乐段被转成歌词 | 音乐被当成人声 | 无解，只能靠下游过滤 |
| 「dialed」听成「died」 | 8kHz 电话带宽不足 | 无解（受限于源音频） |
| 语气词、重复词较多 | 电话口语本身如此 | 属正常 |

---

## 10. 失败处理与证据

### 失败发生在哪几个环节

| 环节 | 典型异常 |
|---|---|
| `ffprobe` 探时长 | 超时（网络盘卡顿）、无法解析、时长字段非数字 |
| `ffmpeg` 转码 | 非零退出、文件损坏 |
| 模型推理 | 内存不足、输入格式异常、模型内部错误 |
| 写输出 | 磁盘满、权限不足 |

**任何环节失败都不会写输出文件**，所以不会留下半截 txt 被下游误读。

### 重试

- 每次尝试 `attempts + 1`
- `attempts < MAX_RETRY`（默认 3）→ 下一轮自动重试
- `attempts ≥ MAX_RETRY` → 放弃，状态留在 `FAILED`，错误信息存前 500 字

### 证据文件

达到上限的那一刻，把完整现场写到 `EVIDENCE_DIR_HOST`：

```
<证据目录>/20260101/000/20260101120000000--13800138000-Out-000.txt
```

内容：

```
时间      2026-01-01 12:05:30
源文件    20260101/000/20260101120000000--13800138000-Out-000.wav
文件大小  12,345,678 字节
重试次数  3
错误      RuntimeError: ffprobe 无法解析 xxx: Invalid data found when processing input

---- traceback ----
Traceback (most recent call last):
  File "/app/app/main.py", line 131, in process
    duration = probe_duration(task.path)
  ...
```

带完整 traceback，能直接看出是文件坏了、超时了、还是模型报错。

**只写一次**——达到上限的那次。之后重新跑也不会再写（除非手动清零 `attempts` 后再次失败到上限）。

### 补跑已放弃的记录

```sql
-- 1. 清零（在容器里执行）
UPDATE tasks SET status='PENDING', attempts=0 WHERE status='FAILED';

-- 2. 或者只清某一天
UPDATE tasks SET status='PENDING', attempts=0
WHERE status='FAILED' AND key LIKE '20260101/%';
```

清零后下一轮就会重新进入候选，不需要重启容器（`retry_candidates` 每轮都查）。

---

## 11. 运维

### 日志

```bash
docker logs -f asr-transcribe           # 实时
docker logs --since 30m asr-transcribe  # 最近 30 分钟
docker logs --tail 100 asr-transcribe   # 最后 100 行
```

compose 里已经配了 `max-size=10m` / `max-file=3`，最多占 30MB，按量估算能回溯几千条。

**正常日志长这样：**

```
[INFO] 配置 in=/data/in out=/data/out device=cpu threads=4 窗口=3天 最小文件年龄=60s 扫描=incremental
[INFO] 系统时间 2026-01-01T12:00:00+08:00（时区 CST）
[INFO] 上次扫到 20260101，本次从该日续扫
[INFO] 开始监听 /data/in | 轮询 30s | 扫描 incremental | 全量兜底 24h | 窗口 3 天
[INFO] L3 全量扫描：12 个目录 / 1024 个文件，快照已重建
[INFO] 本轮待处理 3 条 / 20260101 起共 30 条
[INFO] [开始] 20260101/000/x.wav | 音频 12.8s | 0.1 MB
[INFO] [完成] 20260101/000/x.wav | 音频 12.8s | 27 字 | 1 人 | 耗时 1.5s
[INFO] 无待处理任务（20260101 起共 0 条），30s 后再扫
```

### 怎么判断它活着且在干活

| 信号 | 含义 |
|---|---|
| 每 `POLL_INTERVAL` 秒一条 `无待处理任务` | 空闲，正常 |
| 出现 `本轮待处理 N 条` + `[完成]` | 在干活 |
| 长时间没有 `[完成]` 但有 `[开始]` | 正在处理长录音，正常 |
| `仍在等待输入目录（已等待 N 秒）` | 输入不可见，等挂载恢复 |

### 定时重启（可选，长期运行建议）

用 `install-systemd.sh` 时会自动装上，不需要手写：

```bash
RESTART_AT=05:00 bash scripts/install-systemd.sh   # 默认就是 05:00
WITH_RESTART=0 bash scripts/install-systemd.sh     # 不要定时重启
```

手工装的话是两个 unit 文件——**timer 类型单元没有 `ExecStart`，只能激活另一个 unit**，
所以必须拆成两个：

`/etc/systemd/system/asr-restart.service`

```ini
[Unit]
Description=重启 ASR 转写容器，释放长跑累积的内存
Requires=docker.service
After=docker.service

[Service]
Type=oneshot
ExecStart=/usr/bin/docker restart asr-transcribe
TimeoutStartSec=300
```

`/etc/systemd/system/asr-restart.timer`

```ini
[Unit]
Description=每天 05:00 重启 ASR 转写容器

[Timer]
OnCalendar=*-*-* 05:00:00
Persistent=true
AccuracySec=1min

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now asr-restart.timer
systemctl list-timers asr-restart.timer        # 确认 NEXT
```

#### 字段为什么这么写

| 字段 | 作用 | 不写会怎样 |
|---|---|---|
| `Type=oneshot` | 「跑一次就完」，进程退出算正常结束 | 用默认的 `simple` 会认为「服务挂了」，状态变 failed |
| `Requires=` + `After=docker.service` | docker 没起来就不执行、且排在 docker 之后 | `Persistent` 在开机补跑时会撞上 docker 还没初始化，报 `Cannot connect to the Docker daemon` |
| `ExecStart` 用绝对路径 | systemd 不读 `PATH`、不经过 shell | 写 `docker` 会 `No such file or directory`；管道和重定向也不生效 |
| `TimeoutStartSec=300` | oneshot 的启动超时 | 默认 90 秒，而 `docker restart` 要等容器优雅停止（`stop_grace_period` 180 秒），会被判超时 |
| service **不写** `[Install]` | 它只该被 timer 触发，不该开机自启 | 写了 `WantedBy=multi-user.target` 会开机就执行一次 |
| `OnCalendar=*-*-* 05:00:00` | 日历表达式，用**系统本地时区** | — |
| `Persistent=true` | 记住上次触发时间（stamp 在 `/var/lib/systemd/timers/`），错过就开机补一次 | 关机错过的那次直接丢失 |
| `AccuracySec=1min` | 允许前后 1 分钟内浮动，便于合并唤醒 | 默认值就是 1min，写出来只是明确意图 |
| timer 的 `WantedBy=timers.target` | 让 `systemctl enable` 能生效 | 缺了会报「Unit file does not exist」无法 enable |

**几个容易踩的点：**

- 改了 unit 文件必须 `systemctl daemon-reload`，否则 systemd 还在用旧的内存副本
- 改完 timer 要 `restart` 而不是只 `reload`，让它重新计算下次触发时间
- `enable --now` **不会**补跑今天已过的时刻（首次启用时 stamp 以当前时间为基准），
  所以下午装好不会立刻重启一次
- 想立刻验证：`systemctl start asr-restart.service`（会真的重启容器，挑空闲时段做）
- 查看执行记录：`journalctl -u asr-restart.service -n 20`

**必须用 `docker restart`，不能用 `kill` / `stop`。**

`restart: unless-stopped` 的语义是「除非手动停过，否则自动拉起」——`kill` 和 `stop`
都被算作手动停止，容器会一直躺着。`restart` 是 stop+start 的原子操作，立刻回来。

重启的好处：释放长跑可能累积的内存、顺带触发一次全量扫描做一致性校验。
代价：模型冷启动 30 秒～2 分钟，这段时间不扫描（新文件只是晚处理，不会丢）。

**不想用 systemd 的话，cron 也能做：**

```bash
sudo tee /etc/cron.d/asr-restart > /dev/null <<'EOF'
SHELL=/bin/sh
PATH=/usr/bin:/bin:/usr/local/bin

0 5 * * * root /usr/bin/docker restart asr-transcribe >> /var/log/asr-restart.log 2>&1
EOF
sudo chmod 644 /etc/cron.d/asr-restart
```

差别在可观测性和可靠性：cron 看不到下次执行时间、日志要自己管大小、关机错过后不会补跑。

### 看门狗（可选）

Docker 的 restart 策略只能覆盖「进程退出了」，**覆盖不了「进程活着但卡死」**。卡死时
`docker ps` 显示 `Up` 正常，restart 策略完全不触发。

判断依据只能是「有没有新日志」：

```bash
# 超过 20 分钟没有任何日志输出 → 重启
if [ -z "$(docker logs --since 20m asr-transcribe 2>&1)" ]; then
    docker restart asr-transcribe
fi
```

**阈值怎么定**：要大于「最长单文件处理时间」。`MAX_DURATION=1800` 时，单条最长可能
跑十几分钟（取决于 RTF），所以 20 分钟是比较安全的起点。

**不要设得太短**（比如 5 分钟）：模型冷启动期间没有应用日志，会被误判成卡死，
导致反复重启。

### 磁盘与内存

```bash
df -h                          # 输出盘、work 盘
docker stats --no-stream       # 容器 CPU / 内存
free -h
```

需要关注的：

- **输出盘**：纯文本，2.9 万个文件约 84MB。一年也长不了多少，基本不用担心
- **work 盘**：`tasks.db` 几十 KB 到几 MB；`_current.wav` 单条最大 `MAX_DURATION × 32KB/s`
  （30 分钟 ≈ 58MB），正常情况处理完即删
- **内存**：常驻约 3.3GB（模型），单条峰值取决于音频长度

### 心跳与卡死的关系

应用在输入目录不可见时每 `WAIT_LOG_INTERVAL` 秒打一条心跳，这是为了让看门狗能区分
「在等外部恢复」和「真的卡死」。**如果没有这条心跳，网络盘掉线会被看门狗误判成卡死**，
重启后还是看不到盘，于是反复重启——一个只需等待的故障被放大成重启风暴。

---

## 12. 性能与容量

### 实测基准

测试条件：8 核 CPU、4 线程、说话人分离开启（`cam++`）、CPU 推理。

| 指标 | 数值 |
|---|---|
| 单文件耗时 | 1.8 ~ 2.0 秒（10 秒左右的短录音） |
| RTF | 0.02 ~ 0.05（提示音类短音频），0.1 左右（真人对话） |
| 吞吐 | 约 2,000 条/小时/容器 |
| 常驻内存 | 约 3.3 GB |
| 镜像大小 | 3.16 GB |
| 模型体积 | 2.3 GB |
| 冷启动（加载模型） | 30 秒 ~ 2 分钟 |

**RTF** = 处理耗时 / 音频时长。RTF 0.05 意味着 1 小时音频用 3 分钟转完。

### 容量估算

```
总耗时 ≈ 总音频时长 × RTF ÷ 并行容器数
```

例子：10 万条录音、平均 40 秒 → 约 1,111 小时音频

- 单容器：1111 × 0.08 ≈ 89 小时（3.7 天）
- 双容器：约 45 小时

**条数不是瓶颈，音频总时长才是。** 同样是 1 万条，10 秒的和 5 分钟的工作量差 30 倍。

### 硬件建议

| 规模 | 配置 |
|---|---|
| 每天几百条 | 4 核 / 8GB / 100GB 盘 |
| 每天几千条 | 8 核 / 16GB / 200GB 盘 |
| 补 10 万条历史 | 8～16 核 / 16GB，双容器并行，跑 2～4 天 |

**关闭说话人分离能提速约 6 倍**，如果不需要区分谁在说，这是最划算的优化。

**GPU**：`DEVICE=cuda` 受限于镜像（当前是 CPU 版 torch），需要自己改 Dockerfile
换 CUDA 版基础镜像。

---

## 13. 排错手册

按症状查。

### 容器起来了，但一直「无待处理任务」，可输入目录明明有文件

按顺序排查：

1. **容器里能看到文件吗**
   ```bash
   docker exec asr-transcribe ls /data/in | head
   ```
   空的 → 挂载问题。Docker Desktop 不支持 bind mount 网络驱动器，换原生 Linux
   或改用 `sync-in.sh`。

2. **文件名合规吗**
   ```bash
   docker logs asr-transcribe | grep 文件名不符合规则 | head
   ```
   有输出 → 文件名不匹配规则，改名或放弃这些文件。

3. **文件静置够久吗**
   `MIN_AGE_SEC`（默认 60 秒）内刚写入的文件不会进候选。

4. **日期目录在窗口内吗**
   `DATE_WINDOW=3` 只看最近 3 天。历史数据要用 `FROM_DATE`/`TO_DATE`。

5. **任务库里已经是 DONE 了**
   ```bash
   # 看这条在库里的状态
   docker exec asr-transcribe python -c "
   import sqlite3
   c = sqlite3.connect('/data/work/tasks.db')
   for r in c.execute('SELECT status, size FROM tasks LIMIT 5'): print(r)
   "
   ```

### 日志刷满「文件名不符合规则」

每个扫描周期（默认 30 秒）都会重复打。如果目录里有几十个不合规文件，日志会被冲掉。

处理：把文件改名成合规格式，或者接受这个噪音（30MB 上限，轮替掉不影响功能）。

### 卡在「加载模型」很久

首次启动在下载 2.3GB 模型，看 `docker logs -f` 有进度。网络慢的话可能要十几分钟。

如果一直失败 → 离线部署（§6.3），把模型目录一起带过去。

### 报 `Device or resource busy`

文件正被别的进程独占打开。通常是录音端还没关文件。程序会记为失败并重试，
最多 3 次。如果某条因此被放弃，等文件释放后用 §10 的方法清零重试。

### 某条录音转出来明显短于实际时长

看日志有没有 `[延后] 转写期间文件仍在增长`。有 → 机制在工作，会重试。
一条都没有但结果仍然偏短 → 说明写入方不更新 mtime，`MIN_AGE_SEC` 失效，
且文件没有被独占锁定。这种组合很少见，但一旦出现，需要在写入侧解决。

### 输出目录里的文件删不掉（Permission denied）

文件属主是 `root`，父目录也是 `root` 的 `0755`。删除取决于**父目录**写权限。

```bash
sudo chown -R 1000:1000 /path/to/out/20260101
```

### 磁盘满了

输出目录在根分区时容易踩到。`write_text_atomic` 会抛 `OSError`，该条被记为失败。

清盘后记得清零 `attempts`（§10），否则那批失败不会自动重跑。

### 容器反复重启

可能原因：

1. **模型加载失败**（`/models` 没挂上、模型文件损坏）→ 容器一直启动失败 → 反复被拉起
   ```bash
   docker logs --tail 50 asr-transcribe
   ```
2. **看门狗阈值太短** → 冷启动期间没日志，被误判成卡死
3. **OOM** → `docker inspect` 看 `State.OOMKilled`

### 想确认增量扫描真的在省 IO

```bash
# 稳态下应该每隔 POLL_INTERVAL 出现一次「共 0 条」
docker logs asr-transcribe | grep 无待处理 | tail -3

# 对比：先看一次全量扫描的目录/文件数
docker logs asr-transcribe | grep "L3 全量扫描"
```

---

## 14. 升级与回滚

### 升级镜像

```bash
# 1. 备份当前镜像标签
docker tag ghcr.io/qia4849/asr-transcribe:latest ghcr.io/qia4849/asr-transcribe:backup-$(date +%Y%m%d)

# 2. 拉新版
docker pull ghcr.io/qia4849/asr-transcribe:latest

# 3. 重建容器（会中断当前任务，正在处理的那条会重新排队）
docker compose -f docker/docker-compose.yml up -d --force-recreate

# 4. 确认
docker logs --tail 20 asr-transcribe
```

**升级不会重跑已完成的任务**：`tasks.db` 里 `DONE` 且 size 未变的记录会被跳过。
新代码只影响「以后怎么找文件」和「以后怎么写日志」。

### 回滚

```bash
docker tag ghcr.io/qia4849/asr-transcribe:backup-20260101 ghcr.io/qia4849/asr-transcribe:latest
docker compose -f docker/docker-compose.yml up -d --force-recreate
```

### 备份

只需要备份一个目录：

```bash
cp -a /path/to/work/tasks.db /backup/tasks-$(date +%Y%m%d).db
```

输出目录和输入目录都是「可重建/可再生成」的，`tasks.db` 才是唯一的状态。
丢了也能跑，只是会把当前窗口内的文件重转一遍。

### 版本兼容性

`tasks.db` 的表结构在历次版本中保持稳定（`tasks` + `meta`）。跨版本升级不需要迁移。
如果哪天表结构变了，会在提交说明里明确写出迁移方法。

---

## 15. FAQ

**Q：能同时处理多个输入目录吗？**

不能，一个容器一个 `IN_DIR`。多目录请起多个容器（各自独立的 `WORK_HOST`）。

**Q：能处理 mp3 / amr 吗？**

当前只扫 `.wav`。其他格式需要先转码，或者改 `scanner.py` 里的扩展名过滤。

**Q：说话人 A 和 B 能对应到具体的人吗？**

不能。A/B/C 只是「本条录音里第几个开口的人」，跨录音无关联。要做声纹识别得另外建库。

**Q：能识别方言 / 英文吗？**

`paraformer-zh` 是中文模型。英文能识别一部分，但 8kHz 带宽下质量很差
（`dialed` 会变成 `died`）。方言看具体口音，粤语等效果明显下降。

**Q：输出能加时间戳对齐到毫秒吗？**

格式是 `【mm:ss】`，秒级。要毫秒级需要改 `writer.fmt_time`。

**Q：为什么不直接输出 JSON？**

设计目标之一是「输出必须和源文件一一对应、文件名只换扩展名」。加伴生文件会破坏
这个约定。需要结构化数据的话，下游自己解析对话稿即可。

**Q：能实时监听新文件吗？**

当前是轮询（`POLL_INTERVAL`），不是 `inotify`。30 秒的间隔对绝大多数场景够用。
真要秒级，把 `POLL_INTERVAL` 调到 5～10，代价是扫描频率上升。

**Q：补历史要多久？**

看音频总时长，不看条数。10 万条平均 40 秒 ≈ 1111 小时音频，单容器约 89 小时。
先算一下再决定要不要开双容器。

**Q：能删掉部分输出重跑吗？**

直接删 txt 不会立刻重跑（增量模式看不见）。要么重启容器触发全量扫描，
要么清掉 `tasks.db` 里对应记录。两者都会重跑那一条，不影响其他。

**Q：`_current.wav` 是什么？能删吗？**

是当前正在转码的临时副本，正常处理完自动删。如果进程被 `SIGKILL`（`docker kill`、
OOM）会留下，下次启动时自动清理（日志里有 `清理上次异常退出的残留`）。
手动删也可以，但别在运行中删。

---

## 附：常用命令速查

```bash
# 建目录 / 自检
bash scripts/init-dirs.sh
bash scripts/preflight.sh

# 构建 / 启动 / 重启
docker compose -f docker/docker-compose.yml build
docker compose -f docker/docker-compose.yml up -d
docker compose -f docker/docker-compose.yml up -d --force-recreate
docker restart asr-transcribe

# 看状态
docker ps --filter name=asr-transcribe
docker logs --tail 50 asr-transcribe
docker stats --no-stream asr-transcribe

# 看任务库
docker exec asr-transcribe python -c "
import sqlite3
c = sqlite3.connect('/data/work/tasks.db')
print(dict(c.execute('SELECT status, COUNT(*) FROM tasks GROUP BY status')))
"

# 补历史（临时容器）
docker run --rm -v /path/in:/data/in:ro -v /path/out:/data/out \
  -v /path/work-a:/data/work -v /path/models:/models \
  -e IN_DIR=/data/in -e OUT_DIR=/data/out -e WORK_DIR=/data/work -e MODEL_DIR=/models \
  -e FROM_DATE=20250101 -e TO_DATE=20251231 -e RUN_ONCE=1 \
  ghcr.io/qia4849/asr-transcribe:latest

# 重置失败 / 中断的任务
docker exec asr-transcribe python -c "
import sqlite3
c = sqlite3.connect('/data/work/tasks.db')
c.execute(\"UPDATE tasks SET status='PENDING', attempts=0 WHERE status IN ('FAILED','RUNNING')\")
c.commit()
print('done')
"
```
