"""结果落盘与排版。先写临时文件再 rename，避免半截文件被下游读到。"""

import os
import tempfile
from pathlib import Path

from .engine.base import Segment

LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def fmt_time(seconds: float) -> str:
    """秒 -> mm:ss，超过一小时自动补小时位。"""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def format_dialogue(segments: list[Segment], merge_gap: float = 2.0) -> str:
    """把句子排成对话稿：

        【00:12】A：喂，您好，我这边是售后客服，想确认一下昨天的订单。
        【00:23】B：好的，你说。

    两条规则：
      1. 说话人按首次出现顺序编号 A/B/C，保证 A 是开口的那个；
      2. 同一人连续发言且间隔不超过 merge_gap 秒，合并成一段——
         逐句一行会把一句完整的话拆成七八行，没法读。
    """
    blocks: list[dict] = []
    labels: dict[int, str] = {}

    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if seg.spk not in labels:
            idx = len(labels)
            labels[seg.spk] = LABELS[idx] if idx < len(LABELS) else f"S{seg.spk}"
        label = labels[seg.spk]

        last = blocks[-1] if blocks else None
        if last and last["label"] == label and seg.start - last["end"] <= merge_gap:
            last["texts"].append(text)
            last["end"] = seg.end
        else:
            blocks.append(
                {"label": label, "texts": [text], "start": seg.start, "end": seg.end}
            )

    return "\n".join(
        f"【{fmt_time(b['start'])}】{b['label']}：{''.join(b['texts'])}" for b in blocks
    )


def write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp 建出来是 0600，容器里是 root，落到 Linux 宿主上普通用户
        # 就读不了（Windows 看不出差别，一上服务器就暴露）。显式放宽到 0644。
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise
