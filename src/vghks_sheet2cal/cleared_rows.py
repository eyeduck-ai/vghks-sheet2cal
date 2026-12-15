"""Exact-value technical cleanup for otherwise completely empty schedule rows."""
from __future__ import annotations

import re
from dataclasses import dataclass

from vghks_sheet_core.calendar import EVENT_HEADER, SYNC_HEADER, UID, headers, sheet_kind
from vghks_sheet_core.cells import cell_at

from .source_journal import has_content


@dataclass(frozen=True)
class ClearedRow:
    sheet_id: int
    row: int
    uid: str
    event_id: str  # Confirmed local event ID, never an arbitrary value from the sheet.
    cells: tuple[tuple[int, str], ...]

    def requests(self):
        for col, old in self.cells:
            bounds = {"sheetId": self.sheet_id, "startRowIndex": self.row, "endRowIndex": self.row + 1,
                      "startColumnIndex": col, "endColumnIndex": col + 1}
            yield {"findReplace": {"range": bounds, "find": "^" + re.escape(old) + "$", "replacement": "",
                                   "searchByRegex": True, "matchEntireCell": True, "matchCase": True,
                                   "includeFormulas": False}}


def _literal(cell):
    if not has_content(cell):
        return ""
    value = cell.get("userEnteredValue", {}).get("stringValue")
    if (not isinstance(value, str) or not value or value.strip() != value or not value.isprintable()
            or cell["userEnteredValue"] != {"stringValue": value}
            or cell.get("effectiveValue", cell["userEnteredValue"]) != cell["userEnteredValue"]
            or cell.get("formattedValue", value) != value or cell.get("note") or cell.get("textFormatRuns")):
        return None
    return value


def _merged(sheet, index):
    return any(m.get("startRowIndex", 0) <= index < m.get("endRowIndex", float("inf"))
               for m in sheet.get("merges", []))


def cleanup_candidates(book, view, events, include_fu):
    """Use raw cells, never the clinical-data-masked planner projection.

    Only a unique, literal pair or a verifiable single remaining ID can qualify.
    A second copy in an archive, an unrelated local binding, a partially filled
    row, or an ambiguous day block keeps the ordinary quarantine in force.
    """
    if view["global_issues"]:
        return []
    sheets = {s["properties"]["title"]: s for s in book["sheets"]}
    by_uid = {old["uid"]: old for old in events}
    by_event = {}
    for old in events:
        for eid in {old.get("event_id"), old.get("legacy_event_id")} - {None, ""}:
            by_event.setdefault(eid, set()).add(old["uid"])
    candidates = []
    for issue in view["row_issues"]:
        if not set(issue["reasons"]) <= {"orphan_sync_id", "orphan_event_id"}:
            continue
        name, index = issue["sheet"], issue["row"] - 1
        sheet = sheets[name]
        kind = sheet_kind(sheet)
        if kind != "MONTHLY" and not (kind == "FU" and include_fu and (name == "FU" or "FU" not in sheets)):
            continue
        header, cols = headers(sheet)
        grid = sheet["properties"]["gridProperties"]
        if (SYNC_HEADER not in cols or not header < index < grid["rowCount"]
                or _merged(sheet, index)):
            continue
        uc, ec = cols[SYNC_HEADER], cols.get(EVENT_HEADER, -1)
        row = sheet["rows"][index]
        if (max(uc, ec) >= grid["columnCount"] or uc == ec
                or any(has_content(cell) for i, cell in enumerate(row) if i not in {uc, ec})):
            continue
        uid, eid = _literal(cell_at(row, uc)), _literal(cell_at(row, ec)) if ec >= 0 else ""
        if uid is None or eid is None or not (uid or eid):
            continue
        values = tuple((col, val) for col, val in ((ec, eid), (uc, uid)) if val)
        if not uid:
            owners = by_event.get(eid, set())
            if len(owners) != 1 or owners & view["active_uids"]:
                continue
            uid = next(iter(owners))
        if not UID.fullmatch(uid) or eid and by_event.get(eid) != {uid}:
            continue
        old = by_uid.get(uid)
        if old:
            aliases = {old.get("event_id"), old.get("legacy_event_id")} - {None, ""}
            if (not old.get("event_id") or old["sheet_id"] != sheet["properties"]["sheetId"]
                    or old.get("status") not in {"ready", "pending", "historical", "missing"}
                    or any(by_event[alias] != {uid} for alias in aliases)
                    or (aliases - {eid}) & view["active_event_ids"]):
                continue
        candidates.append(ClearedRow(sheet["properties"]["sheetId"], index, uid,
                                     old["event_id"] if old else "", values))
    return candidates


def verify_cleared(book, view, cleared):
    sheets = {s["properties"]["sheetId"]: s for s in book["sheets"]}
    for item in cleared:
        sheet = sheets.get(item.sheet_id)
        if (not sheet or view["global_issues"] or item.uid in view["active_uids"]
                or item.event_id in view["active_event_ids"] or _merged(sheet, item.row)
                or any(value in view["active_event_ids"] for _, value in item.cells)
                or item.row < len(sheet["rows"]) and any(map(has_content, sheet["rows"][item.row]))):
            raise ValueError("空列或識別在清理時有變動，本輪不操作日曆，請核對原列。")
