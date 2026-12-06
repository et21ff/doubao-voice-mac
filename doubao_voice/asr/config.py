"""ASR 配置与凭据持久化管理."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

from pydantic import BaseModel

from .constants import AID, USER_AGENT, WEBSOCKET_URL
from .device import DeviceCredentials, get_asr_token, register_device


class _AudioInfo(BaseModel):
    channel: int
    format: str
    sample_rate: int


class _SessionExtraConfig(BaseModel):
    app_name: str
    cell_compress_rate: int
    did: str
    enable_asr_threepass: bool
    enable_asr_twopass: bool
    input_mode: str


class SessionConfig(BaseModel):
    """ASR 任务开始前需要初始化 Session 的配置."""

    audio_info: _AudioInfo
    enable_punctuation: bool
    enable_speech_rejection: bool
    extra: _SessionExtraConfig


@dataclass
class ASRConfig:
    """ASR 配置，支持自动注册虚拟设备、拉取 Token 及本地文件缓存."""

    url: str = WEBSOCKET_URL
    aid: int = AID
    user_agent: str = USER_AGENT

    device_id: Optional[str] = None
    token: Optional[str] = None
    credential_path: Union[str, Path, None] = None

    # 音频配置
    sample_rate: int = 16000
    channels: int = 1
    frame_duration_ms: int = 20

    # 会话配置
    enable_punctuation: bool = True
    enable_speech_rejection: bool = False
    enable_asr_twopass: bool = True
    enable_asr_threepass: bool = True
    app_name: str = "com.android.chrome"

    # 连接配置
    connect_timeout: float = 10.0
    recv_timeout: float = 10.0
    finish_timeout: float = 5.0
    http_timeout: float = 10.0
    use_proxy: bool = False

    _credentials: Optional[DeviceCredentials] = field(default=None, repr=False)
    _initialized: bool = field(default=False, repr=False)

    def _load_credentials_from_file(self) -> Optional[DeviceCredentials]:
        if self.credential_path is None:
            return None

        path = Path(self.credential_path).expanduser()
        if not path.exists():
            return None

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return DeviceCredentials(**data)
        except (json.JSONDecodeError, OSError, ValueError):
            return None

    def _save_credentials_to_file(self, creds: DeviceCredentials) -> None:
        if self.credential_path is None:
            return

        path = Path(self.credential_path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(creds.model_dump(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def ensure_credentials(self) -> None:
        """同步确保 device_id 和 token 已初始化，并在有更新时回写缓存文件."""
        if self._initialized and self.device_id and self.token:
            return

        user_device_id = self.device_id
        user_token = self.token

        file_creds = self._load_credentials_from_file()
        if file_creds:
            self._credentials = file_creds
            if not self.device_id and file_creds.device_id:
                self.device_id = file_creds.device_id
            if not self.token and file_creds.token:
                self.token = file_creds.token

        need_save = False
        if not self.device_id:
            self._credentials = register_device(
                timeout=self.http_timeout, use_proxy=self.use_proxy
            )
            self.device_id = self._credentials.device_id
            need_save = True

        if not self.token:
            cdid = self._credentials.cdid if self._credentials else None
            self.token = get_asr_token(
                self.device_id,
                cdid,
                timeout=self.http_timeout,
                use_proxy=self.use_proxy,
            )
            need_save = True

        if self.credential_path and need_save:
            creds = self._credentials or DeviceCredentials(device_id=self.device_id)
            creds.device_id = self.device_id
            creds.token = self.token
            self._credentials = creds
            self._save_credentials_to_file(creds)

        if user_device_id is not None:
            self.device_id = user_device_id
        if user_token is not None:
            self.token = user_token

        self._initialized = True

    async def ensure_credentials_async(self) -> None:
        """异步安全地初始化凭据（在线程池执行同步 HTTP 请求，不阻塞事件循环）."""
        if self._initialized and self.device_id and self.token:
            return
        await asyncio.to_thread(self.ensure_credentials)

    def refresh_token(self) -> str:
        """强制重新拉取 token 并刷新缓存文件."""
        if not self.device_id:
            self._initialized = False
            self.ensure_credentials()
            assert self.token is not None
            return self.token

        cdid = self._credentials.cdid if self._credentials else None
        self.token = get_asr_token(
            self.device_id,
            cdid,
            timeout=self.http_timeout,
            use_proxy=self.use_proxy,
        )
        if self.credential_path:
            creds = self._credentials or DeviceCredentials(device_id=self.device_id)
            creds.device_id = self.device_id
            creds.token = self.token
            self._credentials = creds
            self._save_credentials_to_file(creds)
        self._initialized = True
        return self.token

    async def refresh_token_async(self) -> str:
        return await asyncio.to_thread(self.refresh_token)

    @property
    def ws_url(self) -> str:
        self.ensure_credentials()
        return f"{self.url}?aid={self.aid}&device_id={self.device_id}"

    @property
    def headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "proto-version": "v2",
            "x-custom-keepalive": "true",
        }

    def session_config(self) -> SessionConfig:
        self.ensure_credentials()
        assert self.device_id is not None
        audio_info = _AudioInfo(
            channel=self.channels,
            format="speech_opus",
            sample_rate=self.sample_rate,
        )
        extra = _SessionExtraConfig(
            app_name=self.app_name,
            cell_compress_rate=8,
            did=self.device_id,
            enable_asr_threepass=self.enable_asr_threepass,
            enable_asr_twopass=self.enable_asr_twopass,
            input_mode="tool",
        )
        return SessionConfig(
            audio_info=audio_info,
            enable_punctuation=self.enable_punctuation,
            enable_speech_rejection=self.enable_speech_rejection,
            extra=extra,
        )

    def get_token(self) -> str:
        self.ensure_credentials()
        assert self.token is not None
        return self.token
