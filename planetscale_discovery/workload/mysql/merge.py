"""Difference MySQL digest snapshots into counts for each interval.

The digest table's counters are cumulative from when a row is created. A row
is created when its statement first runs after the server starts or after the
table is emptied. So an interval's count is the later reading minus the
earlier one, except in two cases, where the later reading is the count:

- The row was created again, after a restart or because someone emptied the
  table: its first_seen changed, or a counter went down.
- The row is not in the earlier reading.

In each case, the later reading counts only statements that ran after the
earlier reading. So a reset never gives a negative count.

The server-wide counters, such as the counts by event name, have no
first_seen. They start again only at a restart, which is found from the
server's start time: see _restarted().

A different server_uuid means the two readings come from two servers, as after
a failover. That interval is skipped, because the later server's counts
started at a time the tool cannot place.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from planetscale_discovery.workload.mysql.capture import EVENT_COUNTS, STATUS_OK

COUNTERS = ("calls", "timer_wait_ps", "rows_sent", "rows_examined")

SKIPPED_SERVER_CHANGED = "server_changed"

# Seconds. Uptime is a whole number of seconds, so each reading of the start
# time can be off by one, and the difference of two readings by two.
RESTART_TOLERANCE = 2


def merge_snapshots(snapshots: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Every interval between two usable snapshots, and each statement's counts."""
    mysql = [s for s in snapshots if s.get("engine") == "mysql"]
    usable = [s for s in mysql if s.get("status") == STATUS_OK]
    if len(usable) < 2:
        return {
            "usable": False,
            "reason": f"this session has {len(usable)} usable MySQL snapshots, "
            "and two are the minimum, since an interval needs two readings. "
            "Run 'workload collect' again later.",
        }

    intervals: List[Dict[str, Any]] = []
    statements: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
    for before, after in zip(usable, usable[1:]):
        interval = _interval(before, after)
        intervals.append(interval)
        if interval["skipped"]:
            continue
        _add_statements(before, after, interval, statements)

    last = usable[-1]
    return {
        "usable": True,
        "engine": "mysql",
        "snapshots": len(snapshots),
        "usable_snapshots": len(usable),
        "failed_snapshots": len(snapshots) - len(usable),
        "start": usable[0]["captured_at_server"],
        "end": last["captured_at_server"],
        "covered_seconds": sum(
            i["seconds"] for i in intervals if not i["skipped"] and i["seconds"]
        ),
        "server": {"version": last["server"]["version"]},
        # Names the bundle directory only. No file in the bundle holds it.
        "server_uuid": last["server"]["server_uuid"],
        "settings": dict(last["settings"]),
        # Only init reads the instruments, so only the baseline has the list.
        "untimed_instruments": sorted(
            {name for s in usable for name in s.get("untimed_instruments") or []}
        ),
        "intervals": intervals,
        "statements": sorted(
            statements.values(),
            key=lambda s: (str(s["schema"] or ""), str(s["digest"] or "")),
        ),
    }


def _interval(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """The interval's own counts: those that are not per digest."""
    seconds = _seconds(before, after)
    restarted = _restarted(before, after, seconds)
    interval: Dict[str, Any] = {
        "start": before["captured_at_server"],
        "end": after["captured_at_server"],
        "seconds": seconds,
        "restarted": restarted,
        "skipped": None,
        "calls": 0,
        "overflow_calls": 0,
        "digest_lost": _delta_value(
            before.get("digest_lost") or 0, after.get("digest_lost") or 0, restarted
        ),
    }
    if after["server"]["server_uuid"] != before["server"]["server_uuid"]:
        interval["skipped"] = SKIPPED_SERVER_CHANGED
        interval["digest_lost"] = None
        for name in EVENT_COUNTS.values():
            interval[name] = None
        return interval

    counts_before = before.get("event_counts")
    counts_after = after.get("event_counts")
    for name in EVENT_COUNTS.values():
        if counts_before is None or counts_after is None:
            interval[name] = None
        else:
            interval[name] = _delta_value(
                counts_before.get(name, 0), counts_after.get(name, 0), restarted
            )
    return interval


def _add_statements(
    before: Dict[str, Any],
    after: Dict[str, Any],
    interval: Dict[str, Any],
    statements: Dict[Tuple[Any, Any], Dict[str, Any]],
) -> None:
    earlier = {(d["schema"], d["digest"]): d for d in before.get("digests") or []}
    for row in after.get("digests") or []:
        key = (row["schema"], row["digest"])
        delta = _delta(earlier.get(key), row)
        if row["digest"] is None:
            # The overflow row: counted, but it describes no statement.
            interval["overflow_calls"] += delta["calls"]
            continue
        interval["calls"] += delta["calls"]
        if not delta["calls"]:
            continue
        record = statements.setdefault(
            key,
            {"schema": row["schema"], "digest": row["digest"], "intervals": []},
        )
        # The latest text wins. A digest's text does not change, but a reading
        # can be cut at a different length after a setting changes.
        record["text"] = row.get("text_redacted")
        record["possibly_cut"] = bool(row.get("possibly_cut"))
        record["intervals"].append({"end": interval["end"], **delta})


def _restarted(
    before: Dict[str, Any], after: Dict[str, Any], seconds: Optional[float]
) -> bool:
    """Whether the server started again between the two readings.

    Without a restart, the later uptime is the earlier one plus the seconds
    between the readings. Uptime is in whole seconds, so a later uptime more
    than RESTART_TOLERANCE seconds short of that is a restart. A comparison of
    the two uptimes alone misses a restart soon after the server started, when
    the later uptime can equal the earlier one.

    A restart empties the digest table, so every row in the later reading was
    first seen after it. A row first seen before the earlier reading disproves
    the restart, whatever the clock says.
    """
    earlier = before["server"]["uptime"]
    later = after["server"]["uptime"]
    if seconds is None:
        moved = later < earlier
    else:
        moved = later + RESTART_TOLERANCE < earlier + seconds
    return moved and not _row_older_than(after, before["captured_at_server"])


def _row_older_than(snapshot: Dict[str, Any], moment: Any) -> bool:
    """Whether a row of the snapshot was first seen before the moment."""
    cutoff = _parse_utc(moment)
    if cutoff is None:
        return False
    for row in snapshot.get("digests") or []:
        seen = _parse_utc(row.get("first_seen"))
        if seen is not None and seen < cutoff:
            return True
    return False


def _parse_utc(value: Any) -> Optional[datetime]:
    """A stored time as UTC. first_seen has no offset: it was read in UTC."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _delta(earlier: Optional[Dict[str, Any]], later: Dict[str, Any]) -> Dict[str, int]:
    """The counts one row gained over the interval. Never negative.

    A restart needs no case of its own: _restarted() finds one only when every
    later row was first seen after the earlier reading, so _recreated() is true
    for each row that both readings hold.
    """
    if earlier is None or _recreated(earlier, later):
        return {name: int(later.get(name) or 0) for name in COUNTERS}
    return {
        name: max(0, int(later.get(name) or 0) - int(earlier.get(name) or 0))
        for name in COUNTERS
    }


def _recreated(earlier: Dict[str, Any], later: Dict[str, Any]) -> bool:
    if earlier.get("first_seen") != later.get("first_seen"):
        return True
    return any(
        int(later.get(name) or 0) < int(earlier.get(name) or 0) for name in COUNTERS
    )


def _delta_value(earlier: int, later: int, restarted: bool) -> int:
    """A server-wide counter's gain. After a reset, the later value is the gain."""
    if restarted or later < earlier:
        return int(later)
    return int(later) - int(earlier)


def _seconds(before: Dict[str, Any], after: Dict[str, Any]) -> Optional[float]:
    try:
        start = datetime.fromisoformat(before["captured_at_server"])
        end = datetime.fromisoformat(after["captured_at_server"])
    except (KeyError, TypeError, ValueError):
        return None
    return (end - start).total_seconds()
