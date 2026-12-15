"""Per-event retirement under partial syncs using only the synthetic Google clients."""
import copy
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from tests.test_partial_sync import change, restart, sample_book, source_row
from vghks_sheet2cal.calendar_client import CalendarError
from vghks_sheet2cal.selftest_calendar import FU_HEADERS, cell, prepared, row

FIRST, HEALTHY, REMOVED = (letter * 32 for letter in "bdf")


class RetirementIsolationTests(unittest.TestCase):
    @contextmanager
    def scenario(self):
        book = sample_book()
        book["sheets"].append({"properties": {"sheetId": 2, "title": "FU",
                               "gridProperties": {"rowCount": 50, "columnCount": len(FU_HEADERS)}},
                               "rows": [list(map(cell, FU_HEADERS))], "column_widths": [], "protectedRanges": []})
        with tempfile.TemporaryDirectory() as directory:
            self.monitor, self.sheets, self.calendar = prepared(directory, book)
            try:
                self.assertTrue(self.monitor.run_once()["ok"])
                self.ids = {uid: source_row(self.sheets, uid)[0]["event_id"] for uid in (FIRST, HEALTHY, REMOVED)}
                yield directory
            finally:
                self.monitor.close()

    def remove(self, *uids):
        for uid in uids:
            item = source_row(self.sheets, uid)[0]
            self.sheets.book["sheets"][0]["rows"].pop(item["row"])

    def missing(self, uid):
        return self.monitor.store.get("event", uid)["missing"]

    def test_two_partial_rounds_can_confirm_a_separate_removal(self):
        with self.scenario():
            self.remove(REMOVED)
            change(self.sheets, FIRST, **{"日期／報到時間": "25:70"})
            before = copy.deepcopy(self.calendar.events[self.ids[FIRST]])
            last_success = self.monitor.store.get("config", "settings")["last_success"]
            for deleted in (0, 1):
                change(self.sheets, HEALTHY, Plan=f"合成更新{deleted}")
                result = self.monitor.run_once()
                self.assertTrue(result["partial"], result)
                self.assertFalse(result["ok"])
                self.assertEqual((result["failed_rows"], result["updated"], result["deleted"]), (1, 1, deleted))
                self.assertEqual(self.ids[REMOVED] in self.calendar.events, not deleted)
                self.assertEqual(self.calendar.events[self.ids[FIRST]], before)
                self.assertEqual(self.monitor.store.get("config", "settings")["last_success"], last_success)

    def test_quarantined_fu_event_reference_protects_only_its_own_missing_monthly_row(self):
        for case in ("event_only", "malformed_uid", "duplicate_event", "legacy", "provider_icaluid"):
            with self.subTest(case=case), self.scenario():
                self.remove(FIRST, REMOVED)
                eid = self.ids[FIRST]
                ref = eid
                if case in {"legacy", "provider_icaluid"}:
                    ref = "synthetic-legacy@google.com"
                    self.calendar.events[eid]["iCalUID"] = ref
                    if case == "legacy":
                        old = self.monitor.store.get("event", FIRST)
                        self.monitor.store.save("event", FIRST, {**old, "legacy_event_id": ref})
                # The original row is gone. No valid UID identifies it in the other tab.
                # Residual content keeps the reference out of ID-only automatic cleanup.
                fu = self.sheets.book["sheets"][1]["rows"]
                fu.append(row(FU_HEADERS, Plan="合成保留", CalendarEventId=ref,
                              ScheduleSyncId="broken" if case == "malformed_uid" else ""))
                if case == "duplicate_event":
                    fu.append(copy.deepcopy(fu[-1]))
                before = copy.deepcopy(fu)
                for _ in range(3):
                    result = self.monitor.run_once()
                    self.assertTrue(result["partial"], result)
                    self.assertIn(eid, self.calendar.events)
                self.assertEqual(fu, before)
                self.assertNotIn(self.ids[REMOVED], self.calendar.events)
                self.assertEqual(self.calendar.deletes, 1)
                # The protected event needs two new confirmations after the reference disappears.
                del fu[1:]
                self.assertEqual(self.monitor.run_once()["deleted"], 0)
                self.assertEqual(self.missing(FIRST), 1)
                self.assertEqual(self.monitor.run_once()["deleted"], 1)
                self.assertNotIn(eid, self.calendar.events)

    def test_rejected_delete_resets_only_the_failed_event_and_continues(self):
        for code in ("event_changed", "row_rejected"):
            with self.subTest(code=code), self.scenario():
                self.remove(FIRST, REMOVED)
                self.assertTrue(self.monitor.run_once()["ok"])
                self.assertEqual((self.missing(FIRST), self.missing(REMOVED)), (1, 1))
                delete = self.calendar.delete
                attempted = []

                def fail_first(eid, code=code, delete=delete, attempted=attempted, **options):
                    attempted.append(eid)
                    if len(attempted) == 1:
                        raise CalendarError("synthetic delete rejection", code=code)
                    return delete(eid, **options)

                with patch.object(self.calendar, "delete", side_effect=fail_first):
                    result = self.monitor.run_once()
                self.assertTrue(result["partial"], result)
                self.assertEqual((result["deleted"], result["failed_rows"]), (1, 1))
                self.assertCountEqual(attempted, [self.ids[FIRST], self.ids[REMOVED]])
                failed = next(uid for uid in (FIRST, REMOVED) if self.ids[uid] == attempted[0])
                self.assertEqual(self.missing(failed), 0)
                self.assertIn(attempted[0], self.calendar.events)
                self.assertNotIn(attempted[1], self.calendar.events)
                self.assertEqual(self.monitor.run_once()["deleted"], 0)
                self.assertEqual(self.missing(failed), 1)
                self.assertEqual(self.monitor.run_once()["deleted"], 1)
                self.assertEqual(set(self.calendar.events), {self.ids[HEALTHY]})

    def test_restart_or_global_failure_breaks_a_partial_confirmation_sequence(self):
        for interruption in ("restart", "permission"):
            with self.subTest(interruption=interruption), self.scenario() as directory:
                self.remove(REMOVED)
                change(self.sheets, FIRST, **{"日期／報到時間": "25:70"})
                self.assertTrue(self.monitor.run_once()["partial"])
                self.assertEqual(self.missing(REMOVED), 1)
                if interruption == "restart":
                    self.monitor = restart(self.monitor, directory, self.sheets, self.calendar)
                else:
                    with patch.object(self.calendar, "get",
                                      side_effect=CalendarError("synthetic permission failure", code="permission")):
                        result = self.monitor.run_once()
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["partial"])
                    self.assertEqual(result["failure_code"], "permission")
                    self.assertEqual(self.missing(REMOVED), 0)
                self.assertEqual(self.monitor.run_once()["deleted"], 0)
                self.assertEqual(self.missing(REMOVED), 1)
                self.assertEqual(self.monitor.run_once()["deleted"], 1)
                self.assertNotIn(self.ids[REMOVED], self.calendar.events)

    def test_missing_other_tab_holds_all_deletions_until_two_complete_scans_after_return(self):
        with self.scenario():
            self.remove(REMOVED)
            self.assertTrue(self.monitor.run_once()["ok"])
            self.assertEqual(self.missing(REMOVED), 1)
            other_tab = self.sheets.book["sheets"].pop()
            for _ in range(4):
                self.assertEqual(self.monitor.run_once()["deleted"], 0)
                self.assertEqual(self.missing(REMOVED), 0)
                self.assertIn(self.ids[REMOVED], self.calendar.events)
            self.sheets.book["sheets"].append(other_tab)
            self.assertEqual(self.monitor.run_once()["deleted"], 0)
            self.assertEqual(self.missing(REMOVED), 1)
            self.assertEqual(self.monitor.run_once()["deleted"], 1)

    def test_verified_archive_can_replace_complete_month_but_not_a_subset_or_wrong_year(self):
        for case in ("complete", "subset", "wrong_year"):
            with self.subTest(case=case), self.scenario():
                month = self.sheets.book["sheets"][0]
                year = "2025" if case == "wrong_year" else "2026"
                archived = [[], [], [], [], [], [*month["rows"][0], cell("ArchiveRowType")]]
                for index, cells in enumerate(month["rows"][1:]):
                    archived.append([*cells, cell("DAY" if index == 0 else "PATIENT")])
                if case == "subset":
                    archived.pop()
                self.sheets.book["sheets"][0] = {
                    "properties": {"sheetId": 3, "title": "刀表封存_" + year,
                                   "gridProperties": {"rowCount": 50, "columnCount": len(archived[5])}},
                    "rows": archived, "column_widths": [], "protectedRanges": []}
                for _ in range(3):
                    result = self.monitor.run_once()
                    self.assertEqual(result.get("deletion_hold"), case != "complete", result)
                    self.assertEqual(result["ok"], case == "complete", result)
                    self.assertEqual(set(self.calendar.events), set(self.ids.values()))

    def test_identity_with_no_usable_anchor_protects_its_tab(self):
        with self.scenario():
            self.remove(REMOVED)
            change(self.sheets, FIRST, ScheduleSyncId="broken", CalendarEventId="")
            for _ in range(3):
                result = self.monitor.run_once()
                self.assertTrue(result["partial"])
                self.assertFalse(result["deletion_hold"])
                self.assertEqual(self.missing(REMOVED), 0)
                self.assertEqual(set(self.calendar.events), set(self.ids.values()))

    def test_effective_id_appearing_just_before_delete_halts_the_cycle(self):
        with self.scenario():
            self.remove(REMOVED)
            self.assertEqual(self.monitor.run_once()["pending_deletions"], 1)
            reads = 0
            read = self.sheets.read_all
            rows = self.sheets.book["sheets"][1]["rows"]
            rows.append(row(FU_HEADERS, Plan="合成占位"))
            col = FU_HEADERS.index("CalendarEventId")

            def update_spill():
                nonlocal reads
                reads += 1
                if reads == 3:
                    rows[1][col] = {"effectiveValue": {"stringValue": self.ids[REMOVED]},
                                    "formattedValue": self.ids[REMOVED]}
                return read()

            with patch.object(self.sheets, "read_all", side_effect=update_spill):
                result = self.monitor.run_once()
            self.assertFalse(result["ok"], result)
            self.assertIn(self.ids[REMOVED], self.calendar.events)
            self.assertEqual(self.missing(REMOVED), 0)
