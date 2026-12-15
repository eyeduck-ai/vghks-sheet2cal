"""Deletion evidence is scoped to identities, not to the UI's success status."""
from __future__ import annotations


def missing_tabs(previous, current):
    """Never silently learn a smaller workbook after a partial read or tab loss.

    The native annual archive intentionally removes monthly tabs. Only accept
    that handoff when the matching year's verified archive contains every UID
    previously recorded for the month, including day headers.
    """
    lost = set(previous.get("sheet_ids", [])) - current["sheet_ids"]
    for sid in tuple(lost):
        prior = previous.get("months", {}).get(str(sid), {})
        if prior.get("uids") and set(prior["uids"]) <= current["archives"].get(prior["year"], set()):
            lost.remove(sid)
    return lost


def aliases(old):
    resource = old.get("resource") or {}
    return {value for value in (old.get("event_id"), old.get("legacy_event_id"),
                                resource.get("id"), resource.get("iCalUID")) if value}


def protected_events(before, after, events):
    """Cover all raw event references, even in rows masked by the planner.

    Include trusted local aliases for live UIDs with a temporarily blank
    CalendarEventId. Do not infer a match by clinical data or row position.
    """
    references = before["event_ids"] | after["event_ids"]
    for event in events:
        if event["uid"] in after["identities"] and event.get("status") != "deleted":
            references.update(aliases(event))
    return references


def referenced(actual, references):
    return bool(actual and (actual.get("id") in references or actual.get("iCalUID") in references))
