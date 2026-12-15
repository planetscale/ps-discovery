import csv
import io as _io
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from planetscale_discovery.workload.burst.collector import (
    SKIP_ALREADY_READ,
    SKIP_NOT_CSV,
)
from planetscale_discovery.workload.burst.coverage import coverage, representativeness
from planetscale_discovery.workload.logs.timestamps import (
    parse_log_stamp,
    parse_window_bound,
    to_rfc3339,
)
from planetscale_discovery.workload.logs.transactions import (
    group_by_session,
    transactions,
)


def render_burst_csv(
    statements: Sequence[Dict[str, Any]],
    log_timezone: Optional[str] = None,
    header: bool = True,
) -> str:
    buffer = _io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    if header:
        writer.writerow(
            [
                "timestamp",
                "session_id",
                "user",
                "schema",
                "query",
                "query_time",
                "query_id",
                "parameters",
                "command_tag",
            ]
        )
    for statement in statements:
        duration = statement.get("duration_ms")
        writer.writerow(
            [
                _safe_cell(to_rfc3339(statement.get("log_time"), log_timezone)),
                _safe_cell(str(statement.get("session_id") or "")),
                _safe_cell(str(statement.get("user_name") or "")),
                _safe_cell(str(statement.get("database_name") or "")),
                _safe_cell(str(statement.get("sql") or "").strip()),
                f"{float(duration) / 1000.0:.6f}" if duration is not None else "",
                _safe_cell(
                    str(statement.get("query_id"))
                    if statement.get("query_id") is not None
                    else ""
                ),
                _safe_cell(str(statement.get("parameters") or "")),
                _safe_cell(str(statement.get("command_tag") or "")),
            ]
        )
    return buffer.getvalue()


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: str) -> str:
    if value[:1] in _FORMULA_START:
        return "'" + value
    return value


def _bursts_in_window(bursts, merged):
    readable = [b for b in bursts if b.get("status") != "unreadable"]
    unreadable = [b for b in bursts if b.get("status") == "unreadable"]

    window = merged.get("coverage") or {}
    window_start = parse_window_bound(window.get("window_start"))
    window_end = parse_window_bound(window.get("window_end"))
    # One snapshot collapses the window to an instant nothing can be inside.
    if window_start is None or window_end is None or window_end <= window_start:
        return readable, [], unreadable, []

    included, excluded, undated = [], [], []
    for burst in readable:
        start = parse_window_bound(burst.get("window_start"))
        end = parse_window_bound(burst.get("window_end"))
        # An unreadable bound means "window unknown", never "outside the window".
        if start is None or end is None:
            undated.append(burst)
            included.append(burst)
        elif end < window_start or start > window_end:
            excluded.append(burst)
        else:
            included.append(burst)
    return included, excluded, unreadable, undated


def _scope_burst(burst: Dict[str, Any], known: Set[str]) -> Dict[str, Any]:
    if not known:
        return burst
    from planetscale_discovery.workload.bundle import _touches_a_known_table

    statements = burst.get("statements") or []
    # Scope whole transactions: row-by-row would drop their BEGIN and COMMIT.
    keep = set()
    for records in group_by_session(statements).values():
        for shape in transactions(records):
            rows = shape["rows"]
            if any(_touches_a_known_table(r.get("sql") or "", known) for r in rows):
                keep.update(id(row) for row in rows)
    return dict(burst, statements=[s for s in statements if id(s) in keep])


def _write_bursts(
    out_dir: Path, bursts: Sequence[Dict[str, Any]], merged: Dict[str, Any]
) -> Dict[str, Any]:
    from planetscale_discovery.workload.bundle import _write_json, _write_text

    statements = [
        statement for burst in bursts for statement in (burst.get("statements") or [])
    ]
    if not statements:
        return {"taken": False}

    parts = []
    header_pending = True
    for burst in bursts:
        rows = burst.get("statements") or []
        if not rows:
            continue
        parts.append(
            render_burst_csv(
                rows, log_timezone=burst.get("log_timezone"), header=header_pending
            )
        )
        header_pending = False
    _write_text(out_dir / "burst.csv", "".join(parts))

    seconds = _burst_seconds(bursts)
    sampling = _sampling(bursts)
    report = {
        "sampling": {
            "rates": sampling["rates"],
            "bursts_without_a_rate": sampling["bursts_without_a_rate"],
        },
        "coverage": coverage(statements, merged),
        "representativeness": representativeness(
            statements,
            merged,
            seconds,
            estimated_statements=sampling["estimated_statements"],
            sample_rates=sampling["rates"],
        ),
    }
    losses = [b["loss_summary"] for b in bursts if b.get("loss_summary")]
    if losses:
        report["loss"] = _sum_losses(losses)
    _write_json(out_dir / "coverage.json", report)

    sessions = group_by_session(statements)
    shapes = [t for records in sessions.values() for t in transactions(records)]
    explicit = [t for t in shapes if t["explicit"]]
    return {
        "taken": True,
        "bursts": len(bursts),
        "degraded_bursts": sum(1 for b in bursts if b.get("status") != "ok"),
        "statements": len(statements),
        "sessions": len(sessions),
        "closed_transactions": sum(1 for t in explicit if t["closed"]),
        "open_transactions": sum(1 for t in explicit if not t["closed"]),
        "with_values": sum(1 for s in statements if s.get("parameters")),
        "sample_rates": [rate for rate in sampling["rates"] if rate < 1],
        "coverage": report["coverage"],
    }


def _sum_losses(losses: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    total: Dict[str, Any] = {}
    for loss in losses:
        for key, value in loss.items():
            if isinstance(value, dict):
                merged_dict = total.setdefault(key, {})
                for sub, count in value.items():
                    merged_dict[sub] = merged_dict.get(sub, 0) + count
            else:
                total[key] = total.get(key, 0) + value
    return total


def _burst_seconds(bursts: Sequence[Dict[str, Any]]) -> Optional[float]:
    total = sum(_span(burst) or 0.0 for burst in bursts)
    return total if total > 0 else None


def _span(burst: Dict[str, Any]) -> Optional[float]:
    stamps = [
        str(statement.get("log_time") or "").strip()
        for statement in (burst.get("statements") or [])
    ]
    stamps = [stamp for stamp in stamps if stamp]
    if len(stamps) < 2:
        return None
    start, end = parse_log_stamp(min(stamps)), parse_log_stamp(max(stamps))
    if start is None or end is None:
        return None
    span = (end - start).total_seconds()
    return span if span > 0 else None


def _sampling(bursts: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Each burst's sample rate, and the counts scaled by it.

    A burst with no recorded rate is read as a complete log, as it was before
    the rate was recorded. So is one whose stored rate is not in (0, 1].
    """
    rates: List[float] = []
    unrecorded = 0
    estimated = 0.0
    for burst in bursts:
        rows = burst.get("statements") or []
        if not rows:
            continue
        rate = _valid_rate(burst.get("sample_rate"))
        if rate is None:
            unrecorded += 1
            rate = 1.0
        rates.append(rate)
        estimated += len(rows) / rate
    return {
        "rates": sorted(set(rates)),
        "bursts_without_a_rate": unrecorded,
        "estimated_statements": estimated,
    }


def _valid_rate(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 < value <= 1 else None


# Each known reason the query log may not hold every statement of the capture
# window. An empty list is not a guarantee: a server can lose log lines that no
# reader sees.
SHORT_NO_LOG = "no_log"
SHORT_NO_WINDOW = "no_window"
SHORT_READ_UNREADABLE = "read_unreadable"
SHORT_BOUNDS_UNKNOWN = "bounds_unknown"
SHORT_GAP = "gap"
SHORT_SAMPLED = "sampled"
SHORT_RATE_UNKNOWN = "rate_unknown"
SHORT_RECORDS_LOST = "records_lost"
SHORT_FILES_NOT_READ = "files_not_read"

# A read leaves these files out on purpose. It could not read any other file
# that it skipped. The producers write the same constants.
_SKIPPED_ON_PURPOSE = frozenset({SKIP_NOT_CSV, SKIP_ALREADY_READ})

# pgAudit counts of records that were in the log and became no statement. The
# records of other commands, of ERROR lines and of function bodies, and the
# lines that are not audit records, are left out on purpose, so they are not
# counted here.
_LOST_RECORDS = ("malformed", "incomplete_chunks", "unmatched")


def log_reads(
    bursts: Sequence[Dict[str, Any]], merged: Dict[str, Any]
) -> Dict[str, Any]:
    """How the query log's reads covered the capture window, for manifest.json.

    Each read in the window gives its bounds, sample rate and losses. ``gaps``
    are the parts of the window that no read covered, or None when a read's
    bounds or the window are not known. ``known_shortfalls`` names each known
    reason the log may not hold every statement of the window.
    """
    in_window, outside, unreadable, _ = _bursts_in_window(bursts or [], merged)
    window = merged.get("coverage") or {}
    start_text, end_text = window.get("window_start"), window.get("window_end")
    start, end = _instant(start_text), _instant(end_text)
    # Its statements place a burst for burst.csv. A read whose statements fall
    # outside the window can still have read part of it, when the host's clock
    # differs from the server's, so its bounds place it too.
    in_window = in_window + [
        burst for burst in outside if _read_meets(burst, start, end)
    ]

    shortfalls: Set[str] = set()
    if not in_window and not unreadable:
        shortfalls.add(SHORT_NO_LOG)
    if unreadable:
        shortfalls.add(SHORT_READ_UNREADABLE)
    window_known = start is not None and end is not None and end > start
    if not window_known:
        shortfalls.add(SHORT_NO_WINDOW)

    reads = sorted(
        (_read(burst) for burst in in_window), key=lambda read: _sort_key(read["start"])
    )
    for read in reads:
        if read["bounds"] != "read":
            shortfalls.add(SHORT_BOUNDS_UNKNOWN)
        if read["sample_rate"] is None:
            shortfalls.add(SHORT_RATE_UNKNOWN)
        elif read["sample_rate"] < 1:
            shortfalls.add(SHORT_SAMPLED)
        if read["records_lost"]:
            shortfalls.add(SHORT_RECORDS_LOST)
        if read["files_not_read"]:
            shortfalls.add(SHORT_FILES_NOT_READ)

    gaps: Optional[List[Dict[str, Any]]] = None
    if window_known and SHORT_BOUNDS_UNKNOWN not in shortfalls:
        # A read that read no file covered nothing.
        covering = [read for read in reads if read["files_read"]]
        gaps = _gaps(start_text, end_text, covering)
        if gaps:
            shortfalls.add(SHORT_GAP)

    return {"reads": reads, "gaps": gaps, "known_shortfalls": sorted(shortfalls)}


def _read(burst: Dict[str, Any]) -> Dict[str, Any]:
    """One read's facts. Without its read bounds, its first and last statement
    stand in, and say only that the read held statements between them."""
    read_start, read_end = burst.get("read_start"), burst.get("read_end")
    bounded = _instant(read_start) is not None and _instant(read_end) is not None
    loss = burst.get("loss_summary")
    return {
        "start": read_start if bounded else burst.get("window_start"),
        "end": read_end if bounded else burst.get("window_end"),
        "bounds": "read" if bounded else "statements",
        "source": burst.get("source"),
        "sample_rate": _valid_rate(burst.get("sample_rate")),
        "files_read": len(burst.get("files_read") or []),
        "files_not_read": sum(
            1
            for skipped in burst.get("files_skipped") or []
            if not isinstance(skipped, dict)
            or skipped.get("why") not in _SKIPPED_ON_PURPOSE
        ),
        # None when the reader keeps no count, which is not a count of zero.
        "records_lost": _records_lost(loss),
    }


def _records_lost(loss: Any) -> Optional[int]:
    """The lost pgAudit records, or None when there is no count or a count is
    not a number, which says nothing about what was lost."""
    if not isinstance(loss, dict):
        return None
    total = 0
    for key in _LOST_RECORDS:
        count = loss.get(key) or 0
        if isinstance(count, bool) or not isinstance(count, int):
            return None
        total += count
    return total


def _read_meets(burst: Dict[str, Any], start: Any, end: Any) -> bool:
    """Whether a read's own bounds meet the window."""
    read_start, read_end = _instant(burst.get("read_start")), _instant(
        burst.get("read_end")
    )
    if None in (read_start, read_end, start, end):
        return False
    return read_end >= start and read_start <= end


def _gaps(
    start_text: Any, end_text: Any, reads: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """The parts of [start, end] that no read covers, each bounded by the
    timestamps as they were recorded. The reads are in order of their start."""
    end = _instant(end_text)
    cursor, cursor_text = _instant(start_text), start_text
    gaps = []
    for read in reads:
        read_start, read_end = _instant(read["start"]), _instant(read["end"])
        if read_start is None or read_end is None:
            continue
        if cursor >= end or read_start >= end:
            break
        if read_start > cursor:
            gaps.append({"start": cursor_text, "end": read["start"]})
        if read_end > cursor:
            cursor, cursor_text = read_end, read["end"]
    if cursor < end:
        gaps.append({"start": cursor_text, "end": end_text})
    return gaps


def _instant(text: Any):
    """A recorded timestamp as an aware datetime, or None. A timestamp with no
    offset has no known zone, so it is not compared."""
    instant = parse_window_bound(text)
    if instant is None or instant.tzinfo is None:
        return None
    return instant


def _sort_key(text: Any) -> float:
    instant = _instant(text)
    return instant.timestamp() if instant is not None else float("inf")


def write_bursts(
    out_dir: Path,
    bursts: Sequence[Dict[str, Any]],
    merged: Dict[str, Any],
    known: Set[str],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    in_window, outside_window, unreadable, undated = _bursts_in_window(
        bursts or [], merged
    )
    in_window = [_scope_burst(b, known) for b in in_window]
    burst_summary = _write_bursts(out_dir, in_window, merged)
    burst_summary["used"] = len(in_window)
    burst_summary["outside_window"] = len(outside_window)
    burst_summary["unreadable"] = len(unreadable)
    burst_summary["undated"] = len(undated)
    return burst_summary, outside_window, unreadable
