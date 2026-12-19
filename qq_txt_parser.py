#!/usr/bin/env python3
"""Parse the native TXT produced by QQ 9.7.25 into JSON-safe message dicts.

Only already-exported files are read. No QQ API/database is accessed here.
The native format is a UTF-8 BOM text file. Each message starts with a
timestamp + sender line ending in "(uin)" or "<email>", followed by one or more
body lines. Empty local history is a legitimate zero-message document.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SHANGHAI = timezone(timedelta(hours=8))
_HEADER = re.compile(r"^(?P<ts>\d{4}-\d{1,2}-\d{1,2} \d{1,2}:\d{2}:\d{2})(?P<tail>.*)$")
_SENDER = re.compile(r"^(?P<name>.*?)(?:\((?P<uin>\d{5,12})\)|<(?P<email>[^>]+)>)\s*$")


class TxtFormatError(ValueError):
    pass


def parse_local_time(value: str) -> datetime:
    """Accept ISO-8601 with optional offset; return naive Asia/Shanghai local."""
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValueError("时间需为 ISO-8601，例如 2026-12-19T08:00:00 或 2026-12-19") from exc
    if dt.tzinfo is not None:
        dt = dt.astimezone(SHANGHAI).replace(tzinfo=None)
    return dt


def parse_native_txt(path: str | Path) -> dict[str, Any]:
    """Return metadata and all messages in file order.

    Empty native export (79 bytes generic notice) returns messages=[].
    """
    p = Path(path)
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TxtFormatError("导出文件不是有效的 UTF-8 BOM 文本") from exc
    if "\ufffd" in text:
        raise TxtFormatError("导出文件包含替换字符，编码不完整")
    lines = text.splitlines()
    messages: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    title = ""
    for line in lines[:8]:
        if line.startswith("消息对象:"):
            title = line.split(":", 1)[1].strip()
            break
    timestamp_lines = 0
    seen_record = False
    for line in lines:
        h = _HEADER.match(line)
        if h:
            timestamp_lines += 1
            tail = h.group("tail")
            if tail.startswith(" "):
                tail = tail[1:]
            sm = _SENDER.match(tail)
            if not sm:
                raise TxtFormatError("消息时间头无法解析发送者标识")
            if current is not None:
                messages.append(_finish_record(current))
            try:
                dt = datetime.strptime(h.group("ts"), "%Y-%m-%d %H:%M:%S")
            except ValueError as exc:
                raise TxtFormatError("消息时间头不是有效日期") from exc
            current = {
                "_dt": dt,
                "timestamp": dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "sender_name": (sm.group("name") or "").strip(),
                "sender_id": sm.group("uin") or sm.group("email") or "",
                "sender_type": "uin" if sm.group("uin") else "email",
                "_body": [],
            }
            seen_record = True
        elif current is not None:
            current["_body"].append(line)
    if current is not None:
        messages.append(_finish_record(current))
    if timestamp_lines == 0 and not seen_record:
        # Only QQ's fixed generic notice is allowed for an empty document.
        nonempty = [x for x in lines if x.strip()]
        if nonempty and nonempty != ["消息记录（此消息记录为文本格式，不支持重新导入）"]:
            raise TxtFormatError("文件既无时间戳消息，也不是已识别的空历史导出")
    out = []
    for i, r in enumerate(messages):
        out.append({
            "sequence": i + 1,
            "timestamp": r["timestamp"],
            "sender_name": r["sender_name"],
            "sender_id": r["sender_id"],
            "sender_type": r["sender_type"],
            "content": r["content"],
            "has_text": r["has_text"],
        })
    return {
        "messages": out,
        "metadata": {
            "file_size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "encoding": "utf-8-sig",
            "bom": raw.startswith(b"\xef\xbb\xbf"),
            "object_title": unicodedata.normalize("NFKC", title).strip(),
            "object_title_len": len(title),
            "total_records": len(out),
            "timestamp_lines": timestamp_lines,
            "empty_history": len(out) == 0,
        },
    }


def _finish_record(r: dict[str, Any]) -> dict[str, Any]:
    r = dict(r)
    r["content"] = "\n".join(r.pop("_body")).strip("\r\n")
    r["has_text"] = bool(r["content"].strip())
    return r


def query_messages(
    messages: list[dict[str, Any]],
    *,
    start_time: str | None = None,
    end_time: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """Filter inclusively by local time and paginate (page is 1-based)."""
    if page < 1:
        raise ValueError("page 必须 >= 1")
    if not (1 <= page_size <= 500):
        raise ValueError("page_size 必须为 1–500")
    start_dt = parse_local_time(start_time) if start_time else None
    end_dt = parse_local_time(end_time) if end_time else None
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        raise ValueError("start_time 不能晚于 end_time")
    selected = []
    for m in messages:
        dt = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S")
        if start_dt is not None and dt < start_dt:
            continue
        if end_dt is not None and dt > end_dt:
            continue
        selected.append(m)
    total = len(selected)
    pages = (total + page_size - 1) // page_size if total else 0
    offset = (page - 1) * page_size
    return {
        "messages": selected[offset:offset + page_size],
        "total": total,
        "total_unfiltered": len(messages),
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "start_time": start_dt.isoformat() if start_dt else None,
        "end_time": end_dt.isoformat() if end_dt else None,
    }
