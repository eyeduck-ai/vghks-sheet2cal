"""Synthetic monthly and follow-up rows exercise the Calendar creation threshold."""
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from vghks_sheet2cal.calendar_client import CalendarUncertain
from vghks_sheet2cal.calendar_sync import resource, scan
from vghks_sheet2cal.selftest_calendar import FU_HEADERS, MONTH_HEADERS, cell, monthly, prepared, row, workbook


@contextmanager
def schedule(kind, mrn="00001", *, name="合成甲", uid_only=False):
    sheet = monthly()
    labels = MONTH_HEADERS if kind == "MONTHLY" else FU_HEADERS
    if kind == "FU":
        sheet["properties"]["title"] = "FU"
        sheet["properties"]["gridProperties"]["columnCount"] = len(labels)
        sheet["rows"] = [list(map(cell, labels))]
    else:
        sheet["rows"] = sheet["rows"][:2]
    if uid_only:
        for cells in sheet["rows"]:
            cells.pop(labels.index("CalendarEventId"))
        labels = [label for label in labels if label != "CalendarEventId"]
        sheet["properties"]["gridProperties"]["columnCount"] = len(labels)
    details = {} if uid_only else {"術式": "CATA", "IOL": "合成水晶體", "Plan": "合成備註"}
    sheet["rows"].append(row(labels, **{"日期": "2026-10-12", "病歷號": mrn, "姓名": name, **details}))
    with tempfile.TemporaryDirectory() as directory:
        monitor, sheets, calendar = prepared(directory, workbook(sheet))
        try:
            def patient():
                return scan(sheets.book)["patients"][0]

            def edit(label, value):
                sheets.book["sheets"][0]["rows"][-1][labels.index(label)] = cell(value)

            yield monitor, calendar, patient, edit
        finally:
            monitor.close()


class MrnGateTests(unittest.TestCase):
    def test_mrn_only_draft_never_contacts_calendar_then_name_activates_same_uid(self):
        for kind in ("MONTHLY", "FU"):
            for incremental in (False, True):
                with self.subTest(kind=kind, incremental=incremental), schedule(
                    kind, name=" \u3000", uid_only=True
                ) as (monitor, calendar, patient, edit):
                    monitor.configure({"enabled": True})
                    uid = patient()["uid"]
                    self.assertTrue(uid)
                    self.assertEqual(monitor.inspect()["eligible_rows"], 0)
                    with patch.object(calendar, "get", wraps=calendar.get) as get:
                        self.assertTrue(monitor.run_once()["ok"])
                        edit("病歷號", "00002")
                        edit("Plan", "補資料中")
                        edit("姓名", "")
                        sync = monitor.incremental_once if incremental else monitor.run_once
                        self.assertTrue(sync()["ok"])
                        get.assert_not_called()
                    self.assertIsNone(monitor.store.get("event", uid))
                    self.assertEqual(calendar.inserts, 0)
                    edit("姓名", "合成乙")
                    self.assertEqual(monitor.inspect()["eligible_rows"], 1)
                    self.assertTrue(sync()["ok"])
                    self.assertEqual(calendar.inserts, 1)
                    self.assertEqual(patient()["uid"], uid)
                    eid = monitor.store.get("event", uid)["event_id"]
                    self.assertEqual(set(calendar.events), {eid})
                    self.assertIn("00002 | 合成乙", calendar.events[eid]["summary"])
                    self.assertTrue(monitor.run_once()["ok"])
                    self.assertEqual((calendar.inserts, calendar.updates), (1, 0))

    def test_bound_event_with_same_mrn_updates_but_cannot_recreate_until_name_returns(self):
        for kind in ("MONTHLY", "FU"):
            for incremental in (False, True):
                with self.subTest(kind=kind, incremental=incremental), schedule(
                    kind, uid_only=True
                ) as (monitor, calendar, patient, edit):
                    monitor.configure({"enabled": True})
                    self.assertTrue(monitor.run_once()["ok"])
                    uid = patient()["uid"]
                    eid = monitor.store.get("event", uid)["event_id"]
                    sync = monitor.incremental_once if incremental else monitor.run_once
                    edit("姓名", "  ")
                    edit("Plan", "合成更新")
                    self.assertTrue(sync()["ok"])
                    self.assertIn("合成更新", calendar.events[eid]["description"])
                    del calendar.events[eid]
                    edit("Plan", "等待補姓名")
                    for _ in range(2):
                        self.assertTrue(sync()["ok"])
                    self.assertEqual((calendar.inserts, calendar.updates, calendar.deletes), (1, 1, 0))
                    self.assertNotIn(eid, calendar.events)
                    self.assertEqual(monitor.store.get("event", uid)["event_id"], eid)
                    edit("姓名", "合成甲")
                    self.assertTrue(sync()["ok"])
                    self.assertEqual(set(calendar.events), {eid})
                    self.assertIn("等待補姓名", calendar.events[eid]["description"])
                    self.assertEqual(calendar.inserts, 2)
                    # The provider event can disappear before the draft edit.
                    # Restoring the exact last confirmed values must still retry.
                    del calendar.events[eid]
                    edit("姓名", "")
                    self.assertTrue(sync()["ok"])
                    self.assertNotIn(eid, calendar.events)
                    self.assertTrue(monitor.store.get("event", uid)["absent_incomplete"])
                    edit("姓名", "合成甲")
                    self.assertTrue(sync()["ok"])
                    self.assertEqual(set(calendar.events), {eid})
                    self.assertFalse(monitor.store.get("event", uid).get("absent_incomplete"))
                    self.assertEqual(calendar.inserts, 3)

    def test_draft_has_no_calendar_io_or_pending_binding_until_mrn(self):
        for kind in ("MONTHLY", "FU"):
            with self.subTest(kind=kind), schedule(kind, "  ") as (monitor, calendar, patient, edit):
                uid = patient()["uid"]
                self.assertTrue(uid)
                self.assertEqual(monitor.inspect()["eligible_rows"], 0)
                with patch.object(calendar, "get", wraps=calendar.get) as get:
                    for _ in range(2):
                        self.assertTrue(monitor.run_once()["ok"])
                    get.assert_not_called()
                self.assertEqual(calendar.inserts, 0)
                self.assertIsNone(monitor.store.get("event", uid))
                self.assertEqual(patient()["event_id"], "")
                edit("姓名", "合成乙")
                edit("病歷號", "00002")
                self.assertEqual(monitor.inspect()["eligible_rows"], 1)
                for _ in range(2):
                    self.assertTrue(monitor.run_once()["ok"])
                self.assertEqual(patient()["uid"], uid)
                self.assertEqual(set(calendar.events), {patient()["event_id"]})
                self.assertEqual((calendar.inserts, calendar.updates), (1, 0))

    def test_bound_event_survives_blank_mrn_but_missing_provider_event_is_not_recreated(self):
        for kind in ("MONTHLY", "FU"):
            with self.subTest(kind=kind), schedule(kind) as (monitor, calendar, patient, edit):
                self.assertTrue(monitor.run_once()["ok"])
                eid = patient()["event_id"]
                edit("病歷號", "")
                edit("Plan", "合成更新")
                self.assertEqual(monitor.inspect()["eligible_rows"], 1)
                self.assertTrue(monitor.run_once()["ok"])
                self.assertIn("合成更新", calendar.events[eid]["description"])
                previous = monitor.store.get("event", patient()["uid"])
                del calendar.events[eid]
                for _ in range(2):
                    self.assertTrue(monitor.run_once()["ok"])
                self.assertEqual((calendar.inserts, calendar.updates, calendar.deletes), (1, 1, 0))
                self.assertEqual(patient()["event_id"], eid)
                self.assertEqual(monitor.store.get("event", patient()["uid"]),
                                 {**previous, "absent_incomplete": True})
                edit("病歷號", "00002")
                self.assertTrue(monitor.run_once()["ok"])
                self.assertEqual(set(calendar.events), {eid})

    def test_uncertain_insert_reconciles_only_if_event_exists_while_mrn_or_name_is_blank(self):
        for kind in ("MONTHLY", "FU"):
            for field, applied in (("病歷號", False), ("病歷號", True), ("姓名", False), ("姓名", True)):
                with self.subTest(kind=kind, field=field, applied=applied), schedule(kind) as (
                    monitor, calendar, patient, edit
                ):
                    if applied:
                        calendar.timeout_insert = True
                        result = monitor.run_once()
                    else:
                        with patch.object(calendar, "insert", side_effect=CalendarUncertain("synthetic timeout")):
                            result = monitor.run_once()
                    self.assertFalse(result["ok"])
                    pending = monitor.store.get("event", patient()["uid"])
                    self.assertEqual(pending["status"], "pending")
                    self.assertEqual(patient()["event_id"], "")
                    edit(field, "")
                    for _ in range(2):
                        self.assertTrue(monitor.run_once()["ok"])
                    self.assertEqual(calendar.inserts, int(applied))
                    self.assertEqual(patient()["event_id"], pending["event_id"] if applied else "")
                    edit(field, "00001" if field == "病歷號" else "合成甲")
                    self.assertTrue(monitor.run_once()["ok"])
                    self.assertEqual(patient()["event_id"], pending["event_id"])
                    self.assertEqual(calendar.inserts, 1)

    def test_unverified_binding_with_one_identity_field_must_match_that_field(self):
        for kind in ("MONTHLY", "FU"):
            for field, mrn, name in (("姓名", "", "合成甲"), ("病歷號", "00001", "")):
                with self.subTest(kind=kind, field=field), schedule(kind, mrn, name=name) as (
                    monitor, calendar, patient, edit
                ):
                    eid = "synthetic-existing-event"
                    edit("CalendarEventId", eid)
                    self.assertTrue(monitor.run_once()["ok"])
                    self.assertEqual(calendar.inserts, 0)
                    other = {**patient(), "mrn": "00003", "name": "合成丙"}
                    calendar.events[eid] = {"id": eid, **resource(other, "synthetic-spreadsheet-00000000000")}
                    for _ in range(2):
                        self.assertTrue(monitor.run_once()["partial"])
                        self.assertIsNone(monitor.store.get("event", patient()["uid"]))
                    self.assertEqual(calendar.updates, 0)
                    edit(field, "合成丙" if field == "姓名" else "00003")
                    self.assertTrue(monitor.run_once()["ok"])
                    self.assertEqual(calendar.updates, 1)
                    self.assertEqual(patient()["event_id"], eid)
