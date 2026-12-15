"""Synthetic full-grid batching, completeness and data retention checks."""
import re
import unittest
from copy import deepcopy
from unittest.mock import Mock

from vghks_sheet2cal.google_sheets import SheetError, SheetsClient, SheetUnavailable, column_name


def tab(sid, title, rows=100, columns=26):
    return {"properties": {"sheetId": sid, "title": title,
                           "gridProperties": {"rowCount": rows, "columnCount": columns}}}


class MonitorGridTests(unittest.TestCase):
    def test_packed_ranges_cover_every_cell_including_blank_tails_and_archive(self):
        for rows, expected_calls in ((100, 2), (1000, 9)):
            with self.subTest(rows=rows):
                tabs = [tab(0, "FU", rows), tab(1, "刀表封存_2026", rows), tab(2, "__VGHKS_SYNC_STATE", rows)]
                tabs.extend(tab(sid, f"2026{sid:02d}", rows) for sid in range(3, 12))
                by_name = {s["properties"]["title"]: s["properties"] for s in tabs}
                offsets = dict.fromkeys(by_name, 0)

                def read(method, *, params, tabs=tabs, by_name=by_name, offsets=offsets):
                    self.assertEqual(method, "GET")
                    if isinstance(params, dict):
                        self.assertNotIn("charts", params["fields"])
                        for field in ("protectedRanges", "conditionalFormats", "developerMetadata"):
                            self.assertIn(field, params["fields"])
                        return {"sheets": tabs + [tab(50, "Other")]}
                    cells, parts = 0, {}
                    ranges = [value for key, value in params if key == "ranges"]
                    self.assertLessEqual(len(ranges), 12)
                    for selected in ranges:
                        title, first, last = re.fullmatch(r"'([^']+)'!A(\d+):Z(\d+)", selected).groups()
                        start, end = int(first) - 1, int(last)
                        self.assertEqual(start, offsets[title])
                        self.assertLess(start, end)
                        self.assertLessEqual(end - start, 400)
                        offsets[title] = end
                        cells += (end - start) * 26
                        part = parts.setdefault(title, {"properties": by_name[title], "data": []})
                        part["data"].append({"startRow": start} if start else {})
                    self.assertLessEqual(cells, 40_000)
                    return {"sheets": list(reversed(parts.values()))}

                client = SheetsClient("synthetic", Mock())
                client.request = Mock(side_effect=read)
                result = client.read_for_monitor()
                self.assertEqual(len(result["sheets"]), 12)
                self.assertTrue(all(not sheet["row_metadata"] for sheet in result["sheets"]))
                self.assertEqual(offsets, dict.fromkeys(by_name, rows))
                self.assertEqual(client.request.call_count, expected_calls)

    def test_wide_tab_retains_merged_ranges_notes_effective_strikes_and_offsets(self):
        source = tab(0, "FU", rows=81, columns=1000)
        del source["properties"]["sheetId"]
        merged = {"startRowIndex": 1, "endRowIndex": 3, "startColumnIndex": 1, "endColumnIndex": 2}
        fired = {"effectiveFormat": {"textFormat": {"strikethrough": True}},
                 "userEnteredValue": {"formulaValue": '=""'}, "note": "manual", "textFormatRuns": [{}]}

        def grid(block, merges=()):
            return {"sheets": [{"properties": {"title": "FU"}, "data": [block], "merges": list(merges)}]}

        client = SheetsClient("synthetic", Mock())
        client.request = Mock(side_effect=[
            {"sheets": [source]}, grid({"columnMetadata": [{"hiddenByUser": True}]}, [merged]),
            grid({"startRow": 40}, [merged]),
            grid({"startRow": 80, "rowMetadata": [{"hiddenByUser": True}],
                  "rowData": [{"values": [{}] * 999 + [deepcopy(fired)]}]})])
        sheet = client.read_for_monitor()["sheets"][0]
        self.assertEqual(client.request.call_count, 4)
        self.assertEqual([dict(call.kwargs["params"])["ranges"] for call in client.request.call_args_list[1:]],
                         [f"'FU'!A{a}:{column_name(999)}{b}" for a, b in ((1, 40), (41, 80), (81, 81))])
        self.assertEqual(sheet["properties"]["sheetId"], 0)
        self.assertEqual(sheet["merges"], [merged])
        self.assertEqual(sheet["column_widths"], [{"hiddenByUser": True}])
        self.assertEqual(sheet["rows"][80][999], fired)
        self.assertEqual(sheet["row_metadata"][80], {"hiddenByUser": True})

    def test_incomplete_duplicate_or_displaced_grid_never_reaches_monitor(self):
        for data in ([], [{}], [{}, {}], [{}, {"startRow": 399}], [{"startColumn": 1}, {"startRow": 400}],
                     [{}, {"startRow": 400, "rowData": [{}, {}]}]):
            with self.subTest(data=data):
                client = SheetsClient("synthetic", Mock())
                client.request = Mock(side_effect=[{"sheets": [tab(0, "FU", 401)]},
                                                   {"sheets": [{"properties": {}, "data": data}]}])
                with self.assertRaises(SheetUnavailable):
                    client.read_for_monitor()

    def test_unusable_grid_metadata_never_counts_as_an_empty_source(self):
        for tabs in ([], [tab(0, "FU"), tab(0, "202610")], [tab(0, "FU", columns=0)]):
            with self.subTest(tabs=tabs):
                client = SheetsClient("synthetic", Mock())
                client.request = Mock(return_value={"sheets": tabs})
                with self.assertRaises(SheetError):
                    client.read_for_monitor()
                client.request.assert_called_once()

    def test_changed_tab_or_missing_sheet_fails_closed(self):
        for props in (None, {"sheetId": 1}, {"title": "All"}, {"gridProperties": {"rowCount": 101}},
                      {"gridProperties": {"columnCount": 27}}):
            with self.subTest(props=props):
                result = {} if props is None else {"sheets": [{"properties": props, "data": [{}]}]}
                client = SheetsClient("synthetic", Mock())
                client.request = Mock(side_effect=[{"sheets": [tab(0, "FU")]}, result])
                with self.assertRaises(SheetError):
                    client.read_for_monitor()
