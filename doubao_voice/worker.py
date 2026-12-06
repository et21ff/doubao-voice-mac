"""后台 asyncio 线程：管理实时 ASR 会话生命周期、音频流与上屏触发."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Union

from .asr import (
    ASRConfig,
    ASRError,
    DoubaoASR,
    ResponseType,
    VolcengineASR,
    VolcengineASRConfig,
)
from .audio_capture import MicCapture
from .hud import OverlayHUD
from .paster import AutoPaster

logger = logging.getLogger(__name__)

AnyASRClient = Union[VolcengineASR, DoubaoASR]
AnyASRConfig = Union[VolcengineASRConfig, ASRConfig]


@dataclass
class _ActiveSession:
    session_id: int
    started_at: float
    mic: MicCapture
    task: Optional[asyncio.Task] = None
    final_segments: List[str] = field(default_factory=list)
    latest_interim: str = ""
    cancelled: bool = False
    releasing: bool = False

    def current_display_text(self) -> str:
        prefix = "".join(self.final_segments)
        if self.latest_interim and not prefix.endswith(self.latest_interim):
            return prefix + self.latest_interim
        return prefix


class ASRWorker:
    """独立后台事件循环线程，衔接主线程热键/HUD 与异步 WebSocket ASR."""

    def __init__(
        self,
        asr_client: AnyASRClient,
        hud: OverlayHUD,
        paster: AutoPaster,
        *,
        mic_device: str = "builtin",
        min_hold_ms: int = 180,
        on_start_sound: Optional[Callable[[], None]] = None,
        on_stop_sound: Optional[Callable[[], None]] = None,
    ) -> None:
        self._asr = asr_client
        self._config: AnyASRConfig = asr_client.config
        self._hud = hud
        self._paster = paster
        self._mic_device = mic_device
        self._min_hold_ms = min_hold_ms
        self._on_start_sound = on_start_sound
        self._on_stop_sound = on_stop_sound

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="doubao-asr-worker", daemon=True
        )
        self._session_counter = 0
        self._current: Optional[_ActiveSession] = None

    def start(self) -> None:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._warm_up(), self._loop)

    def shutdown(self) -> None:
        if not self._loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(self._cancel_active(), self._loop)
            try:
                fut.result(timeout=1.5)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    async def _warm_up(self) -> None:
        try:
            await self._config.ensure_credentials_async()
            if isinstance(self._config, VolcengineASRConfig):
                logger.info(
                    "火山 ASR 凭据已就绪 (%s, resource_id=%s)",
                    self._config.auth_mode_summary(),
                    self._config.resource_id,
                )
            else:
                logger.info(
                    "ASR 凭据已就绪 (device_id=%s, cache=%s)",
                    self._config.device_id,
                    self._config.credential_path,
                )
        except Exception as exc:
            logger.warning("凭据预热失败: %s", exc)

    # ---- 主线程调用的触发接口 ----

    def begin_recording(self) -> None:
        asyncio.run_coroutine_threadsafe(self._begin_recording(), self._loop)

    def finish_recording(self) -> None:
        asyncio.run_coroutine_threadsafe(self._finish_recording(), self._loop)

    def cancel_recording(self) -> None:
        asyncio.run_coroutine_threadsafe(self._cancel_active(), self._loop)

    # ---- 协程实现 ----

    async def _begin_recording(self) -> None:
        await self._cancel_active()

        self._session_counter += 1
        sid = self._session_counter

        mic = MicCapture(
            loop=self._loop,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            frame_duration_ms=self._config.frame_duration_ms,
            device_selector=self._mic_device,
            on_level=self._hud.update_level,
        )
        try:
            mic.start()
        except Exception as exc:
            logger.error("打开麦克风失败: %s", exc)
            self._hud.show_error(f"麦克风不可用: {exc}")
            return

        session = _ActiveSession(
            session_id=sid,
            started_at=time.monotonic(),
            mic=mic,
        )
        self._current = session

        if self._on_start_sound:
            self._on_start_sound()
        self._hud.show_listening()

        session.task = asyncio.create_task(self._run_session(session))

    async def _finish_recording(self) -> None:
        session = self._current
        if session is None or session.cancelled or session.releasing:
            return

        hold_ms = (time.monotonic() - session.started_at) * 1000.0
        if hold_ms < self._min_hold_ms and not session.current_display_text():
            logger.debug("按键时长 %.0fms 过短且无识别内容，视为误触忽略", hold_ms)
            await self._cancel_active()
            return

        session.releasing = True
        if self._on_stop_sound:
            self._on_stop_sound()
        self._hud.show_finalizing(session.current_display_text())
        session.mic.stop()

    async def _cancel_active(self) -> None:
        session = self._current
        if session is None:
            return

        session.cancelled = True
        session.mic.stop()
        if session.task and not session.task.done():
            session.task.cancel()
        self._current = None
        self._hud.hide()

    async def _run_session(self, session: _ActiveSession) -> None:
        try:
            async for resp in self._asr.transcribe_realtime(session.mic.chunks()):
                if session.cancelled or self._current is not session:
                    return

                if resp.type == ResponseType.INTERIM_RESULT:
                    if resp.text:
                        session.latest_interim = resp.text
                        if session.releasing:
                            self._hud.show_finalizing(session.current_display_text())
                        else:
                            self._hud.update_text(session.current_display_text())

                elif resp.type == ResponseType.FINAL_RESULT:
                    if resp.text:
                        session.final_segments.append(resp.text)
                        session.latest_interim = ""
                        if session.releasing:
                            self._hud.show_finalizing(session.current_display_text())
                        else:
                            self._hud.update_text(session.current_display_text())

                elif resp.type == ResponseType.ERROR:
                    raise ASRError(resp.error_msg, resp)

            if session.cancelled or self._current is not session:
                return

            final_text = "".join(session.final_segments).strip()
            if not final_text:
                final_text = session.latest_interim.strip()

            self._hud.hide()
            if final_text:
                self._paster.paste_text(final_text)
            else:
                logger.info("本次录音未检测到有效语音文本")

        except asyncio.CancelledError:
            return
        except Exception as exc:
            if session.cancelled or self._current is not session:
                return
            logger.error("ASR 识别异常: %s", exc)
            self._hud.show_error(str(exc))

            # 仅非官方 doubaoime provider 支持自动刷新动态 token
            if isinstance(self._config, ASRConfig):
                err_lower = str(exc).lower()
                if any(
                    k in err_lower
                    for k in ("token", "auth", "401", "403", "starttask", "startsession")
                ):
                    logger.info("尝试在后台刷新 ASR token...")
                    try:
                        await self._config.refresh_token_async()
                    except Exception as refresh_exc:
                        logger.warning("刷新 token 失败: %s", refresh_exc)
        finally:
            session.mic.stop()
            if self._current is session:
                self._current = None
