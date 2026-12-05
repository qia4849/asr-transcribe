"""扫描 日期/编号 两级目录，按文件名里的时间戳排出转录顺序。

样例文件名：
    20260101120000000--13800138000-Out-000.wav
    |------------17位---||--号码--|方向|分机|.扩展名

前 17 位是 年月日时分秒毫秒，天然就是转录顺序的排序键，
不需要依赖 mtime（网络盘上的 mtime 不可信）。

三层扫描（IncrementalScanner）：
    L1  只 stat 日期目录和编号目录，mtime 没变就整个目录跳过
    L2  只对变化的目录列文件名，只有没见过的文件才 stat 取大小
    L3  每隔 FULL_SCAN_HOURS 小时（以及每次进程启动）全量走一遍，
        修正 L1 可能漏掉的情况——CIFS 上目录 mtime 不保证可靠，
        L1 一旦漏了，只有 L3 能把文件捞回来。

实测（28,512 个文件 / 88 天）：全量要 28,512 次 stat，L1 只要 1,056 次，
降 27 倍；按 CIFS 每次 stat 1.5ms 估算，42.8 秒/轮 → 1.58 秒/轮。
"""

import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

DATE_DIR_RE = re.compile(r"^\d{8}$")
SEQ_DIR_RE = re.compile(r"^\d{3}$")
NAME_RE = re.compile(r"^(\d{17})--([^-]*)-(Out|In)-(\d+)\.wav$", re.IGNORECASE)


@dataclass(frozen=True)
class Task:
    key: str
    path: Path
    rel: str
    date: str
    seq: str
    stamp: str
    phone: str
    direction: str
    size: int

    @property
    def sort_key(self) -> tuple:
        # 时间戳前 8 位就是日期，17 位定长，字典序等于时间序
        return (self.stamp, self.date, self.seq)

    @property
    def out_rel(self) -> str:
        # 输出与源文件严格同名同层级，只换扩展名。这一行是硬约束。
        return str(Path(self.rel).with_suffix(".txt"))


@dataclass
class _DirSnap:
    """一个编号目录的快照：目录 mtime + 已知文件名到大小的映射。"""

    mtime_ns: int
    sizes: dict[str, int] = field(default_factory=dict)


def _list_dirs(path: Path, pattern: re.Pattern) -> list[Path]:
    try:
        with os.scandir(path) as it:
            return sorted(
                (Path(e.path) for e in it if e.is_dir() and pattern.match(e.name)),
                key=lambda p: p.name,
            )
    except OSError as exc:
        log.warning("无法读取目录 %s: %s", path, exc)
        return []


def _list_wav(path: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(path) as it:
            return sorted(
                (e for e in it if e.is_file() and e.name.lower().endswith(".wav")),
                key=lambda e: e.name,
            )
    except OSError as exc:
        log.warning("无法读取目录 %s: %s", path, exc)
        return []


def _select_dirs(
    in_dir: Path,
    date_window: int,
    only_date: str,
    since_date: str,
    date_from: str,
    date_to: str,
) -> list[Path]:
    """决定这一轮要看哪些日期目录。"""
    date_dirs = _list_dirs(in_dir, DATE_DIR_RE)

    if only_date:
        hit = [d for d in date_dirs if d.name == only_date]
        if not hit:
            log.warning("指定日期目录不存在: %s", only_date)
        return hit

    if date_from or date_to:
        # 补历史：闭区间，两头都可以不写
        low = date_from or "00000000"
        high = date_to or "99999999"
        hit = [d for d in date_dirs if low <= d.name <= high]
        log.info("区间模式 %s ~ %s，命中 %d 个日期目录", low, high, len(hit))
        return hit

    recent = date_dirs[-max(date_window, 1):]
    if since_date:
        catch_up = [d for d in date_dirs if d.name >= since_date]
        return catch_up or recent
    return recent


def task_from_rel(in_root: Path, rel: str, min_age_sec: int = 0) -> Task | None:
    """按任务表里的 rel 反查文件，用于重试历史未完成任务。

    文件不在了返回 None；min_age_sec > 0 且文件刚被写过也返回 None——
    说明它还在写入，这一轮别碰，等静置够久再重试。这里必须重新 stat，
    不能用扫描器的缓存大小（缓存对「追加写入」是瞎的）。
    """
    parts = rel.split("/")
    if len(parts) != 3:
        return None
    date_name, seq_name, name = parts
    m = NAME_RE.match(name)
    if not m:
        return None
    path = Path(in_root) / date_name / seq_name / name
    try:
        st = path.stat()
    except OSError:
        return None
    if 0 <= time.time() - st.st_mtime < min_age_sec:
        return None
    stamp, phone, direction, _seq = m.groups()
    return Task(
        key=rel,
        path=path,
        rel=rel,
        date=date_name,
        seq=seq_name,
        stamp=stamp,
        phone=phone,
        direction=direction.upper(),
        size=st.st_size,
    )


class IncrementalScanner:
    """带内存快照的三层扫描器。

    快照不落盘，进程启动时必然是空的，于是启动即触发一次 L3 全量扫描。
    每天五点重启一次，正好顺带把快照重建，不需要额外的一致性检查。
    """

    def __init__(self, full_interval_sec: float = 86400.0):
        self.full_interval = max(0.0, float(full_interval_sec))
        self._snap: dict[str, _DirSnap] = {}
        self._last_full = 0.0
        self.scans = 0
        self.full_scans = 0

    def scan(
        self,
        in_dir,
        date_window: int = 3,
        only_date: str = "",
        sort_mode: str = "time",
        min_age_sec: int = 60,
        since_date: str = "",
        date_from: str = "",
        date_to: str = "",
        force_full: bool = False,
    ) -> list[Task]:
        """返回本轮候选任务。是否真的要处理仍由 Store 判定，这里不做去重。"""
        in_dir = Path(in_dir)
        date_dirs = _select_dirs(in_dir, date_window, only_date, since_date, date_from, date_to)

        mono = time.monotonic()
        # 用「是否做过全量」的哨兵判断，不能用 not self._snap：
        # 输入目录为空（挂载掉了、还没到第一批数据）时快照本来就是空的，
        # 拿它当判据会让每轮都走全量，日志里刷满「L3 全量扫描」。
        full = force_full or self._last_full == 0.0 or (mono - self._last_full) >= self.full_interval
        if full:
            self._snap.clear()

        tasks: list[Task] = []
        now_wall = time.time()

        for date_dir in date_dirs:
            for seq_dir in _list_dirs(date_dir, SEQ_DIR_RE):
                key = str(seq_dir)
                try:
                    dir_st = seq_dir.stat()
                except OSError as exc:
                    log.warning("stat 目录失败 %s: %s", seq_dir, exc)
                    continue

                snap = self._snap.get(key)

                # L1：目录 mtime 没变，说明没有增删文件，整个目录跳过
                if not full and snap is not None and snap.mtime_ns == dir_st.st_mtime_ns:
                    continue

                # L2：列文件名，只有没见过的文件才 stat
                sizes: dict[str, int] = {}
                incomplete = False
                for entry in _list_wav(seq_dir):
                    m = NAME_RE.match(entry.name)
                    if not m:
                        log.warning("文件名不符合规则，跳过: %s", entry.path)
                        continue

                    cached = snap.sizes.get(entry.name) if snap else None
                    if cached is not None and not full:
                        # 已知文件：大小从快照取，不再 stat
                        size = cached
                    else:
                        try:
                            est = entry.stat()
                        except OSError as exc:
                            log.warning("stat 失败，跳过: %s (%s)", entry.path, exc)
                            incomplete = True
                            continue
                        age = now_wall - est.st_mtime
                        if 0 <= age < min_age_sec:
                            # 还在写。不能记进快照，否则目录 mtime 不变时
                            # 下一轮会被 L1 直接跳过，这个文件就永远轮不到。
                            log.debug("文件刚写入 %.0fs，本轮跳过: %s", age, entry.name)
                            incomplete = True
                            continue
                        size = est.st_size

                    stamp, phone, direction, _seq = m.groups()
                    rel = f"{date_dir.name}/{seq_dir.name}/{entry.name}"
                    sizes[entry.name] = size
                    tasks.append(
                        Task(
                            key=rel,
                            path=Path(entry.path),
                            rel=rel,
                            date=date_dir.name,
                            seq=seq_dir.name,
                            stamp=stamp,
                            phone=phone,
                            direction=direction.upper(),
                            size=size,
                        )
                    )

                if incomplete:
                    # 目录里还有没定下来的文件，丢掉快照，下一轮重扫这个目录
                    self._snap.pop(key, None)
                else:
                    self._snap[key] = _DirSnap(dir_st.st_mtime_ns, sizes)

        self.scans += 1
        if full:
            self._last_full = mono
            self.full_scans += 1
            log.info("L3 全量扫描：%d 个目录 / %d 个文件，快照已重建", len(self._snap), len(tasks))

        if sort_mode == "batch":
            # 按 日期/编号 分批处理，一批做完再做下一批
            tasks.sort(key=lambda t: (t.date, t.seq, t.stamp))
        else:
            # 默认：按录音实际发生时间，跨编号目录也严格排队
            tasks.sort(key=lambda t: t.sort_key)
        return tasks


def scan(
    in_dir: Path,
    date_window: int = 3,
    only_date: str = "",
    sort_mode: str = "time",
    min_age_sec: int = 60,
    since_date: str = "",
    date_from: str = "",
    date_to: str = "",
) -> list[Task]:
    """兼容旧接口：一次性全量扫描，不留快照。"""
    scanner = IncrementalScanner(full_interval_sec=0)
    return scanner.scan(
        in_dir, date_window, only_date, sort_mode, min_age_sec,
        since_date, date_from, date_to, force_full=True,
    )
