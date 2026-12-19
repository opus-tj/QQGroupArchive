"""Offline tests for the existing exporter. No QQ interaction or real data."""
from __future__ import annotations

import hashlib
import inspect
import json
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

import qq_exporter as exporter
import qq_ui as ui
from qq_txt_parser import parse_native_txt

SYNTHETIC_GROUP = "123456789"


def synthetic_export(title: str = "虚构测试群") -> bytes:
    return (
        "\ufeff消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n"
        "================================================================\r\n"
        "消息分组:虚构分类\r\n================================================================\r\n"
        f"消息对象:{title}\r\n================================================================\r\n\r\n"
        "2026-01-01 09:00:00 虚构成员(10001)\r\n虚构正文\r\n\r\n"
    ).encode("utf-8")


class _ExportingSession:
    """Stands in for Win32/UIA; writes only synthetic bytes into our staging path."""
    mode = "success"
    final_path: Path | None = None
    staged_paths: list[Path] = []

    def __init__(self, deadline, *, auto_open=True):
        self.foreground_restored = True
        self.not_found_scan = {}

    def prepare(self):
        return None

    def search(self, target):
        return {
            "group_number": target, "profile_title": "虚构测试群", "category_label": "虚构分类(1)",
            "point": [100, 100],
            "scan": {"rows_probed": 1, "verified_unique_groups": 1, "duplicate_rows": 0,
                     "unverified_rows": 0, "scroll_steps": 0, "categories": []},
        }

    def export_verified(self, located, target, output, deadline):
        self.staged_path = Path(output)
        type(self).staged_paths.append(self.staged_path)
        if type(self).mode == "partial_then_fail":
            self.staged_path.write_bytes(b"unverified partial bytes")
            raise exporter.ExporterError("EXPORT_FAILED", "模拟导出失败")
        self.staged_path.write_bytes(synthetic_export())
        if type(self).mode == "race_create_final":
            type(self).final_path.write_bytes(b"created by another program during export")
        stats = ui.analyze_export(self.staged_path, expected_title=located["profile_title"])
        stats["_header_title_exact_match"] = True
        stats["_header_title_normalized_match"] = True
        stats["_empty_history_placeholder"] = False
        return stats

    def cleanup(self):
        self.foreground_restored = True


class ExporterOfflineTests(unittest.TestCase):
    def test_category_count_parser(self):
        self.assertEqual(exporter._parse_cat_count("示例分类(37)"), 37)
        with self.assertRaises(exporter.ExporterError):
            exporter._parse_cat_count("没有数量")

    def test_authorization_required(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.txt"
            r = exporter.export_group(SYNTHETIC_GROUP, p)
            self.assertEqual(r["status"], "AUTHORIZATION_REQUIRED")
            self.assertFalse(r["success"])
            self.assertFalse(p.exists())
            self.assertIsNone(r["record_count"])
            self.assertIsNone(r["file_size"])
            self.assertIsNone(r["sha256"])

    def test_invalid_group_number(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.txt"
            for bad in ("", "abc", "1234", "1234567890123", "-123456"):
                r = exporter.export_group(bad, p, consent=True)
                self.assertEqual(r["status"], "INVALID_GROUP_NUMBER")
                self.assertFalse(p.exists())

    def test_native_txt_parser_including_empty_sender_and_multiline(self):
        header = (
            "\ufeff消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n"
            "================================================================\r\n"
            "消息分组:测试分类\r\n================================================================\r\n"
            "消息对象:解析单元测试\r\n================================================================\r\n\r\n"
        )
        records = (
            "2026-12-19 8:01:02 甲(10001)\r\n第一行正文\r\n第二行正文\r\n\r\n"
            "2026-12-19 8:02:03 乙<example@example.invalid>\r\n邮箱标识\r\n\r\n"
            "2026-12-19 8:03:04 (10002)\r\n空显示名\r\n\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "synthetic.txt"
            p.write_bytes((header + records).encode("utf-8"))
            s = ui.analyze_export(p, expected_title="解析单元测试")
            self.assertEqual(s["parsed_records"], 3)
            self.assertEqual(s["unparsed_timestamp_lines"], 0)
            self.assertEqual(s["encoding"], "utf-8-sig")
            self.assertEqual(s["nonempty_body_records"], 3)
            self.assertEqual(s["multiline_body_records"], 1)
            self.assertEqual(s["sender_email"], 1)
            self.assertEqual(s["sender_empty"], 1)
            self.assertTrue(s["header_title_matches_expected"])
            messages = parse_native_txt(p)["messages"]
            self.assertEqual(messages[0]["content"], "第一行正文\n第二行正文")
            self.assertEqual(messages[2]["sender_name"], "")

    def test_empty_history_notice_parser(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "empty.txt"
            p.write_bytes(b"\xef\xbb\xbf" + "消息记录（此消息记录为文本格式，不支持重新导入）\r\n\r\n".encode("utf-8"))
            parsed = parse_native_txt(p)
            self.assertEqual(parsed["metadata"]["file_size"], 79)
            self.assertEqual(parsed["metadata"]["total_records"], 0)
            self.assertTrue(parsed["metadata"]["empty_history"])

    def test_existing_output_is_not_touched(self):
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "keep.txt"
            existing.write_bytes(b"do not replace this fixture")
            before = existing.read_bytes()
            r = exporter.export_group(SYNTHETIC_GROUP, existing, consent=True, timeout_seconds=5)
            self.assertEqual(r["status"], "OUTPUT_EXISTS")
            self.assertEqual(existing.read_bytes(), before)
            self.assertFalse(r["success"])

    def test_scan_incomplete_when_some_groups_cannot_be_verified(self):
        class FakeSession:
            def __init__(self, deadline, *, auto_open=True):
                self.foreground_restored = True
                self.not_found_scan = {
                    "rows_probed": 5, "verified_unique_groups": 3, "duplicate_rows": 0,
                    "unverified_rows": 2, "scroll_steps": 0, "categories": [],
                }
            def prepare(self):
                return None
            def search(self, target):
                return {}
            def cleanup(self):
                self.foreground_restored = True

        with tempfile.TemporaryDirectory() as td, mock.patch.object(exporter, "ExportSession", FakeSession):
            p = Path(td) / "never.txt"
            r = exporter.export_group("987654321", p, consent=True, timeout_seconds=10)
            self.assertEqual(r["status"], "SCAN_INCOMPLETE")
            self.assertEqual(r["error_code"], "SCAN_INCOMPLETE")
            self.assertEqual(r["scan"]["unverified_rows"], 2)
            self.assertFalse(p.exists())

    def test_title_mismatch_details_are_counts_not_unverified_content(self):
        details = exporter._title_mismatch_details("未核验私有标题", "虚拟核验标题",
                                                    {"parsed_records": 2, "bytes": 100}, 3)
        self.assertEqual(set(details), {
            "header_title_len", "expected_title_len", "parsed_records", "bytes", "first_lines_nonempty",
        })
        self.assertTrue(all(type(v) is int for v in details.values()))
        encoded = json.dumps(details, ensure_ascii=False)
        self.assertNotIn("未核验私有标题", encoded)
        self.assertNotIn("虚拟核验标题", encoded)
        source = inspect.getsource(exporter.ExportSession.export_verified)
        self.assertNotIn("QQ_EXPORTER_DIAG" + "NOSTIC_DIR", source)
        self.assertNotIn("prefix_" + "shapes", source)
        self.assertNotIn("header_title_sha256_" + "12", source)


class ExportFailureProtectionTests(unittest.TestCase):
    """P0: failed invocations never delete an existing caller-owned file."""
    SENTINEL = b"pre-existing user file - must survive every failure path\r\n\x00\xff"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "pre_existing.txt"
        self.path.write_bytes(self.SENTINEL)
        self.before = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def assert_preserved(self, result, status):
        self.assertEqual(result["status"], status)
        self.assertFalse(result["success"])
        self.assertTrue(self.path.is_file())
        self.assertEqual(self.path.read_bytes(), self.SENTINEL)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), self.before)

    def test_existing_file_survives_authorization_required(self):
        r = exporter.export_group(SYNTHETIC_GROUP, self.path, consent=False)
        self.assert_preserved(r, "AUTHORIZATION_REQUIRED")

    def test_existing_file_survives_invalid_group_number(self):
        r = exporter.export_group("not-a-number", self.path, consent=True)
        self.assert_preserved(r, "INVALID_GROUP_NUMBER")

    def test_existing_file_survives_busy_mutex(self):
        class BusyMutex:
            def __init__(self, *_a, **_k):
                raise exporter.ExporterError("BUSY", "模拟已有导出任务")
        with mock.patch.object(exporter, "NamedMutex", BusyMutex):
            r = exporter.export_group(SYNTHETIC_GROUP, self.path, consent=True)
        self.assert_preserved(r, "BUSY")

    def test_existing_file_survives_timeout(self):
        r = exporter.export_group(SYNTHETIC_GROUP, self.path, consent=True, timeout_seconds=0)
        self.assert_preserved(r, "TIMEOUT")

    def test_existing_file_survives_simulated_internal_error(self):
        with mock.patch.object(exporter, "Deadline", side_effect=RuntimeError("simulated internal failure")):
            r = exporter.export_group(SYNTHETIC_GROUP, self.path, consent=True)
        self.assert_preserved(r, "INTERNAL_ERROR")

    def test_existing_file_survives_output_exists(self):
        r = exporter.export_group(SYNTHETIC_GROUP, self.path, consent=True, timeout_seconds=5)
        self.assert_preserved(r, "OUTPUT_EXISTS")


class StagedOutputTests(unittest.TestCase):
    """P0: native output goes to a task-owned staging directory and commits no-clobber."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.final = self.dir / "result.txt"
        _ExportingSession.staged_paths = []
        _ExportingSession.final_path = None
        _ExportingSession.mode = "success"

    def test_success_writes_only_owned_stage_then_atomically_commits(self):
        with mock.patch.object(exporter, "ExportSession", _ExportingSession):
            r = exporter.export_group(SYNTHETIC_GROUP, self.final, consent=True, timeout_seconds=10)
        expected = synthetic_export()
        self.assertEqual(r["status"], "SUCCESS")
        self.assertEqual(self.final.read_bytes(), expected)
        self.assertEqual(r["file_size"], len(expected))
        self.assertEqual(r["sha256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(len(_ExportingSession.staged_paths), 1)
        staged = _ExportingSession.staged_paths[0]
        self.assertNotEqual(staged, self.final)
        self.assertTrue(staged.parent.name.startswith(".qqarchive-stage-"))
        self.assertFalse(staged.exists())
        self.assertFalse(staged.parent.exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["result.txt"])

    def test_target_created_by_other_program_during_export_is_preserved(self):
        sentinel = b"created by another program during export"
        _ExportingSession.mode = "race_create_final"
        _ExportingSession.final_path = self.final
        with mock.patch.object(exporter, "ExportSession", _ExportingSession):
            r = exporter.export_group(SYNTHETIC_GROUP, self.final, consent=True, timeout_seconds=10)
        self.assertEqual(r["status"], "OUTPUT_EXISTS")
        self.assertFalse(r["success"])
        self.assertEqual(self.final.read_bytes(), sentinel)
        self.assertIsNone(r["record_count"])
        staged = _ExportingSession.staged_paths[0]
        self.assertFalse(staged.exists())
        self.assertFalse(staged.parent.exists())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["result.txt"])

    def test_partial_stage_is_removed_on_failure_but_other_files_survive(self):
        neighbor = self.dir / "neighbor.txt"
        neighbor.write_bytes(b"unrelated user file")
        _ExportingSession.mode = "partial_then_fail"
        with mock.patch.object(exporter, "ExportSession", _ExportingSession):
            r = exporter.export_group(SYNTHETIC_GROUP, self.final, consent=True, timeout_seconds=10)
        self.assertEqual(r["status"], "EXPORT_FAILED")
        self.assertFalse(self.final.exists())
        self.assertEqual(neighbor.read_bytes(), b"unrelated user file")
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["neighbor.txt"])
        self.assertFalse(_ExportingSession.staged_paths[0].exists())


if __name__ == "__main__":
    unittest.main()
