"""主循环：扫描 -> 排序 -> 逐条处理 -> 落盘。

单进程串行，模型常驻。顺序由文件名里的时间戳决定（规范化为 17 位后比较），
每轮扫描都重新排序，新到的文件会自动插到正确位置。

扫描走 IncrementalScanner 的三层策略；任务表负责最终裁决（幂等 + 重试）。
"""

import gc
import logging
import os
import signal
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import Config
from .engine.funasr_engine import FunASREngine
from .evidence import write_evidence
from .preprocess import probe_duration, to_asr_wav
from .scanner import IncrementalScanner, Task, task_from_rel
from .store import Store
from .writer import format_dialogue, write_text_atomic

log = logging.getLogger("asr")
_stop = False


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        stream=sys.stdout,
    )


def _handle_stop(signum, frame) -> None:
    global _stop
    _stop = True
    log.info("收到信号 %s，当前任务结束后退出", signum)


def _sleep(seconds: int) -> None:
    """分片睡眠，收到退出信号能立刻响应。"""
    for _ in range(seconds):
        if _stop:
            return
        time.sleep(1)


def _cleanup_stale(work_dir: Path) -> None:
    """回收上次被 SIGKILL 打死留下的临时文件（finally 在 SIGKILL 下不执行）。"""
    try:
        stale = list(work_dir.glob("_current*.wav"))
    except OSError:
        return
    for path in stale:
        try:
            size = path.stat().st_size
            path.unlink()
            log.warning("清理上次异常退出的残留: %s（%.1f MB）", path.name, size / 1048576)
        except OSError as exc:
            log.warning("清理 %s 失败: %s", path, exc)


def _time_check(store: Store) -> None:
    """启动时做一次时间自检。时区或时钟跑偏，后面全靠它判断扫描窗口。"""
    now = datetime.now().astimezone()
    log.info("系统时间 %s（时区 %s）", now.isoformat(timespec="seconds"), now.tzname())

    last = store.get_meta("last_scan_date")
    today = date.today().strftime("%Y%m%d")
    if not last:
        log.info("无历史扫描水位，本轮按默认窗口计算")
        return
    if last > today:
        log.warning("last_scan_date=%s 晚于系统日期 %s，系统时间可能被改过", last, today)
    else:
        log.info("上次扫到 %s，本次从该日续扫", last)


def _prepare_evidence(cfg: Config) -> None:
    """准备失败证据目录。容器以 root 建目录，这里顺手改成普通用户所有。"""
    if not cfg.evidence_dir:
        log.info("未配置失败证据目录（EVIDENCE_DIR 为空），放弃时仅记日志")
        return
    root = Path(cfg.evidence_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
        os.chown(root, cfg.evidence_uid, cfg.evidence_gid)
    except OSError as exc:
        log.warning("准备失败证据目录出错 %s: %s", root, exc)
        return
    log.info("失败证据目录 %s（属主 %d:%d）", root, cfg.evidence_uid, cfg.evidence_gid)


def _abandon(cfg: Config, task: Task, error: str, tb: str, attempts: int) -> None:
    """重试到上限，放弃这条任务，并把失败现场存成证据文件。"""
    log.error("[放弃] %s 已重试 %d 次仍失败", task.rel, attempts)
    if not cfg.evidence_dir:
        return
    try:
        path = write_evidence(
            cfg.evidence_dir, task.rel, error, tb, attempts, task.size,
            cfg.evidence_uid, cfg.evidence_gid,
        )
    except Exception as exc:                 # 证据写不出来不能影响主循环
        log.error("写失败证据出错: %s: %s", type(exc).__name__, exc)
        return
    if path:
        log.warning("[证据] 失败日志已存: %s", path)


def process(task: Task, cfg: Config, store: Store, engine: FunASREngine) -> None:
    started = time.time()
    work_wav = Path(cfg.work_dir) / "_current.wav"

    try:
        # 先判定文件是否还在写入，再登记状态。顺序不能反，
        # 否则没写完的文件会白白消耗一次重试机会。
        current_size = task.path.stat().st_size
        if current_size != task.size:
            log.info("[延后] 文件仍在写入: %s (%d -> %d)", task.rel, task.size, current_size)
            store.mark_pending(task.key, task.rel, current_size, "文件仍在写入")
            return

        store.mark_running(task.key, task.rel, task.size)

        duration = probe_duration(task.path)
        if duration < cfg.min_duration:
            log.info("[跳过] 时长 %.2fs 过短: %s", duration, task.rel)
            write_text_atomic(Path(cfg.out_dir) / task.out_rel, "")
            store.mark_done(task.key, duration, 0, time.time() - started)
            return

        if cfg.max_duration and duration > cfg.max_duration:
            # 线路没挂断会录出几小时的空录音，喂给模型能把内存吃穿。
            # 这类文件没有对话内容，直接出空文件。
            log.info("[跳过] 时长 %.0fs 超过上限 %ds: %s", duration, cfg.max_duration, task.rel)
            write_text_atomic(Path(cfg.out_dir) / task.out_rel, "")
            store.mark_done(task.key, duration, 0, time.time() - started)
            return

        # 长文件处理期间不会有其他日志，这条是给看门狗的信号：
        # 「我开始干了」，避免把正常的长耗时误判成卡死。
        log.info("[开始] %s | 音频 %.1fs | %.1f MB", task.rel, duration, task.size / 1048576)

        to_asr_wav(task.path, work_wav)
        segments = engine.transcribe(work_wav)

        # 转写期间文件可能还在增长（通话没挂断）。此时标 DONE 会造成永久丢数据：
        # 追加内容不改变父目录 mtime，增量扫描再也看不见这段文件变大，
        # should_process 也会因为 size 相等判定「已完成」。
        # 所以落盘前必须复核一次，变了就延后，等录音结束再来。
        after_size = task.path.stat().st_size
        if after_size != current_size:
            log.info(
                "[延后] 转写期间文件仍在增长: %s (%d -> %d)",
                task.rel, current_size, after_size,
            )
            store.mark_pending(task.key, task.rel, after_size, "转写期间仍在写入")
            return

        plain = "".join(s.text for s in segments)
        content = format_dialogue(segments) if cfg.spk_model else plain
        write_text_atomic(Path(cfg.out_dir) / task.out_rel, content)

        elapsed = time.time() - started
        speakers = len({s.spk for s in segments}) if cfg.spk_model else 0
        store.mark_done(task.key, duration, len(plain), elapsed)
        log.info(
            "[完成] %s | 音频 %.1fs | %d 字 | %d 人 | 耗时 %.1fs",
            task.rel, duration, len(plain), speakers, elapsed,
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        tb = traceback.format_exc()
        log.error("[失败] %s | %s", task.rel, error)
        log.debug(tb)
        attempts = store.mark_failed(task.key, error)
        if attempts >= cfg.max_retry:
            _abandon(cfg, task, error, tb, attempts)
    finally:
        if work_wav.exists():
            try:
                work_wav.unlink()
            except OSError:
                pass


def _pending(tasks: list[Task], cfg: Config, store: Store) -> list[Task]:
    """挑出本轮要处理的条目。

    额外加一条保险：任务表说 DONE 但输出文件不在了（换了机器、输出目录被清过），
    就重跑一次。否则搬到新机器后，数据库里全是「已完成」，一条都不会产出。
    增量模式下这条只对「本轮扫描到的目录」生效，全量兜底时覆盖所有目录。
    """
    result: list[Task] = []
    for task in tasks:
        ok, reason = store.should_process(task.key, task.size, cfg.max_retry)
        if not ok and reason == "已完成":
            if not (Path(cfg.out_dir) / task.out_rel).exists():
                log.info("[重跑] 输出文件缺失: %s", task.rel)
                ok = True
        if ok:
            result.append(task)
    return result


def _merge_retries(pending: list[Task], cfg: Config, store: Store) -> list[Task]:
    """把任务表里还没收尾的记录补回本轮。

    增量扫描只返回「新出现的文件」，所以上次标成 PENDING（文件还在写）
    或 FAILED（未到重试上限）的条目不会再出现在扫描结果里。不在这里补，
    它们就永远轮不到。
    """
    have = {t.key for t in pending}
    extra: list[Task] = []
    for key, _size in store.retry_candidates(cfg.max_retry):
        if key in have:
            continue
        task = task_from_rel(Path(cfg.in_dir), key, cfg.min_age_sec)
        if task is None:
            # 文件此刻读不到（删了、网络盘抽了一下），或者还在写入。
            # 不消耗重试次数，下一轮还会再来问一次，所以不会永久丢。
            log.debug("重试记录对应文件当前不可读或仍在写入: %s", key)
            continue
        extra.append(task)
    if extra:
        log.info("补充 %d 条上次未完成的任务重试", len(extra))
        pending = sorted(pending + extra, key=lambda t: t.sort_key)
    return pending


MAX_CATCHUP_DAYS = 30


def _window_start(store: Store, date_window: int) -> str:
    """本轮扫描的起始日期。

    正常情况下就是「今天往前数 window-1 天」。但如果上次扫描是 5 天前
    （停机、断网、挂载掉了），只看最近 3 天就会漏掉中间两天，而且永远补不回来。
    所以取「上次扫到的日期」和「默认窗口起点」里更早的那个，把缺口补上。
    上限 MAX_CATCHUP_DAYS 天，避免数据库被删后一口气回扫几百个历史目录。
    """
    today = date.today()
    default_start = today - timedelta(days=max(date_window - 1, 0))
    start = default_start

    last = store.get_meta("last_scan_date")
    if last:
        try:
            start = min(date(int(last[:4]), int(last[4:6]), int(last[6:8])), start)
        except ValueError:
            log.warning("last_scan_date 格式异常，忽略: %r", last)

    start = max(start, today - timedelta(days=MAX_CATCHUP_DAYS))
    return min(start, today).strftime("%Y%m%d")


def run(cfg: Config) -> int:
    in_dir = Path(cfg.in_dir)
    _cleanup_stale(Path(cfg.work_dir))
    _prepare_evidence(cfg)

    store = Store(cfg.db_path)
    _time_check(store)

    if not in_dir.exists():
        # 开机时 docker 可能比 cifs 挂载先起来，这里不能直接退出——
        # 退出会触发重启循环，日志刷屏还拖慢恢复。等挂载出现再继续。
        log.warning("输入目录暂不可见: %s，等待挂载恢复", in_dir)

    engine = FunASREngine(cfg)

    scanner = IncrementalScanner(cfg.full_scan_hours * 3600)
    force_full = cfg.scan_mode == "full"
    log.info(
        "开始监听 %s | 轮询 %ds | 扫描 %s | 全量兜底 %dh | 窗口 %d 天 | GC 每 %d 条",
        in_dir, cfg.poll_interval, cfg.scan_mode,
        cfg.full_scan_hours, cfg.date_window, cfg.gc_every,
    )

    missing = not in_dir.exists()
    wait_since = time.monotonic() if missing else 0.0
    last_wait_log = wait_since
    since_gc = 0

    try:
        while not _stop:
            if not in_dir.exists():
                now = time.monotonic()
                if not missing:
                    log.warning("输入目录消失: %s，暂停处理", in_dir)
                    missing = True
                    wait_since = last_wait_log = now
                elif now - last_wait_log >= cfg.wait_log_interval:
                    # 心跳：让看门狗知道「在等外部恢复」，不是进程卡死。
                    # 没有这条，等待期间的静默会被误判成故障，反复重启。
                    waited = now - wait_since
                    if waited < 90:
                        log.warning("仍在等待输入目录: %s（已等待 %.0f 秒）", in_dir, waited)
                    else:
                        log.warning("仍在等待输入目录: %s（已等待 %.1f 分钟）", in_dir, waited / 60)
                    last_wait_log = now
                _sleep(cfg.poll_interval)
                continue

            if missing:
                log.info(
                    "输入目录已恢复: %s（中断 %.0f 秒）",
                    in_dir, time.monotonic() - wait_since,
                )
                missing = False

            start_date = _window_start(store, cfg.date_window)
            tasks = scanner.scan(
                in_dir, cfg.date_window, cfg.only_date, cfg.sort_mode,
                cfg.min_age_sec, start_date, cfg.date_from, cfg.date_to,
                force_full=force_full,
            )
            pending = _pending(tasks, cfg, store)
            pending = _merge_retries(pending, cfg, store)

            if not pending:
                log.info(
                    "无待处理任务（%s 起共 %d 条），%ds 后再扫",
                    start_date, len(tasks), cfg.poll_interval,
                )
                if cfg.run_once:
                    log.info("RUN_ONCE 且无待处理任务，退出")
                    break
                _sleep(cfg.poll_interval)
                continue

            log.info("本轮待处理 %d 条 / %s 起共 %d 条", len(pending), start_date, len(tasks))
            for task in pending:
                if _stop:
                    break
                process(task, cfg, store, engine)
                since_gc += 1
                if cfg.gc_every and since_gc >= cfg.gc_every:
                    # 只是顺手回收 Python 侧的循环引用，对 torch 的常驻内存
                    # 作用有限；真要压内存还是靠定期重启容器。
                    gc.collect()
                    since_gc = 0

            # 只在整轮扫完（且不是单日/区间补跑）时推进水位，否则会误标成"今天扫过了"
            if not cfg.only_date and not (cfg.date_from or cfg.date_to):
                store.set_meta("last_scan_date", date.today().strftime("%Y%m%d"))

            if cfg.run_once:
                log.info("RUN_ONCE 已处理完本轮，退出")
                break
            _sleep(cfg.poll_interval)
    finally:
        log.info("退出，任务统计: %s", store.stats())
        store.close()

    return 0


def main() -> int:
    _setup_logging()
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    cfg = Config.from_env()
    log.info(
        "配置 in=%s out=%s device=%s threads=%d 窗口=%d天 最小文件年龄=%ds 扫描=%s",
        cfg.in_dir, cfg.out_dir, cfg.device, cfg.num_threads,
        cfg.date_window, cfg.min_age_sec, cfg.scan_mode,
    )
    return run(cfg)


if __name__ == "__main__":
    sys.exit(main())
