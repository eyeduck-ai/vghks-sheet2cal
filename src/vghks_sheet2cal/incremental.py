"""Select a bounded set of Calendar work from a complete, validated sheet read."""
from dataclasses import dataclass, field

from .calendar_sync import matches, resource
from .monitor_policy import INCREMENTAL_BATCH_SIZE
from .retirement import aliases


@dataclass
class Cycle:
    at: str
    updated: int = 0
    past_skipped: int = 0
    deferred: set = field(default_factory=set)
    copies: int = 0
    cleared: int = 0
    revision: int | None = None
    issues: list = field(default_factory=list)


def needs_calendar(item, old, source):
    """The journal is not an acknowledgement. Pending or missing bindings must retry."""
    if not item["date"]:
        return False
    if old and old.get("absent_incomplete"):
        return bool(item["mrn"].strip() and item["name"].strip())
    if not old or old.get("status") != "ready":
        return True
    if "CalendarEventId" in item["cols"] and not item["event_id"]:
        return True  # Legacy Sheet binding repair.
    return not matches(old.get("resource"), resource(item, source))


def incremental_batch(items, cycle, store):
    """Resume at the first deferred UID so a rejected prefix cannot starve later edits."""
    if len(items) <= INCREMENTAL_BATCH_SIZE:
        return items
    start_uid = (store.get("binding", "next_candidate") or {}).get("uid")
    start = next((n for n, item in enumerate(items) if item["uid"] == start_uid), 0)
    ordered = items[start:] + items[:start]
    rest = ordered[INCREMENTAL_BATCH_SIZE:]
    cycle.deferred.update(item["uid"] for item in rest)
    store.save("binding", "next_candidate", {"uid": rest[0]["uid"]})
    return ordered[:INCREMENTAL_BATCH_SIZE]


def restored_reference(event, snapshot):
    """Incremental observations can contradict absence, never prove it."""
    return (event["uid"] in snapshot["identities"] or aliases(event) & snapshot["event_ids"]
            or event["sheet_id"] in snapshot["unresolved_sheets"])
