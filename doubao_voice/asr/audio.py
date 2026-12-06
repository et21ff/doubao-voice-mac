"""直接通过 ctypes 调用 libopus 动态库的 Opus 编码器（零第三方 PyPI 封装依赖，完全适配 Nix Flake）."""
from __future__ import annotations

import ctypes
import ctypes.util
import glob
import os
from pathlib import Path
from typing import List, Optional

from .config import ASRConfig

# libopus constants (opus_defines.h)
OPUS_OK = 0
OPUS_APPLICATION_VOIP = 2048
OPUS_APPLICATION_AUDIO = 2049

_OPUS_CANDIDATES = (
    "/opt/homebrew/lib/libopus.dylib",
    "/opt/homebrew/opt/opus/lib/libopus.dylib",
    "/usr/local/lib/libopus.dylib",
    "/usr/local/opt/opus/lib/libopus.dylib",
)

_LIBOPUS: Optional[ctypes.CDLL] = None


def _find_opus_library_path() -> Optional[str]:
    env_path = os.environ.get("LIBOPUS_PATH")
    if env_path and Path(env_path).exists():
        return env_path

    found = ctypes.util.find_library("opus")
    if found:
        return found

    for candidate in _OPUS_CANDIDATES:
        if Path(candidate).exists():
            return candidate

    for pattern in (
        "/Users/*/.nix-profile/lib/libopus*.dylib",
        "/etc/profiles/per-user/*/lib/libopus*.dylib",
        "/run/current-system/sw/lib/libopus*.dylib",
    ):
        matches = glob.glob(pattern)
        if matches:
            return matches[0]

    return None


def _load_libopus() -> ctypes.CDLL:
    global _LIBOPUS
    if _LIBOPUS is not None:
        return _LIBOPUS

    lib_path = _find_opus_library_path()
    if not lib_path:
        raise RuntimeError(
            "找不到 libopus 动态库。请通过 `nix run` / `nix develop` 运行，"
            "或设置环境变量 LIBOPUS_PATH 指向 libopus.dylib。"
        )

    lib = ctypes.CDLL(lib_path)

    lib.opus_encoder_create.argtypes = [
        ctypes.c_int32,  # Fs (sample_rate)
        ctypes.c_int,    # channels
        ctypes.c_int,    # application
        ctypes.POINTER(ctypes.c_int),  # error
    ]
    lib.opus_encoder_create.restype = ctypes.c_void_p

    lib.opus_encode.argtypes = [
        ctypes.c_void_p,  # OpusEncoder *st
        ctypes.c_char_p,  # const opus_int16 *pcm (passed as raw bytes)
        ctypes.c_int,     # frame_size (samples per channel)
        ctypes.c_char_p,  # unsigned char *data
        ctypes.c_int32,   # max_data_bytes
    ]
    lib.opus_encode.restype = ctypes.c_int32

    lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_encoder_destroy.restype = None

    lib.opus_strerror.argtypes = [ctypes.c_int]
    lib.opus_strerror.restype = ctypes.c_char_p

    _LIBOPUS = lib
    return lib


class OpusEncoder:
    """单个会话的 libopus 编码器实例，自动释放底层 C 资源."""

    def __init__(
        self,
        sample_rate: int = 16000,
        channels: int = 1,
        application: int = OPUS_APPLICATION_VOIP,
    ) -> None:
        self._lib = _load_libopus()
        err = ctypes.c_int(0)
        state = self._lib.opus_encoder_create(
            sample_rate, channels, application, ctypes.byref(err)
        )
        if not state or err.value != OPUS_OK:
            msg = self._lib.opus_strerror(err.value).decode("utf-8", errors="replace")
            raise RuntimeError(f"创建 OpusEncoder 失败 (code={err.value}): {msg}")
        self._state: Optional[int] = state
        self._max_packet_bytes = 4000

    def encode(self, pcm_bytes: bytes, frame_size: int) -> bytes:
        if not self._state:
            raise RuntimeError("OpusEncoder 已被释放")

        out_buf = ctypes.create_string_buffer(self._max_packet_bytes)
        nbytes = self._lib.opus_encode(
            self._state,
            pcm_bytes,
            frame_size,
            out_buf,
            self._max_packet_bytes,
        )
        if nbytes < 0:
            msg = self._lib.opus_strerror(nbytes).decode("utf-8", errors="replace")
            raise RuntimeError(f"Opus 编码失败 (code={nbytes}): {msg}")
        return out_buf.raw[:nbytes]

    def close(self) -> None:
        if self._state:
            self._lib.opus_encoder_destroy(self._state)
            self._state = None

    def __enter__(self) -> OpusEncoder:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


class AudioEncoder:
    """将 16-bit PCM 编码为 20ms Opus 帧."""

    def __init__(self, config: ASRConfig) -> None:
        self.config = config

    @property
    def samples_per_frame(self) -> int:
        return self.config.sample_rate * self.config.frame_duration_ms // 1000

    @property
    def bytes_per_frame(self) -> int:
        return self.samples_per_frame * 2 * self.config.channels

    def create_encoder(self) -> OpusEncoder:
        """为每次会话创建全新的 Opus 编码器，避免跨会话残留编码状态."""
        return OpusEncoder(
            sample_rate=self.config.sample_rate,
            channels=self.config.channels,
            application=OPUS_APPLICATION_VOIP,
        )

    def pcm_to_opus_frames(self, pcm_data: bytes) -> List[bytes]:
        spf = self.samples_per_frame
        bpf = self.bytes_per_frame

        frames: List[bytes] = []
        with self.create_encoder() as encoder:
            for i in range(0, len(pcm_data), bpf):
                chunk = pcm_data[i : i + bpf]
                if len(chunk) < bpf:
                    chunk = chunk + b"\x00" * (bpf - len(chunk))
                frames.append(encoder.encode(chunk, spf))
        return frames
