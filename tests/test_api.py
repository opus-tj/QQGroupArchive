"""FastAPI tests with synthetic native TXT fixtures and a mock exporter.

No network, real QQ, real group ids, or real chat data are used.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qq_api import Settings, create_app, load_settings
from qq_txt_parser import parse_native_txt, query_messages

TOKEN = "unit-test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
GROUP = "100000001"
EMPTY_GROUP = "100000002"
NO_ARTIFACT_GROUP = "100000003"
UNAUTHORIZED = "999999999"
EMPTY_NOTICE = "\ufeff消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n".encode("utf-8")


def native_txt(title: str, entries: list[tuple[str, str, str]]) -> bytes:
    header = (
        "消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n"
        "================================================================\r\n"
        "消息分组:测试分类\r\n================================================================\r\n"
        f"消息对象:{title}\r\n================================================================\r\n\r\n"
    )
    body = "".join(f"{ts} {sender}\r\n{text}\r\n\r\n" for ts, sender, text in entries)
    return b"\xef\xbb\xbf" + (header + body).encode("utf-8")


def test_health_requires_token_and_reports_serial_worker(tmp_path):
    settings = Settings(token=TOKEN, authorized_groups={GROUP}, data_dir=tmp_path / "tasks")
    with TestClient(create_app(settings)) as c:
        assert c.get("/health").status_code == 401
        assert c.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        r = c.get("/health", headers=AUTH)
        assert r.status_code == 200
        j = r.json()
        assert j["status"] == "ok" and j["serial_exports"] is True and j["worker_running"] is True
        assert j["bind"] == "127.0.0.1:8000"


def test_synthetic_exports_to_json_time_filter_pagination_and_empty_history(tmp_path):
    entries = [
        (f"2026-01-01 08:0{i}:00", f"测试成员(10001)", f"这是第{i + 1}条合成消息")
        for i in range(7)
    ]
    entries += [
        ("2026-01-02 09:00:00", "邮箱用户<example@example.invalid>", "第一行\n第二行"),
        ("2026-01-02 10:00:00", "(10002)", "空显示名"),
    ]
    visible = tmp_path / "synthetic_nonempty.txt"
    visible.write_bytes(native_txt("合成测试群", entries))
    empty = tmp_path / "synthetic_empty.txt"
    empty.write_bytes(EMPTY_NOTICE)
    settings = Settings(
        token=TOKEN,
        authorized_groups={GROUP, EMPTY_GROUP, NO_ARTIFACT_GROUP},
        data_dir=tmp_path / "tasks",
        seed_exports={GROUP: visible, EMPTY_GROUP: empty},
    )
    parsed = parse_native_txt(visible)
    assert parsed["metadata"]["total_records"] == 9
    with TestClient(create_app(settings)) as c:
        r = c.get(f"/groups/{GROUP}/messages?page=1&page_size=4", headers=AUTH)
        assert r.status_code == 200
        j = r.json()
        assert j["total"] == 9 and j["total_unfiltered"] == 9 and j["pages"] == 3
        assert [m["sequence"] for m in j["messages"]] == [1, 2, 3, 4]
        assert j["messages"][0]["content"] == "这是第1条合成消息"
        assert j["source"]["sha256"] == hashlib.sha256(visible.read_bytes()).hexdigest()
        assert j["source"]["encoding"] == "utf-8-sig"
        r2 = c.get(f"/groups/{GROUP}/messages?page=1&page_size=20", headers=AUTH).json()
        assert r2["messages"][7]["sender_name"] == "邮箱用户" and r2["messages"][7]["sender_type"] == "email"
        assert r2["messages"][7]["content"] == "第一行\n第二行" and r2["messages"][7]["has_text"] is True
        assert r2["messages"][8]["sender_name"] == "" and r2["messages"][8]["sender_id"] == "10002"
        same = c.get(f"/groups/{GROUP}/messages", params={"start_time": "2026-01-02 09:00:00", "end_time": "2026-01-02T09:00:00", "page_size": 50}, headers=AUTH).json()
        assert same["total"] == 1 and same["messages"][0]["sequence"] == 8
        one = c.get(f"/groups/{GROUP}/messages", params={"end_time": "2026-01-01T08:00:00", "page_size": 50}, headers=AUTH).json()
        assert one["total"] == 1 and one["messages"][0]["sequence"] == 1
        far = c.get(f"/groups/{GROUP}/messages", params={"page": 999, "page_size": 4}, headers=AUTH).json()
        assert far["messages"] == [] and far["total"] == 9
        e = c.get(f"/groups/{EMPTY_GROUP}/messages", headers=AUTH).json()
        assert e["total"] == 0 and e["messages"] == [] and e["pages"] == 0 and e["source"]["empty_history"] is True
        assert e["source"]["file_size"] == 79
        assert c.get(f"/groups/{NO_ARTIFACT_GROUP}/messages", headers=AUTH).status_code == 404
        assert c.get(f"/groups/{UNAUTHORIZED}/messages", headers=AUTH).status_code == 403
        assert c.get(f"/groups/{GROUP}/messages", params={"start_time": "not-a-time"}, headers=AUTH).status_code == 422
        assert c.get(f"/groups/{GROUP}/messages", params={"start_time": "2026-01-03", "end_time": "2026-01-01"}, headers=AUTH).status_code == 422
        assert c.get(f"/groups/{GROUP}/messages", params={"page": 0}, headers=AUTH).status_code == 422
        assert c.get(f"/groups/{GROUP}/messages", params={"page_size": 501}, headers=AUTH).status_code == 422


def test_async_jobs_are_serial_and_convert_new_export(tmp_path):
    gate = threading.Lock()
    state = {"active": 0, "max_active": 0, "calls": []}

    def fake_exporter(group_id, output_path, *, consent, timeout_seconds, auto_open):
        assert consent is True and auto_open is True and timeout_seconds == 30
        with gate:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            state["calls"].append(group_id)
            serial = len(state["calls"])
        try:
            time.sleep(0.3)
            data = native_txt("mock-group", [("2026-01-03 11:00:00", "测试成员(10001)", f"mock-body-{group_id}-{serial}")])
            Path(output_path).write_bytes(data)
        finally:
            with gate:
                state["active"] -= 1
        return {"status": "SUCCESS", "success": True, "record_count": 1, "file_size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "error_code": None, "error_reason": None}

    allowed = {"123450001", "123450002", "123450003"}
    settings = Settings(token=TOKEN, authorized_groups=allowed, data_dir=tmp_path / "tasks", export_timeout_seconds=30)
    with TestClient(create_app(settings, exporter=fake_exporter)) as c:
        assert c.post("/exports", json={"group_id": "123450001"}).status_code == 401
        assert c.post("/exports", json={"group_id": UNAUTHORIZED}, headers=AUTH).status_code == 403
        assert c.post("/exports", json={"group_id": "bad"}, headers=AUTH).status_code == 422
        r1 = c.post("/exports", json={"group_id": "123450001"}, headers=AUTH)
        r2 = c.post("/exports", json={"group_id": "123450002"}, headers=AUTH)
        assert r1.status_code == 202 and r2.status_code == 202
        t1, t2 = r1.json()["task_id"], r2.json()["task_id"]
        assert r1.json()["status"] == "queued" and r2.json()["status"] in ("queued", "running")
        deadline = time.time() + 10
        while time.time() < deadline:
            a = c.get(f"/exports/{t1}", headers=AUTH).json()
            b = c.get(f"/exports/{t2}", headers=AUTH).json()
            if a["status"] in ("succeeded", "failed") and b["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.04)
        assert a["status"] == "succeeded" and b["status"] == "succeeded"
        assert a["record_count"] == 1 and b["record_count"] == 1
        assert a["finished_at"] <= b["started_at"]
        assert state["max_active"] == 1 and len(state["calls"]) == 2
        assert c.get("/exports/not-a-task", headers=AUTH).status_code == 404
        m = c.get("/groups/123450001/messages", headers=AUTH).json()
        assert m["total"] == 1 and m["task_id"] == t1
        assert m["messages"][0]["content"].startswith("mock-body-123450001")
        assert m["source"]["sha256"] == a["result"]["sha256"] and m["source"]["file_size"] == a["result"]["file_size"]
        health = c.get("/health", headers=AUTH).json()
        assert health["queue_size"] == 0 and health["current_task_id"] is None

        def fail_exporter(*_a, **_k):
            return {"status": "NOT_READY", "error_code": "NOT_READY", "error_reason": "mock not ready",
                    "record_count": None, "file_size": None, "sha256": None}
        c.app.state.service.exporter = fail_exporter
        tf = c.post("/exports", json={"group_id": "123450003"}, headers=AUTH).json()["task_id"]
        end = time.time() + 5
        while time.time() < end:
            f = c.get(f"/exports/{tf}", headers=AUTH).json()
            if f["status"] == "failed":
                break
            time.sleep(0.04)
        assert f["status"] == "failed" and f["error"]["code"] == "NOT_READY"
        assert c.get("/groups/123450003/messages", headers=AUTH).status_code == 404


def test_timezone_offset_is_normalized_to_local():
    rows = [
        {"sequence": i + 1, "timestamp": f"2026-12-19T08:0{i}:00", "sender_name": "x",
         "sender_id": "10001", "sender_type": "uin", "content": "x", "has_text": True}
        for i in range(3)
    ]
    out = query_messages(rows, start_time="2026-12-19T00:01:00Z", end_time="2026-12-19T00:01:30Z")
    assert [x["sequence"] for x in out["messages"]] == [2]


def _wait_terminal(client, task_id, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        task = client.get(f"/exports/{task_id}", headers=AUTH).json()
        if task["status"] in ("succeeded", "failed"):
            return task
        time.sleep(0.03)
    raise AssertionError("task did not reach a terminal state")


def test_worker_survives_unavailable_data_dir_and_recovers(tmp_path):
    blocked = tmp_path / "blocked_path"
    blocked.write_text("not a directory", encoding="utf-8")
    fake_group = "123450010"
    calls = []

    def fake_exporter(group_id, output_path, *, consent, timeout_seconds, auto_open):
        calls.append(group_id)
        data = native_txt("模拟恢复群", [("2026-01-04 12:00:00", "虚构成员(10001)", "恢复后的合成消息")])
        Path(output_path).write_bytes(data)
        return {"status": "SUCCESS", "success": True, "record_count": 1, "file_size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "error_code": None, "error_reason": None}

    settings = Settings(token=TOKEN, authorized_groups={fake_group}, data_dir=blocked, export_timeout_seconds=30)
    with TestClient(create_app(settings, exporter=fake_exporter)) as c:
        health = c.get("/health", headers=AUTH).json()
        assert health["worker_running"] is True and health["data_dir_ready"] is False
        service = c.app.state.service
        task_id = c.post("/exports", json={"group_id": fake_group}, headers=AUTH).json()["task_id"]
        failed = _wait_terminal(c, task_id)
        assert failed["status"] == "failed"
        assert failed["error"]["code"] == "EXPORTER_EXCEPTION"
        assert failed["finished_at"] is not None and failed["result"] is None
        assert calls == []
        assert service.active_exports == 0 and service.current_task_id is None
        health = c.get("/health", headers=AUTH).json()
        assert health["worker_running"] is True and health["queue_size"] == 0
        assert not service.worker.done()

        # Repair the path at runtime; the same serial worker must handle the next task.
        blocked.unlink()
        blocked.mkdir()
        task_id2 = c.post("/exports", json={"group_id": fake_group}, headers=AUTH).json()["task_id"]
        succeeded = _wait_terminal(c, task_id2)
        assert succeeded["status"] == "succeeded" and succeeded["record_count"] == 1
        assert calls == [fake_group]
        assert service.active_exports == 0 and service.current_task_id is None
        assert service.max_active_exports == 1
        health = c.get("/health", headers=AUTH).json()
        assert health["worker_running"] is True and health["data_dir_ready"] is True
        assert health["data_dir_error"] is None and health["queue_size"] == 0
        messages = c.get(f"/groups/{fake_group}/messages", headers=AUTH)
        assert messages.status_code == 200 and messages.json()["total"] == 1


def test_load_settings_rejects_known_placeholder_tokens_and_accepts_random(tmp_path, monkeypatch):
    monkeypatch.delenv("QQ_API_TOKEN", raising=False)
    monkeypatch.delenv("QQ_AUTHORIZED_GROUPS", raising=False)
    monkeypatch.delenv("QQ_API_DATA_DIR", raising=False)
    placeholders = [
        "CHANGE_ME_TO_A_LONG_RANDOM_TOKEN", "REPLACE_WITH_A_LONG_RANDOM_TOKEN",
        "replace_with_a_long_random_token", "YOUR_TOKEN_HERE_1234567890",
        "TODO_ADD_A_REAL_TOKEN_123456", "unit-test-token-0123456789", "too_short",
    ]
    for i, bad in enumerate(placeholders):
        path = tmp_path / f"placeholder_{i}.json"
        path.write_text(json.dumps({"token": bad, "authorized_groups": ["123456789"]}), encoding="utf-8")
        with pytest.raises(ValueError, match="placeholder"):
            load_settings(path)
    # The shipped example itself must never be usable as a live Token.
    with pytest.raises(ValueError, match="placeholder"):
        load_settings(Path(__file__).resolve().parents[1] / "api_config.example.json")
    good = secrets.token_hex(32)
    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps({"token": good, "authorized_groups": ["123456789"],
                                 "data_dir": str(tmp_path / "data")}), encoding="utf-8")
    settings = load_settings(valid)
    assert settings.token == good and settings.authorized_groups == {"123456789"}
