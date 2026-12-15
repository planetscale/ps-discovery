"""Query log windows of a MySQL capture: stored by collect, written by finalize.

A window is the statements of the slow log over a stretch of time, with their
literal values. collect stores one window each time it runs: from an exported
slow log file, read once in a session, or from mysql.slow_log, for the
capture_log_seconds before its snapshot. Its statements go to a file beside it
as they are read. finalize writes the windows that fall inside the capture to
burst.csv one statement at a time, so no window, and no burst.csv, is held in
memory.

burst.csv keeps each statement that names a captured table. Its columns are a
CSV query log's, and the planner frames transactions per session_id from the
statement text, as it does for a log, so this tool frames none. It keeps the
statements that open and close a transaction (BEGIN, START TRANSACTION,
COMMIT, ROLLBACK, SET autocommit) only where they frame a kept statement, so
the planner sees each such transaction and no transaction that is only a
BEGIN and a COMMIT. See Selector.
"""

import csv
import io
import os
import re
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from planetscale_discovery.workload.bundle_burst import _safe_cell
from planetscale_discovery.workload.mysql import slowlog
from planetscale_discovery.workload.mysql.bundle import names_a_captured_table

SOURCE_FILE = "file"
SOURCE_TABLE = "table"
LOG_SOURCES = (SOURCE_FILE, SOURCE_TABLE)
LOG_TYPE = "slow_log"

# A table window holds at most this many statements: the newest, so the
# window ends at the snapshot and starts later than asked.
TABLE_ROW_LIMIT = 200_000

# A collect reads an export one line at a time. The limit bounds what one
# collect adds to the session.
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024

BURST_COLUMNS = (
    "timestamp",
    "session_id",
    "user",
    "schema",
    "query",
    "query_time",
    "lock_time",
    "rows_sent",
    "rows_examined",
)

STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"

# Log text need not quote names: shop.orders, `shop`.`orders` or a mix.
_NAME = r"(?:`(?:[^`]|``)+`|[0-9A-Za-z_$\u0080-\uffff]+)"
QUALIFIED_NAME_IN_LOG = re.compile(rf"({_NAME})\s*\.\s*({_NAME})")

# Statements that open or close a transaction, by their leading words. A BEGIN
# while one is open commits it on MySQL, which a new transaction expresses.
_OPENS = re.compile(
    r"^\s*(?:BEGIN(?:\s+WORK)?|START\s+TRANSACTION\b.*)\s*;?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_CLOSES = re.compile(
    r"^\s*(?:COMMIT|ROLLBACK)(?:\s+WORK)?(?:\s+AND\s+(?:NO\s+)?CHAIN)?"
    r"(?:\s+(?:NO\s+)?RELEASE)?\s*;?\s*$",
    re.IGNORECASE,
)
# The value a SET gives the session's autocommit, with = or :=. A SET can make
# several assignments, so it is found among them. Strings are taken out of the
# text first, so a comma inside a value starts no assignment.
_SET = re.compile(r"^\s*SET\s", re.IGNORECASE)
_AUTOCOMMIT = re.compile(
    r"(?:^\s*SET\s+|,\s*)(?:(?:SESSION|LOCAL)\s+|@@(?:SESSION\.|LOCAL\.)?)?"
    r"autocommit\s*:?=\s*(0|OFF|FALSE|1|ON|TRUE)\s*(?=,|;|$)",
    re.IGNORECASE,
)


def autocommit_set(code: str) -> Optional[bool]:
    """The value a SET statement gives autocommit, or None when it sets none.
    code is the statement's text with its strings and comments taken out."""
    if not _SET.match(code):
        return None
    found = _AUTOCOMMIT.search(code)
    if found is None:
        return None
    return found.group(1).upper() in ("1", "ON", "TRUE")


def framing_tag(sql: str) -> Optional[str]:
    """BEGIN or COMMIT when the statement opens or closes a transaction.

    Comments are read past, as a tracing library puts one first. Turning
    autocommit off opens a transaction, and turning it on commits one.
    """
    code = slowlog.scan(sql)[0]
    setting = autocommit_set(code)
    if setting is not None:
        return "COMMIT" if setting else "BEGIN"
    if _OPENS.match(code):
        return "BEGIN"
    if _CLOSES.match(code):
        return "ROLLBACK" if code.lstrip()[:8].upper() == "ROLLBACK" else "COMMIT"
    return None


# ---------------------------------------------------------------------------
# collect
# ---------------------------------------------------------------------------


def from_file(
    path: str, already_read: Sequence[str], sink: Callable[[Dict[str, Any]], None]
) -> Optional[Dict[str, Any]]:
    """A window of every statement in an exported file, each given to sink as
    it is read.

    None when an earlier collect in the session read the same file, because a
    second read would count each statement twice. Raises OSError or ValueError
    when the file cannot be read.
    """
    if os.path.realpath(path) in {os.path.realpath(p) for p in already_read}:
        return None
    size = os.path.getsize(path)
    if size > MAX_FILE_BYTES:
        raise ValueError(
            f"it is {size / 1024 ** 3:.1f} GB, over the "
            f"{MAX_FILE_BYTES // 1024 ** 3} GB one collect reads. Export a "
            "shorter window"
        )
    counts: Dict[str, int] = {}
    first: Optional[str] = None
    last: Optional[str] = None
    statements = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        for statement in slowlog.read_file(handle, counts):
            sink(statement)
            statements += 1
            stamp = statement["log_time"]
            if stamp:
                # UTC ISO 8601 with one offset, so text order is time order.
                first = stamp if first is None or stamp < first else first
                last = stamp if last is None or stamp > last else last
    if not counts.get("entries"):
        raise ValueError("it holds no slow log entry")
    now = _now()
    return _window(
        SOURCE_FILE,
        start=first or now,
        end=last or now,
        counts=counts,
        files_read=[{"file": path, "bytes": size, "statements": statements}],
    )


def from_table(
    connection,
    end: datetime,
    seconds: int,
    server_started: Optional[datetime],
    settings: Dict[str, Any],
    sink: Callable[[Dict[str, Any]], None],
    row_limit: int = TABLE_ROW_LIMIT,
) -> Dict[str, Any]:
    """A window of mysql.slow_log for the seconds before end, each statement
    given to sink.

    A restart inside the window starts the thread ids again, so the statements
    before the server's start are one run and those after it another.
    """
    start = end - timedelta(seconds=seconds)
    read = slowlog.read_table(connection, start, end, row_limit)
    statements = read["statements"]
    capped = read["rows"] >= row_limit
    for statement in statements:
        if server_started is not None:
            began = datetime.fromisoformat(statement["log_time"])
            statement["run"] = 1 if began >= server_started else 0
        sink(statement)
    first = read["oldest"]
    window = _window(
        SOURCE_TABLE,
        start=first if capped and first else start.isoformat(),
        end=end.isoformat(),
        counts={"entries": len(statements)},
        settings=settings,
    )
    window["row_cap_reached"] = capped
    if capped:
        window["warnings"].append(
            {
                "code": "slow_log_row_cap",
                "detail": f"mysql.slow_log held more than {row_limit:,} statements "
                f"in the {seconds}s before the snapshot, so this window holds "
                f"the newest {row_limit:,}, from {first} on",
            }
        )
    return window


def _window(
    source: str,
    start: str,
    end: str,
    counts: Dict[str, int],
    settings: Optional[Dict[str, Any]] = None,
    files_read: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """A window's description. Its statements are stored beside it."""
    return {
        "kind": "burst",
        "engine": "mysql",
        "schema_version": 2,
        "source": source,
        "status": STATUS_OK,
        "captured_at_client": _now(),
        "window_start": start,
        "window_end": end,
        "settings": settings,
        "files_read": files_read or [],
        "counts": counts,
        "row_cap_reached": False,
        "warnings": [],
    }


def settings_warnings(settings: Dict[str, Any], source: str) -> List[Dict[str, str]]:
    """What the server's settings mean for the windows collect reads."""
    warnings = []
    if not settings["slow_query_log"]:
        warnings.append(
            {
                "code": "slow_log_off",
                "detail": "slow_query_log is OFF, so the server writes no slow log",
            }
        )
    limits = []
    if settings["long_query_time"] > 0:
        limits.append(f"that ran {settings['long_query_time']:g}s or longer")
    if settings["min_examined_row_limit"] > 0:
        limits.append(f"that read {settings['min_examined_row_limit']:,} rows or more")
    if limits:
        warnings.append(
            {
                "code": "slow_log_partial",
                "detail": "the slow log holds only the statements "
                f"{' and '.join(limits)}, so the transactions in burst.csv are "
                "incomplete. Set long_query_time = 0 and min_examined_row_limit "
                "= 0 for the capture",
            }
        )
    if source == SOURCE_TABLE and "TABLE" not in settings["log_output"]:
        warnings.append(
            {
                "code": "slow_log_table_unavailable",
                "detail": f"log_output is {','.join(settings['log_output'])}, so "
                "the server writes nothing to mysql.slow_log. Add TABLE to "
                "log_output, or export the file and set capture_log_source: file",
            }
        )
    return warnings


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# finalize
# ---------------------------------------------------------------------------


def windows_in_capture(
    bursts: Sequence[Dict[str, Any]], start: str, end: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """The MySQL windows inside the capture, those outside it, and the unreadable."""
    lower, upper = _parse(start), _parse(end)
    inside, outside, unreadable = [], [], 0
    for burst in bursts:
        if burst.get("status") == "unreadable":
            unreadable += 1
            continue
        if burst.get("engine") != "mysql":
            continue
        first, last = _parse(burst.get("window_start")), _parse(burst.get("window_end"))
        if first is None or last is None or lower is None or upper is None:
            outside.append(burst)
        elif last < lower or first > upper:
            outside.append(burst)
        else:
            inside.append(burst)
    inside.sort(key=lambda b: str(b.get("window_start")))
    return inside, outside, unreadable


class Selector:
    """Which statements burst.csv keeps, one statement at a time.

    The planner's reader frames transactions per session, and this follows
    the same rules for the whole log, so that the rows it keeps frame the
    same transactions:

    - BEGIN and START TRANSACTION open a transaction. A BEGIN commits the
      transaction before it when that one was opened, and drops the
      statements before it when nothing opened them: they ran outside a
      transaction.
    - SET autocommit = 0 opens a transaction when none is open, and is part
      of the open one otherwise.
    - COMMIT, ROLLBACK and SET autocommit = 1 close the open transaction.
    - Any other statement joins the open transaction, or starts one that
      nothing opened. That is how a transaction under autocommit = 0, which
      logs no BEGIN, is framed after its first COMMIT.

    A statement is kept when it names a captured table. An opener is held
    until its transaction runs a kept statement, and then written before it.
    A closer is kept when its transaction holds a kept statement or a written
    opener. An opener that commits a transaction holding a kept statement is
    written at once, because it is what commits it: without it, a later
    ROLLBACK would close that transaction. So the planner frames each
    transaction that holds a kept statement, and no transaction of only an
    opener and a closer, apart from the one an opener like that begins when
    nothing in it is kept.

    The state is the open transaction of each session, four fields, never a
    window.
    """

    def __init__(self, captured: Set[Tuple[str, str]]):
        self.captured = captured
        self.sessions: Dict[str, Optional[Dict[str, Any]]] = {}

    def feed(self, statement: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The rows to write for this statement, in order. It must carry
        session_id."""
        session = statement["session_id"]
        current = self.sessions.get(session)
        code = slowlog.scan(statement["sql"])[0]
        tag = framing_tag(statement["sql"])
        if tag == "BEGIN":
            if current is not None and autocommit_set(code) is False:
                # Part of the open transaction, and it names no table.
                return []
            if current is not None and current["opened"] and current["kept"]:
                # It commits that transaction, so it is written now.
                self.sessions[session] = _transaction(opened=True, written=True)
                return [statement]
            self.sessions[session] = _transaction(opened=True, held=statement)
            return []
        if tag is not None:
            closes = current is not None and (current["kept"] or current["written"])
            self.sessions[session] = None
            return [statement] if closes else []
        if current is None:
            current = self.sessions[session] = _transaction(opened=False)
        # A string value can hold a name, as in VALUES ('renamed shop.orders'),
        # and a comment a quote, as in /* user's orders */.
        if not names_a_captured_table(
            code, statement.get("schema"), self.captured, QUALIFIED_NAME_IN_LOG
        ):
            return []
        written = [current["held"], statement] if current["held"] else [statement]
        current.update(held=None, kept=True, written=current["opened"])
        return written


def _transaction(
    opened: bool, written: bool = False, held: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """A session's open transaction: whether an opener began it, whether that
    opener was written, the opener still held, and whether it holds a kept
    statement."""
    return {"opened": opened, "written": written, "held": held, "kept": False}


def select(
    statements: Iterable[Dict[str, Any]], captured: Set[Tuple[str, str]]
) -> List[Dict[str, Any]]:
    """The rows burst.csv keeps of these statements, in order."""
    selector = Selector(captured)
    return [row for statement in statements for row in selector.feed(statement)]


def session_id(window: int, statement: Dict[str, Any], position: int = 0) -> str:
    """<window>.<run>.<thread id>: a thread id is one connection only within
    one run of the server, and no transaction spans two windows. A statement
    whose entry gives no thread id cannot be placed in a connection, so it is
    a session of its own: <window>.<run>.n<position>."""
    thread = statement.get("thread_id")
    if thread is None:
        thread = f"n{position}"
    return f"{window}.{statement.get('run') or 0}.{thread}"


def _csv_row(row: Dict[str, Any]) -> Tuple[Any, ...]:
    return (
        _rfc3339(row.get("log_time")),
        _safe_cell(row["session_id"]),
        _safe_cell(str(row.get("user") or "")),
        _safe_cell(str(row.get("schema") or "")),
        _safe_cell(row["sql"]),
        _number(row.get("query_time")),
        _number(row.get("lock_time")),
        "" if row.get("rows_sent") is None else int(row["rows_sent"]),
        "" if row.get("rows_examined") is None else int(row["rows_examined"]),
    )


def render_burst_csv(rows: Sequence[Dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(BURST_COLUMNS)
    for row in rows:
        writer.writerow(_csv_row(row))
    return out.getvalue()


class CsvFile:
    """burst.csv, written one row at a time.

    The file is created at its first row, owner-only, under a temporary name,
    and takes its name when it is complete, as the bundle's other files do.
    So a capture that keeps nothing writes no file, and an earlier
    finalize's file is removed.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows = 0
        self._tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}")
        self._handle: Any = None
        self._writer: Any = None

    def __enter__(self) -> "CsvFile":
        self.path.unlink(missing_ok=True)
        return self

    def write(self, row: Dict[str, Any]) -> None:
        if self._handle is None:
            fd = os.open(self._tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            self._handle = os.fdopen(fd, "w", encoding="utf-8", newline="")
            self._writer = csv.writer(self._handle, lineterminator="\n")
            self._writer.writerow(BURST_COLUMNS)
        self._writer.writerow(_csv_row(row))
        self.rows += 1

    def __exit__(self, kind, value, traceback) -> None:
        if self._handle is None:
            return
        self._handle.flush()
        os.fsync(self._handle.fileno())
        self._handle.close()
        if kind is None:
            os.replace(self._tmp, self.path)
        else:
            self._tmp.unlink(missing_ok=True)


def build(
    bursts: Sequence[Dict[str, Any]],
    start: str,
    end: str,
    captured: Set[Tuple[str, str]],
    statements_of: Callable[[Dict[str, Any]], Iterable[Dict[str, Any]]],
    out_path: Path,
) -> Dict[str, Any]:
    """Write burst.csv to out_path, a row at a time, and return the counts
    that describe it. statements_of gives a window's statements in log order.
    """
    found, outside, unreadable = windows_in_capture(bursts, start, end)
    # A window whose statements cannot be read whole is left out whole, so
    # burst.csv never holds half of one. The check reads each file once
    # more, a statement at a time.
    inside = [burst for burst in found if _readable(statements_of, burst)]
    unreadable += len(found) - len(inside)
    windows = []
    read = kept = protocol = sessions = overlapping = repeated = 0
    covered: Optional[datetime] = None
    with CsvFile(out_path) as out:
        for number, burst in enumerate(inside, start=1):
            # Collects closer together than capture_log_seconds read some
            # statements twice. The earlier windows already hold every
            # statement to their end.
            since = covered
            begins = _parse(burst.get("window_start"))
            overlaps = since is not None and begins is not None and begins < since
            overlapping += 1 if overlaps else 0
            ends = _parse(burst.get("window_end"))
            if ends is not None and (covered is None or ends > covered):
                covered = ends
            selector = Selector(captured)
            seen: Set[str] = set()
            window_read = window_kept = 0
            for position, statement in enumerate(statements_of(burst)):
                if overlaps and since and not _after(statement.get("log_time"), since):
                    repeated += 1
                    continue
                window_read += 1
                statement = {
                    **statement,
                    "session_id": session_id(number, statement, position),
                }
                for row in selector.feed(statement):
                    out.write(row)
                    window_kept += 1
                    seen.add(row["session_id"])
            read += window_read
            kept += window_kept
            # A session id names its window, so no session spans two.
            sessions += len(seen)
            counts = burst.get("counts") or {}
            protocol += int(counts.get("administrator_commands", 0))
            windows.append(
                {
                    "window": number,
                    "source": burst.get("source"),
                    "start": burst.get("window_start"),
                    "end": burst.get("window_end"),
                    "statements_read": window_read,
                    "statements_kept": window_kept,
                    "row_cap_reached": bool(burst.get("row_cap_reached")),
                    "settings": burst.get("settings"),
                }
            )
    return {
        "written": out.rows > 0,
        "coverage": {
            "windows": windows,
            "windows_outside_capture": len(outside),
            "windows_unreadable": unreadable,
            "statements_read": read,
            "statements_kept": kept,
            "statements_left_out": read - kept,
            "protocol_commands_left_out": protocol,
            "sessions": sessions,
            "windows_overlapping": overlapping,
            "statements_in_overlaps": repeated,
        },
        "warnings": [w for b in inside for w in b.get("warnings") or []],
    }


def _readable(
    statements_of: Callable[[Dict[str, Any]], Iterable[Dict[str, Any]]],
    burst: Dict[str, Any],
) -> bool:
    """Whether a window's statements can be read to their end: its file can
    be missing, cut short or damaged."""
    try:
        for _ in statements_of(burst):
            pass
    except (OSError, EOFError, ValueError, zlib.error):
        return False
    return True


def _parse(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _after(value: Any, moment: datetime) -> bool:
    """Whether a statement's time is after the moment. A statement with no
    time cannot be placed, so it is kept."""
    parsed = _parse(value)
    return parsed is None or parsed > moment


def _rfc3339(value: Any) -> str:
    parsed = _parse(value)
    if parsed is None:
        return ""
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _number(value: Any) -> str:
    return "" if value is None else f"{float(value):.6f}"
