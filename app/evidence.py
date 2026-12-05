"""失败证据落盘。

任务重试到上限（MAX_RETRY）后被放弃，此时把失败现场单独存一份：
不放音频（可能是几百 MB），只放一份文本日志，便于事后判断到底是
文件坏了、网络抖了、还是模型报错。

命名与源文件严格对应，只换扩展名：
    20260918/004/20260918172242801--18091850786-Out-004.wav
 →  20260918/004/20260918172242801--18091850786-Out-004.txt

容器以 root 运行，产出的文件默认归 root；这里显式把目录和文件都
改成普通用户（默认 1000:1000），方便直接在宿主上查看、清理。
"""

import logging
import os
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


def _ensure_owner(path: Path, uid: int, gid: int) -> None:
    try:
        st = path.stat()
        if st.st_uid != uid or st.st_gid != gid:
            os.chown(path, uid, gid)
    except OSError as exc:
        log.warning("修改属主失败 %s: %s", path, exc)


def _chown_chain(path: Path, stop: Path, uid: int, gid: int) -> None:
    """从最深一层往上改属主，直到证据根目录为止（根目录本身也改）。"""
    stop_abs = stop.resolve()
    cur = path
    for _ in range(8):                      # 层级有限，防死循环
        _ensure_owner(cur, uid, gid)
        if cur.resolve() == stop_abs or cur.parent == cur:
            return
        cur = cur.parent


def build_content(rel: str, error: str, tb: str, attempts: int, size: int) -> str:
    return "\n".join(
        [
            f"时间      {datetime.now():%Y-%m-%d %H:%M:%S}",
            f"源文件    {rel}",
            f"文件大小  {size:,} 字节",
            f"重试次数  {attempts}",
            f"错误      {error}",
            "",
            "---- traceback ----",
            tb.rstrip(),
            "",
        ]
    )


def write_evidence(
    evidence_dir: str,
    rel: str,
    error: str,
    tb: str,
    attempts: int,
    size: int,
    uid: int = 1000,
    gid: int = 1000,
) -> Path | None:
    """写一份失败证据。成功返回路径，任何环节出错返回 None（不影响主循环）。"""
    if not evidence_dir:
        return None

    root = Path(evidence_dir)
    target = root / Path(rel).with_suffix(".txt")

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log.warning("创建证据目录失败 %s: %s", target.parent, exc)
        return None

    content = build_content(rel, error, tb, attempts, size)

    try:
        with open(target, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(target, 0o644)
    except OSError as exc:
        log.warning("写证据文件失败 %s: %s", target, exc)
        return None

    _ensure_owner(target, uid, gid)
    _chown_chain(target.parent, root, uid, gid)
    return target
