"""Split only proven copies. A physical row number alone never proves identity."""
from __future__ import annotations

import uuid
from collections import defaultdict

from vghks_sheet_core.calendar import EVENT_HEADER, SYNC_HEADER, UID, scan
from vghks_sheet_core.cells import cell_at
from vghks_sheet_core.common import digest

from .cleared_rows import _literal, _merged


def _evidence(item, sheet):
    """A movable patient anchor, including the effective day, all manual data and notes.

    Never compare by a row index, MRN or name alone. The original sheet ID,
    day UID and effective date/campus must all match. Technical cells and
    formatting-only empty cells are deliberately not patient data.
    """
    cols = item["cols"]
    skip = {cols.get(EVENT_HEADER), cols[SYNC_HEADER]}
    row = sheet["rows"][item["row"]]
    values = []
    for col, cell in enumerate(row):
        if col in skip:
            continue
        content = {k: cell[k] for k in ("userEnteredValue", "effectiveValue", "note", "textFormatRuns")
                   if cell.get(k)}
        if content:
            values.append((col, content))
    return digest([item["sheet_id"], item["kind"], item["header_uid"], item["date"], item["hospital"],
                   item["cancelled"], values])


def confirmed_origins(book, snapshot, issues):
    sheets = {s["properties"]["sheetId"]: s for s in book["sheets"]}
    blocked = {issue["uid"] for issue in issues} | snapshot["blocked_uids"]
    return {p["uid"]: _evidence(p, sheets[p["sheet_id"]]) for p in snapshot["patients"]
            if p["uid"] not in blocked and UID.fullmatch(p["uid"])}


def plan_copies(book, view, previous, events, include_fu):
    """Strict parser diagnostics remain authoritative outside exact duplicate groups."""
    if not previous or view["global_issues"]:
        return []
    conflicts = defaultdict(list)
    for issue in view["row_issues"]:
        if issue["uid"]:
            conflicts[issue["uid"]].append(issue)
    eligible = {uid for uid, issues in conflicts.items() if uid in previous and len(issues) > 1
                and all(i["reasons"] == ["duplicate_sync_id"] for i in issues)}
    if not eligible:
        return []
    raw = scan(book, include_fu)
    candidates = defaultdict(list)
    sheets = {s["properties"]["sheetId"]: s for s in book["sheets"]}
    invalid = {i["uid"] for i in raw["row_issues"]}
    for p in raw["patients"]:
        if p["uid"] in eligible:
            candidates[p["uid"]].append(p)
    plans = []
    for uid, group in candidates.items():
        if uid in invalid or len(group) != len(conflicts[uid]) or uid in raw["archive_ids"]:
            continue
        if uid in events and events[uid].get("status") != "ready":
            continue
        points = []
        for p in group:
            sid, row, col = p["sheet_id"], p["row"], p["cols"][SYNC_HEADER]
            sheet = sheets[sid]
            if (EVENT_HEADER in p["cols"] or _merged(sheet, row)
                    or _literal(cell_at(sheet["rows"][row], col)) != uid
                    or p["kind"] == "MONTHLY" and not UID.fullmatch(p["header_uid"])):
                break
            points.append({"sheet": sid, "row": row, "col": col, "proof": _evidence(p, sheet)})
        originals = [point for point in points if point["proof"] == previous[uid]]
        if len(points) != len(group) or len(originals) != 1:
            continue
        # Two identical rows on the same day are ambiguous even if one is
        # still sitting at its former address. Never break a tie by ordering.
        plans.append({"uid": uid, "original": originals[0],
                      "copies": [point for point in points if point != originals[0]]})
    return plans


def replacement_requests(plans, reserved):
    """Generate exact-cell conditional writes with durable readback expectations."""
    requests = []
    for group in plans:
        for point in group["copies"]:
            new = uuid.uuid4().hex
            if new in reserved:
                raise ValueError("新排程識別碼重複，請稍後重試。")
            reserved.add(new)
            point["new"] = new
            col, row = point["col"], point["row"]
            requests.append({"findReplace": {"range": {"sheetId": point["sheet"], "startRowIndex": row,
                "endRowIndex": row + 1, "startColumnIndex": col, "endColumnIndex": col + 1},
                "find": "^" + group["uid"] + "$", "replacement": new, "searchByRegex": True,
                "matchCase": True, "matchEntireCell": True, "includeFormulas": False}})
    return requests


def verify_copies(book, snapshot, plans):
    """On an ambiguous network outcome resume from the prior plan, never mint twice."""
    verified = confirmed_origins(book, snapshot, snapshot["row_issues"])
    if snapshot["issues"]:
        return False
    return all(verified.get(g["uid"]) == g["original"]["proof"]
               and all(verified.get(c["new"]) == c["proof"] for c in g["copies"]) for g in plans)
