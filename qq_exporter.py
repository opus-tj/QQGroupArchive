#!/usr/bin/env python3
"""Formal QQ 9.7.25 group locator and consented native-TXT exporter.

Run with the normal, non-elevated Python 3.12 installation.  The module is
built on the validated UI helpers in ``qq_ui.py`` and adds:
physical-DPI scrolling, numeric-row de-duplication, cross-category search,
strict window/process validation, a named mutex, deadlines and UI restoration.

It never types in chat windows, never invokes Delete/Send menu items, never
opens QQ databases, and never uploads anything.  No chat text is printed in
results or logs.
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import qq_ui as probe
from pywinauto import Application, keyboard
from PIL import ImageGrab


MUTEX_NAME = r"Local\DSH_QQExporter_9_7_25_v1"
ALLOWED_MENU_LABELS = {
    "导出消息记录(&E)",
    "删除消息记录(&D)",
    "",
    "刷新(&R)",
    "发送即时消息(&C)",
    "查看群资料(&V)",
}
VIEW_LABEL = "查看群资料(&V)"
EXPORT_LABEL = "导出消息记录(&E)"
QQ_PID_IMAGE_SUFFIX = r"\tencent\qq\bin\qq.exe"


class ExporterError(Exception):
    def __init__(self, status: str, reason: str, *, details: dict[str, Any] | None = None):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.details = details or {}


class IdentityUnavailable(Exception):
    """The row was opened, but its numeric 群号码 field could not be verified."""


class Deadline:
    def __init__(self, seconds: float):
        self.seconds = float(seconds)
        self.end = time.monotonic() + self.seconds

    def check(self) -> None:
        if time.monotonic() >= self.end:
            raise ExporterError("TIMEOUT", f"超过执行时限 {self.seconds:g} 秒，已停止且未继续导出")

    def remaining(self) -> float:
        return max(0.0, self.end - time.monotonic())


class NamedMutex:
    """Non-blocking cross-process Windows named mutex."""

    def __init__(self, name: str = MUTEX_NAME):
        self.name = name
        self.handle = None
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        self.kernel32.CreateMutexW.restype = ctypes.c_void_p
        self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        h = self.kernel32.CreateMutexW(None, False, name)
        last = ctypes.get_last_error()
        if not h:
            raise OSError(last, "CreateMutexW failed")
        if last == 183:  # ERROR_ALREADY_EXISTS
            self.kernel32.CloseHandle(h)
            raise ExporterError("BUSY", "已有另一个 QQ 导出任务持有互斥锁；本次未执行")
        self.handle = h

    def release(self) -> None:
        if self.handle:
            try:
                self.kernel32.ReleaseMutex(self.handle)
            finally:
                self.kernel32.CloseHandle(self.handle)
                self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release()


def _image_path(pid: int) -> str:
    import win32api
    import win32process
    h = win32api.OpenProcess(0x1000, False, pid)
    try:
        return win32process.GetModuleFileNameEx(h, 0)
    finally:
        win32api.CloseHandle(h)


def _validated_pid(handle: int, title: str | None, class_name: str) -> int:
    import win32gui
    import win32process
    if not handle or not win32gui.IsWindowVisible(handle):
        raise ExporterError("UI_VALIDATION_FAILED", "目标窗口不存在或不可见")
    if win32gui.GetClassName(handle) != class_name:
        raise ExporterError("UI_VALIDATION_FAILED", "目标窗口类名与预期不符")
    if title is not None and win32gui.GetWindowText(handle) != title:
        raise ExporterError("UI_VALIDATION_FAILED", "目标窗口标题与预期不符")
    _thread, pid = win32process.GetWindowThreadProcessId(handle)
    if not pid:
        raise ExporterError("UI_VALIDATION_FAILED", "目标窗口没有有效进程号")
    image = _image_path(pid)
    if not os.path.normcase(os.path.abspath(image)).endswith(QQ_PID_IMAGE_SUFFIX):
        raise ExporterError("UI_VALIDATION_FAILED", "窗口不属于已安装的 QQ.exe 进程")
    return pid


def _parse_cat_count(label: str) -> int:
    m = re.search(r"\((\d+)\)\s*$", label)
    if not m:
        raise ExporterError("UI_VALIDATION_FAILED", "无法从分类标签读取预期群数")
    return int(m.group(1))


def _robust_mouse(point: tuple[int, int], right: bool = False) -> None:
    """Retry transient SetCursorPos code-0 failures seen under desktop churn."""
    last = None
    for _ in range(4):
        try:
            probe.mouse_button(point, right=right)
            return
        except Exception as exc:
            last = exc
            time.sleep(0.25)
    raise ExporterError("UI_INPUT_ERROR", f"鼠标输入未能送达 QQ 列表: {type(last).__name__}: {last}")


def _empty_result(group_number: str, output: Path) -> dict[str, Any]:
    return {
        "status": "INTERNAL_ERROR",
        "success": False,
        "target_group_number": group_number,
        "record_count": None,
        "file_size": None,
        "sha256": None,
        "encoding": None,
        "output_path": str(output.resolve()),
        "error_code": "INTERNAL_ERROR",
        "error_reason": None,
        "duration_ms": 0,
        "scan": {},
    }


def _title_mismatch_details(header_title: str, expected_title: str, stats: dict[str, Any],
                            nonempty_header_lines: int) -> dict[str, int]:
    """Minimal failure metadata: counts and lengths only, never raw title bytes."""
    return {
        "header_title_len": len(header_title),
        "expected_title_len": len(expected_title),
        "parsed_records": int(stats.get("parsed_records") or 0),
        "bytes": int(stats.get("bytes") or 0),
        "first_lines_nonempty": nonempty_header_lines,
    }


class ExportSession:
    def __init__(self, deadline: Deadline, *, auto_open: bool = True):
        self.deadline = deadline
        self.auto_open = auto_open
        self.mgr = None
        self.pid: int | None = None
        self.main_hwnd: int | None = None
        self.original_visible: set[int] = set()
        self.previous_foreground: int | None = None
        self.original_manager_existed = False
        self.opened_manager = False
        self.moved_main = False
        self.original_main_rect: tuple[int, int, int, int] | None = None
        self.topmost_set = False
        self.profile_handles_closed: list[int] = []
        self.foreground_restored: bool | None = None

    # ----- lifecycle -----------------------------------------------------
    def prepare(self) -> None:
        probe.require_normal_context()
        info = probe.token_info()
        if info.get("elevated"):
            raise ExporterError("UNSAFE_CONTEXT", "当前自动化进程已提升权限；按任务要求拒绝运行")
        self.previous_foreground = int(probe.win32gui.GetForegroundWindow())
        mgr = probe.find_manager()
        if mgr is not None:
            self.original_manager_existed = True
            self.pid = _validated_pid(mgr.handle, "消息管理器", "TXGuiFoundation")
            self.mgr = mgr
        else:
            if not self.auto_open:
                raise ExporterError("NOT_READY", "消息管理器未打开；auto_open 已禁用，未尝试导出")
            self._open_manager()
            self.opened_manager = True
        self.original_visible = probe.visible_tx(self.pid)
        self._verify_manager()
        probe.set_topmost(self.mgr.handle, True)
        self.topmost_set = True

    def _open_manager(self) -> None:
        main = probe.find_main()
        if main is None:
            raise ExporterError("NOT_READY", "未发现已登录 QQ 的主窗口；QQ 可能未登录或未运行")
        pid = _validated_pid(main.handle, "QQ", "TXGuiFoundation")
        self.main_hwnd = main.handle
        r = probe.win32gui.GetWindowRect(main.handle)
        self.original_main_rect = tuple(r)
        sw, sh = probe.win32api.GetSystemMetrics(0), probe.win32api.GetSystemMetrics(1)
        if r[0] < 0 or r[1] < 0 or r[2] > sw or r[3] > sh:
            width, height = r[2] - r[0], r[3] - r[1]
            x = max(24, sw - width - 24)
            y = max(24, (sh - height) // 2)
            main.iface_transform.Move(float(x), float(y))
            time.sleep(0.7)
            self.moved_main = True
        menu = None
        for _attempt in range(3):
            probe.activate_window(main.handle)
            time.sleep(0.35)
            before = probe.visible_tx(pid)
            probe.key_chord(probe.win32con.VK_MENU, ord("M"), 0.9)
            for _ in range(20):
                self.deadline.check()
                cand = [h for h in probe.visible_tx(pid) - before
                        if probe.win32gui.GetWindowText(h) == "TXMenuWindow"]
                if len(cand) == 1:
                    menu = cand[0]
                    break
                time.sleep(0.1)
            if menu is not None:
                break
            probe.key_tap(probe.win32con.VK_ESCAPE, False, 0.25)
            time.sleep(0.3)
        if menu is None:
            raise ExporterError("NOT_READY", "未能打开 QQ 主菜单；未执行导出")
        _validated_pid(menu, "TXMenuWindow", "TXGuiFoundation")
        owner = probe.win32gui.GetWindow(menu, probe.win32con.GW_OWNER)
        if owner not in (main.handle, 0):
            raise ExporterError("UI_VALIDATION_FAILED", "主菜单 owner 不是 QQ 主窗口")
        # Wait for the self-drawn menu to become hit-testable, then click the
        # top-right 消息管理 tile. Ratios are relative to the popup's runtime rect.
        time.sleep(1.0)
        mr = probe.win32gui.GetWindowRect(menu)
        mw, mh = mr[2] - mr[0], mr[3] - mr[1]
        if not (250 <= mw <= 450 and 450 <= mh <= 700):
            raise ExporterError("UI_VALIDATION_FAILED", "QQ 主菜单尺寸异常，拒绝按位置点击")
        tile = (mr[0] + int(mw * 0.84), mr[1] + int(mh * 0.11))
        _robust_mouse(tile, right=False)
        opened = None
        for _ in range(50):
            self.deadline.check()
            m = probe.find_manager()
            if m is not None:
                opened = m.handle
                break
            time.sleep(0.15)
        if opened is None:
            raise ExporterError("NOT_READY", "点击消息管理入口后未出现消息管理器")
        self.mgr = probe.find_manager()
        self.pid = _validated_pid(opened, "消息管理器", "TXGuiFoundation")
        if self.pid != pid:
            raise ExporterError("UI_VALIDATION_FAILED", "消息管理器与 QQ 主窗口不属同一进程")
        # Wait until the rich Qt accessibility tree has populated.
        end = time.time() + min(4.0, self.deadline.remaining())
        while time.time() < end:
            self.deadline.check()
            if len(self.mgr.descendants()) > 50:
                break
            time.sleep(0.2)

    def _verify_manager(self) -> Any:
        import win32gui
        import win32process
        # Fast, still-strict path for the handle validated at prepare time.
        if self.mgr is not None and self.pid is not None:
            try:
                h = self.mgr.handle
                if (win32gui.IsWindow(h) and win32gui.IsWindowVisible(h)
                        and win32gui.GetClassName(h) == "TXGuiFoundation"
                        and win32gui.GetWindowText(h) == "消息管理器"
                        and win32process.GetWindowThreadProcessId(h)[1] == self.pid):
                    return self.mgr
            except Exception:
                pass
        mgr = probe.find_manager()
        if mgr is None:
            raise ExporterError("NOT_READY", "消息管理器已关闭")
        if self.mgr is not None and mgr.handle != self.mgr.handle:
            raise ExporterError("UI_VALIDATION_FAILED", "消息管理器窗口句柄在执行中发生变化")
        pid = _validated_pid(mgr.handle, "消息管理器", "TXGuiFoundation")
        if self.pid is not None and pid != self.pid:
            raise ExporterError("UI_VALIDATION_FAILED", "消息管理器进程身份发生变化")
        self.mgr = mgr
        self.pid = pid
        return mgr

    def cleanup(self) -> None:
        import win32con
        import win32gui
        try:
            if self.topmost_set:
                h = probe.find_manager()
                if h is not None and h.handle == getattr(self.mgr, "handle", None):
                    probe.set_topmost(h.handle, False)
        except Exception:
            pass
        try:
            # Close only the manager we opened; never close pre-existing user windows.
            if self.opened_manager:
                h = probe.find_manager()
                if h is not None:
                    win32gui.PostMessage(h.handle, win32con.WM_CLOSE, 0, 0)
                    end = time.time() + 3.0
                    while time.time() < end and probe.find_manager() is not None:
                        time.sleep(0.1)
            # Restore the main panel only when this session moved it.
            if self.moved_main and self.original_main_rect:
                main = probe.find_main()
                if main is not None:
                    left, top, _r, _b = self.original_main_rect
                    try:
                        main.iface_transform.Move(float(left), float(top))
                    except Exception:
                        pass
            # Bring the original foreground window back (never steal the target
            # from another application that the user switched to later, unless
            # it is still our own export dialog/manager).
            fg = int(win32gui.GetForegroundWindow())
            our = {getattr(self.mgr, "handle", None), self.original_main_rect and None}
            still_ours = False
            if fg and win32gui.IsWindow(fg):
                try:
                    tid, fpid = probe.win32process.GetWindowThreadProcessId(fg)
                    still_ours = fpid == self.pid and win32gui.GetClassName(fg) in ("TXGuiFoundation", "#32770")
                except Exception:
                    pass
            if self.previous_foreground and win32gui.IsWindow(self.previous_foreground) and (still_ours or self.opened_manager):
                try:
                    probe.activate_window(self.previous_foreground)
                except Exception:
                    pass
            self.foreground_restored = int(win32gui.GetForegroundWindow()) == self.previous_foreground
        except Exception:
            self.foreground_restored = False
        self.topmost_set = False

    # ----- geometry and scrolling ---------------------------------------
    @property
    def scale(self) -> float:
        try:
            dpi = int(ctypes.windll.user32.GetDpiForWindow(self.mgr.handle))
            return dpi / 96.0 if dpi > 0 else 1.0
        except Exception:
            return 1.0

    def _lists(self):
        for _ in range(8):
            self.deadline.check()
            de = self.mgr.descendants()
            lists = [x for x in de if x.element_info.control_type == "List"]
            if len(lists) == 5 and len(lists[2].children()) > 0:
                return lists
            time.sleep(0.2)
        raise ExporterError("UI_VALIDATION_FAILED", "消息管理器未呈现预期的五个列表")

    def group_list(self):
        lists = self._lists()
        gs = [k for k in lists[2].children() if k.element_info.control_type == "ListItem"]
        return gs, lists[2]

    def _wheel(self, notches: int) -> None:
        import win32api
        import win32con
        n = int(notches)
        if n == 0:
            return
        self._verify_manager()
        probe.activate_window(self.mgr.handle)
        _gs, lst = self.group_list()
        lr = lst.rectangle()
        win32api.SetCursorPos(((lr.left + lr.right) // 2, lr.top + min(100, (lr.bottom - lr.top) // 3)))
        time.sleep(0.05)
        for _ in range(abs(n)):
            self.deadline.check()
            win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, 120 if n > 0 else -120, 0)
            time.sleep(0.025)
        time.sleep(0.6)

    def _centers(self) -> list[int]:
        """Detect fully visible text-row bands in the current outer List rect.

        UIA list-item rectangles on this Qt/DirectUI build use logical 96-DPI
        metrics and do not match physical hit-testing. Outer list bounds and
        rendered pixel text bands do. The scan reads geometry only, never OCR.
        """
        self._verify_manager()
        probe.activate_window(self.mgr.handle)
        _gs, lst = self.group_list()
        lr = lst.rectangle()
        im = ImageGrab.grab(bbox=(lr.left, lr.top, lr.right, lr.bottom), all_screens=True).convert("L")
        w, h = im.size
        px = im.load()
        counts = []
        for y in range(h):
            c = 0
            for x in range(4, max(5, w - 18)):
                if px[x, y] < 175:
                    c += 1
            counts.append(c)
        raw = []
        start = None
        for y, c in enumerate(counts + [0]):
            if c >= 3 and start is None:
                start = y
            elif c < 3 and start is not None:
                raw.append([start, y - 1])
                start = None
        merged = []
        for a, b in raw:
            if merged and a - merged[-1][1] <= 7:
                merged[-1][1] = b
            else:
                merged.append([a, b])
        centers = []
        for a, b in merged:
            if b - a >= 4 and a >= 2 and b <= h - 3:
                centers.append(int(round(lr.top + (a + b) / 2.0)))
        return centers

    def _stable_centers(self) -> list[int]:
        last = self._centers()
        for _ in range(12):
            self.deadline.check()
            time.sleep(0.15)
            now = self._centers()
            if now == last:
                return now
            last = now
        return last

    def _selected_category(self) -> tuple[int, str]:
        lists = self._lists()
        cats = [k for k in lists[0].children() if k.element_info.control_type == "ListItem"]
        selected = [(i, k.window_text() or "") for i, k in enumerate(cats)
                    if k.iface_selection_item.CurrentIsSelected]
        if len(selected) != 1:
            raise ExporterError("UI_VALIDATION_FAILED", "左侧群分类未唯一选中")
        return selected[0]

    def switch_category(self, index: int) -> str:
        self._verify_manager()
        probe.activate_window(self.mgr.handle)
        lists = self._lists()
        cat = lists[0]
        cats = [k for k in cat.children() if k.element_info.control_type == "ListItem"]
        if index >= len(cats):
            raise ExporterError("UI_VALIDATION_FAILED", "分类下标超出范围")
        label = cats[index].window_text() or ""
        if self._selected_category()[0] != index:
            lr = cat.rectangle()
            # Category rows use the same rendered 44-px pitch as group rows.
            sx = self.scale
            pt = ((lr.left + lr.right) // 2,
                  int(round(lr.top + 14.5 * sx + index * 29.33 * sx)))
            _robust_mouse(pt, right=False)
            end = time.time() + 4.0
            while time.time() < end:
                self.deadline.check()
                try:
                    if self._selected_category()[0] == index:
                        break
                except ExporterError:
                    pass
                time.sleep(0.15)
            else:
                raise ExporterError("UI_VALIDATION_FAILED", "点击后群分类未切换")
        # Reset this category to its top so scan coverage is deterministic.
        self._wheel(65)
        _stable = self._stable_centers()
        return label

    # ----- strict popup and profile validation ---------------------------
    def _open_context_menu(self, point: tuple[int, int], required: str):
        import win32con
        import win32gui
        import win32process
        self._verify_manager()
        probe.activate_window(self.mgr.handle)
        _robust_mouse(point, right=True)
        menu = None
        end = time.time() + 2.5
        while time.time() < end:
            self.deadline.check()
            cand = [h for h in probe.visible_tx(self.pid)
                    if win32gui.GetWindowText(h) == "TXMenuWindow"]
            if len(cand) == 1:
                menu = cand[0]
                break
            time.sleep(0.1)
        if menu is None:
            raise ExporterError("UI_VALIDATION_FAILED", "右键后未出现唯一上下文菜单")
        if _validated_pid(menu, "TXMenuWindow", "TXGuiFoundation") != self.pid:
            raise ExporterError("UI_VALIDATION_FAILED", "右键菜单不属于同一 QQ 进程")
        owner = win32gui.GetWindow(menu, win32con.GW_OWNER)
        # QQ creates this popup unowned (GW_OWNER == 0) on this build. Process,
        # class, title and UIA Menu/MenuItem identity are therefore checked
        # separately above; an owner, when present, must be manager/main.
        if owner not in (self.mgr.handle, self.main_hwnd, 0):
            raise ExporterError("UI_VALIDATION_FAILED", "右键菜单 owner 不是已知消息管理器")
        wrapper = probe.uia_wrapper(menu)
        if wrapper.element_info.control_type != "Menu":
            raise ExporterError("UI_VALIDATION_FAILED", "右键弹窗不是可识别的 Menu")
        items = wrapper.children()
        labels = []
        for item in items:
            if item.element_info.control_type != "MenuItem":
                raise ExporterError("UI_VALIDATION_FAILED", "右键菜单包含非 MenuItem 子节点")
            label = item.window_text() or ""
            if label not in ALLOWED_MENU_LABELS:
                raise ExporterError("UI_VALIDATION_FAILED", "右键菜单出现未允许的菜单项，停止")
            labels.append(label)
        if required not in labels:
            raise ExporterError("UI_VALIDATION_FAILED", f"右键菜单缺少必需的 {required}")
        return menu, wrapper, items, labels

    def verify_point(self, point: tuple[int, int]) -> tuple[str, str, bool]:
        """Reopen the profile for a physical point and return numeric id + title.

        Returns (numeric_id, profile_title, was_new_window). Raises
        IdentityUnavailable if the profile has no numeric 群号码 control.
        """
        import win32con
        import win32gui
        before = probe.visible_tx(self.pid)
        _menu, _wrapper, items, _labels = self._open_context_menu(point, VIEW_LABEL)
        view = next(x for x in items if (x.window_text() or "") == VIEW_LABEL)
        view.click_input()
        profile = None
        end = time.time() + 4.0
        while time.time() < end:
            self.deadline.check()
            fg = int(win32gui.GetForegroundWindow())
            try:
                if (fg not in (self.mgr.handle,) and
                        win32gui.GetClassName(fg) == "TXGuiFoundation" and
                        win32gui.GetWindowText(fg) not in probe.GENERIC_QQ_TITLES):
                    if _validated_pid(fg, None, "TXGuiFoundation") == self.pid:
                        profile = fg
                        break
            except ExporterError:
                pass
            new = [h for h in probe.visible_tx(self.pid) - before
                   if win32gui.GetWindowText(h) not in probe.GENERIC_QQ_TITLES]
            if len(new) == 1:
                profile = new[0]
                break
            time.sleep(0.1)
        if profile is None:
            raise ExporterError("UI_VALIDATION_FAILED", "点击查看群资料后未识别到合法群资料窗口")
        _validated_pid(profile, None, "TXGuiFoundation")
        wrapper = probe.uia_wrapper(profile)
        if wrapper.element_info.control_type != "Window":
            raise ExporterError("UI_VALIDATION_FAILED", "群资料窗口 UIA 根类型不是 Window")
        was_new = profile not in self.original_visible
        try:
            gid, title, _processed = probe.read_group_profile(profile)
        except RuntimeError as exc:
            if "群号码" in str(exc) or "labels=0" in str(exc):
                raise IdentityUnavailable("群资料「首页」未提供群号码数值字段") from exc
            raise ExporterError("UI_VALIDATION_FAILED", "读取群资料数值失败") from exc
        finally:
            if was_new and win32gui.IsWindowVisible(profile):
                win32gui.PostMessage(profile, win32con.WM_CLOSE, 0, 0)
                end2 = time.time() + 3.0
                while time.time() < end2 and win32gui.IsWindowVisible(profile):
                    time.sleep(0.1)
                self.profile_handles_closed.append(profile)
        self._verify_manager()
        return gid, title, was_new

    # ----- search --------------------------------------------------------
    def search(self, target: str) -> dict[str, Any]:
        self._verify_manager()
        # Bring manager foreground and activate 群聊 tab using real input.
        probe.activate_window(self.mgr.handle)
        de = self.mgr.descendants()
        tab = next((t for t in de if t.element_info.control_type == "TabItem" and t.window_text() == "群聊"), None)
        if tab is None:
            raise ExporterError("UI_VALIDATION_FAILED", "未找到群聊标签")
        if not tab.is_selected():
            tab.click_input()
            time.sleep(1.0)
        self._verify_manager()
        self._lists()
        stats: dict[str, Any] = {
            "categories": [],
            "rows_probed": 0,
            "verified_unique_groups": 0,
            "duplicate_rows": 0,
            "unverified_rows": 0,
            "scroll_steps": 0,
            "wheel_notches": 0,
        }
        global_ids: set[str] = set()
        cat_count = len([k for k in self._lists()[0].children()
                         if k.element_info.control_type == "ListItem"])
        for ci in range(cat_count):
            self.deadline.check()
            label = self.switch_category(ci)
            expected = _parse_cat_count(label)
            gs, _lst = self.group_list()
            if len(gs) != expected:
                raise ExporterError("UI_VALIDATION_FAILED", "群分类条目数与标签声明不一致")
            cstat = {"label": label, "expected_count": expected, "verified_unique": 0,
                     "unverified_rows": 0, "duplicate_rows": 0, "states": 0,
                     "unverified_visits": 0}
            local_ids: set[str] = set()
            previous_sig: list[int] | None = None
            while True:
                self.deadline.check()
                centers = self._stable_centers()
                if not centers:
                    raise ExporterError("UI_VALIDATION_FAILED", "未能识别群列表的可见行")
                cstat["states"] += 1
                for y in centers:
                    self.deadline.check()
                    _gs, lst = self.group_list()
                    lr = lst.rectangle()
                    if not (lr.top + 5 <= y <= lr.bottom - 5):
                        raise ExporterError("UI_VALIDATION_FAILED", "行坐标在扫描中移出列表，停止")
                    pt = ((lr.left + lr.right) // 2, int(y))
                    # Re-fetch immediately before the physical right click.
                    lr2 = self.group_list()[1].rectangle()
                    if lr2 != lr:
                        raise ExporterError("UI_VALIDATION_FAILED", "列表几何在扫描中变化，停止")
                    self._verify_manager()
                    try:
                        gid, title, _was_new = self.verify_point(pt)
                    except IdentityUnavailable:
                        # The same unidentifiable row can be visible in several
                        # overlapping scroll states. Keep raw visits for now and
                        # reconcile to unique rows against the category count.
                        cstat["unverified_visits"] += 1
                        stats["rows_probed"] += 1
                        continue
                    stats["rows_probed"] += 1
                    if gid in local_ids:
                        cstat["duplicate_rows"] += 1
                        stats["duplicate_rows"] += 1
                        continue
                    local_ids.add(gid)
                    cstat["verified_unique"] = len(local_ids)
                    if gid not in global_ids:
                        global_ids.add(gid)
                    stats["verified_unique_groups"] = len(global_ids)
                    if gid == target:
                        cstat["unverified_rows"] = min(cstat["unverified_visits"], max(0, expected - len(local_ids)))
                        del cstat["unverified_visits"]
                        stats["unverified_rows"] += cstat["unverified_rows"]
                        stats["categories"].append(cstat)
                        return {"group_number": gid, "profile_title": title, "point": pt,
                                "category_index": ci, "category_label": label, "scan": stats}
                # A complete numeric-verified category is safe to finish without scrolling.
                estimated_unverified = min(cstat["unverified_visits"], max(0, expected - len(local_ids)))
                if len(local_ids) >= expected or (len(local_ids) + estimated_unverified) >= expected:
                    break
                self._wheel(-24)
                stats["scroll_steps"] += 1
                stats["wheel_notches"] += 24
                self.deadline.check()
                new_sig = self._stable_centers()
                if new_sig == centers:
                    # Reached bottom; stop even if expected count wasn't reached so
                    # a missing row can never be silently reported as "not found".
                    break
                if previous_sig is not None and new_sig == previous_sig:
                    break
                previous_sig = centers
            cstat["unverified_rows"] = min(cstat["unverified_visits"], max(0, expected - len(local_ids)))
            del cstat["unverified_visits"]
            stats["unverified_rows"] += cstat["unverified_rows"]
            cstat["complete"] = (len(local_ids) + cstat["unverified_rows"]) >= expected
            stats["categories"].append(cstat)
            # If a category declared N rows and we verified fewer than N numeric
            # identities (with no unverified rows explaining the shortfall), fail
            # closed rather than claiming non-existence.
            if not cstat["complete"]:
                raise ExporterError("SCAN_INCOMPLETE", "滚动扫描结束但未覆盖分类声明的全部行，停止且未导出")
        stats["verified_unique_groups"] = len(global_ids)
        self.not_found_scan = stats
        return {}

    # ----- final re-verification and native export -----------------------
    def _confirm_before_export(self, located: dict[str, Any], target: str) -> tuple[str, str]:
        pt = tuple(located["point"])
        _gs, lst = self.group_list()
        lr = lst.rectangle()
        if not (lr.left < pt[0] < lr.right and lr.top + 5 <= pt[1] <= lr.bottom - 5):
            raise ExporterError("IDENTITY_UNVERIFIED", "导出前坐标已不在群列表内，拒绝导出")
        centers = self._stable_centers()
        if not any(abs(pt[1] - c) <= 24 for c in centers):
            raise ExporterError("IDENTITY_UNVERIFIED", "导出前目标坐标不再对应可见行，拒绝导出")
        gid, title, _new = self.verify_point(pt)
        if gid != target or title != located["profile_title"]:
            raise ExporterError("IDENTITY_UNVERIFIED", "导出前重新读取的群号码/群资料标题与原目标不一致")
        # Another fresh geometry check: the row band must still exist at the point.
        lr2 = self.group_list()[1].rectangle()
        if lr2 != lr or not any(abs(pt[1] - c) <= 24 for c in self._stable_centers()):
            raise ExporterError("IDENTITY_UNVERIFIED", "复核后列表发生滚动或移动，拒绝导出")
        return gid, title

    def export_verified(self, located: dict[str, Any], target: str, output: Path, deadline: Deadline) -> dict[str, Any]:
        import win32con
        import win32gui
        import win32process
        pt = tuple(located["point"])
        gid, _title = self._confirm_before_export(located, target)
        if gid != target:
            raise ExporterError("IDENTITY_UNVERIFIED", "复核失败，拒绝导出")
        # Right-clicking only opens a menu; it does NOT make that row the
        # active conversation on this QQ build. Native "导出消息记录" uses
        # the active right-pane conversation, so activate the verified row
        # explicitly and require the pane title to match before exporting.
        _robust_mouse(pt, right=False)
        time.sleep(1.2)
        self._verify_manager()
        expected_header = "在" + located["profile_title"] + "的消息记录"
        texts = [t.window_text() or "" for t in self.mgr.descendants()
                 if t.element_info.control_type == "Text"]
        if not any(t == expected_header for t in texts):
            raise ExporterError("IDENTITY_UNVERIFIED", "左键激活后消息管理器右窗标题不是已核验目标，拒绝导出")
        # Second independent numeric check AFTER activation and immediately
        # before opening the export menu. This closes the coordinate/race gap.
        gid2, title2, _new2 = self.verify_point(pt)
        if gid2 != target or title2 != located["profile_title"]:
            raise ExporterError("IDENTITY_UNVERIFIED", "激活后再次读取群号码/标题不一致，拒绝导出")
        self._verify_manager()
        # Right-click again, only after fresh numeric+title verification.
        _menu, _wrap, items, labels = self._open_context_menu(pt, EXPORT_LABEL)
        if EXPORT_LABEL not in labels or "导出全部消息记录" in labels:
            raise ExporterError("UI_VALIDATION_FAILED", "导出前菜单身份异常，拒绝点击")
        export_item = next(x for x in items if (x.window_text() or "") == EXPORT_LABEL)
        export_item.click_input()
        dlg = None
        end = time.time() + 8.0
        while time.time() < end:
            deadline.check()
            fg = int(win32gui.GetForegroundWindow())
            try:
                if win32gui.GetClassName(fg) == "#32770" and win32gui.GetWindowText(fg) == "另存为":
                    if _validated_pid(fg, "另存为", "#32770") == self.pid:
                        dlg = fg
                        break
            except ExporterError:
                # A foreground #32770 can be transient during dialog creation.
                pass
            time.sleep(0.12)
        if dlg is None:
            raise ExporterError("EXPORT_FAILED", "未出现属于 QQ 进程的原生另存为对话框")
        try:
            app = Application(backend="win32").connect(handle=dlg)
            dialog = app.window(handle=dlg).wrapper_object()
            combos = [c for c in dialog.children() if c.class_name() == "ComboBox"]
            edits = [c for c in dialog.children() if c.class_name() == "Edit"]
            if len(edits) != 1:
                raise ExporterError("UI_VALIDATION_FAILED", "另存为对话框顶层 Edit 身份异常")
            txt_combo = None
            for combo in combos:
                try:
                    options = [combo.item_texts()[j] for j in range(combo.item_count())]
                except Exception:
                    continue
                if any("文本文件" in x and ".txt" in x for x in options):
                    txt_combo = combo
                    break
            if txt_combo is None:
                raise ExporterError("EXPORT_FAILED", "原生另存为对话框没有 TXT 类型")
            txt_option = next(x for x in txt_combo.item_texts() if "文本文件" in x and ".txt" in x)
            txt_combo.select(txt_option)
            edits[0].set_edit_text(str(output.resolve()))
            if txt_combo.selected_text() != txt_option or edits[0].window_text() != str(output.resolve()):
                raise ExporterError("UI_VALIDATION_FAILED", "TXT 类型或文件名设置未生效")
            if output.exists():
                raise ExporterError("OUTPUT_EXISTS", "保存对话框打开后发现输出文件已存在，已取消")
            if int(win32gui.GetForegroundWindow()) != dlg:
                raise ExporterError("UI_VALIDATION_FAILED", "另存为对话框不是前台窗口，拒绝发送保存键")
            keyboard.send_keys("{ENTER}")
        except Exception:
            # Cancel only our own Save As dialog if it remains open.
            if win32gui.IsWindowVisible(dlg):
                try:
                    win32gui.PostMessage(dlg, win32con.WM_CLOSE, 0, 0)
                except Exception:
                    pass
            raise
        if not probe.wait_until(lambda: not win32gui.IsWindow(dlg), min(4.0, max(0.5, deadline.remaining())), 0.15):
            raise ExporterError("TIMEOUT", "保存后另存为对话框未在时限内关闭")
        if not probe.wait_until(lambda: output.exists() and output.stat().st_size > 0, min(6.0, max(0.2, deadline.remaining())), 0.15):
            raise ExporterError("EXPORT_FAILED", "保存后未观察到非空 TXT")
        last = -1
        stable_since = None
        while True:
            deadline.check()
            size = output.stat().st_size if output.exists() else -1
            if size != last:
                last = size
                stable_since = time.monotonic()
            elif stable_since is not None and time.monotonic() - stable_since >= 1.8:
                fg = int(win32gui.GetForegroundWindow())
                if not (fg and win32gui.IsWindowVisible(fg) and win32gui.GetWindowText(fg) == "导出"):
                    break
            time.sleep(0.15)
        try:
            stats = probe.analyze_export(output, expected_title=located["profile_title"])
        except Exception as exc:
            raise ExporterError("EXPORT_VALIDATION_FAILED", f"输出解析失败：{type(exc).__name__}") from exc
        # Compare the exported group title with the profile title that was
        # numerically verified. Some QQ titles contain emoji or unusual
        # whitespace that the native TXT writer can normalize; compare both
        # exact text and a conservative Unicode/whitespace-normalized form.
        import unicodedata
        header_title = ""
        preview_lines: list[str] = []
        try:
            preview_lines = output.read_text(encoding="utf-8-sig").splitlines()[:8]
            for line in preview_lines:
                if line.startswith("消息对象:"):
                    header_title = line.split(":", 1)[1]
                    break
        except Exception:
            pass
        expected_title = located["profile_title"]
        def _norm_title(x: str) -> str:
            x = unicodedata.normalize("NFKC", x)
            x = x.replace("\u200b", "").replace("\ufeff", "")
            return re.sub(r"\s+", "", x)
        exact_header_match = header_title == expected_title
        normalized_header_match = bool(header_title) and _norm_title(header_title) == _norm_title(expected_title)
        # A verified group with no locally exported messages produces only
        # QQ's 79-byte UTF-8-BOM notice:
        # "消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n".
        # There is no 消息对象 line to compare; identity was already confirmed
        # twice in the UI (numeric 群号码, pane title) immediately beforehand.
        nonempty_prefix = [x for x in preview_lines if x.strip()]
        empty_history_placeholder = (
            stats.get("parsed_records") == 0 and stats.get("timestamp_lines") == 0
            and stats.get("bytes", 0) <= 160 and len(nonempty_prefix) == 1
            and nonempty_prefix[0] == "消息记录（此消息记录为文本格式，不支持重新导入）"
        )
        if not (exact_header_match or normalized_header_match or empty_history_placeholder):
            raise ExporterError(
                "IDENTITY_UNVERIFIED",
                "导出 TXT 的“消息对象”与已核验群资料标题不一致",
                details=_title_mismatch_details(header_title, expected_title, stats, len(nonempty_prefix)),
            )
        if stats.get("unparsed_timestamp_lines") != 0:
            raise ExporterError("EXPORT_VALIDATION_FAILED", "导出 TXT 存在未解析时间戳头")
        stats["_header_title_exact_match"] = exact_header_match
        stats["_header_title_normalized_match"] = normalized_header_match
        stats["_empty_history_placeholder"] = empty_history_placeholder
        return stats


def export_group(
    group_number: str,
    output_path: str | os.PathLike,
    *,
    consent: bool = False,
    timeout_seconds: float = 300.0,
    auto_open: bool = True,
) -> dict[str, Any]:
    """Run the complete task and always return a structured result dictionary."""
    import win32gui
    started = time.monotonic()
    output = Path(output_path)
    if not output.is_absolute():
        output = Path(__file__).resolve().parent / output
    result = _empty_result(str(group_number), output)
    lock = None
    session = None
    stage_dir: Path | None = None
    stage_path: Path | None = None
    try:
        deadline = Deadline(timeout_seconds)
        if not consent:
            raise ExporterError("AUTHORIZATION_REQUIRED", "缺少显式导出授权（CLI 需 --consent；API 需 consent=True）")
        if not isinstance(group_number, str) or not re.fullmatch(r"\d{5,12}", group_number):
            raise ExporterError("INVALID_GROUP_NUMBER", "群号必须是 5–12 位纯十进制数字")
        lock = NamedMutex()
        deadline.check()
        if os.path.lexists(output):
            raise ExporterError("OUTPUT_EXISTS", "输出文件已存在，拒绝覆盖")
        if output.suffix.lower() != ".txt":
            raise ExporterError("INVALID_OUTPUT", "输出路径必须以 .txt 结尾")
        output.parent.mkdir(parents=True, exist_ok=True)
        session = ExportSession(deadline, auto_open=auto_open)
        session.prepare()
        located = session.search(group_number)
        if not located:
            scan = getattr(session, "not_found_scan", {})
            result["scan"] = scan
            if scan.get("unverified_rows", 0):
                raise ExporterError(
                    "SCAN_INCOMPLETE",
                    "已遍历分类与滚动行，但仍有 %d 个群条目无法通过“群号码”核验，不能确认全量未匹配；未尝试导出" % scan["unverified_rows"],
                )
            raise ExporterError("GROUP_NOT_FOUND", "已自动滚动并跨分类精确核验，未发现该群号")
        result["scan"] = located["scan"]
        result["scan"]["target_category"] = located["category_label"]
        result["scan"]["target_point"] = list(located["point"])
        deadline.check()
        # Every invocation owns a fresh directory beside the final target.
        # Native Save As writes there, never to a user's existing output path.
        stage_dir = Path(tempfile.mkdtemp(prefix=".qqarchive-stage-", dir=str(output.parent)))
        stage_path = stage_dir / "export.txt"
        stats = session.export_verified(located, group_number, stage_path, deadline)
        # Publish only after validation. A hard link creates the final name
        # atomically and fails if anything already exists there; it never
        # replaces a pre-existing file or one created concurrently.
        try:
            os.link(stage_path, output)
        except FileExistsError as exc:
            raise ExporterError("OUTPUT_EXISTS", "提交时发现输出文件已存在，保留原文件，拒绝覆盖") from exc
        except OSError as exc:
            if os.path.lexists(output):
                raise ExporterError("OUTPUT_EXISTS", "提交时发现输出文件已存在，保留原文件，拒绝覆盖") from exc
            raise ExporterError("EXPORT_FAILED", f"无法将已验证导出提交到目标路径：{type(exc).__name__}") from exc
        result.update({
            "status": "SUCCESS", "success": True, "error_code": None, "error_reason": None,
            "record_count": stats["parsed_records"], "file_size": stats["bytes"],
            "sha256": stats["sha256"], "encoding": stats["encoding"],
            "bom": stats["bom"], "timestamp_min": stats["timestamp_min"],
            "timestamp_max": stats["timestamp_max"], "nonempty_body_records": stats["nonempty_body_records"],
            "empty_body_records": stats["empty_body_records"],
            "header_title_matches_verified_profile": bool(stats.get("_header_title_exact_match") or stats.get("_header_title_normalized_match")),
            "empty_history_placeholder": bool(stats.get("_empty_history_placeholder")),
        })
        result["export_header_title_exact_match"] = bool(stats.get("_header_title_exact_match"))
        result["export_header_title_normalized_match"] = bool(stats.get("_header_title_normalized_match"))
    except ExporterError as exc:
        if os.environ.get("QQ_EXPORTER_DEBUG"):
            import traceback
            traceback.print_exc()
        result["status"] = exc.status
        result["error_code"] = exc.status
        result["error_reason"] = exc.reason
        if exc.details:
            result["error_details"] = exc.details
    except Exception as exc:
        result["status"] = "INTERNAL_ERROR"
        result["error_code"] = "INTERNAL_ERROR"
        result["error_reason"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if session is not None:
            try:
                session.cleanup()
            except Exception:
                result["cleanup_warning"] = "cleanup encountered an exception"
            result["ui_restored"] = bool(session.foreground_restored) if session.foreground_restored is not None else None
        if lock is not None:
            try:
                lock.release()
            except Exception:
                pass
        # Cleanup is limited to paths created by tempfile.mkdtemp for THIS
        # invocation. Never unlink or rename onto the caller's output path.
        if stage_path is not None:
            try:
                stage_path.unlink(missing_ok=True)
            except OSError:
                pass
        if stage_dir is not None:
            try:
                stage_dir.rmdir()
            except OSError:
                pass
        result["duration_ms"] = int(round((time.monotonic() - started) * 1000))
    return result


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    except Exception:
        pass
    p = argparse.ArgumentParser(description="QQ 9.7.25 正式群聊自动定位与原生 TXT 导出（需显式 --consent）")
    p.add_argument("--group-number", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--consent", action="store_true", help="确认目标群有权导出且用户明确授权本轮导出")
    p.add_argument("--timeout-seconds", type=float, default=300.0)
    p.add_argument("--no-auto-open", action="store_true", help="消息管理器未打开时不自动打开，直接返回 NOT_READY")
    args = p.parse_args(argv)
    result = export_group(
        args.group_number, args.output, consent=args.consent,
        timeout_seconds=args.timeout_seconds, auto_open=not args.no_auto_open,
    )
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if result["status"] == "SUCCESS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
