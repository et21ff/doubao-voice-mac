"""自动上屏模块：备份剪贴板 -> 写入识别文本 -> 发送 Cmd+V -> 延迟还原剪贴板."""
from __future__ import annotations

import logging
from typing import List, Tuple

import AppKit
import Quartz
from PyObjCTools import AppHelper

logger = logging.getLogger(__name__)

_KEYCODE_V = 9  # kVK_ANSI_V
_KEYCODE_COMMAND = 55  # kVK_Command


class AutoPaster:
    """将识别结果无痕粘贴到当前焦点输入框，并在粘贴后恢复原剪贴板内容."""

    def __init__(
        self,
        restore_clipboard: bool = True,
        restore_delay: float = 0.40,
    ) -> None:
        self._restore_clipboard = restore_clipboard
        self._restore_delay = restore_delay

    def paste_text(self, text: str) -> None:
        """线程安全接口：调度到主线程执行粘贴与剪贴板恢复."""
        if not text:
            return
        AppHelper.callAfter(self._paste_on_main_thread, text)

    def _snapshot_pasteboard(
        self, pb: AppKit.NSPasteboard
    ) -> List[List[Tuple[str, AppKit.NSData]]]:
        """完整保存当前剪贴板所有条目与数据类型（图片、富文本、文件链接均不丢失）."""
        snapshot: List[List[Tuple[str, AppKit.NSData]]] = []
        items = pb.pasteboardItems()
        if not items:
            return snapshot

        for item in items:
            item_data: List[Tuple[str, AppKit.NSData]] = []
            for ptype in item.types():
                data = item.dataForType_(ptype)
                if data is not None:
                    # 拷贝一份字节，避免原对象被释放
                    copied = AppKit.NSData.dataWithData_(data)
                    item_data.append((str(ptype), copied))
            if item_data:
                snapshot.append(item_data)
        return snapshot

    def _restore_pasteboard(
        self,
        pb: AppKit.NSPasteboard,
        snapshot: List[List[Tuple[str, AppKit.NSData]]],
        expected_change_count: int,
    ) -> None:
        # 如果用户在短暂间隔内主动复制了新内容，则不覆盖用户的新剪贴板
        if pb.changeCount() != expected_change_count:
            logger.debug("剪贴板已发生外部变更，跳过自动还原")
            return

        pb.clearContents()
        if not snapshot:
            return

        restored_items = []
        for item_data in snapshot:
            new_item = AppKit.NSPasteboardItem.alloc().init()
            for ptype, data in item_data:
                new_item.setData_forType_(data, ptype)
            restored_items.append(new_item)
        pb.writeObjects_(restored_items)
        logger.debug("已无痕还原原剪贴板内容（%d 项）", len(restored_items))

    def _send_cmd_v(self) -> None:
        """通过 kCGHIDEventTap 发送完整干净的 Command+V 序列（兼容 Electron / IDE / 终端）."""
        source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)

        cmd_down = Quartz.CGEventCreateKeyboardEvent(source, _KEYCODE_COMMAND, True)
        Quartz.CGEventSetFlags(cmd_down, Quartz.kCGEventFlagMaskCommand)

        v_down = Quartz.CGEventCreateKeyboardEvent(source, _KEYCODE_V, True)
        Quartz.CGEventSetFlags(v_down, Quartz.kCGEventFlagMaskCommand)

        v_up = Quartz.CGEventCreateKeyboardEvent(source, _KEYCODE_V, False)
        Quartz.CGEventSetFlags(v_up, Quartz.kCGEventFlagMaskCommand)

        cmd_up = Quartz.CGEventCreateKeyboardEvent(source, _KEYCODE_COMMAND, False)
        Quartz.CGEventSetFlags(cmd_up, 0)

        for ev in (cmd_down, v_down, v_up, cmd_up):
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def _paste_on_main_thread(self, text: str) -> None:
        pb = AppKit.NSPasteboard.generalPasteboard()
        snapshot = self._snapshot_pasteboard(pb) if self._restore_clipboard else []

        pb.clearContents()
        ok = pb.setString_forType_(text, AppKit.NSPasteboardTypeString)
        if not ok:
            logger.error("写入系统剪贴板失败")
            return

        change_count = pb.changeCount()

        def _do_paste() -> None:
            self._send_cmd_v()
            logger.info("已自动上屏 (%d 字): %s", len(text), text)
            if self._restore_clipboard:
                AppHelper.callLater(
                    self._restore_delay,
                    self._restore_pasteboard,
                    pb,
                    snapshot,
                    change_count,
                )

        # 给剪贴板留 30ms 落盘时间，避免目标 App 读到旧内容
        AppHelper.callLater(0.03, _do_paste)
