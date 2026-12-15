"""Exercise five-minute Calendar reconciliation without a network or live sheet."""
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import date
from unittest.mock import patch

from vghks_sheet_core.schema import cell_text

from vghks_sheet2cal.calendar_client import CalendarError
from vghks_sheet2cal.calendar_monitor import CalendarMonitor
from vghks_sheet2cal.google_sheets import SheetError
from vghks_sheet2cal.monitor_policy import INCREMENTAL_BATCH_SIZE
from vghks_sheet2cal.selftest_calendar import FU_HEADERS, MONTH_HEADERS, cell, monthly, prepared, row, workbook
from vghks_sheet2cal.sheet_archive_lock import acquire_request

LABELS = [name for name in MONTH_HEADERS if name != "CalendarEventId"]


class IncrementalSyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.directory = directory.name
        self.addCleanup(directory.cleanup)
        sheet = monthly(ids=False)
        sheet["rows"][3][0] = cell("2026-10-23")
        self.monitor, self.sheets, self.calendar = prepared(self.directory, workbook(sheet))
        self.addCleanup(lambda: self.monitor.close())
        self.monitor.configure({"enabled": True})
        self.full()
        self.rows = self.sheets.book["sheets"][0]["rows"]
        self.first, self.second = (cell_text(self.rows[i][-1]) for i in (2, 4))
        self.a, self.b = (self.record(uid)["event_id"] for uid in (self.first, self.second))
        self.assertEqual(set(self.calendar.events), {self.a, self.b})
        self.sheets.writes.clear()

    def record(self, uid):
        return self.monitor.store.get("event", uid)

    def restart(self):
        self.monitor.close()
        self.monitor = CalendarMonitor(self.directory, clients=lambda _: (self.sheets, self.calendar),
                                       background=False, today=lambda: date(2026, 10, 1))

    def full(self):
        result = self.monitor.run_once()
        self.assertTrue(result["ok"], result)
        return result

    def quick(self, expected_updates=0):
        result = self.monitor.incremental_once()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated"], expected_updates)
        return result

    @contextmanager
    def no_calendar(self):
        with ExitStack() as stack:
            spies = [stack.enter_context(patch.object(self.calendar, name, wraps=getattr(self.calendar, name)))
                     for name in ("probe", "get", "insert", "update", "delete")]
            yield
            for spy in spies:
                spy.assert_not_called()

    def test_idle_and_layout_edits_reuse_one_read_and_skip_calendar(self):
        with self.no_calendar(), patch.object(self.sheets, "read_all", wraps=self.sheets.read_all) as read:
            self.quick()
            read.assert_called_once()
            self.rows[2][LABELS.index("心得")] = cell("合成未顯示於日曆的欄位")
            self.rows.insert(2, row(LABELS))
            self.quick()
        self.assertFalse(self.sheets.writes)

    def test_edit_coalescing_preserves_hourly_schedule_and_reports_separate_result(self):
        config = self.monitor.store.get("config", "settings")
        history = self.monitor.store.recent("history")
        self.rows[2][LABELS.index("Plan")] = cell("合成計畫")
        self.rows[2][LABELS.index("術式")] = cell("合成術式")
        self.rows[2][0] = cell("09:10")
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            self.quick(1)
            self.assertEqual({call.args[0] for call in get.call_args_list}, {self.a})
        event = self.calendar.events[self.a]
        self.assertIn("合成計畫", event["description"])
        self.assertIn("合成術式", event["summary"])
        self.assertIn("T09:10", event["start"]["dateTime"])
        self.assertEqual(self.monitor.store.get("config", "settings"), config)
        self.assertEqual(self.monitor.store.recent("history"), history)
        self.assertEqual(self.monitor.public()["incremental"]["updated"], 1)
        self.assertEqual(self.monitor.public()["updated"], 2)
        self.restart()
        self.assertEqual(self.monitor.public()["incremental"]["updated"], 1)
        with self.no_calendar():
            self.quick()

    def test_header_edit_reconciles_each_affected_patient_only(self):
        self.rows.insert(3, row(LABELS, 病歷號="00003", 姓名="合成丙"))
        self.quick(1)
        third = self.record(cell_text(self.rows[3][-1]))["event_id"]
        self.rows[1][0] = cell("2026-10-14")
        self.rows[1][1] = cell("聯醫")
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            self.quick(2)
            self.assertEqual({call.args[0] for call in get.call_args_list}, {self.a, third})
        for eid in (self.a, third):
            event = self.calendar.events[eid]
            self.assertIn("2026-10-14", str(event["start"]))
            self.assertIn("醫院: 聯醫", event["description"])

    def test_cross_month_move_updates_original_and_skips_unrelated_rows(self):
        dest = monthly("202611", 2, ids=False)
        dest["properties"]["gridProperties"]["columnCount"] = len(LABELS)
        dest["rows"] = [deepcopy(self.rows[0]), row(LABELS, **{
            "日期／報到時間": "2026-11-02", "醫院": "聯醫", "病歷號": "◆ 刀日", "ScheduleSyncId": "e" * 32}),
            self.rows.pop(2)]
        self.sheets.book["sheets"].append(dest)
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            self.quick(1)
            self.assertEqual({call.args[0] for call in get.call_args_list}, {self.a})
        self.assertEqual(set(self.calendar.events), {self.a, self.b})
        self.assertIn("2026-11-02", self.calendar.events[self.a]["start"]["dateTime"])
        self.assertEqual(self.record(self.first)["event_id"], self.a)

    def test_cancellation_format_alone_changes_state_not_event_identity(self):
        mrn = self.rows[2][LABELS.index("病歷號")]
        for cancelled, state in ((True, "CANCELLED"), (False, "ACTIVE")):
            mrn["effectiveFormat"] = {"textFormat": {"strikethrough": cancelled}}
            self.quick(1)
            private = self.calendar.events[self.a]["extendedProperties"]["private"]
            self.assertEqual(private["surgerySyncState"], state)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (2, 0))

    def test_current_to_past_move_updates_once_and_skips_new_past_rows(self):
        self.monitor.today = lambda: date(2026, 10, 12)
        self.rows[1][0] = cell("2026-10-10")
        self.rows.insert(3, row(LABELS, 病歷號="00003", 姓名="合成丙"))
        self.quick(1)
        self.assertIn("2026-10-10", self.calendar.events[self.a]["start"]["dateTime"])
        with self.no_calendar():
            self.quick()
        self.assertEqual(set(self.calendar.events), {self.a, self.b})

    def test_copy_of_recently_edited_original_uses_verified_incremental_proof(self):
        self.rows[2][LABELS.index("Plan")] = cell("合成後補資料")
        self.quick(1)
        original = deepcopy(self.calendar.events[self.a])
        self.rows.append(deepcopy(self.rows[2]))
        self.assertEqual(self.quick(1)["copies_assigned"], 1)
        uid = cell_text(self.rows[-1][-1])
        self.assertNotEqual(uid, self.first)
        self.assertEqual(cell_text(self.rows[2][-1]), self.first)
        self.assertEqual(self.calendar.events[self.a], original)
        eid = self.record(uid)["event_id"]
        self.assertIn("2026-10-23", self.calendar.events[eid]["start"]["dateTime"])
        self.assertEqual(self.calendar.inserts, 3)
        with self.no_calendar():
            self.quick()

    def test_ambiguous_copy_holds_group_but_another_patient_updates(self):
        self.rows.insert(3, deepcopy(self.rows[2]))
        self.rows[5][LABELS.index("Plan")] = cell("可更新")
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            result = self.monitor.incremental_once()
            self.assertEqual({call.args[0] for call in get.call_args_list}, {self.b})
        self.assertTrue(result["partial"], result)
        self.assertEqual(result["failed_rows"], 2)
        self.assertEqual({i["row"] for i in result["row_issues"]}, {3, 4})
        self.assertIn("可更新", self.calendar.events[self.b]["description"])
        self.assertFalse(self.sheets.writes)

    def test_manual_drafts_wait_for_both_fields_then_get_one_uid_and_one_event_each(self):
        self.rows.extend([row(LABELS, 病歷號="00003", 姓名="  "), row(LABELS, 姓名="合成丁")])
        with self.no_calendar():
            self.quick()
        self.rows[-2][LABELS.index("姓名")] = cell("合成丙")
        self.rows[-1][LABELS.index("病歷號")] = cell("00004")
        self.quick(2)
        uids = {cell_text(r[-1]) for r in self.rows[-2:]}
        self.assertEqual(len(uids), 2)
        for uid in uids:
            self.assertRegex(uid, r"^[a-f0-9]{32}$")
            self.assertEqual(self.record(uid)["status"], "ready")
        self.assertEqual(self.calendar.inserts, 4)
        with self.no_calendar():
            self.quick()
        self.assertEqual(self.full()["updated"], 0)
        self.assertEqual(self.calendar.inserts, 4)

    def test_fu_needs_date_mrn_and_name_before_insertion(self):
        labels = [name for name in FU_HEADERS if name != "CalendarEventId"]
        follow_up = row(labels, 病歷號="00003")
        self.sheets.book["sheets"].append({
            "properties": {"title": "FU", "sheetId": 0,
                           "gridProperties": {"rowCount": 20, "columnCount": len(labels)}},
            "rows": [list(map(cell, labels)), follow_up], "column_widths": []})
        with self.no_calendar():
            self.quick()
            follow_up[labels.index("姓名")] = cell("合成追蹤")
            self.quick()
        follow_up[labels.index("日期")] = cell("2026-10-31")
        self.quick(1)
        eid = self.record(cell_text(follow_up[-1]))["event_id"]
        self.assertEqual(self.calendar.events[eid]["start"], {"date": "2026-10-31"})
        self.assertEqual(self.calendar.inserts, 3)

    def test_removed_patient_waits_for_two_full_scans(self):
        self.rows.pop(2)
        with self.no_calendar():
            for _ in range(3):
                self.quick()
                self.assertEqual(self.record(self.first)["missing"], 0)
        self.assertEqual(self.full()["pending_deletions"], 1)
        with self.no_calendar():
            for _ in range(3):
                self.quick()
                self.assertEqual(self.record(self.first)["missing"], 1)
                self.assertIn(self.a, self.calendar.events)
        self.assertEqual(self.full()["deleted"], 1)
        self.assertEqual(set(self.calendar.events), {self.b})

    def test_row_restored_during_quick_pass_interrupts_deletion_evidence(self):
        removed = self.rows.pop(2)
        self.assertEqual(self.full()["pending_deletions"], 1)
        self.rows.insert(2, removed)
        self.quick()
        self.assertEqual(self.record(self.first)["missing"], 0)
        self.rows.pop(2)
        self.assertEqual(self.full()["deleted"], 0)
        self.assertIn(self.a, self.calendar.events)
        self.assertEqual(self.full()["deleted"], 1)

    def test_quick_pass_never_clears_a_residual_uid(self):
        self.rows[2] = row(LABELS, ScheduleSyncId=self.first)
        with self.no_calendar():
            self.monitor.incremental_once()
            self.monitor.incremental_once()
        self.assertFalse(self.sheets.writes)
        self.assertEqual(cell_text(self.rows[2][-1]), self.first)
        self.assertEqual(self.record(self.first)["missing"], 0)
        self.assertEqual(self.full()["cleared_rows"], 1)

    def test_missing_provider_event_waits_for_name_then_recreates_with_unchanged_original_details(self):
        del self.calendar.events[self.b]
        name = self.rows[4][LABELS.index("姓名")]
        self.rows[4][LABELS.index("姓名")] = {}
        self.quick()
        self.assertNotIn(self.b, self.calendar.events)
        with self.no_calendar():
            self.quick()
        self.rows[4][LABELS.index("姓名")] = name
        self.quick(1)
        self.assertIn(self.b, self.calendar.events)
        self.assertEqual(self.calendar.inserts, 3)

    def test_limit_on_new_events_preserves_unfinished_work_for_the_next_pass(self):
        n = INCREMENTAL_BATCH_SIZE
        self.rows.extend(row(LABELS, 病歷號=f"01{i:03}", 姓名=f"合成{i}") for i in range(n + 2))
        first = self.monitor.incremental_once()
        self.assertEqual(first["updated"], n, first)
        self.assertEqual(first["deferred"], 2)
        completed = set(self.calendar.events)
        self.restart()
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            self.assertEqual(self.quick(2)["deferred"], 0)
            self.assertFalse({call.args[0] for call in get.call_args_list} & completed)
        self.assertEqual(len(self.calendar.events), n + 4)
        with self.no_calendar():
            self.quick()

    def test_repeated_failures_at_front_of_batch_cannot_starve_later_rows(self):
        n = INCREMENTAL_BATCH_SIZE
        self.rows.extend(row(LABELS, 病歷號=f"02{i:03}", 姓名=f"合成{i}") for i in range(n + 1))
        attempts = set()

        def always_reject(eid, payload):
            attempts.add(eid)
            raise CalendarError("synthetic per-row rejection", code="row_rejected")

        with patch.object(self.calendar, "insert", side_effect=always_reject):
            self.assertTrue(self.monitor.incremental_once()["partial"])
            self.assertEqual(len(attempts), n)
            self.assertTrue(self.monitor.incremental_once()["partial"])
        self.assertEqual(len(attempts), n + 1)

    def test_provider_drift_is_repaired_by_hourly_pass_only(self):
        self.calendar.events[self.a]["summary"] = "外部修改"
        del self.calendar.events[self.b]
        with self.no_calendar():
            self.quick()
        self.assertEqual(self.full()["updated"], 2)
        self.assertEqual(set(self.calendar.events), {self.a, self.b})
        self.assertIn("合成甲", self.calendar.events[self.a]["summary"])

    def test_read_only_observation_does_not_consume_a_pending_edit(self):
        self.rows[4][LABELS.index("術式")] = cell("合成變動")
        with self.no_calendar():
            self.assertTrue(self.monitor.observe_once()["ok"])
        self.quick(1)
        self.assertIn("合成變動", self.calendar.events[self.b]["summary"])

    def test_lost_insert_response_reconciles_after_restart_without_duplicate(self):
        self.rows.append(row(LABELS, 病歷號="00003", 姓名="合成丙"))
        self.calendar.timeout_insert = True
        self.assertFalse(self.monitor.incremental_once()["ok"])
        uid = cell_text(self.rows[-1][-1])
        self.assertEqual(self.record(uid)["status"], "pending")
        eid = self.record(uid)["event_id"]
        self.assertIn(eid, self.calendar.events)
        self.restart()
        self.quick()
        self.assertEqual(self.record(uid)["status"], "ready")
        self.assertEqual(self.record(uid)["event_id"], eid)
        self.assertEqual(self.calendar.inserts, 3)
        with self.no_calendar():
            self.quick()

    def test_rejected_update_retries_without_new_edits_and_does_not_replay_other_successes(self):
        self.rows[2][LABELS.index("Plan")] = cell("待重試")
        self.rows[4][LABELS.index("Plan")] = cell("可更新")
        update = self.calendar.update

        def reject(eid, payload, **kwargs):
            if eid == self.a:
                raise CalendarError("synthetic conflict", code="event_changed", retryable=True)
            return update(eid, payload, **kwargs)

        with patch.object(self.calendar, "update", side_effect=reject):
            result = self.monitor.incremental_once()
            self.assertTrue(result["partial"], result)
        self.assertEqual(result["updated"], 1)
        self.assertEqual(self.record(self.first)["status"], "pending")
        self.assertIn("可更新", self.calendar.events[self.b]["description"])
        with patch.object(self.calendar, "get", wraps=self.calendar.get) as get:
            self.quick(1)
            self.assertEqual({call.args[0] for call in get.call_args_list}, {self.a})
        self.assertIn("待重試", self.calendar.events[self.a]["description"])

    def test_wrong_owner_blocks_technical_and_calendar_writes_and_keeps_full_schedule(self):
        self.rows.append(row(LABELS, 病歷號="00003", 姓名="合成丙"))
        self.sheets.book["developerMetadata"].clear()
        config = self.monitor.store.get("config", "settings")
        with self.no_calendar():
            self.assertFalse(self.monitor.incremental_once()["ok"])
        self.assertFalse(self.sheets.writes)
        self.assertEqual(self.monitor.store.get("config", "settings"), config)
        self.assertFalse(self.monitor.busy.locked())

    def test_archive_lock_acquired_just_before_patch_blocks_calendar_mutation(self):
        self.rows[2][LABELS.index("Plan")] = cell("合成變動")
        lock = acquire_request("synthetic-archive")["createDeveloperMetadata"]["developerMetadata"]
        metadata = self.sheets.read_metadata()
        metadata["developerMetadata"].append(lock)
        with patch.object(self.sheets, "read_metadata", return_value=metadata):
            result = self.monitor.incremental_once()
        self.assertEqual(result["failure_code"], "archive_in_progress")
        self.assertEqual(self.calendar.updates, 0)
        self.assertFalse(self.sheets.writes)
        self.quick(1)

    def test_transient_read_failure_preserves_full_health_and_last_observation_then_retries(self):
        authority = self.monitor.store.get("config", "settings")
        revision = self.monitor.journal.latest()["revision"]
        self.rows[2][LABELS.index("Plan")] = cell("合成變動")
        with self.no_calendar(), patch.object(
                self.sheets, "read_all", side_effect=SheetError("PRIVATE_RAW_RESPONSE", code="transport")), \
                patch("vghks_sheet2cal.calendar_monitor.time.monotonic", return_value=1000):
            result = self.monitor.incremental_once()
        self.assertEqual(result["failure_code"], "transport")
        self.assertEqual(self.monitor.next_observation, 1060)
        self.assertNotIn("PRIVATE_RAW_RESPONSE", str(self.monitor.public()))
        self.assertEqual(self.monitor.store.get("config", "settings"), authority)
        self.assertEqual(self.monitor.journal.latest()["revision"], revision)
        self.quick(1)
        self.assertFalse(self.monitor.public()["source_observation_error"])

    def test_paused_worker_does_not_read_or_write(self):
        self.monitor.pause()
        with self.no_calendar(), patch.object(self.sheets, "read_all", wraps=self.sheets.read_all) as read:
            self.assertFalse(self.monitor.incremental_once()["ok"])
            read.assert_not_called()
        self.assertFalse(self.sheets.writes)
