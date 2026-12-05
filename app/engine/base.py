"""ASR 引擎抽象。换引擎只改一个文件，调度和落盘逻辑不动。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Segment:
    """一句话。start/end 单位是秒，spk 是说话人编号（0 起，未知为 -1）。"""

    start: float
    end: float
    text: str
    spk: int = -1


class BaseEngine(ABC):
    @abstractmethod
    def transcribe(self, wav: Path) -> list[Segment]:
        """输入 16k 单声道 wav，返回按时间排列的句子。失败抛异常。"""
        raise NotImplementedError
