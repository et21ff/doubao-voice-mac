"""火山引擎官方豆包大模型流式语音识别 v3（WebSocket 双向流式二进制协议）."""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import os
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Optional, Union

import websockets
from websockets import ClientConnection

from .client import ASRError, ASRResponse, AudioChunk, ResponseType

logger = logging.getLogger(__name__)

# 官方 WebSocket 双向流式优化版（结果变化或结束时下发，低延迟）
VOLC_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
# 豆包流式语音识别大模型 2.0（按时长计费）；1.0 为 volc.bigasr.sauc.duration
DEFAULT_VOLC_RESOURCE_ID = "volc.seedasr.sauc.duration"
DEFAULT_VOLC_CONFIG_PATH = Path("~/.config/doubao-voice-mac/volc.json").expanduser()

# ---- V3 二进制协议常量 ----
_PROTOCOL_VERSION = 0b0001
_HEADER_SIZE_UNITS = 0b0001  # 1 * 4 = 4 bytes

_MSG_FULL_CLIENT_REQUEST = 0b0001
_MSG_AUDIO_ONLY_REQUEST = 0b0010
_MSG_FULL_SERVER_RESPONSE = 0b1001
_MSG_SERVER_ACK = 0b1011
_MSG_SERVER_ERROR_RESPONSE = 0b1111

_FLAG_NO_SEQUENCE = 0b0000
_FLAG_POS_SEQUENCE = 0b0001
_FLAG_NEG_SEQUENCE = 0b0010
_FLAG_NEG_WITH_SEQUENCE = 0b0011

_SERIALIZATION_NONE = 0b0000
_SERIALIZATION_JSON = 0b0001

_COMPRESSION_NONE = 0b0000
_COMPRESSION_GZIP = 0b0001


@dataclass
class VolcengineASRConfig:
    """火山引擎大模型流式 ASR 配置.

    支持两种官方鉴权方式：
    1. 新版 API Key：`api_key`（发送 Header `X-Api-Key`）
    2. 旧版双密钥：`app_key` + `access_key`（发送 `X-Api-App-Key` + `X-Api-Access-Key`）

    加载优先级：显式参数 > 环境变量 > 本地配置文件（默认 ~/.config/doubao-voice-mac/volc.json）。
    """

    url: str = VOLC_WS_URL
    resource_id: Optional[str] = None

    api_key: Optional[str] = None
    app_key: Optional[str] = None
    access_key: Optional[str] = None
    config_path: Union[str, Path, None] = DEFAULT_VOLC_CONFIG_PATH

    # 音频配置
    sample_rate: int = 16000
    channels: int = 1
    frame_duration_ms: int = 20
    # 聚合到 ~100ms 发一包（官方推荐 100~200ms 分包，延迟与稳定性最佳）
    send_chunk_ms: int = 100

    # 识别特性
    model_name: str = "bigmodel"
    enable_punc: bool = True
    enable_itn: bool = True
    enable_ddc: bool = True  # 语义顺滑（去口语词/重复词）
    show_utterances: bool = True
    uid: str = "doubao-voice-mac"

    # 连接配置
    connect_timeout: float = 10.0
    finish_timeout: float = 5.0
    use_proxy: bool = False

    def _load_file_config(self) -> dict:
        if self.config_path is None:
            return {}
        path = Path(self.config_path).expanduser()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取火山配置文件 %s 失败: %s", path, exc)
            return {}

    def resolve_credentials(self) -> None:
        """按 显式参数 > 环境变量 > 配置文件 补全鉴权信息."""
        file_cfg = self._load_file_config()

        if not self.api_key:
            self.api_key = (
                os.environ.get("VOLC_API_KEY")
                or file_cfg.get("api_key")
                or None
            )
        if not self.app_key:
            self.app_key = (
                os.environ.get("VOLC_APP_KEY")
                or os.environ.get("VOLC_APP_ID")
                or file_cfg.get("app_key")
                or file_cfg.get("app_id")
                or None
            )
        if not self.access_key:
            self.access_key = (
                os.environ.get("VOLC_ACCESS_KEY")
                or os.environ.get("VOLC_ACCESS_TOKEN")
                or file_cfg.get("access_key")
                or file_cfg.get("access_token")
                or None
            )
        if not self.resource_id:
            self.resource_id = (
                os.environ.get("VOLC_RESOURCE_ID")
                or file_cfg.get("resource_id")
                or DEFAULT_VOLC_RESOURCE_ID
            )
        if file_cfg.get("url") and self.url == VOLC_WS_URL:
            self.url = str(file_cfg["url"])

    def ensure_credentials(self) -> None:
        self.resolve_credentials()
        if not self.api_key and not (self.app_key and self.access_key):
            cfg_hint = (
                str(Path(self.config_path).expanduser())
                if self.config_path
                else "~/.config/doubao-voice-mac/volc.json"
            )
            raise ASRError(
                "未配置火山引擎语音识别凭据。\n"
                "请使用以下任意一种方式配置：\n"
                "  1) 新版 API Key：设置环境变量 VOLC_API_KEY\n"
                "  2) 旧版 AppID+Token：设置 VOLC_APP_KEY 与 VOLC_ACCESS_KEY\n"
                f"  3) 写入本地配置文件 {cfg_hint}（见 README 示例）"
            )

    async def ensure_credentials_async(self) -> None:
        self.ensure_credentials()

    def auth_mode_summary(self) -> str:
        self.resolve_credentials()
        if self.api_key:
            masked = self.api_key[:6] + "..." if len(self.api_key) > 6 else "***"
            return f"X-Api-Key ({masked})"
        if self.app_key and self.access_key:
            masked = self.access_key[:6] + "..." if len(self.access_key) > 6 else "***"
            return f"AppKey={self.app_key}, AccessKey={masked}"
        return "未配置"

    def build_headers(self, connect_id: str) -> dict[str, str]:
        self.ensure_credentials()
        headers = {
            "X-Api-Resource-Id": self.resource_id or DEFAULT_VOLC_RESOURCE_ID,
            "X-Api-Connect-Id": connect_id,
        }
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        else:
            assert self.app_key and self.access_key
            headers["X-Api-App-Key"] = self.app_key
            headers["X-Api-Access-Key"] = self.access_key
        return headers

    def build_full_client_payload(self) -> dict:
        return {
            "user": {"uid": self.uid},
            "audio": {
                "format": "pcm",
                "codec": "raw",
                "rate": self.sample_rate,
                "bits": 16,
                "channel": self.channels,
            },
            "request": {
                "model_name": self.model_name,
                "enable_itn": self.enable_itn,
                "enable_punc": self.enable_punc,
                "enable_ddc": self.enable_ddc,
                "show_utterances": self.show_utterances,
            },
        }


def _build_header(
    msg_type: int,
    flags: int,
    serialization: int,
    compression: int,
) -> bytes:
    byte0 = ((_PROTOCOL_VERSION & 0x0F) << 4) | (_HEADER_SIZE_UNITS & 0x0F)
    byte1 = ((msg_type & 0x0F) << 4) | (flags & 0x0F)
    byte2 = ((serialization & 0x0F) << 4) | (compression & 0x0F)
    byte3 = 0x00
    return bytes((byte0, byte1, byte2, byte3))


def build_full_client_request(payload_dict: dict, sequence: int = 1) -> bytes:
    """构造首包 FULL_CLIENT_REQUEST（JSON + GZIP + 正序列号）."""
    raw_json = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(raw_json)
    header = _build_header(
        _MSG_FULL_CLIENT_REQUEST,
        _FLAG_POS_SEQUENCE,
        _SERIALIZATION_JSON,
        _COMPRESSION_GZIP,
    )
    return header + struct.pack("!iI", sequence, len(compressed)) + compressed


def build_audio_only_request(
    pcm_bytes: bytes,
    sequence: int,
    *,
    is_last: bool = False,
) -> bytes:
    """构造音频数据包 AUDIO_ONLY_REQUEST（Raw 序列化 + GZIP，尾包使用负序列号）."""
    compressed = gzip.compress(pcm_bytes)
    if is_last:
        flags = _FLAG_NEG_WITH_SEQUENCE
        seq_val = -abs(sequence)
    else:
        flags = _FLAG_POS_SEQUENCE
        seq_val = abs(sequence)

    header = _build_header(
        _MSG_AUDIO_ONLY_REQUEST,
        flags,
        _SERIALIZATION_NONE,
        _COMPRESSION_GZIP,
    )
    return header + struct.pack("!iI", seq_val, len(compressed)) + compressed


def parse_server_frame(data: Union[bytes, str]) -> ASRResponse:
    """解析火山引擎 v3 二进制响应帧."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    if len(data) < 4:
        return ASRResponse(type=ResponseType.UNKNOWN)

    header_size = (data[0] & 0x0F) * 4
    msg_type = (data[1] >> 4) & 0x0F
    flags = data[1] & 0x0F
    serialization = (data[2] >> 4) & 0x0F
    compression = data[2] & 0x0F

    offset = header_size
    if len(data) < offset:
        return ASRResponse(type=ResponseType.UNKNOWN)

    sequence: Optional[int] = None
    is_last = bool(flags & 0x02)

    if msg_type == _MSG_SERVER_ERROR_RESPONSE:
        if offset + 8 > len(data):
            return ASRResponse(type=ResponseType.ERROR, error_msg="服务端返回未知错误帧")
        error_code, msg_size = struct.unpack("!II", data[offset : offset + 8])
        offset += 8
        err_payload = data[offset : offset + msg_size]
        if compression == _COMPRESSION_GZIP and err_payload:
            try:
                err_payload = gzip.decompress(err_payload)
            except OSError:
                pass
        err_text = err_payload.decode("utf-8", errors="replace").strip()
        return ASRResponse(
            type=ResponseType.ERROR,
            error_msg=f"[{error_code}] {err_text}",
        )

    if flags in (_FLAG_POS_SEQUENCE, _FLAG_NEG_WITH_SEQUENCE):
        if offset + 4 > len(data):
            return ASRResponse(type=ResponseType.UNKNOWN)
        sequence = struct.unpack("!i", data[offset : offset + 4])[0]
        offset += 4
        if sequence < 0:
            is_last = True

    if msg_type not in (_MSG_FULL_SERVER_RESPONSE, _MSG_SERVER_ACK):
        return ASRResponse(type=ResponseType.UNKNOWN)

    if offset + 4 > len(data):
        return ASRResponse(type=ResponseType.UNKNOWN)
    payload_size = struct.unpack("!I", data[offset : offset + 4])[0]
    offset += 4
    payload_bytes = data[offset : offset + payload_size]

    if compression == _COMPRESSION_GZIP and payload_bytes:
        try:
            payload_bytes = gzip.decompress(payload_bytes)
        except OSError as exc:
            return ASRResponse(type=ResponseType.ERROR, error_msg=f"响应解压失败: {exc}")

    if serialization != _SERIALIZATION_JSON or not payload_bytes:
        if is_last:
            return ASRResponse(type=ResponseType.SESSION_FINISHED, is_final=True)
        return ASRResponse(type=ResponseType.HEARTBEAT)

    try:
        json_data = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return ASRResponse(type=ResponseType.ERROR, error_msg=f"响应 JSON 解析失败: {exc}")

    # 检查 JSON 内的错误码字段
    if isinstance(json_data, dict) and json_data.get("error"):
        return ASRResponse(
            type=ResponseType.ERROR,
            error_msg=str(json_data["error"]),
            raw_json=json_data,
        )

    result = json_data.get("result") if isinstance(json_data, dict) else None
    text = ""
    if isinstance(result, dict):
        text = str(result.get("text") or "")

    if is_last:
        return ASRResponse(
            type=ResponseType.FINAL_RESULT,
            text=text,
            is_final=True,
            packet_number=sequence if sequence is not None else -1,
            raw_json=json_data,
        )

    if text:
        return ASRResponse(
            type=ResponseType.INTERIM_RESULT,
            text=text,
            is_final=False,
            packet_number=sequence if sequence is not None else -1,
            raw_json=json_data,
        )

    return ASRResponse(
        type=ResponseType.HEARTBEAT,
        packet_number=sequence if sequence is not None else -1,
        raw_json=json_data,
    )


class VolcengineASR:
    """火山引擎官方大模型双向流式语音识别客户端."""

    def __init__(self, config: Optional[VolcengineASRConfig] = None) -> None:
        self.config = config or VolcengineASRConfig()

    async def __aenter__(self) -> VolcengineASR:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        pass

    async def verify_connection(self) -> None:
        """发送一包极短静音帧验证鉴权与 Resource ID 是否可用."""
        async def _tiny_silence() -> AsyncIterator[bytes]:
            bytes_100ms = self.config.sample_rate * 2 * self.config.channels // 10
            yield b"\x00" * bytes_100ms

        async for resp in self.transcribe_realtime(_tiny_silence()):
            if resp.type == ResponseType.ERROR:
                raise ASRError(resp.error_msg, resp)

    async def transcribe_realtime(
        self,
        audio_source: AsyncIterator[AudioChunk],
    ) -> AsyncIterator[ASRResponse]:
        """实时双向流式语音识别（持续接收 16-bit PCM 块并产出中间/最终结果）."""
        await self.config.ensure_credentials_async()
        connect_id = str(uuid.uuid4())
        headers = self.config.build_headers(connect_id)
        send_done_event = asyncio.Event()
        stop_sending = asyncio.Event()

        try:
            async with websockets.connect(
                self.config.url,
                additional_headers=headers,
                open_timeout=self.config.connect_timeout,
                proxy=True if self.config.use_proxy else None,
            ) as ws:
                # 1. 发送首包 FULL_CLIENT_REQUEST (seq = 1)
                init_packet = build_full_client_request(
                    self.config.build_full_client_payload(), sequence=1
                )
                await ws.send(init_packet)

                # 等待首包 ACK/响应，若鉴权或参数有误立即快速失败
                first_raw = await asyncio.wait_for(
                    ws.recv(), timeout=self.config.connect_timeout
                )
                first_resp = parse_server_frame(first_raw)
                if first_resp.type == ResponseType.ERROR:
                    raise ASRError(f"火山 ASR 初始化失败: {first_resp.error_msg}", first_resp)

                yield ASRResponse(type=ResponseType.SESSION_STARTED)
                if first_resp.type in (ResponseType.INTERIM_RESULT, ResponseType.FINAL_RESULT):
                    yield first_resp

                response_queue: asyncio.Queue[Optional[ASRResponse]] = asyncio.Queue()
                send_task = asyncio.create_task(
                    self._send_audio_chunks(ws, audio_source, stop_sending, send_done_event)
                )
                recv_task = asyncio.create_task(
                    self._receive_loop(ws, stop_sending, response_queue)
                )

                try:
                    while True:
                        if send_done_event.is_set():
                            try:
                                resp = await asyncio.wait_for(
                                    response_queue.get(),
                                    timeout=self.config.finish_timeout,
                                )
                            except asyncio.TimeoutError:
                                break
                        else:
                            resp = await response_queue.get()

                        if resp is None:
                            break
                        if resp.type == ResponseType.HEARTBEAT:
                            continue

                        yield resp
                        if resp.type in (
                            ResponseType.ERROR,
                            ResponseType.FINAL_RESULT,
                            ResponseType.SESSION_FINISHED,
                        ):
                            break

                    if not send_task.done():
                        await send_task
                finally:
                    stop_sending.set()
                    send_task.cancel()
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await send_task
                    with contextlib.suppress(asyncio.CancelledError):
                        await recv_task

        except websockets.exceptions.InvalidStatus as e:
            resp_obj = getattr(e, "response", None)
            status = getattr(resp_obj, "status_code", "")
            resp_headers = getattr(resp_obj, "headers", {}) or {}
            api_msg = resp_headers.get("X-Api-Message") or resp_headers.get("x-api-message") or ""
            logid = resp_headers.get("X-Tt-Logid") or resp_headers.get("x-tt-logid") or ""
            body = getattr(resp_obj, "body", b"")
            body_text = body.decode("utf-8", errors="replace").strip() if isinstance(body, (bytes, bytearray)) else ""
            parts = [p for p in (api_msg, body_text) if p]
            detail = " | ".join(parts) or str(e)
            if logid:
                detail = f"{detail} (logid={logid})"
            raise ASRError(f"火山 WebSocket 握手被拒绝 (HTTP {status}): {detail}") from e
        except websockets.exceptions.WebSocketException as e:
            raise ASRError(f"WebSocket 错误: {e}") from e

    async def _send_audio_chunks(
        self,
        ws: ClientConnection,
        audio_source: AsyncIterator[AudioChunk],
        stop_sending: asyncio.Event,
        send_done_event: asyncio.Event,
    ) -> None:
        chunk_bytes = (
            self.config.sample_rate
            * self.config.send_chunk_ms
            // 1000
            * 2
            * self.config.channels
        )
        pcm_buffer = bytearray()
        seq = 2  # seq 1 已被 FULL_CLIENT_REQUEST 占用

        try:
            async for chunk in audio_source:
                if stop_sending.is_set():
                    break
                if not chunk:
                    continue

                pcm_buffer.extend(chunk)
                while len(pcm_buffer) >= chunk_bytes:
                    frame = bytes(pcm_buffer[:chunk_bytes])
                    del pcm_buffer[:chunk_bytes]
                    await ws.send(build_audio_only_request(frame, seq, is_last=False))
                    seq += 1

            # 结束：发送尾包（带剩余 PCM 或空字节，负序列号告知服务端输出最终结果）
            if not stop_sending.is_set():
                tail = bytes(pcm_buffer)
                await ws.send(build_audio_only_request(tail, seq, is_last=True))
        finally:
            send_done_event.set()

    async def _receive_loop(
        self,
        ws: ClientConnection,
        stop_sending: asyncio.Event,
        queue: asyncio.Queue[Optional[ASRResponse]],
    ) -> None:
        try:
            while True:
                raw = await ws.recv()
                resp = parse_server_frame(raw)
                await queue.put(resp)
                if resp.type in (
                    ResponseType.ERROR,
                    ResponseType.FINAL_RESULT,
                    ResponseType.SESSION_FINISHED,
                ):
                    stop_sending.set()
                    break
        except websockets.exceptions.ConnectionClosed:
            stop_sending.set()
        finally:
            await queue.put(None)
