"""音频预处理：探测时长、统一转成 ASR 期望的格式。

源文件是 8kHz / 单声道 / 8bit PCM 的电话录音，
8bit 是无符号编码且量化噪声大，必须先升位深，
再统一到 16kHz 16bit，避免模型内部重采样引入差异。
"""

import logging
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
ASR_SAMPLE_RATE = 16000
# 网络盘偶发卡顿会让 ffprobe 超时。原来写死 30 秒偏紧，现场已经因此
# 打挂过两条（日志：ffprobe timed out after 30 seconds），放宽到 120 秒。
PROBE_TIMEOUT = 120


def probe_duration(path: Path) -> float:
    """探测时长。真正的失败抛异常，"没有音频"返回 0。

    这里要区分两种 N/A：
      - 录音机只建了文件没写数据（实测有 46 字节的，只有 WAV 头）→ 时长就是 0，
        应当输出空 txt，不能算失败；
      - 网络盘读不动 / 文件损坏导致 ffprobe 报错 → 抛异常，让上层重试。
    早期版本一律返回 0.0，把"读失败"也吞成空文件，属于静默丢数据；
    后来改成一律抛异常，又把 53 个空录音判成了失败。所以两者必须分开。
    """
    cmd = [
        FFPROBE, "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
    except subprocess.SubprocessError as exc:
        raise RuntimeError(f"ffprobe 调用失败: {exc}") from exc

    raw = proc.stdout.strip()
    if proc.returncode != 0 or not raw:
        raise RuntimeError(f"ffprobe 无法解析 {path.name}: {proc.stderr.strip()[:200]}")
    if raw == "N/A":
        # 头里没写长度：可能是空录音，也可能是边写边录的流式 WAV。
        # 按数据量估算，46 字节那种算出来约等于 0，会走"过短"分支。
        return _estimate_duration(path)
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(f"ffprobe 时长字段异常: {raw!r}") from exc


def _estimate_duration(path: Path) -> float:
    """按时长 = 数据量 / 码率估算。只对定长编码（PCM/A-law/μ-law）成立。"""
    cmd = [
        FFPROBE, "-v", "error",
        "-show_entries", "stream=codec_name,sample_rate,channels",
        "-of", "default=noprint_wrappers=1",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        size = path.stat().st_size
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"估算时长失败 {path.name}: {exc}") from exc

    info = dict(
        line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line
    )
    try:
        rate = int(info.get("sample_rate", 0))
        channels = int(info.get("channels", 1))
    except ValueError:
        return 0.0
    if rate <= 0:
        return 0.0

    # A-law / μ-law 是 8bit，其余按 16bit 估
    bits = 8 if info.get("codec_name") in ("pcm_alaw", "pcm_mulaw") else 16
    bytes_per_sec = rate * channels * bits // 8
    if bytes_per_sec <= 0:
        return 0.0
    return max(0.0, (size - 44) / bytes_per_sec)


def to_asr_wav(src: Path, dst: Path) -> None:
    """单声道 16kHz 16bit，交给 ffmpeg 做重采样。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-y", "-v", "error",
        "-i", str(src),
        "-vn",
        "-ac", "1",
        "-ar", str(ASR_SAMPLE_RATE),
        "-c:a", "pcm_s16le",
        str(dst),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 转码失败: {proc.stderr.strip()[:300]}")
