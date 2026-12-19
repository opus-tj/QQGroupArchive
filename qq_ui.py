"""Low-level Windows UI Automation helpers used by qq_exporter.

Extracted verbatim from the validated qq_export_probe helpers; this module is
not a standalone user-facing probe and contains no export workflow of its own.
"""
from __future__ import annotations

import collections
import ctypes
import hashlib
import re
import sys
import time
from datetime import datetime
from typing import Any

try:
    import win32api
    import win32con
    import win32gui
    import win32process
    import win32security
    from pywinauto import Desktop
    from pywinauto.controls.uiawrapper import UIAWrapper
    from pywinauto.uia_element_info import UIAElementInfo
except ImportError as exc:  # pragma: no cover
    raise SystemExit("Windows UI Automation dependencies are missing: " + str(exc))

if sys.platform != "win32":
    raise SystemExit("QQGroupArchive exporter is supported on Windows only")

try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass

GENERIC_QQ_TITLES = {"QQ", "消息管理器", "TXMenuWindow", "", "导出", "另存为"}
EXPORT_HEADER_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{1,2} \d{1,2}:\d{2}:\d{2})(?P<tail>.*)$"
)
SENDER_RE = re.compile(
    r"^(?P<sender>.*?)(?:\((?P<uin>\d{5,12})\)|<(?P<email>[^>]+)>)\s*$"
)



def token_info() -> dict[str, Any]:
    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
    )
    sid = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)[0]
    elevated = bool(win32security.GetTokenInformation(token, win32security.TokenElevation))
    return {"integrity_sid": win32security.ConvertSidToStringSid(sid), "elevated": elevated}


def require_normal_context() -> dict[str, Any]:
    info = token_info()
    if info["integrity_sid"] == "S-1-16-4096":
        raise RuntimeError(
            "当前进程为 Low 完整性（常见于直接运行 qq_probe\\.venv\\Scripts\\python.exe）。"
            "请改为运行正常安装的 Python 3.12：%LOCALAPPDATA%\\Programs\\Python\\Python312\\python.exe"
        )
    return info


def uia_windows():
    return Desktop(backend="uia").windows()


def find_window(title: str, class_name: str | None = None):
    for w in uia_windows():
        try:
            if w.window_text() == title and (class_name is None or w.class_name() == class_name):
                return w
        except Exception:
            continue
    return None


def find_manager():
    return find_window("消息管理器", "TXGuiFoundation")


def find_main():
    return find_window("QQ", "TXGuiFoundation")


def visible_tx(pid: int) -> set[int]:
    out: set[int] = set()

    def cb(hwnd: int, _lparam: int) -> bool:
        try:
            if (
                win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) == "TXGuiFoundation"
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
            ):
                out.add(hwnd)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def wait_until(predicate, timeout: float, interval: float = 0.1) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def key_tap(vk: int, extended: bool = False, after: float = 0.15) -> None:
    sc = win32api.MapVirtualKey(vk, 0)
    flags = win32con.KEYEVENTF_EXTENDEDKEY if extended else 0
    win32api.keybd_event(vk, sc, flags, 0)
    time.sleep(0.08)
    win32api.keybd_event(vk, sc, flags | win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(after)


def key_chord(modifier: int, vk: int, after: float = 0.35) -> None:
    sm = win32api.MapVirtualKey(modifier, 0)
    sk = win32api.MapVirtualKey(vk, 0)
    win32api.keybd_event(modifier, sm, 0, 0)
    time.sleep(0.08)
    win32api.keybd_event(vk, sk, 0, 0)
    time.sleep(0.09)
    win32api.keybd_event(vk, sk, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.08)
    win32api.keybd_event(modifier, sm, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(after)


def activate_window(hwnd: int) -> None:
    """Foreground a QQ window without clicking on its contents."""
    if win32gui.GetForegroundWindow() == hwnd:
        return
    for _ in range(2):
        # A synthetic Alt tap releases the foreground lock for this normal
        # user-level process. No privilege manipulation is involved.
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        time.sleep(0.04)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.06)
        ctypes.WinDLL("user32", use_last_error=True).SetForegroundWindow(hwnd)
        time.sleep(0.3)
        if win32gui.GetForegroundWindow() == hwnd:
            return
    raise RuntimeError("无法把 QQ 窗口切到前台；未继续发送点击或键盘输入")


def set_topmost(hwnd: int, enabled: bool) -> None:
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_TOPMOST if enabled else win32con.HWND_NOTOPMOST,
        0,
        0,
        0,
        0,
        flags,
    )


def mouse_button(pt: tuple[int, int], right: bool = False) -> None:
    """One physical click at a dynamically computed point (not a hardcoded screen coord)."""
    win32api.SetCursorPos((int(pt[0]), int(pt[1])))
    time.sleep(0.06)
    down = win32con.MOUSEEVENTF_RIGHTDOWN if right else win32con.MOUSEEVENTF_LEFTDOWN
    up = win32con.MOUSEEVENTF_RIGHTUP if right else win32con.MOUSEEVENTF_LEFTUP
    win32api.mouse_event(down, 0, 0, 0, 0)
    time.sleep(0.055)
    win32api.mouse_event(up, 0, 0, 0, 0)
    time.sleep(0.25)


def uia_wrapper(hwnd: int) -> UIAWrapper:
    return UIAWrapper(UIAElementInfo(hwnd))


def read_group_profile(hwnd: int) -> tuple[str, str, int]:
    """Return (labeled group number, profile window title, nodes processed)."""
    last_error = ""
    for _ in range(12):
        try:
            profile = uia_wrapper(hwnd)
            title = profile.window_text() or ""
            queue = collections.deque(profile.children())
            controls = []
            processed = 0
            while queue and processed < 600:
                w = queue.popleft()
                processed += 1
                if w.element_info.control_type == "Pane":
                    queue.extend(w.children())
                else:
                    controls.append(w)
            labels = [
                w for w in controls
                if w.element_info.control_type == "Text" and (w.window_text() or "").strip() == "群号码"
            ]
            if len(labels) != 1:
                last_error = f"群号码 labels={len(labels)}"
                time.sleep(0.2)
                continue
            lr = labels[0].rectangle()
            values: list[str] = []
            for w in controls:
                if w.element_info.control_type != "Edit":
                    continue
                r = w.rectangle()
                try:
                    value = w.get_value() or ""
                except Exception:
                    continue
                if (
                    value.isdigit()
                    and 5 <= len(value) <= 12
                    and r.top >= lr.top - 6
                    and r.bottom <= lr.bottom + 8
                    and 0 <= r.left - lr.right < 100
                ):
                    values.append(value)
            if len(values) == 1:
                return values[0], title, processed
            last_error = f"群号码 adjacent numeric Edit count={len(values)}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.2)
    raise RuntimeError("无法从群资料窗口读取群号码字段：" + last_error[:160])


def analyze_export(path: Path, expected_title: str | None = None) -> dict[str, Any]:
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")  # strict: raises UnicodeDecodeError if invalid
    lines = text.splitlines()
    records: list[dict[str, Any]] = []
    current = None
    timestamp_lines = 0
    unparsed = 0
    for line in lines:
        m = EXPORT_HEADER_RE.match(line)
        if m:
            timestamp_lines += 1
            tail = m.group("tail")
            if tail.startswith(" "):
                tail = tail[1:]
            sm = SENDER_RE.match(tail)
            if not sm:
                unparsed += 1
                continue
            if current is not None:
                records.append(current)
            current = {
                "ts": m.group("ts"),
                "sender": sm.group("sender"),
                "uin": sm.group("uin"),
                "email": sm.group("email"),
                "body": [],
            }
        elif current is not None:
            current["body"].append(line)
    if current is not None:
        records.append(current)
    dts = [datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S") for r in records]
    bodies = ["\n".join(r["body"]).strip("\r\n") for r in records]
    header_title = ""
    for line in lines[:8]:
        if line.startswith("消息对象:"):
            header_title = line.split(":", 1)[1]
            break
    result: dict[str, Any] = {
        "path": str(path.resolve()),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bom": "UTF-8 BOM" if raw.startswith(b"\xef\xbb\xbf") else "none",
        "encoding": "utf-8-sig",
        "decoded_chars": len(text),
        "lines": len(lines),
        "timestamp_lines": timestamp_lines,
        "unparsed_timestamp_lines": unparsed,
        "parsed_records": len(records),
        "nonempty_body_records": sum(bool(x.strip()) for x in bodies),
        "empty_body_records": sum(not x.strip() for x in bodies),
        "multiline_body_records": sum("\n" in x.strip("\n") for x in bodies),
        "sender_empty": sum(not r["sender"] for r in records),
        "sender_numeric": sum(bool(r["uin"]) for r in records),
        "sender_email": sum(bool(r["email"]) for r in records),
        "timestamp_min": min(dts).strftime("%Y-%m-%d %H:%M:%S") if dts else None,
        "timestamp_max": max(dts).strftime("%Y-%m-%d %H:%M:%S") if dts else None,
        "distinct_dates": len(set(d.date() for d in dts)),
        "nondecreasing_steps": sum(dts[i] <= dts[i + 1] for i in range(len(dts) - 1)),
        "order_comparisons": max(0, len(dts) - 1),
        "header_title_len": len(header_title),
        "header_title_matches_expected": (
            None if expected_title is None else header_title.strip() == expected_title.strip()
        ),
    }
    return result
