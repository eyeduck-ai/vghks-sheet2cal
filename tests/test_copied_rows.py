"""Full-row copy resolution with synthetic, single-column workbooks."""
import tempfile
import unittest
from copy import deepcopy
from datetime import date
from unittest.mock import patch

from vghks_sheet_core.schema import cell_text

from vghks_sheet2cal.calendar_monitor import CalendarMonitor
from vghks_sheet2cal.calendar_sync import scan
from vghks_sheet2cal.selftest_calendar import MONTH_HEADERS, cell, monthly, prepared, row, workbook

LABELS = [label for label in MONTH_HEADERS if label != "CalendarEventId"]


class CopiedRowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.directory = directory.name
        self.addCleanup(directory.cleanup)
        source = monthly(ids=False)
        source["rows"][3][0] = cell("2026-10-23")
        self.monitor, self.sheets, self.calendar = prepared(self.directory, workbook(source))
        self.addCleanup(lambda: self.monitor.close())
        self.rows = self.sheets.book["sheets"][0]["rows"]
        self.uid = cell_text(self.rows[2][-1])
        self.assertTrue(self.uid)
        self.assertEqual([cell_text(c) for c in self.rows[0]], LABELS)

    def restart(self):
        self.monitor.close()
        self.monitor = CalendarMonitor(self.directory, clients=lambda _: (self.sheets, self.calendar),
                                       background=False, today=lambda: date(2026, 10, 1))

    def sync(self):
        result = self.monitor.run_once()
        self.assertTrue(result["ok"], result)
        return result

    def event_id(self, uid):
        return self.monitor.store.get("event", uid)["event_id"]

    def assert_ambiguous(self, rows):
        before = self.sheets.read_all()
        result = self.monitor.run_once()
        self.assertTrue(result["partial"], result)
        self.assertEqual(result["copies_assigned"], 0)
        self.assertEqual({(i["sheet"], i["row"]) for i in result["row_issues"]
                          if "duplicate_sync_id" in i["reasons"]}, {("202610", r) for r in rows})
        self.assertEqual(self.sheets.read_all(), before)

    def test_cross_day_copy_only_replaces_copy_uid_and_inserts_one_event(self):
        self.sync()
        original = self.event_id(self.uid)
        old_event = self.calendar.get(original)
        self.rows.append(deepcopy(self.rows[2]))
        before = deepcopy(self.rows)
        self.sheets.writes.clear()
        self.assertEqual(self.sync()["copies_assigned"], 1)
        new_uid = cell_text(self.rows[-1][-1])
        self.assertTrue(new_uid and new_uid != self.uid)
        self.assertEqual(self.rows[:-1], before[:-1])
        self.assertEqual(self.rows[-1][:-1], before[-1][:-1])
        replacements = [r["findReplace"] for r in self.sheets.writes if "findReplace" in r]
        self.assertEqual(len(replacements), 1)
        self.assertEqual(replacements[0]["range"], {"sheetId": 1, "startRowIndex": 5, "endRowIndex": 6,
                                                    "startColumnIndex": len(LABELS) - 1, "endColumnIndex": len(LABELS)})
        self.assertEqual(replacements[0]["find"], "^" + self.uid + "$")
        self.assertEqual(self.event_id(self.uid), original)
        self.assertEqual(self.calendar.get(original), old_event)
        new_event = self.calendar.get(self.event_id(new_uid))
        self.assertTrue(new_event["start"]["dateTime"].startswith("2026-10-23"))
        self.assertEqual(new_event["extendedProperties"]["private"]["vghksSyncId"], new_uid)
        self.assertEqual(self.sync()["updated"], 0)
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (3, 0, 0))

    def test_cross_month_multiple_copies_after_observation_and_restart(self):
        self.sync()
        dest = monthly("202611", 2, ids=False)
        dest["properties"]["gridProperties"]["columnCount"] = len(LABELS)
        dest["rows"] = [deepcopy(self.rows[0]), row(LABELS, **{
            "日期／報到時間": "2026-11-02", "醫院": "聯醫", "病歷號": "◆ 刀日", "ScheduleSyncId": "e" * 32}),
            deepcopy(self.rows[2])]
        self.sheets.book["sheets"].append(dest)
        self.rows.append(deepcopy(self.rows[2]))
        self.monitor.configure({"enabled": True})
        before = self.sheets.read_all()
        self.assertTrue(self.monitor.observe_once()["ok"])
        self.assertEqual(self.sheets.read_all(), before)
        self.restart()
        self.assertEqual(self.sync()["copies_assigned"], 2)
        self.assertEqual(cell_text(self.rows[2][-1]), self.uid)
        self.assertEqual(len({p["uid"] for p in scan(self.sheets.book)["patients"]}), 4)
        november = self.event_id(cell_text(dest["rows"][2][-1]))
        self.assertTrue(self.calendar.get(november)["start"]["dateTime"].startswith("2026-11-02"))
        self.assertEqual(self.calendar.inserts, 4)

    def test_moved_original_follows_its_day_not_the_old_row_index_or_first_occurrence(self):
        self.sync()
        self.rows[:] = [self.rows[0], self.rows[3], deepcopy(self.rows[2]), self.rows[4], self.rows[1], self.rows[2]]
        self.assertEqual(self.sync()["copies_assigned"], 1)
        self.assertEqual(cell_text(self.rows[5][-1]), self.uid)
        self.assertNotEqual(cell_text(self.rows[2][-1]), self.uid)
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (3, 0, 0))

    def test_identical_same_day_copy_stays_held_then_can_resolve(self):
        self.sync()
        old_event = self.calendar.get(self.event_id(self.uid))
        self.rows.insert(3, deepcopy(self.rows[2]))
        for _ in range(3):
            self.assert_ambiguous([3, 4])
        self.assertEqual(self.calendar.get(self.event_id(self.uid)), old_event)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (2, 0))
        self.rows.append(self.rows.pop(3))
        self.assertEqual(self.sync()["copies_assigned"], 1)
        self.assertEqual(cell_text(self.rows[2][-1]), self.uid)
        self.assertEqual(self.calendar.inserts, 3)

    def test_duplicate_before_first_verified_sync_has_no_original(self):
        self.rows.append(deepcopy(self.rows[2]))
        for _ in range(2):
            self.assert_ambiguous([3, 6])
        self.assertEqual(self.calendar.inserts, 1)
        self.assertIsNone(self.monitor.store.get("event", self.uid))

    def test_original_note_changed_neither_position_nor_same_mrn_is_sufficient(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        self.rows[2][LABELS.index("Plan")]["note"] = "合成註記"
        self.rows[-1][LABELS.index("術式")] = cell("合成術式")
        self.assert_ambiguous([3, 6])
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (2, 0, 0))

    def test_new_copy_without_mrn_gets_uid_but_no_event_until_completed(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        mrn = self.rows[-1][LABELS.index("病歷號")]
        self.rows[-1][LABELS.index("病歷號")] = {}
        self.assertEqual(self.sync()["copies_assigned"], 1)
        new_uid = cell_text(self.rows[-1][-1])
        self.assertTrue(new_uid and new_uid != self.uid)
        self.assertIsNone(self.monitor.store.get("event", new_uid))
        self.assertEqual(self.calendar.inserts, 2)
        self.rows[-1][LABELS.index("病歷號")] = mrn
        self.assertEqual(self.sync()["updated"], 1)
        self.assertNotEqual(self.event_id(new_uid), self.event_id(self.uid))

    def test_edit_between_reads_aborts_id_replacement(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        read = self.sheets.read_all
        self.sheets.writes.clear()

        def edited():
            book = read()
            self.rows[2][LABELS.index("Plan")] = cell("合成計畫")
            return book

        with patch.object(self.sheets, "read_all", side_effect=edited):
            self.assertFalse(self.monitor.run_once()["ok"])
        self.assertFalse(self.sheets.writes)
        self.assert_ambiguous([3, 6])
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (2, 0, 0))

    def test_timeout_after_applied_write_recovers_same_uid_after_restart(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        write = self.sheets.write

        def applied(requests):
            write(requests)
            raise TimeoutError("Synthetic lost response")

        with patch.object(self.sheets, "write", side_effect=applied):
            self.assertFalse(self.monitor.run_once()["ok"])
        new_uid = cell_text(self.rows[-1][-1])
        self.assertTrue(new_uid and new_uid != self.uid)
        self.assertEqual(self.calendar.inserts, 2)
        self.restart()
        self.assertEqual(self.sync()["copies_assigned"], 0)
        self.assertEqual(cell_text(self.rows[-1][-1]), new_uid)
        self.assertNotEqual(self.event_id(new_uid), self.event_id(self.uid))
        self.assertEqual(self.sync()["updated"], 0)
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (3, 0, 0))

    def test_legacy_copy_with_event_column_is_left_for_manual_resolution(self):
        self.sync()
        sheet = self.sheets.book["sheets"][0]
        for i, cells in enumerate(self.rows):
            cells.insert(-1, cell("CalendarEventId" if i == 0 else ""))
        sheet["properties"]["gridProperties"]["columnCount"] += 1
        sheet["column_widths"].insert(-1, {"hiddenByUser": True})
        self.rows[2][-2] = cell(self.event_id(self.uid))
        self.rows[4][-2] = cell(self.event_id(cell_text(self.rows[4][-1])))
        self.rows.append(deepcopy(self.rows[2]))
        self.assert_ambiguous([3, 6])
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (2, 0, 0))

    def test_ambiguous_group_does_not_block_another_proven_copy(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        self.rows.append(deepcopy(self.rows[4]))
        result = self.monitor.run_once()
        self.assertTrue(result["partial"], result)
        self.assertEqual(result["copies_assigned"], 1)
        self.assertEqual({i["row"] for i in result["row_issues"]}, {5, 7})
        self.assertEqual(cell_text(self.rows[2][-1]), self.uid)
        self.assertNotEqual(cell_text(self.rows[5][-1]), self.uid)
        self.assertEqual(self.rows[4], self.rows[6])
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (3, 0, 0))

    def test_formula_returning_same_uid_is_not_a_literal_copy(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        self.rows[-1][-1] = {"userEnteredValue": {"formulaValue": "=Q3"},
                            "effectiveValue": {"stringValue": self.uid}, "formattedValue": self.uid}
        self.assert_ambiguous([3, 6])
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (2, 0, 0))

    def test_uncertain_copy_edited_after_timeout_only_holds_its_own_group(self):
        self.sync()
        self.rows.append(deepcopy(self.rows[2]))
        write = self.sheets.write

        def applied(requests):
            write(requests)
            raise TimeoutError("lost response")

        with patch.object(self.sheets, "write", side_effect=applied):
            self.assertFalse(self.monitor.run_once()["ok"])
        new_uid = cell_text(self.rows[-1][-1])
        self.rows[-1][LABELS.index("Plan")] = cell("核對中")
        self.rows[4][LABELS.index("術式")] = cell("合成術式")
        self.restart()
        result = self.monitor.run_once()
        self.assertTrue(result["partial"], result)
        self.assertEqual({i["row"] for i in result["row_issues"] if "copy_review" in i["reasons"]}, {3, 6})
        self.assertIn("無法確認原排程", result["message"])
        self.assertEqual((self.calendar.inserts, self.calendar.updates), (2, 1))
        self.assertIsNone(self.monitor.store.get("event", new_uid))
        self.rows[-1][LABELS.index("Plan")] = {}
        self.assertEqual(self.sync()["copies_assigned"], 0)
        self.assertEqual(self.calendar.inserts, 3)
