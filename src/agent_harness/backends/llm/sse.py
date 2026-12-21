"""有状态 SSE 解码器（P2-6）—— 跨行 event / 多行 data / 空行分帧 / [DONE]。

老的 iter_sse_lines 每行重建状态，导致：
- `event: response.completed` 状态在下一行 data 丢失；
- 多行 data 无法拼接；
- [DONE] 只结束单行解析，无法向 Session 传递整体结束。

本模块提供 SseDecoder：逐行 feed，遇空行 emit 一帧 (event, data)；
done 标志表示收到 [DONE] 或连接截断由调用方判定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator, Iterator


@dataclass
class SseFrame:
    event: str
    data: str


@dataclass
class SseDecoder:
    """增量 SSE 解码器。feed(line) -> 0~1 帧；finish() 冲刷末帧。"""

    _event: str = ""
    _data: list[str] = field(default_factory=list)
    done: bool = False
    saw_any: bool = False

    def feed(self, raw: str) -> SseFrame | None:
        if self.done:
            return None
        line = raw.rstrip("\r\n")
        if line == "":
            return self._flush()
        if line.startswith(":"):
            return None  # 注释 / 心跳
        if line.startswith("event:"):
            self._event = line[len("event:"):].strip()
            self.saw_any = True
            return None
        if line.startswith("data:"):
            data = line[len("data:"):].strip()
            self.saw_any = True
            if data == "[DONE]":
                self.done = True
                return self._flush()
            self._data.append(data)
            return None
        # 其它字段（id:/retry:）忽略
        self.saw_any = True
        return None

    def _flush(self) -> SseFrame | None:
        if not self._data:
            self._event = ""
            return None
        frame = SseFrame(event=self._event, data="\n".join(self._data))
        self._event = ""
        self._data = []
        return frame

    def finish(self) -> SseFrame | None:
        """流结束时冲刷没有尾随空行的最后一帧。"""
        return self._flush()


def iter_frames(lines: Iterator[str]) -> Iterator[SseFrame]:
    """同步迭代器：从行序列解码帧。"""
    decoder = SseDecoder()
    for line in lines:
        frame = decoder.feed(line)
        if frame is not None:
            yield frame
    tail = decoder.finish()
    if tail is not None:
        yield tail


async def aiter_frames(lines: AsyncIterator[str]) -> AsyncIterator[SseFrame]:
    """异步迭代器：从异步行流解码帧（退出时显式关闭上游生成器）。"""
    decoder = SseDecoder()
    try:
        async for line in lines:
            frame = decoder.feed(line)
            if frame is not None:
                yield frame
        tail = decoder.finish()
        if tail is not None:
            yield tail
    finally:
        aclose = getattr(lines, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:  # noqa: BLE001 - 收尾不抛
                pass
