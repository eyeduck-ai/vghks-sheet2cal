"""End-to-end checks for clearing visible cells while leaving technical IDs."""
import copy
import tempfile
import unittest
from unittest.mock import patch

from vghks_sheet_core.schema import cell_text

from vghks_sheet2cal.calendar_sync import scan
from vghks_sheet2cal.selftest_calendar import MONTH_HEADERS, cell, prepared, row


class ClearedRowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.monitor, self.sheets, self.calendar = prepared(directory.name)
        self.addCleanup(self.monitor.close)
        self.sync()
        self.sheet = self.sheets.book["sheets"][0]
        self.rows = self.sheet["rows"]
        self.old = scan(self.sheets.book)["patients"][0]
        self.index = self.old["row"]
        self.ids = {"ScheduleSyncId": self.old["uid"], "CalendarEventId": self.old["event_id"]}

    def sync(self):
        result = self.monitor.run_once()
        self.assertTrue(result["ok"], result)
        return result

    def test_move_only_visible_cells_assigns_new_ids_and_retires_old_on_second_clean_sync(self):
        moved = copy.deepcopy(self.rows[self.index])
        for key in self.ids:
            moved[self.old["cols"][key]] = {}
        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        self.rows.append(row(MONTH_HEADERS, **{"日期／報到時間": "2026-10-15", "醫院": "聯醫",
                                              "病歷號": "◆ 刀日", "ScheduleSyncId": "e" * 32}))
        self.rows.append(moved)
        self.monitor.configure({"enabled": True})
        before = self.sheets.read_all()
        self.assertTrue(self.monitor.observe_once()["ok"])
        self.assertEqual(self.sheets.book, before)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (2, 0))

        first = self.sync()
        self.assertEqual((first["updated"], first["deleted"]), (1, 0))
        self.assertFalse(any(map(cell_text, self.rows[self.index])))
        new = next(p for p in scan(self.sheets.book)["patients"] if p["mrn"] == self.old["mrn"])
        self.assertTrue(new["uid"] and new["event_id"])
        self.assertNotEqual(new["uid"], self.old["uid"])
        self.assertNotEqual(new["event_id"], self.old["event_id"])
        self.assertIn(self.old["event_id"], self.calendar.events)
        event = self.calendar.events[new["event_id"]]
        self.assertEqual(event["extendedProperties"]["private"]["vghksSyncId"], new["uid"])
        self.assertTrue(event["start"]["dateTime"].startswith("2026-10-15"))
        self.assertEqual(self.sync()["deleted"], 1)
        self.assertNotIn(self.old["event_id"], self.calendar.events)
        self.assertIn(new["event_id"], self.calendar.events)
        self.assertEqual(self.sync()["updated"], 0)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (3, 1))

    def test_cleared_draft_releases_its_uid_without_calendar_write(self):
        self.rows.append(row(MONTH_HEADERS, 姓名="合成佔位"))
        self.sync()
        draft = scan(self.sheets.book)["patients"][-1]
        self.assertTrue(draft["uid"])
        self.assertFalse(draft["event_id"])
        self.assertIsNone(self.monitor.store.get("event", draft["uid"]))
        self.rows[-1] = row(MONTH_HEADERS, ScheduleSyncId=draft["uid"])
        self.sync()
        self.assertFalse(any(map(cell_text, self.rows[-1])))
        self.assertEqual((self.calendar.inserts, self.calendar.updates, self.calendar.deletes), (2, 0, 0))

    def assert_held(self):
        before = self.sheets.read_all()
        event = self.calendar.get(self.old["event_id"])
        result = self.monitor.run_once()
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.sheets.book, before)
        self.assertEqual(self.calendar.get(self.old["event_id"]), event)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (2, 0))

    def test_residual_content_even_outside_known_columns_prevents_cleanup(self):
        self.sheet["properties"]["gridProperties"]["columnCount"] += 1
        for label, value in (
            ("note", {"note": "合成備註"}),
            ("formula", {"userEnteredValue": {"formulaValue": '=""'}, "effectiveValue": {"stringValue": ""}}),
            ("zero", cell(0)),
            ("false", {"userEnteredValue": {"boolValue": False}}),
            ("manual_tail", cell("手填")),
        ):
            with self.subTest(label=label):
                cells = row(MONTH_HEADERS, **self.ids)
                if label == "manual_tail":
                    cells.append(value)
                else:
                    cells[self.old["cols"]["Plan"]] = value
                self.rows[self.index] = cells
                self.assert_held()

    def test_duplicate_or_mismatched_ids_prevent_cleanup(self):
        self.rows.append(row(MONTH_HEADERS, **self.ids))
        self.assert_held()
        self.rows.pop()
        self.rows[self.index] = row(MONTH_HEADERS, ScheduleSyncId=self.old["uid"], CalendarEventId="other12345")
        self.assert_held()

    def test_foreign_calendar_ownership_prevents_cleanup(self):
        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        event = self.calendar.events[self.old["event_id"]]
        event["extendedProperties"]["private"]["vghksSource"] = "different-synthetic-sheet"
        self.assert_held()

    def test_refill_before_confirmation_keeps_the_original_binding(self):
        original = self.rows[self.index]
        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        read = self.sheets.read_all
        restored = False

        def restore_after_first_read():
            nonlocal restored
            data = read()
            if not restored:
                self.rows[self.index] = copy.deepcopy(original)
                restored = True
            return data

        with patch.object(self.sheets, "read_all", side_effect=restore_after_first_read):
            self.monitor.run_once()
        self.assertEqual(self.rows[self.index], original)
        self.sync()
        self.sync()
        self.assertIn(self.old["event_id"], self.calendar.events)
        self.assertEqual((self.calendar.inserts, self.calendar.deletes), (2, 0))

    def test_only_event_id_left_requires_a_unique_local_binding(self):
        self.rows[self.index] = row(MONTH_HEADERS, CalendarEventId="unknown-id")
        self.assert_held()
        self.rows[self.index] = row(MONTH_HEADERS, CalendarEventId=self.old["event_id"])
        self.assertEqual(self.sync()["cleared_rows"], 1)
        self.assertFalse(any(map(cell_text, self.rows[self.index])))
        self.assertEqual(self.sync()["deleted"], 1)

    def test_new_draft_destination_waits_even_when_old_event_is_retired(self):
        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        self.rows.append(row(MONTH_HEADERS, 姓名=self.old["name"], 術式="合成術式"))
        self.assertEqual(self.sync()["cleared_rows"], 1)
        draft = scan(self.sheets.book)["patients"][-1]
        self.assertNotEqual(draft["uid"], self.old["uid"])
        self.assertEqual(draft["event_id"], "")
        self.assertEqual(self.sync()["deleted"], 1)
        self.assertEqual(self.calendar.inserts, 2)
        self.rows[-1][draft["cols"]["病歷號"]] = cell(self.old["mrn"])
        self.assertEqual(self.sync()["updated"], 1)
        added = scan(self.sheets.book)["patients"][-1]
        self.assertEqual(added["uid"], draft["uid"])
        self.assertNotEqual(added["event_id"], self.old["event_id"])
        self.assertIn(added["event_id"], self.calendar.events)

    def test_past_event_remains_protected_after_clearing(self):
        from datetime import date

        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        self.monitor.today = lambda: date(2026, 11, 1)
        self.assertEqual(self.sync()["cleared_rows"], 1)
        self.assertEqual(self.sync()["deleted"], 0)
        self.assertIn(self.old["event_id"], self.calendar.events)

    def test_formula_id_and_merged_rows_cannot_be_cleared(self):
        cells = row(MONTH_HEADERS, **self.ids)
        self.rows[self.index] = copy.deepcopy(cells)
        self.rows[self.index][self.old["cols"]["ScheduleSyncId"]] = {
            "userEnteredValue": {"formulaValue": '="x"'}, "formattedValue": self.old["uid"]}
        self.assert_held()
        self.rows[self.index] = cells
        self.sheet["merges"] = [{"sheetId": 1, "startRowIndex": self.index, "endRowIndex": self.index + 1,
                                 "startColumnIndex": 2, "endColumnIndex": 4}]
        self.assert_held()

    def test_condition_prevents_wiping_replacement_id_after_final_read(self):
        self.rows[self.index] = row(MONTH_HEADERS, **self.ids)
        original_write = self.sheets.write
        eid_index = self.old["cols"]["CalendarEventId"]
        replacement = cell("replacement")
        before = len(self.sheets.writes)

        def concurrent_change(requests):
            self.rows[self.index][eid_index] = replacement
            return original_write(requests)

        with patch.object(self.sheets, "write", side_effect=concurrent_change):
            result = self.monitor.run_once()
        self.assertFalse(result["ok"])
        self.assertEqual(self.rows[self.index][eid_index], replacement)
        self.assertIn(self.old["event_id"], self.calendar.events)
        self.assertEqual(self.calendar.deletes, 0)
        writes = self.sheets.writes[before:]
        self.assertEqual(len(writes), 2)
        for req in writes:
            op = req["findReplace"]
            self.assertEqual(op["replacement"], "")
            self.assertTrue(op["matchCase"] and op["matchEntireCell"])
            self.assertFalse(op["includeFormulas"])
            bounds = op["range"]
            self.assertEqual(bounds["startRowIndex"], self.index)
            self.assertEqual(bounds["endRowIndex"], self.index + 1)
            self.assertIn(bounds["startColumnIndex"], [self.old["cols"][label] for label in self.ids])
            self.assertEqual(bounds["endColumnIndex"], bounds["startColumnIndex"] + 1)
