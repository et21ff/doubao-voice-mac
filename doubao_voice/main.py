"""doubao-voice CLI 入口：macOS 全局热键 + 悬浮预览条 + 自动上屏."""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Union

import AppKit
from PyObjCTools import AppHelper

from .asr import (
    ASRConfig,
    DEFAULT_VOLC_CONFIG_PATH,
    DEFAULT_VOLC_RESOURCE_ID,
    VOLC_WS_URL,
    DoubaoASR,
    VolcengineASR,
    VolcengineASRConfig,
)
from .audio_capture import list_input_devices, resolve_input_device
from .hotkey import SUPPORTED_HOTKEYS, HotkeyListener, is_accessibility_trusted
from .hud import SUPPORTED_HUD_STYLES, OverlayHUD
from .paster import AutoPaster
from .worker import ASRWorker

DEFAULT_DOUBAOIME_CREDENTIAL_PATH = Path(
    "~/.config/doubao-voice-mac/credentials.json"
).expanduser()

logger = logging.getLogger("doubao_voice")


def _play_sound(name: str, volume: float = 0.25) -> None:
    def _play() -> None:
        sound = AppKit.NSSound.soundNamed_(name)
        if sound is not None:
            sound.setVolume_(volume)
            sound.play()

    AppHelper.callAfter(_play)


def _run_diagnostics(
    asr_client: Union[VolcengineASR, DoubaoASR], mic_selector: str
) -> int:
    print("== doubao-voice-mac 环境自检 ==")
    ok = True

    # 1. 麦克风设备
    try:
        import sounddevice as sd

        dev_idx, dev_name = resolve_input_device(mic_selector)
        sd.check_input_settings(
            device=dev_idx,
            samplerate=asr_client.config.sample_rate,
            channels=asr_client.config.channels,
            dtype="int16",
        )
        print(f"[OK] 已锁定麦克风 ({mic_selector}): [{dev_idx}] {dev_name}")
    except Exception as exc:
        print(f"[FAIL] 无法打开麦克风设备 ({mic_selector}): {exc}")
        ok = False

    # 2. 辅助功能权限
    if is_accessibility_trusted():
        print("[OK] macOS 辅助功能（Accessibility）权限已授予")
    else:
        print(
            "[WARN] 尚未授予辅助功能权限，请到「系统设置 → 隐私与安全性 → 辅助功能」勾选当前终端"
        )
        ok = False

    # 3. 后端检查与真实握手测试
    if isinstance(asr_client, VolcengineASR):
        cfg = asr_client.config
        print(f"[INFO] 当前后端: 火山引擎官方豆包大模型流式 ASR ({cfg.url})")
        try:
            cfg.ensure_credentials()
            print(f"[OK] 火山凭据已加载: {cfg.auth_mode_summary()}")
            print(f"     Resource ID: {cfg.resource_id}")
            asyncio.run(asr_client.verify_connection())
            print("[OK] 火山 WebSocket 鉴权与流式握手测试通过！")
        except Exception as exc:
            print(f"[FAIL] 火山 ASR 检查失败: {exc}")
            ok = False
    else:
        cfg = asr_client.config
        print("[INFO] 当前后端: doubaoime（非官方逆向协议）")
        try:
            from .asr.audio import AudioEncoder

            AudioEncoder(cfg).create_encoder()
            print("[OK] libopus 编码器加载正常")
        except Exception as exc:
            print(f"[FAIL] libopus 加载失败: {exc}")
            ok = False

        try:
            cfg.ensure_credentials()
            masked_token = (cfg.token or "")[:6] + "..." if cfg.token else "None"
            print(
                f"[OK] 豆包输入法凭据就绪: device_id={cfg.device_id}, token={masked_token}"
            )
            print(f"     凭据缓存路径: {cfg.credential_path}")
        except Exception as exc:
            print(f"[FAIL] 获取凭据失败: {exc}")
            ok = False

    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="doubao-voice",
        description="macOS 全局快捷键语音输入（火山引擎豆包流式 ASR + 实时悬浮条 + 无痕自动上屏）",
    )
    parser.add_argument(
        "--provider",
        default="volcengine",
        choices=["volcengine", "doubaoime"],
        help="语音识别后端（默认: volcengine 火山引擎官方大模型流式 ASR）",
    )
    parser.add_argument(
        "--hotkey",
        default="globe",
        choices=list(SUPPORTED_HOTKEYS.keys()),
        help="Push-to-Talk 全局热键（默认: globe 地球键）",
    )

    # 火山引擎官方 ASR 参数
    volc_group = parser.add_argument_group("火山引擎官方 ASR 选项 (--provider volcengine)")
    volc_group.add_argument(
        "--volc-config",
        type=Path,
        default=DEFAULT_VOLC_CONFIG_PATH,
        help=f"火山凭据 JSON 配置文件路径（默认: {DEFAULT_VOLC_CONFIG_PATH}）",
    )
    volc_group.add_argument(
        "--volc-api-key",
        default=None,
        help="新版 API Key（X-Api-Key），也可通过环境变量 VOLC_API_KEY 设置",
    )
    volc_group.add_argument(
        "--volc-app-key",
        default=None,
        help="旧版 App ID（X-Api-App-Key），也可通过 VOLC_APP_KEY / VOLC_APP_ID 设置",
    )
    volc_group.add_argument(
        "--volc-access-key",
        default=None,
        help="旧版 Access Token（X-Api-Access-Key），也可通过 VOLC_ACCESS_KEY / VOLC_ACCESS_TOKEN 设置",
    )
    volc_group.add_argument(
        "--volc-resource-id",
        default=None,
        help=f"资源 ID（默认: {DEFAULT_VOLC_RESOURCE_ID}；1.0 模型可填 volc.bigasr.sauc.duration）",
    )
    volc_group.add_argument(
        "--volc-url",
        default=VOLC_WS_URL,
        help=f"WebSocket 地址（默认: {VOLC_WS_URL}）",
    )
    volc_group.add_argument(
        "--no-itn",
        action="store_true",
        help="禁用数字/日期规范化（ITN）",
    )
    volc_group.add_argument(
        "--no-ddc",
        action="store_true",
        help="禁用语义顺滑（口语语气词/重复词过滤）",
    )

    # 旧版 doubaoime 参数
    ime_group = parser.add_argument_group("豆包输入法非官方协议选项 (--provider doubaoime)")
    ime_group.add_argument(
        "--credentials",
        type=Path,
        default=DEFAULT_DOUBAOIME_CREDENTIAL_PATH,
        help=f"虚拟设备凭据缓存文件路径（默认: {DEFAULT_DOUBAOIME_CREDENTIAL_PATH}）",
    )

    # 通用交互选项
    parser.add_argument(
        "--mic",
        default="builtin",
        help="麦克风选择：builtin（默认，自动锁定 Mac 内置麦克风，避免蓝牙耳机切通话模式）/ default（系统默认）/ 设备名关键词或编号",
    )
    parser.add_argument(
        "--list-mics",
        action="store_true",
        help="列出当前系统所有可用麦克风设备后退出",
    )
    parser.add_argument(
        "--hud-style",
        default="auto",
        choices=list(SUPPORTED_HUD_STYLES),
        help="悬浮预览条材质风格（默认: auto 自动跟随系统全局玻璃透明度；可选 glass-clear / glass-regular / frosted / none）",
    )
    parser.add_argument(
        "--no-punctuation",
        action="store_true",
        help="禁用自动标点",
    )
    parser.add_argument(
        "--no-sound",
        action="store_true",
        help="禁用开始/结束轻提示音",
    )
    parser.add_argument(
        "--no-restore-clipboard",
        action="store_true",
        help="粘贴后不还原原剪贴板内容",
    )
    parser.add_argument(
        "--restore-delay",
        type=float,
        default=0.40,
        help="粘贴后延迟还原剪贴板的秒数（默认: 0.40）",
    )
    parser.add_argument(
        "--min-hold-ms",
        type=int,
        default=180,
        help="最短按键时长毫秒数，低于此值且无语音则忽略防误触（默认: 180）",
    )
    parser.add_argument(
        "--use-proxy",
        action="store_true",
        help="允许通过系统/环境变量代理连接服务端（默认直连，延迟更低且避免 SOCKS 代理冲突）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="自检麦克风、权限与 ASR 鉴权握手后退出",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="输出详细调试日志",
    )
    return parser


def _build_asr_client(args: argparse.Namespace) -> Union[VolcengineASR, DoubaoASR]:
    if args.provider == "volcengine":
        cfg = VolcengineASRConfig(
            url=args.volc_url,
            resource_id=args.volc_resource_id,
            api_key=args.volc_api_key,
            app_key=args.volc_app_key,
            access_key=args.volc_access_key,
            config_path=args.volc_config,
            enable_punc=not args.no_punctuation,
            enable_itn=not args.no_itn,
            enable_ddc=not args.no_ddc,
            use_proxy=args.use_proxy,
        )
        return VolcengineASR(cfg)

    cfg = ASRConfig(
        credential_path=args.credentials,
        enable_punctuation=not args.no_punctuation,
        use_proxy=args.use_proxy,
    )
    return DoubaoASR(cfg)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.list_mics:
        print("当前可用麦克风输入设备：")
        for idx, name, sr in list_input_devices():
            print(f"  [{idx}] {name} ({sr:.0f}Hz)")
        try:
            chosen_idx, chosen_name = resolve_input_device(args.mic)
            print(f"\n当前 --mic={args.mic} 将选用: [{chosen_idx}] {chosen_name}")
        except Exception as exc:
            print(f"\n当前 --mic={args.mic} 匹配失败: {exc}")
        return 0

    asr_client = _build_asr_client(args)

    if args.check:
        return _run_diagnostics(asr_client, args.mic)

    # 初始化无 Dock 图标的后台 AppKit 应用
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    hotkey_spec = SUPPORTED_HOTKEYS[args.hotkey]
    hud = OverlayHUD(hotkey_label=hotkey_spec.label, style=args.hud_style)
    hud.setup()

    paster = AutoPaster(
        restore_clipboard=not args.no_restore_clipboard,
        restore_delay=args.restore_delay,
    )

    worker = ASRWorker(
        asr_client=asr_client,
        hud=hud,
        paster=paster,
        mic_device=args.mic,
        min_hold_ms=args.min_hold_ms,
        on_start_sound=None if args.no_sound else (lambda: _play_sound("Tink", 0.22)),
        on_stop_sound=None if args.no_sound else (lambda: _play_sound("Pop", 0.20)),
    )

    listener = HotkeyListener(
        hotkey_name=args.hotkey,
        on_press=worker.begin_recording,
        on_release=worker.finish_recording,
        on_cancel=worker.cancel_recording,
    )

    try:
        listener.start()
    except PermissionError as exc:
        logger.error("%s", exc)
        return 1

    if not is_accessibility_trusted():
        logger.warning(
            "未检测到辅助功能（Accessibility）权限！虽然能监听热键，但自动上屏（Cmd+V）可能被 macOS 拦截。"
            "请在「系统设置 → 隐私与安全性 → 辅助功能」中勾选当前终端后重启。"
        )

    worker.start()

    def _handle_signal(signum, frame) -> None:
        logger.info("收到退出信号，正在停止服务...")
        AppHelper.callAfter(AppHelper.stopEventLoop)

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    def _signal_heartbeat() -> None:
        AppHelper.callLater(0.5, _signal_heartbeat)

    AppHelper.callLater(0.5, _signal_heartbeat)

    try:
        mic_idx, mic_name = resolve_input_device(args.mic)
        mic_info = f"[{mic_idx}] {mic_name}"
    except Exception as exc:
        mic_info = f"未匹配 ({exc})"

    logger.info("========================================")
    logger.info("doubao-voice 已就绪（provider=%s）", args.provider)
    logger.info("锁定麦克风: %s (--mic=%s)", mic_info, args.mic)
    logger.info("按住 [%s] 说话，松手自动上屏；录音中按 [Esc] 取消", hotkey_spec.label)
    logger.info("按 Ctrl+C 退出")
    logger.info("========================================")

    try:
        AppHelper.runEventLoop(installInterrupt=False)
    finally:
        listener.stop()
        worker.shutdown()
        logger.info("已退出")

    return 0


if __name__ == "__main__":
    sys.exit(main())
