"""FunASR 引擎。

选它的原因：源音频是 8kHz 电话音，Paraformer 训练集包含大量电话场景，
在这个采样率下明显优于 Whisper（后者全部训练在 16kHz 宽带音频上）。

模型在进程启动时加载一次并常驻，绝不能在每条任务里重新初始化，
否则加载开销会远大于推理本身。

关于模型路径：FunASR 接受「别名」（如 paraformer-zh），但别名要靠 ModelScope
在线解析。容器断网时解析失败，直接报 `model 'paraformer-zh' is not registered`。
所以这里先把别名换成本地缓存目录，缓存里没有才退回别名（首次联网下载用）。
"""

import logging
import os
from pathlib import Path

from funasr import AutoModel

from ..config import Config
from .base import BaseEngine, Segment

log = logging.getLogger(__name__)

# 别名 -> 缓存目录名。ModelScope 缓存布局：
#   /models/models/iic--<目录名>/snapshots/master/   （实体）
#   /models/models/iic/<目录名> -> 上面那个           （软链）
ALIAS_MAP = {
    "paraformer-zh": "speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
    "fsmn-vad": "speech_fsmn_vad_zh-cn-16k-common-pytorch",
    "ct-punc": "punc_ct-transformer_cn-en-common-vocab471067-large",
    "cam++": "speech_campplus_sv_zh-cn_16k-common",
}
# 别名变了也能兜住：按关键词在缓存里找带 configuration.json 的目录
KEYWORDS = {"asr": "paraformer", "vad": "vad", "punc": "punc", "spk": "campplus"}


def _resolve_model(name: str, cache_root: str, kind: str) -> str:
    """别名或路径 -> 可离线加载的本地目录。找不到就原样返回，让 FunASR 自己下载。"""
    if not name:
        return name
    if Path(name).is_dir():
        return name

    base = Path(cache_root) / "models"
    if not base.is_dir():
        return name

    exact = ALIAS_MAP.get(name)
    if exact:
        for cand in (base / "iic" / exact, base / f"iic--{exact}" / "snapshots" / "master"):
            if (cand / "configuration.json").exists():
                return str(cand)

    keyword = KEYWORDS.get(kind, "")
    hit = None
    for cand in sorted(base.glob("*/*")):
        try:
            if not cand.is_dir():
                continue
        except OSError:
            continue
        if keyword in cand.name.lower() and (cand / "configuration.json").exists():
            hit = cand
    if hit:
        return str(hit)
    return name


class FunASREngine(BaseEngine):
    def __init__(self, cfg: Config):
        os.environ.setdefault("MODELSCOPE_CACHE", cfg.model_dir)
        self.hotword = cfg.hotwords
        self.diarize = bool(cfg.spk_model)

        asr = _resolve_model(cfg.asr_model, cfg.model_dir, "asr")
        vad = _resolve_model(cfg.vad_model, cfg.model_dir, "vad")
        punc = _resolve_model(cfg.punc_model, cfg.model_dir, "punc")
        spk = _resolve_model(cfg.spk_model, cfg.model_dir, "spk") if self.diarize else None
        log.info(
            "加载模型 asr=%s vad=%s punc=%s spk=%s device=%s",
            asr, vad, punc, spk or "(不分离)", cfg.device,
        )

        kwargs = dict(
            model=asr,
            vad_model=vad,
            punc_model=punc,
            device=cfg.device,
            ncpu=cfg.num_threads,
            disable_update=True,
            # 关掉 tqdm 进度条。它直接写 stderr，绕过 logging，
            # 常驻跑几个月会把 json-file 日志顶满，真正有用的行被挤掉。
            disable_pbar=True,
        )
        if spk:
            # 说话人分离：按句聚成若干 spk，代价是推理慢 5~7 倍
            kwargs["spk_model"] = spk
        self.model = AutoModel(**kwargs)
        log.info("模型加载完成")

    def transcribe(self, wav: Path) -> list[Segment]:
        res = self.model.generate(
            input=str(wav),
            batch_size_s=300,
            hotword=self.hotword,
        )
        if not res:
            return []

        r = res[0]
        if self.diarize:
            info = r.get("sentence_info") or []
            segs = [
                Segment(
                    start=float(s.get("start", 0)) / 1000.0,
                    end=float(s.get("end", 0)) / 1000.0,
                    text=(s.get("text") or "").strip(),
                    spk=int(s.get("spk", 0)),
                )
                for s in info
            ]
            segs = [s for s in segs if s.text]
            if segs:
                return segs

        # 没开分离，或者分离没返回句子：退化成一条整段
        text = (r.get("text") or "").strip()
        return [Segment(start=0.0, end=0.0, text=text, spk=-1)] if text else []
