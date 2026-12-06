"""macOS 原生真·通透毛玻璃 / 液态玻璃质感无焦点悬浮胶囊预览条.

核心渲染架构（解决 Nix Python 链接 macOS 14.4 SDK 导致 NSGlassEffectView 退化为不透明的问题）：
  root_view (clear)
   ├── backdrop_view : NSVisualEffectView (BehindWindow + Active + maskImage 矢量圆角，真 WindowServer 实时背景模糊)
   ├── rim_view      : 0.75px 液态玻璃高光描边（顶部柔光 + 边缘细线，自动适配深浅色）
   ├── wave_container: 左侧 4 柱实时声波条（100% 锐利不随背景变淡）
   └── label         : SF Pro 实时文字（100% 锐利，深浅色自适应）

默认 `auto` 模式每次弹出时实时读取 macOS 全局 `NSGlassTintAmount` 与「降低透明度」设置，
直接控制底层玻璃通透度，做到真正看得透背景且跟随系统全局透明度。
"""
from __future__ import annotations

import logging
import math
import time
from typing import List, Optional

import AppKit
import Foundation
import objc
import Quartz  # noqa: F401 - 注册 CGColorRef 桥接
from PyObjCTools import AppHelper

logger = logging.getLogger(__name__)

SUPPORTED_HUD_STYLES = ("auto", "glass-clear", "glass-regular", "frosted", "none")

_MIN_WIDTH = 136.0
_MAX_WIDTH = 520.0
_MIN_HEIGHT = 42.0
_MAX_HEIGHT = 114.0
_PAD_LEFT = 16.0
_PAD_RIGHT = 18.0
_PAD_Y = 10.0

_WAVE_BAR_COUNT = 4
_WAVE_BAR_WIDTH = 3.0
_WAVE_BAR_GAP = 3.0
_WAVE_MIN_H = 5.0
_WAVE_MAX_H = 18.0
_WAVE_WIDTH = _WAVE_BAR_COUNT * _WAVE_BAR_WIDTH + (_WAVE_BAR_COUNT - 1) * _WAVE_BAR_GAP
_WAVE_TEXT_GAP = 12.0
_BOTTOM_OFFSET = 76.0


def _read_global_glass_tint_amount() -> Optional[float]:
    """读取 macOS 全局玻璃透明度/着色比例（0.0 最通透 ~ 1.0 最厚重）."""
    try:
        ud = Foundation.NSUserDefaults.standardUserDefaults()
        global_domain = ud.persistentDomainForName_(Foundation.NSGlobalDomain)
        if global_domain is None:
            return None
        val = global_domain.get("NSGlassTintAmount")
        if val is None:
            return None
        return max(0.0, min(1.0, float(val)))
    except Exception:
        return None


def _should_reduce_transparency() -> bool:
    try:
        return bool(
            AppKit.NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceTransparency()
        )
    except Exception:
        return False


def _make_pill_mask_image(width: float, height: float, radius: float) -> AppKit.NSImage:
    """生成精准抗锯齿胶囊蒙版，供 NSVisualEffectView.setMaskImage_ 裁剪真实背景模糊."""
    size = Foundation.NSMakeSize(width, height)
    img = AppKit.NSImage.alloc().initWithSize_(size)
    img.lockFocus()
    AppKit.NSColor.clearColor().set()
    AppKit.NSRectFill(Foundation.NSMakeRect(0, 0, width, height))
    AppKit.NSColor.blackColor().set()
    path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        Foundation.NSMakeRect(0, 0, width, height),
        radius,
        radius,
    )
    path.fill()
    img.unlockFocus()
    return img


class _NonActivatingPanel(AppKit.NSPanel):
    """永不抢占输入焦点的 NSPanel，确保松手后粘贴准确落入原输入框."""

    def canBecomeKeyWindow(self) -> bool:  # noqa: N802
        return False

    def canBecomeMainWindow(self) -> bool:  # noqa: N802
        return False


class _GlassRimView(AppKit.NSView):
    """绘制液态玻璃边缘高光与极轻内衬层，不干扰底层 CABackdropLayer 模糊."""

    def initWithFrame_(self, frame):  # noqa: N802
        self = objc.super(_GlassRimView, self).initWithFrame_(frame)
        if self is not None:
            self._corner_radius = _MIN_HEIGHT / 2.0
            self._reduce_transparency = False
        return self

    def setCornerRadius_(self, radius: float) -> None:  # noqa: N802
        self._corner_radius = radius
        self.setNeedsDisplay_(True)

    def setReduceTransparency_(self, reduced: bool) -> None:  # noqa: N802
        self._reduce_transparency = bool(reduced)
        self.setNeedsDisplay_(True)

    def _is_dark(self) -> bool:
        try:
            app_name = self.effectiveAppearance().bestMatchFromAppearancesWithNames_(
                [AppKit.NSAppearanceNameAqua, AppKit.NSAppearanceNameDarkAqua]
            )
            return app_name == AppKit.NSAppearanceNameDarkAqua
        except Exception:
            return False

    def drawRect_(self, dirty_rect) -> None:  # noqa: N802
        bounds = self.bounds()
        r = getattr(self, "_corner_radius", _MIN_HEIGHT / 2.0)
        reduced = getattr(self, "_reduce_transparency", False)
        is_dark = self._is_dark()

        # 降低透明度时绘制纯系统背景色
        if reduced:
            AppKit.NSColor.windowBackgroundColor().setFill()
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                bounds, r, r
            ).fill()

        # 外圈液态玻璃细高光描边
        inset_rect = Foundation.NSInsetRect(bounds, 0.5, 0.5)
        outer_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            inset_rect, max(0.0, r - 0.5), max(0.0, r - 0.5)
        )
        outer_path.setLineWidth_(1.0)
        if is_dark:
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.24).setStroke()
        else:
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.62).setStroke()
        outer_path.stroke()

        # 极细外轮廓暗线，确保浅色壁纸上依然轮廓利落
        if not is_dark:
            edge_rect = Foundation.NSInsetRect(bounds, 0.25, 0.25)
            edge_path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                edge_rect, max(0.0, r - 0.25), max(0.0, r - 0.25)
            )
            edge_path.setLineWidth_(0.5)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.12).setStroke()
            edge_path.stroke()


class OverlayHUD:
    """真·通透毛玻璃/液态玻璃质感动态自适应胶囊悬浮条（线程安全）."""

    def __init__(self, hotkey_label: str = "地球键", style: str = "auto") -> None:
        if style not in SUPPORTED_HUD_STYLES:
            raise ValueError(
                f"不支持的 HUD 风格 '{style}'，可选: {', '.join(SUPPORTED_HUD_STYLES)}"
            )
        self._hotkey_label = hotkey_label
        self._hud_style = style

        self._panel: Optional[_NonActivatingPanel] = None
        self._root_view: Optional[AppKit.NSView] = None
        self._backdrop_view: Optional[AppKit.NSVisualEffectView] = None
        self._rim_view: Optional[_GlassRimView] = None
        self._wave_container: Optional[AppKit.NSView] = None
        self._wave_bars: List[AppKit.NSView] = []
        self._label: Optional[AppKit.NSTextField] = None

        self._hide_token = 0
        self._is_visible = False
        self._mode = "idle"  # idle | listening | finalizing | error
        self._smoothed_level = 0.0
        self._phase = 0.0
        self._last_mask_key: tuple[int, int, int] = (0, 0, 0)

    def setup(self) -> None:
        """必须在主线程调用：初始化隐藏的悬浮窗口."""
        if self._hud_style == "none":
            return

        init_rect = Foundation.NSMakeRect(0, 0, _MIN_WIDTH, _MIN_HEIGHT)
        style_mask = (
            AppKit.NSWindowStyleMaskBorderless
            | AppKit.NSWindowStyleMaskNonactivatingPanel
        )
        panel = _NonActivatingPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            init_rect,
            style_mask,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        panel.setLevel_(AppKit.NSStatusWindowLevel)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setFloatingPanel_(True)
        panel.setAlphaValue_(0.0)
        panel.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorTransient
            | AppKit.NSWindowCollectionBehaviorIgnoresCycle
        )

        # 根容器（透明，承载同级的背景模糊层 + 玻璃描边层 + 前景内容层）
        root_view = AppKit.NSView.alloc().initWithFrame_(init_rect)

        # 1) 真实背景模糊层：严格使用 maskImage 裁剪，不调用 setWantsLayer_，避免破坏 BehindWindow 模糊
        backdrop = AppKit.NSVisualEffectView.alloc().initWithFrame_(init_rect)
        backdrop.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        backdrop.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
        backdrop.setState_(AppKit.NSVisualEffectStateActive)
        backdrop.setMaskImage_(_make_pill_mask_image(_MIN_WIDTH, _MIN_HEIGHT, _MIN_HEIGHT / 2.0))
        root_view.addSubview_(backdrop)

        # 2) 液态玻璃边缘高光描边层
        rim_view = _GlassRimView.alloc().initWithFrame_(init_rect)
        rim_view.setCornerRadius_(_MIN_HEIGHT / 2.0)
        root_view.addSubview_(rim_view)

        # 3) 左侧 4 柱实时声波条（与 backdrop 同级，前景保持 100% 锐利）
        wave_rect = Foundation.NSMakeRect(
            _PAD_LEFT,
            (_MIN_HEIGHT - _WAVE_MAX_H) / 2.0,
            _WAVE_WIDTH,
            _WAVE_MAX_H,
        )
        wave_container = AppKit.NSView.alloc().initWithFrame_(wave_rect)
        wave_container.setWantsLayer_(True)

        wave_bars: List[AppKit.NSView] = []
        accent = self._bar_color("listening")
        for i in range(_WAVE_BAR_COUNT):
            bx = i * (_WAVE_BAR_WIDTH + _WAVE_BAR_GAP)
            bh = _WAVE_MIN_H
            by = (_WAVE_MAX_H - bh) / 2.0
            bar = AppKit.NSView.alloc().initWithFrame_(
                Foundation.NSMakeRect(bx, by, _WAVE_BAR_WIDTH, bh)
            )
            bar.setWantsLayer_(True)
            bar_layer = bar.layer()
            bar_layer.setCornerRadius_(_WAVE_BAR_WIDTH / 2.0)
            bar_layer.setBackgroundColor_(accent.CGColor())
            wave_container.addSubview_(bar)
            wave_bars.append(bar)
        root_view.addSubview_(wave_container)

        # 4) 苹果原生 SF Pro 文本标签
        text_x = _PAD_LEFT + _WAVE_WIDTH + _WAVE_TEXT_GAP
        label_rect = Foundation.NSMakeRect(text_x, _PAD_Y, 80.0, 22.0)
        label = AppKit.NSTextField.alloc().initWithFrame_(label_rect)
        label.setBezeled_(False)
        label.setDrawsBackground_(False)
        label.setEditable_(False)
        label.setSelectable_(False)
        label.setFont_(
            AppKit.NSFont.systemFontOfSize_weight_(14.5, AppKit.NSFontWeightMedium)
        )
        label.setTextColor_(AppKit.NSColor.labelColor())
        label.setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
        label.setUsesSingleLineMode_(False)
        label.cell().setWraps_(True)
        label.cell().setTruncatesLastVisibleLine_(True)
        root_view.addSubview_(label)

        panel.setContentView_(root_view)
        self._panel = panel
        self._root_view = root_view
        self._backdrop_view = backdrop
        self._rim_view = rim_view
        self._wave_container = wave_container
        self._wave_bars = wave_bars
        self._label = label
        self._last_mask_key = (int(_MIN_WIDTH), int(_MIN_HEIGHT), int(_MIN_HEIGHT / 2.0))

        self._sync_system_transparency()

    def _sync_system_transparency(self) -> None:
        """实时同步 macOS 全局透明度设置（NSGlassTintAmount 与降低透明度）."""
        if self._backdrop_view is None or self._rim_view is None:
            return

        reduce_trans = _should_reduce_transparency()
        tint_amount = _read_global_glass_tint_amount()
        self._rim_view.setReduceTransparency_(reduce_trans)

        if reduce_trans:
            self._backdrop_view.setState_(AppKit.NSVisualEffectStateInactive)
            self._backdrop_view.setAlphaValue_(1.0)
            return

        self._backdrop_view.setState_(AppKit.NSVisualEffectStateActive)

        if self._hud_style == "glass-clear":
            self._backdrop_view.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
            self._backdrop_view.setAlphaValue_(0.50)
        elif self._hud_style == "glass-regular":
            self._backdrop_view.setMaterial_(AppKit.NSVisualEffectMaterialHUDWindow)
            self._backdrop_view.setAlphaValue_(0.78)
        elif self._hud_style == "frosted":
            self._backdrop_view.setMaterial_(AppKit.NSVisualEffectMaterialPopover)
            self._backdrop_view.setAlphaValue_(0.90)
        else:
            # auto：跟随 macOS 全局 NSGlassTintAmount（0.0 -> 0.50 最通透；1.0 -> 0.96 最厚重）
            t = 0.25 if tint_amount is None else tint_amount
            material = (
                AppKit.NSVisualEffectMaterialHUDWindow
                if t < 0.45
                else AppKit.NSVisualEffectMaterialPopover
            )
            backdrop_alpha = 0.50 + 0.46 * t
            self._backdrop_view.setMaterial_(material)
            self._backdrop_view.setAlphaValue_(backdrop_alpha)

    # ---- 线程安全外部接口 ----

    def show_listening(self) -> None:
        if self._hud_style == "none":
            return
        AppHelper.callAfter(self._enter_listening)

    def update_level(self, level: float) -> None:
        if self._hud_style == "none":
            return
        clamped = max(0.0, min(1.0, float(level)))
        AppHelper.callAfter(self._apply_level, clamped)

    def update_text(self, text: str) -> None:
        if self._hud_style == "none":
            return
        display = text.strip()
        if not display:
            return
        if len(display) > 96:
            display = "…" + display[-94:]
        AppHelper.callAfter(self._update_ui, display, "listening", False, True)

    def show_finalizing(self, text: str = "") -> None:
        if self._hud_style == "none":
            return
        display = text.strip()
        if display:
            if len(display) > 96:
                display = "…" + display[-94:]
        else:
            display = "识别中…"
        AppHelper.callAfter(
            self._update_ui, display, "finalizing", not bool(text.strip()), True
        )

    def show_error(self, message: str, duration: float = 2.2) -> None:
        if self._hud_style == "none":
            return
        short = message.strip().splitlines()[0][:64]
        AppHelper.callAfter(self._show_transient, short, "error", duration)

    def hide(self) -> None:
        if self._hud_style == "none":
            return
        AppHelper.callAfter(self._hide_now)

    # ---- 主线程内部实现 ----

    def _bar_color(self, mode: str) -> AppKit.NSColor:
        if mode == "listening":
            return AppKit.NSColor.systemRedColor()
        if mode == "finalizing":
            return AppKit.NSColor.systemOrangeColor()
        if mode == "error":
            return AppKit.NSColor.systemPinkColor()
        return AppKit.NSColor.secondaryLabelColor()

    def _active_screen_frame(self) -> Foundation.NSRect:
        mouse = AppKit.NSEvent.mouseLocation()
        for screen in AppKit.NSScreen.screens():
            frame = screen.frame()
            if Foundation.NSPointInRect(mouse, frame):
                return screen.visibleFrame()
        main_screen = AppKit.NSScreen.mainScreen()
        if main_screen is not None:
            return main_screen.visibleFrame()
        return Foundation.NSMakeRect(0, 0, 1440, 900)

    def _enter_listening(self) -> None:
        self._sync_system_transparency()
        self._smoothed_level = 0.08
        self._update_ui("聆听中…", "listening", True, True)

    def _apply_level(self, level: float) -> None:
        if not self._is_visible or self._mode != "listening":
            return
        if level > self._smoothed_level:
            self._smoothed_level = self._smoothed_level * 0.45 + level * 0.55
        else:
            self._smoothed_level = self._smoothed_level * 0.72 + level * 0.28
        self._phase += 0.65
        self._render_waveform(self._smoothed_level, self._mode)

    def _render_waveform(self, level: float, mode: str) -> None:
        if not self._wave_bars:
            return
        color_cg = self._bar_color(mode).CGColor()
        weights = (0.62, 1.0, 0.88, 0.58)
        now = time.monotonic()

        for i, bar in enumerate(self._wave_bars):
            bar.layer().setBackgroundColor_(color_cg)
            if mode == "listening":
                wave = 0.55 + 0.45 * math.sin(self._phase + i * 1.15)
                amp = max(0.08, level) * weights[i] * wave
                bh = _WAVE_MIN_H + (_WAVE_MAX_H - _WAVE_MIN_H) * min(1.0, amp)
            elif mode == "finalizing":
                pulse = 0.5 + 0.5 * math.sin(now * 8.0 + i * 0.9)
                bh = _WAVE_MIN_H + 5.0 * pulse
            else:
                bh = _WAVE_MIN_H

            bx = i * (_WAVE_BAR_WIDTH + _WAVE_BAR_GAP)
            by = (_WAVE_MAX_H - bh) / 2.0
            bar.setFrame_(Foundation.NSMakeRect(bx, by, _WAVE_BAR_WIDTH, bh))

    def _update_ui(
        self,
        text: str,
        mode: str,
        muted: bool,
        show: bool,
    ) -> None:
        if (
            self._panel is None
            or self._root_view is None
            or self._backdrop_view is None
            or self._rim_view is None
            or self._wave_container is None
            or self._label is None
        ):
            return

        self._hide_token += 1
        self._mode = mode

        self._label.setStringValue_(text)
        self._label.setTextColor_(
            AppKit.NSColor.secondaryLabelColor()
            if muted
            else AppKit.NSColor.labelColor()
        )
        self._render_waveform(self._smoothed_level, mode)

        text_x = _PAD_LEFT + _WAVE_WIDTH + _WAVE_TEXT_GAP
        max_text_w = _MAX_WIDTH - text_x - _PAD_RIGHT

        single_size = self._label.cell().cellSizeForBounds_(
            Foundation.NSMakeRect(0, 0, 10000.0, 32.0)
        )
        if single_size.width <= max_text_w:
            text_w = max(48.0, math.ceil(single_size.width) + 4.0)
            text_h = max(20.0, math.ceil(single_size.height) + 1.0)
        else:
            text_w = max_text_w
            multi_size = self._label.cell().cellSizeForBounds_(
                Foundation.NSMakeRect(0, 0, text_w, _MAX_HEIGHT - _PAD_Y * 2)
            )
            text_h = max(
                20.0, min(math.ceil(multi_size.height) + 2.0, _MAX_HEIGHT - _PAD_Y * 2)
            )

        hud_w = max(_MIN_WIDTH, min(_MAX_WIDTH, text_x + text_w + _PAD_RIGHT))
        hud_h = max(_MIN_HEIGHT, text_h + _PAD_Y * 2)
        radius = min(hud_h / 2.0, 22.0)

        vis = self._active_screen_frame()
        x = vis.origin.x + (vis.size.width - hud_w) / 2.0
        y = vis.origin.y + _BOTTOM_OFFSET

        frame = Foundation.NSMakeRect(x, y, hud_w, hud_h)
        bounds = Foundation.NSMakeRect(0, 0, hud_w, hud_h)

        self._panel.setFrame_display_(frame, True)
        self._root_view.setFrame_(bounds)
        self._backdrop_view.setFrame_(bounds)
        self._rim_view.setFrame_(bounds)
        self._rim_view.setCornerRadius_(radius)

        mask_key = (int(hud_w), int(hud_h), int(radius))
        if mask_key != self._last_mask_key:
            self._backdrop_view.setMaskImage_(_make_pill_mask_image(hud_w, hud_h, radius))
            self._last_mask_key = mask_key

        self._wave_container.setFrame_(
            Foundation.NSMakeRect(
                _PAD_LEFT,
                (hud_h - _WAVE_MAX_H) / 2.0,
                _WAVE_WIDTH,
                _WAVE_MAX_H,
            )
        )
        self._label.setFrame_(
            Foundation.NSMakeRect(
                text_x,
                (hud_h - text_h) / 2.0,
                text_w,
                text_h,
            )
        )
        self._panel.invalidateShadow()

        if show:
            if not self._is_visible:
                self._is_visible = True
                self._panel.setAlphaValue_(0.0)
                self._panel.orderFrontRegardless()
                AppKit.NSAnimationContext.beginGrouping()
                AppKit.NSAnimationContext.currentContext().setDuration_(0.14)
                self._panel.animator().setAlphaValue_(1.0)
                AppKit.NSAnimationContext.endGrouping()
            else:
                self._panel.setAlphaValue_(1.0)
                self._panel.orderFrontRegardless()

    def _show_transient(self, text: str, mode: str, duration: float) -> None:
        self._sync_system_transparency()
        self._update_ui(text, mode, False, True)
        token = self._hide_token

        def _maybe_hide() -> None:
            if self._hide_token == token:
                self._hide_now()

        AppHelper.callLater(duration, _maybe_hide)

    def _hide_now(self) -> None:
        self._hide_token += 1
        token = self._hide_token
        self._mode = "idle"
        self._smoothed_level = 0.0
        if self._panel is None or not self._is_visible:
            return
        self._is_visible = False

        AppKit.NSAnimationContext.beginGrouping()
        AppKit.NSAnimationContext.currentContext().setDuration_(0.12)
        self._panel.animator().setAlphaValue_(0.0)
        AppKit.NSAnimationContext.endGrouping()

        def _order_out() -> None:
            if self._hide_token == token and not self._is_visible and self._panel is not None:
                self._panel.orderOut_(None)

        AppHelper.callLater(0.14, _order_out)
