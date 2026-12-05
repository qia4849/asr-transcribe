"""运行配置，全部来自环境变量，方便在 compose 里调整而不用改代码。"""

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    in_dir: str
    out_dir: str
    work_dir: str
    model_dir: str
    db_path: str
    asr_model: str
    vad_model: str
    punc_model: str
    spk_model: str
    device: str
    num_threads: int
    poll_interval: int
    skip_empty_number: bool
    max_retry: int
    min_duration: float
    max_duration: int
    min_age_sec: int
    hotwords: str
    date_window: int
    only_date: str
    date_from: str
    date_to: str
    sort_mode: str
    run_once: bool
    # 扫描策略：incremental=目录 mtime 快筛 + 文件 diff；full=每轮全量 stat
    scan_mode: str
    # 增量模式下每隔多少小时强制全量扫一次，兜底 mtime 不可靠导致的漏检
    full_scan_hours: int
    # 输入目录不可见时每隔多少秒打一条心跳日志（看门狗靠它区分「在等」和「卡死」）
    wait_log_interval: int
    # 每处理多少条做一次 gc.collect()，0=关闭
    gc_every: int
    # 失败证据目录：任务重试到上限后把失败日志写到这里，空=关闭
    evidence_dir: str
    evidence_uid: int
    evidence_gid: int

    @classmethod
    def from_env(cls) -> "Config":
        work_dir = os.getenv("WORK_DIR", "/data/work")
        return cls(
            in_dir=os.getenv("IN_DIR", "/data/in"),
            out_dir=os.getenv("OUT_DIR", "/data/out"),
            work_dir=work_dir,
            model_dir=os.getenv("MODEL_DIR", "/models"),
            db_path=os.getenv("DB_PATH", os.path.join(work_dir, "tasks.db")),
            asr_model=os.getenv("ASR_MODEL", "paraformer-zh"),
            vad_model=os.getenv("VAD_MODEL", "fsmn-vad"),
            punc_model=os.getenv("PUNC_MODEL", "ct-punc"),
            # 说话人分离模型。置空则关闭，输出退化为纯文本，速度约快 6 倍
            spk_model=os.getenv("SPK_MODEL", "cam++").strip(),
            device=os.getenv("DEVICE", "cpu"),
            num_threads=int(os.getenv("NUM_THREADS", "4")),
            poll_interval=int(os.getenv("POLL_INTERVAL", "30")),
            skip_empty_number=_env_bool("SKIP_EMPTY_NUMBER", False),
            max_retry=int(os.getenv("MAX_RETRY", "3")),
            min_duration=float(os.getenv("MIN_DURATION", "1.0")),
            # 超过这个秒数的直接跳过（0=不限）。线路没挂断会录出几小时的
            # 空录音，送进模型能把内存吃穿（实测一个 13GB 进程）。
            # 默认必须是有限值：compose 漏传时这里就是最后一道防线，
            # 曾经默认 0 导致一条 16.9 小时的录音被整段转码（1.9GB 临时文件）。
            max_duration=int(os.getenv("MAX_DURATION", "1800")),
            min_age_sec=int(os.getenv("MIN_AGE_SEC", "60")),
            hotwords=os.getenv("HOTWORDS", ""),
            date_window=int(os.getenv("DATE_WINDOW", "3")),
            only_date=os.getenv("ONLY_DATE", "").strip(),
            # 补历史用：FROM_DATE/TO_DATE 指定闭区间，优先于窗口和断点续扫
            date_from=os.getenv("FROM_DATE", "").strip(),
            date_to=os.getenv("TO_DATE", "").strip(),
            sort_mode=os.getenv("SORT_MODE", "time").strip().lower(),
            run_once=_env_bool("RUN_ONCE", False),
            scan_mode=os.getenv("SCAN_MODE", "incremental").strip().lower(),
            full_scan_hours=int(os.getenv("FULL_SCAN_HOURS", "24")),
            wait_log_interval=int(os.getenv("WAIT_LOG_INTERVAL", "60")),
            gc_every=int(os.getenv("GC_EVERY", "500")),
            evidence_dir=os.getenv("EVIDENCE_DIR", "").strip(),
            # 容器以 root 写文件，这里把证据目录和文件改成普通用户所有，
            # 免得每次都要 sudo 才能看/删
            evidence_uid=int(os.getenv("EVIDENCE_UID", "1000")),
            evidence_gid=int(os.getenv("EVIDENCE_GID", "1000")),
        )
