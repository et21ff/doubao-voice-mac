"""基于 sounddevice 的低延迟麦克风 PCM 采集器（支持锁定 Mac 内置麦克风与实时电平回调）."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncIterator, Callable, List, Optional, Tuple

import numpy as np
import sounddevice as sd

logger = logging.getLogger(__name__)

_BUILTIN_INCLUDE_KEYWORDS = (
    "macbook",
    "built-in",
    "内建",
    "内置",
    "imac",
    "mac studio",
    "mac mini",
    "mac pro",
)
_BUILTIN_EXCLUDE_KEYWORDS = (
    "iphone",
    "ipad",
    "airpods",
    "bluetooth",
    "continuity",
    "虚拟",
    "virtual",
    "blackhole",
)


def list_input_devices() -> List[Tuple[int, str, float]]:
    """返回所有可用输入设备列表: [(index, name, default_samplerate), ...]."""
    devices: List[Tuple[int, str, float]] = []
    for idx, dev in enumerate(sd.query_devices()):
        if dev.get("max_input_channels", 0) > 0:
            devices.append(
                (idx, str(dev["name"]), float(dev.get("default_samplerate", 16000.0)))
            )
    return devices


def resolve_input_device(selector: str = "builtin") -> Tuple[Optional[int], str]:
    """根据选择器动态解析当前输入设备索引与名称（避免蓝牙插拔导致索引漂移）.

    selector 支持：
    - "builtin": 自动锁定 Mac 内置麦克风（如 "MacBook Air麦克风"），绝不抢占耳机蓝牙通话通道
    - "default": 使用 macOS 当前系统默认输入设备
    - 数字字符串: 指定设备索引
    - 其他关键词: 按设备名称大小写不敏感子串匹配
    """
    raw = (selector or "builtin").strip()
    lower = raw.lower()
    inputs = list_input_devices()

    if lower == "default":
        default_dev = sd.query_devices(kind="input")
        default_idx = sd.default.device[0]
        return (
            int(default_idx) if default_idx is not None and int(default_idx) >= 0 else None,
            str(default_dev["name"]),
        )

    if lower == "builtin":
        for idx, name, _ in inputs:
            lname = name.lower()
            if any(ex in lname for ex in _BUILTIN_EXCLUDE_KEYWORDS):
                continue
            if any(inc in lname for inc in _BUILTIN_INCLUDE_KEYWORDS):
                return idx, name

        logger.warning("未找到 Mac 内置麦克风，回退使用系统默认输入设备")
        default_dev = sd.query_devices(kind="input")
        default_idx = sd.default.device[0]
        return (
            int(default_idx) if default_idx is not None and int(default_idx) >= 0 else None,
            str(default_dev["name"]),
        )

    if raw.isdigit():
        target_idx = int(raw)
        for idx, name, _ in inputs:
            if idx == target_idx:
                return idx, name
        raise RuntimeError(f"找不到编号为 {target_idx} 的音频输入设备")

    for idx, name, _ in inputs:
        if lower in name.lower():
            return idx, name

    available = ", ".join(f"[{i}] {n}" for i, n, _ in inputs) or "无"
    raise RuntimeError(f"找不到匹配 '{raw}' 的麦克风设备。当前可用输入设备: {available}")


class MicCapture:
    """采集 16-bit PCM 音频并通过 asyncio.Queue 异步喂给实时 ASR."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        sample_rate: int = 16000,
        channels: int = 1,
        frame_duration_ms: int = 20,
        device_selector: str = "builtin",
        on_level: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._loop = loop
        self._sample_rate = sample_rate
        self._channels = channels
        self._samples_per_frame = sample_rate * frame_duration_ms // 1000
        self._device_selector = device_selector
        self._on_level = on_level

        self._queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._stream: Optional[sd.InputStream] = None
        self._stopped = False
        self._last_level_ts = 0.0

    def start(self) -> None:
        """打开指定麦克风输入流（非阻塞回调模式）."""
        if self._stream is not None:
            return

        dev_idx, dev_name = resolve_input_device(self._device_selector)

        def _callback(indata, frames, time_info, status) -> None:
            if status:
                logger.debug("麦克风采集状态: %s", status)
            if self._stopped:
                return

            pcm_bytes = indata.tobytes()
            self._loop.call_soon_threadsafe(self._queue.put_nowait, pcm_bytes)

            if self._on_level is not None:
                now = time.monotonic()
                if now - self._last_level_ts >= 0.05:
                    self._last_level_ts = now
                    samples = indata.astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(samples * samples)))
                    level = min(1.0, (rms * 7.5) ** 0.72)
                    try:
                        self._on_level(level)
                    except Exception:
                        pass

        self._stream = sd.InputStream(
            device=dev_idx,
            samplerate=self._sample_rate,
            channels=self._channels,
            dtype=np.int16,
            blocksize=self._samples_per_frame,
            callback=_callback,
        )
        self._stream.start()
        logger.debug(
            "麦克风开始采集: [%s] %s (%dHz, %dch, %d samples/frame)",
            dev_idx,
            dev_name,
            self._sample_rate,
            self._channels,
            self._samples_per_frame,
        )

    def stop(self) -> None:
        """停止麦克风采集并向队列发送结束标记（可安全重复调用）."""
        if self._stopped:
            return
        self._stopped = True

        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception as exc:
                logger.debug("关闭麦克风流时忽略异常: %s", exc)

        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        logger.debug("麦克风停止采集")

    async def chunks(self) -> AsyncIterator[bytes]:
        while True:
            item = await self._queue.get()
            if item is None:
                break
            yield item
