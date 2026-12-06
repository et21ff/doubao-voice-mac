"""macOS 全局热键监听（基于 Quartz CGEventTap，支持 Push-to-Talk 与 Esc 取消）."""
from __future__ import annotations

import ctypes
import logging
from dataclasses import dataclass
from typing import Callable, Dict, Optional

import Quartz

logger = logging.getLogger(__name__)

# macOS virtual key codes
_KEYCODE_ESCAPE = 53


@dataclass(frozen=True)
class HotkeySpec:
    name: str
    keycodes: tuple[int, ...]
    modifier_mask: Optional[int] = None  # None 表示普通功能键（KeyDown/KeyUp）
    label: str = ""


SUPPORTED_HOTKEYS: Dict[str, HotkeySpec] = {
    "globe": HotkeySpec(
        name="globe",
        keycodes=(63, 179),
        modifier_mask=Quartz.kCGEventFlagMaskSecondaryFn,
        label="地球键 (🌐 / Fn)",
    ),
    "fn": HotkeySpec(
        name="fn",
        keycodes=(63, 179),
        modifier_mask=Quartz.kCGEventFlagMaskSecondaryFn,
        label="地球键 (🌐 / Fn)",
    ),
    "right_option": HotkeySpec(
        name="right_option",
        keycodes=(61,),
        modifier_mask=Quartz.kCGEventFlagMaskAlternate,
        label="右 Option (⌥)",
    ),
    "left_option": HotkeySpec(
        name="left_option",
        keycodes=(58,),
        modifier_mask=Quartz.kCGEventFlagMaskAlternate,
        label="左 Option (⌥)",
    ),
    "right_command": HotkeySpec(
        name="right_command",
        keycodes=(54,),
        modifier_mask=Quartz.kCGEventFlagMaskCommand,
        label="右 Command (⌘)",
    ),
    "right_shift": HotkeySpec(
        name="right_shift",
        keycodes=(60,),
        modifier_mask=Quartz.kCGEventFlagMaskShift,
        label="右 Shift (⇧)",
    ),
    "right_control": HotkeySpec(
        name="right_control",
        keycodes=(62,),
        modifier_mask=Quartz.kCGEventFlagMaskControl,
        label="右 Control (⌃)",
    ),
    "f5": HotkeySpec(name="f5", keycodes=(96,), modifier_mask=None, label="F5"),
    "f6": HotkeySpec(name="f6", keycodes=(97,), modifier_mask=None, label="F6"),
    "f18": HotkeySpec(name="f18", keycodes=(79,), modifier_mask=None, label="F18"),
    "f19": HotkeySpec(name="f19", keycodes=(80,), modifier_mask=None, label="F19"),
}


def is_accessibility_trusted() -> bool:
    """检查当前进程是否已获得 macOS 辅助功能权限."""
    try:
        app_services = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(app_services.AXIsProcessTrusted())
    except Exception:
        return False


class HotkeyListener:
    """监听全局按住说话（Push-to-Talk）热键，运行在主线程 CFRunLoop 中."""

    def __init__(
        self,
        hotkey_name: str,
        on_press: Callable[[], None],
        on_release: Callable[[], None],
        on_cancel: Callable[[], None],
    ) -> None:
        if hotkey_name not in SUPPORTED_HOTKEYS:
            supported = ", ".join(SUPPORTED_HOTKEYS.keys())
            raise ValueError(f"不支持的热键 '{hotkey_name}'，可选: {supported}")

        self.spec = SUPPORTED_HOTKEYS[hotkey_name]
        self._on_press = on_press
        self._on_release = on_release
        self._on_cancel = on_cancel

        self._is_pressed = False
        self._cancelled_during_hold = False
        self._tap = None
        self._runloop_source = None

    def start(self) -> None:
        """创建 CGEventTap 并挂载到当前主线程 RunLoop."""
        event_mask = (
            Quartz.CGEventMaskBit(Quartz.kCGEventFlagsChanged)
            | Quartz.CGEventMaskBit(Quartz.kCGEventKeyDown)
            | Quartz.CGEventMaskBit(Quartz.kCGEventKeyUp)
        )

        self._tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionDefault,
            event_mask,
            self._handle_event,
            None,
        )
        if self._tap is None:
            raise PermissionError(
                "无法创建全局快捷键监听（CGEventTapCreate 返回 None）。\n"
                "请在「系统设置 → 隐私与安全性」中为当前终端/Python 授予：\n"
                "  1. 辅助功能（Accessibility）\n"
                "  2. 输入监控（Input Monitoring）\n"
                "授权后请重新运行本脚本。"
            )

        self._runloop_source = Quartz.CFMachPortCreateRunLoopSource(
            None, self._tap, 0
        )
        Quartz.CFRunLoopAddSource(
            Quartz.CFRunLoopGetCurrent(),
            self._runloop_source,
            Quartz.kCFRunLoopCommonModes,
        )
        Quartz.CGEventTapEnable(self._tap, True)
        logger.info("全局热键已启用: %s (%s)", self.spec.label, self.spec.name)

    def stop(self) -> None:
        if self._tap is not None:
            Quartz.CGEventTapEnable(self._tap, False)
        if self._runloop_source is not None:
            Quartz.CFRunLoopRemoveSource(
                Quartz.CFRunLoopGetCurrent(),
                self._runloop_source,
                Quartz.kCFRunLoopCommonModes,
            )
        self._runloop_source = None
        self._tap = None

    def _handle_event(self, proxy, event_type, event, refcon):
        # 系统超时或偶发禁用 tap 时自动恢复
        if event_type in (
            Quartz.kCGEventTapDisabledByTimeout,
            Quartz.kCGEventTapDisabledByUserInput,
        ):
            logger.warning("CGEventTap 被系统暂停，正在自动恢复...")
            if self._tap is not None:
                Quartz.CGEventTapEnable(self._tap, True)
            return event

        keycode = Quartz.CGEventGetIntegerValueField(
            event, Quartz.kCGKeyboardEventKeycode
        )
        flags = Quartz.CGEventGetFlags(event)

        # 1) 修饰键模式（如地球键 Globe/Fn、Right Option）
        if self.spec.modifier_mask is not None:
            if event_type == Quartz.kCGEventFlagsChanged and keycode in self.spec.keycodes:
                pressed_now = bool(flags & self.spec.modifier_mask)
                logger.debug(
                    "FlagsChanged keycode=%s flags=0x%x pressed=%s",
                    keycode,
                    flags,
                    pressed_now,
                )
                if pressed_now and not self._is_pressed:
                    self._is_pressed = True
                    self._cancelled_during_hold = False
                    logger.debug("热键按下: %s", self.spec.name)
                    self._on_press()
                elif not pressed_now and self._is_pressed:
                    self._is_pressed = False
                    was_cancelled = self._cancelled_during_hold
                    self._cancelled_during_hold = False
                    logger.debug("热键松开: %s (cancelled=%s)", self.spec.name, was_cancelled)
                    if not was_cancelled:
                        self._on_release()
                return event

            # 按住修饰键期间如果按了 Esc -> 取消录音并吞掉 Esc
            if self._is_pressed and event_type == Quartz.kCGEventKeyDown:
                if keycode == _KEYCODE_ESCAPE:
                    if not self._cancelled_during_hold:
                        self._cancelled_during_hold = True
                        logger.info("检测到 Esc，取消本次语音识别")
                        self._on_cancel()
                    return None

                # 按住修饰键期间如果按了其他常规键（例如右 Option + 某字母快捷键）-> 取消录音，不干扰组合键
                if not self._cancelled_during_hold:
                    self._cancelled_during_hold = True
                    logger.debug("检测到组合按键 (keycode=%s)，取消语音触发", keycode)
                    self._on_cancel()
                return event

            return event

        # 2) 普通功能键模式（如 F5 / F18）
        is_autorepeat = bool(
            Quartz.CGEventGetIntegerValueField(
                event, Quartz.kCGKeyboardEventAutorepeat
            )
        )
        if keycode in self.spec.keycodes:
            if event_type == Quartz.kCGEventKeyDown:
                if not is_autorepeat and not self._is_pressed:
                    self._is_pressed = True
                    self._cancelled_during_hold = False
                    self._on_press()
                return None  # 吞掉功能键自身，避免触发前台应用快捷键
            if event_type == Quartz.kCGEventKeyUp:
                if self._is_pressed:
                    self._is_pressed = False
                    was_cancelled = self._cancelled_during_hold
                    self._cancelled_during_hold = False
                    if not was_cancelled:
                        self._on_release()
                return None

        if self._is_pressed and event_type == Quartz.kCGEventKeyDown and keycode == _KEYCODE_ESCAPE:
            if not self._cancelled_during_hold:
                self._cancelled_during_hold = True
                logger.info("检测到 Esc，取消本次语音识别")
                self._on_cancel()
            return None

        return event
