"""豆包输入法 ASR WebSocket + Protobuf 异步客户端（修复版）."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import AsyncIterator, Callable, List, Optional, Union

import websockets
from pydantic import BaseModel, Field
from websockets import ClientConnection

from .asr_pb2 import AsrRequest
from .asr_pb2 import AsrResponse as AsrResponsePb
from .asr_pb2 import FrameState
from .audio import AudioEncoder
from .config import ASRConfig, SessionConfig

AudioChunk = bytes


class ResponseType(Enum):
    TASK_STARTED = auto()
    SESSION_STARTED = auto()
    SESSION_FINISHED = auto()
    VAD_START = auto()
    INTERIM_RESULT = auto()
    FINAL_RESULT = auto()
    HEARTBEAT = auto()
    ERROR = auto()
    UNKNOWN = auto()


@dataclass
class ASRResponse:
    type: ResponseType
    text: str = ""
    is_final: bool = False
    vad_start: bool = False
    vad_finished: bool = False
    packet_number: int = -1
    error_msg: str = ""
    raw_json: Optional[dict] = None


class ASRError(Exception):
    def __init__(self, message: str, response: Optional[ASRResponse] = None) -> None:
        super().__init__(message)
        self.response = response


class _SessionState(BaseModel):
    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    final_segments: List[str] = Field(default_factory=list)
    is_finished: bool = False
    send_done: bool = False
    error: Optional[ASRResponse] = None


class DoubaoASR:
    """豆包输入法 ASR 客户端."""

    def __init__(self, config: Optional[ASRConfig] = None) -> None:
        self.config = config or ASRConfig()
        self._encoder = AudioEncoder(self.config)

    async def __aenter__(self) -> DoubaoASR:
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        pass

    async def transcribe(
        self,
        audio: Union[str, Path, bytes],
        *,
        realtime: bool = False,
        on_interim: Optional[Callable[[str], None]] = None,
    ) -> str:
        """非流式语音识别，支持长音频多句拼接."""
        segments: List[str] = []
        last_interim = ""
        async for response in self.transcribe_stream(audio, realtime=realtime):
            if response.type == ResponseType.INTERIM_RESULT:
                last_interim = response.text
                if on_interim:
                    on_interim(response.text)
            elif response.type == ResponseType.FINAL_RESULT:
                if response.text:
                    segments.append(response.text)
            elif response.type == ResponseType.ERROR:
                raise ASRError(response.error_msg, response)
        return "".join(segments) if segments else last_interim

    async def transcribe_stream(
        self,
        audio: Union[str, Path, bytes],
        *,
        realtime: bool = False,
    ) -> AsyncIterator[ASRResponse]:
        """对完整 PCM 字节或 WAV 文件进行流式识别."""
        await self.config.ensure_credentials_async()

        if isinstance(audio, (str, Path)):
            import wave

            with wave.open(str(audio), "rb") as wf:
                if wf.getsampwidth() != 2 or wf.getframerate() != self.config.sample_rate:
                    raise ASRError(
                        f"WAV 格式需为 {self.config.sample_rate}Hz / 16-bit PCM，"
                        f"当前为 {wf.getframerate()}Hz / {wf.getsampwidth() * 8}-bit"
                    )
                pcm_data = wf.readframes(wf.getnframes())
        else:
            pcm_data = audio

        opus_frames = self._encoder.pcm_to_opus_frames(pcm_data)
        state = _SessionState()

        try:
            async with websockets.connect(
                self.config.ws_url,
                additional_headers=self.config.headers,
                open_timeout=self.config.connect_timeout,
                proxy=True if self.config.use_proxy else None,
            ) as ws:
                async for resp in self._initialize_session(ws, state):
                    yield resp

                response_queue: asyncio.Queue[Optional[ASRResponse]] = asyncio.Queue()
                send_task = asyncio.create_task(
                    self._send_audio(ws, opus_frames, state, realtime)
                )
                recv_task = asyncio.create_task(
                    self._receive_responses(ws, state, response_queue)
                )

                try:
                    while True:
                        try:
                            resp = await asyncio.wait_for(
                                response_queue.get(),
                                timeout=self.config.recv_timeout,
                            )
                            if resp is None:
                                break
                            if resp.type == ResponseType.HEARTBEAT:
                                continue
                            yield resp
                            if resp.type == ResponseType.ERROR:
                                break
                        except asyncio.TimeoutError:
                            break
                    await send_task
                finally:
                    send_task.cancel()
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await send_task
                    with contextlib.suppress(asyncio.CancelledError):
                        await recv_task

        except websockets.exceptions.WebSocketException as e:
            raise ASRError(f"WebSocket 错误: {e}") from e

    async def transcribe_realtime(
        self,
        audio_source: AsyncIterator[AudioChunk],
    ) -> AsyncIterator[ASRResponse]:
        """实时流式语音识别（持续接收 16-bit PCM 块）."""
        await self.config.ensure_credentials_async()
        state = _SessionState()
        send_done_event = asyncio.Event()

        try:
            async with websockets.connect(
                self.config.ws_url,
                additional_headers=self.config.headers,
                open_timeout=self.config.connect_timeout,
                proxy=True if self.config.use_proxy else None,
            ) as ws:
                async for resp in self._initialize_session(ws, state):
                    yield resp

                response_queue: asyncio.Queue[Optional[ASRResponse]] = asyncio.Queue()
                send_task = asyncio.create_task(
                    self._send_audio_realtime(ws, audio_source, state, send_done_event)
                )
                recv_task = asyncio.create_task(
                    self._receive_responses(ws, state, response_queue)
                )

                try:
                    while True:
                        # 音频发送完并发送 FinishSession 后，施加有限等待超时，避免服务端不回包导致永久阻塞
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
                        if resp.type in (ResponseType.ERROR, ResponseType.SESSION_FINISHED):
                            break

                    if not send_task.done():
                        await send_task
                finally:
                    send_task.cancel()
                    recv_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await send_task
                    with contextlib.suppress(asyncio.CancelledError):
                        await recv_task

        except websockets.exceptions.WebSocketException as e:
            raise ASRError(f"WebSocket 错误: {e}") from e

    async def _send_audio_realtime(
        self,
        ws: ClientConnection,
        audio_source: AsyncIterator[AudioChunk],
        state: _SessionState,
        send_done_event: asyncio.Event,
    ) -> None:
        samples_per_frame = self._encoder.samples_per_frame
        bytes_per_frame = self._encoder.bytes_per_frame

        timestamp_ms = int(time.time() * 1000)
        frame_index = 0
        pcm_buffer = bytearray()

        try:
            with self._encoder.create_encoder() as encoder:
                async for chunk in audio_source:
                    if state.is_finished:
                        break
                    if not chunk:
                        continue

                    pcm_buffer.extend(chunk)
                    while len(pcm_buffer) >= bytes_per_frame:
                        pcm_frame = bytes(pcm_buffer[:bytes_per_frame])
                        del pcm_buffer[:bytes_per_frame]

                        opus_frame = encoder.encode(pcm_frame, samples_per_frame)
                        frame_state = (
                            FrameState.FRAME_STATE_FIRST
                            if frame_index == 0
                            else FrameState.FRAME_STATE_MIDDLE
                        )
                        msg = _build_asr_request(
                            opus_frame,
                            state.request_id,
                            frame_state,
                            timestamp_ms + frame_index * self.config.frame_duration_ms,
                        )
                        await ws.send(msg)
                        frame_index += 1

                # 结束：发送尾帧（补零或静音帧）并发送 FinishSession
                if not state.is_finished:
                    if pcm_buffer:
                        if len(pcm_buffer) < bytes_per_frame:
                            pcm_buffer.extend(b"\x00" * (bytes_per_frame - len(pcm_buffer)))
                        opus_frame = encoder.encode(bytes(pcm_buffer), samples_per_frame)
                        msg = _build_asr_request(
                            opus_frame,
                            state.request_id,
                            FrameState.FRAME_STATE_LAST,
                            timestamp_ms + frame_index * self.config.frame_duration_ms,
                        )
                        await ws.send(msg)
                    elif frame_index > 0:
                        silent_frame = b"\x00" * bytes_per_frame
                        opus_frame = encoder.encode(silent_frame, samples_per_frame)
                        msg = _build_asr_request(
                            opus_frame,
                            state.request_id,
                            FrameState.FRAME_STATE_LAST,
                            timestamp_ms + frame_index * self.config.frame_duration_ms,
                        )
                        await ws.send(msg)

                    await ws.send(
                        _build_finish_session(state.request_id, self.config.get_token())
                    )
        finally:
            state.send_done = True
            send_done_event.set()

    async def _initialize_session(
        self,
        ws: ClientConnection,
        state: _SessionState,
    ) -> AsyncIterator[ASRResponse]:
        token = self.config.get_token()

        await ws.send(_build_start_task(state.request_id, token))
        resp = await asyncio.wait_for(ws.recv(), timeout=self.config.connect_timeout)
        parsed = _parse_response(resp)
        if parsed.type == ResponseType.ERROR:
            raise ASRError(f"StartTask 失败：{parsed.error_msg}", parsed)
        yield parsed

        await ws.send(
            _build_start_session(state.request_id, token, self.config.session_config())
        )
        resp = await asyncio.wait_for(ws.recv(), timeout=self.config.connect_timeout)
        parsed = _parse_response(resp)
        if parsed.type == ResponseType.ERROR:
            raise ASRError(f"StartSession 失败：{parsed.error_msg}", parsed)
        yield parsed

    async def _send_audio(
        self,
        ws: ClientConnection,
        opus_frames: List[bytes],
        state: _SessionState,
        realtime: bool,
    ) -> None:
        timestamp_ms = int(time.time() * 1000)
        frame_interval = self.config.frame_duration_ms / 1000.0

        for i, opus_frame in enumerate(opus_frames):
            if state.is_finished:
                break
            if i == 0:
                frame_state = FrameState.FRAME_STATE_FIRST
            elif i == len(opus_frames) - 1:
                frame_state = FrameState.FRAME_STATE_LAST
            else:
                frame_state = FrameState.FRAME_STATE_MIDDLE

            msg = _build_asr_request(
                opus_frame,
                state.request_id,
                frame_state,
                timestamp_ms + i * self.config.frame_duration_ms,
            )
            await ws.send(msg)
            if realtime:
                await asyncio.sleep(frame_interval)

        if not state.is_finished:
            await ws.send(_build_finish_session(state.request_id, self.config.get_token()))

    async def _receive_responses(
        self,
        ws: ClientConnection,
        state: _SessionState,
        queue: asyncio.Queue[Optional[ASRResponse]],
    ) -> None:
        try:
            while not state.is_finished:
                response = await ws.recv()
                resp = _parse_response(response)

                if resp.type == ResponseType.ERROR:
                    state.error = resp
                    state.is_finished = True
                    await queue.put(resp)
                    break
                elif resp.type == ResponseType.SESSION_FINISHED:
                    state.is_finished = True
                    await queue.put(resp)
                    break
                elif resp.type == ResponseType.FINAL_RESULT:
                    if resp.text:
                        state.final_segments.append(resp.text)
                    await queue.put(resp)
                else:
                    await queue.put(resp)
        except websockets.exceptions.ConnectionClosed:
            state.is_finished = True
        finally:
            await queue.put(None)


def _build_start_task(request_id: str, token: str) -> bytes:
    request = AsrRequest()
    request.token = token
    request.service_name = "ASR"
    request.method_name = "StartTask"
    request.request_id = request_id
    return request.SerializeToString()


def _build_start_session(request_id: str, token: str, config: SessionConfig) -> bytes:
    request = AsrRequest()
    request.token = token
    request.service_name = "ASR"
    request.method_name = "StartSession"
    request.request_id = request_id
    request.payload = config.model_dump_json()
    return request.SerializeToString()


def _build_finish_session(request_id: str, token: str) -> bytes:
    request = AsrRequest()
    request.token = token
    request.service_name = "ASR"
    request.method_name = "FinishSession"
    request.request_id = request_id
    return request.SerializeToString()


def _build_asr_request(
    audio_data: bytes,
    request_id: str,
    frame_state: FrameState,
    timestamp_ms: int,
) -> bytes:
    request = AsrRequest()
    request.service_name = "ASR"
    request.method_name = "TaskRequest"
    request.payload = json.dumps({"extra": {}, "timestamp_ms": timestamp_ms})
    request.audio_data = audio_data
    request.request_id = request_id
    request.frame_state = frame_state
    return request.SerializeToString()


def _parse_response(data: Union[bytes, str]) -> ASRResponse:
    if isinstance(data, str):
        data = data.encode("utf-8")

    pb = AsrResponsePb()
    pb.ParseFromString(data)

    message_type = pb.message_type
    result_json = pb.result_json
    status_message = pb.status_message

    if message_type == "TaskStarted":
        return ASRResponse(type=ResponseType.TASK_STARTED)
    if message_type == "SessionStarted":
        return ASRResponse(type=ResponseType.SESSION_STARTED)
    if message_type == "SessionFinished":
        return ASRResponse(type=ResponseType.SESSION_FINISHED)
    if message_type in ("TaskFailed", "SessionFailed"):
        return ASRResponse(type=ResponseType.ERROR, error_msg=status_message)

    if not result_json:
        return ASRResponse(type=ResponseType.UNKNOWN)

    try:
        json_data = json.loads(result_json)
    except json.JSONDecodeError:
        return ASRResponse(type=ResponseType.UNKNOWN)

    results = json_data.get("results")
    extra = json_data.get("extra", {})

    if results is None:
        return ASRResponse(
            type=ResponseType.HEARTBEAT,
            packet_number=extra.get("packet_number", -1),
            raw_json=json_data,
        )

    if extra.get("vad_start"):
        return ASRResponse(
            type=ResponseType.VAD_START, vad_start=True, raw_json=json_data
        )

    text = ""
    is_interim = True
    vad_finished = False
    nonstream_result = False

    for r in results:
        if r.get("text"):
            text = r.get("text")
        if r.get("is_interim") is False:
            is_interim = False
        if r.get("is_vad_finished"):
            vad_finished = True
        if r.get("extra", {}).get("nonstream_result"):
            nonstream_result = True

    if nonstream_result or (not is_interim and vad_finished):
        return ASRResponse(
            type=ResponseType.FINAL_RESULT,
            text=text,
            is_final=True,
            vad_finished=vad_finished,
            raw_json=json_data,
        )

    return ASRResponse(
        type=ResponseType.INTERIM_RESULT,
        text=text,
        is_final=False,
        raw_json=json_data,
    )


async def transcribe(
    audio: Union[str, Path, bytes],
    *,
    config: Optional[ASRConfig] = None,
    on_interim: Optional[Callable[[str], None]] = None,
    realtime: bool = False,
) -> str:
    async with DoubaoASR(config) as asr:
        return await asr.transcribe(audio, on_interim=on_interim, realtime=realtime)


async def transcribe_stream(
    audio: Union[str, Path, bytes],
    *,
    config: Optional[ASRConfig] = None,
    realtime: bool = False,
) -> AsyncIterator[ASRResponse]:
    async with DoubaoASR(config) as asr:
        async for resp in asr.transcribe_stream(audio, realtime=realtime):
            yield resp


async def transcribe_realtime(
    audio_source: AsyncIterator[AudioChunk],
    *,
    config: Optional[ASRConfig] = None,
) -> AsyncIterator[ASRResponse]:
    async with DoubaoASR(config) as asr:
        async for resp in asr.transcribe_realtime(audio_source):
            yield resp
