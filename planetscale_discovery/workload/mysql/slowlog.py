"""Read MySQL's slow query log: an exported file, or the mysql.slow_log table.

With long_query_time = 0 and min_examined_row_limit = 0, the slow log holds
every statement the server ran, with its literal values, its thread and its
timing. A prepared statement run over the binary protocol, and an SQL EXECUTE,
are logged with their values filled in, so the log holds statements that the
digest table cannot describe. A statement inside a stored program is not
logged: only the CALL is.

An entry in a file looks like this:

    # Time: 2026-11-29T21:16:50.900676Z
    # User@Host: app[app] @  [10.0.0.5]  Id:    10
    # Query_time: 0.000060  Lock_time: 0.000000 Rows_sent: 1  Rows_examined: 1
    use shop;
    SET timestamp=1795987010;
    SELECT * FROM orders WHERE id = 5;

The server writes "use <db>;" only when the database differs from that of the
entry it wrote last, whatever the thread. So an entry's database is the last
one named before it in the file. The server writes three header lines when it
opens the file, as it does when it starts. Thread ids start again after a
restart, so each header starts a new run.

This tool's own statements start with capture.TOOL_MARK, and are left out.

A protocol command, such as a COM_STMT_PREPARE, is an entry too. In a file its
text is "# administrator command: Prepare;". In the table it is the command's
name alone. Neither is a statement, so both are left out.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, Optional, TextIO, Tuple

from planetscale_discovery.workload.mysql.capture import TOOL_MARK, rows

# The first of the three lines a server writes when it opens the file. The two
# after it come before the next entry, so they are skipped with the lines
# outside every entry.
_HEADER = re.compile(r"^\S.*, Version: .* started with:\s*$")
_TIME = re.compile(r"^# Time: (\S+)")
_USER_HOST = re.compile(
    r"^# User@Host: [^\[]*\[(?P<user>[^\]]*)\] @ (?P<name>\S*)\s*"
    r"\[(?P<ip>[^\]]*)\](?:\s+Id:\s+(?P<thread>\d+))?"
)
_QUERY_TIME = re.compile(
    r"^# Query_time: (?P<query_time>[\d.]+)\s+Lock_time: (?P<lock_time>[\d.]+)"
    r"\s+Rows_sent: (?P<rows_sent>\d+)\s+Rows_examined: (?P<rows_examined>\d+)"
)
# Percona Server writes the entry's database on a line of its own.
_SCHEMA = re.compile(r"^# Schema: (\S+)")
_USE = re.compile(r"^use (.+);\s*$")
# The server writes last_insert_id and insert_id before the timestamp when the
# statement used or generated an insert id (File_query_log::write_slow).
_SET_TIMESTAMP = re.compile(
    r"^SET (?:last_insert_id=-?\d+,)?(?:insert_id=-?\d+,)?timestamp=(\d+);\s*$"
)
# What starts a string, a quoted name or a comment, outside all three. "-- "
# starts a comment only before a space or the end, as in MySQL.
_SPECIAL = re.compile(r"['\"`#]|/\*|\*/|--(?=\s|$)")
# The rest of a string or a quoted name, to its closing quote. A string has
# backslash escapes, and in each a doubled quote is the quote itself.
# Unrolled, so a string with no end takes one pass to fail.
_REST = {
    "'": re.compile(r"[^'\\]*(?:(?:\\.|'')[^'\\]*)*'", re.DOTALL),
    '"': re.compile(r'[^"\\]*(?:(?:\\.|"")[^"\\]*)*"', re.DOTALL),
    "`": re.compile(r"[^`]*(?:``[^`]*)*`"),
}
# What can be open at the end of a line: a string, a quoted name or a /* */
# comment. While one is, the next line is part of the statement.
OPEN_STATES = ("'", '"', "`", "/*")
_ADMIN = "# administrator command: "

# The protocol commands the table writes by name. A statement is never one of
# these words alone. From command_name[] in the server's sql_parse.cc.
PROTOCOL_COMMANDS = frozenset(
    {
        "Sleep",
        "Quit",
        "Init DB",
        "Field List",
        "Create DB",
        "Drop DB",
        "Refresh",
        "Shutdown",
        "Statistics",
        "Processlist",
        "Connect",
        "Kill",
        "Debug",
        "Ping",
        "Time",
        "Delayed insert",
        "Change user",
        "Binlog Dump",
        "Table Dump",
        "Connect Out",
        "Register Replica",
        "Register Slave",
        "Prepare",
        "Execute",
        "Long Data",
        "Close stmt",
        "Reset stmt",
        "Set option",
        "Fetch",
        "Daemon",
        "Binlog Dump GTID",
        "Reset Connection",
        "clone",
    }
)

TABLE_SQL = """
    SELECT
        start_time,
        user_host,
        query_time,
        lock_time,
        rows_sent,
        rows_examined,
        db,
        thread_id,
        sql_text
    FROM mysql.slow_log
    WHERE start_time > %s
        AND start_time <= %s
        AND thread_id <> CONNECTION_ID()
    ORDER BY start_time DESC
    LIMIT %s
"""

SETTINGS_SQL = """
    SELECT
        @@slow_query_log AS slow_query_log,
        @@long_query_time AS long_query_time,
        @@min_examined_row_limit AS min_examined_row_limit,
        @@log_output AS log_output
"""


def read_file(handle: TextIO, counts: Dict[str, int]) -> Iterator[Dict[str, Any]]:
    """Each statement in a slow log file, oldest first.

    counts gains "entries" (every entry read), "administrator_commands" (the
    protocol commands left out), "own_statements" (this tool's, left out) and
    "runs" (the server starts in the file).
    """
    counts.setdefault("entries", 0)
    counts.setdefault("administrator_commands", 0)
    counts.setdefault("own_statements", 0)
    counts.setdefault("runs", 0)
    state: Dict[str, Any] = {"run": 0, "schema": None}
    entry: Optional[Dict[str, Any]] = None

    for raw in handle:
        line = raw.rstrip("\r\n")
        if entry is not None and entry["open"] in OPEN_STATES:
            # Inside a string or a comment that spans lines: even "# Time:" is
            # its text.
            _append(entry, line)
            continue
        if _HEADER.match(line):
            if entry is not None:
                yield from _finish(entry, counts)
                entry = None
            state["run"] += 1
            state["schema"] = None
            counts["runs"] += 1
            continue

        time_match = _TIME.match(line)
        user_match = _USER_HOST.match(line)
        starts_entry = time_match is not None or (
            user_match is not None and (entry is None or entry["user"] is not None)
        )
        if starts_entry:
            if entry is not None:
                yield from _finish(entry, counts)
            entry = _new_entry(state)
        if entry is None:
            # A line before the first entry, as in an export cut mid-entry.
            continue
        if time_match is not None:
            entry["logged_at"] = time_match.group(1)
            continue
        if user_match is not None and entry["user"] is None:
            entry["user"] = user_match.group("user")
            entry["host"] = user_match.group("ip") or user_match.group("name")
            thread = user_match.group("thread")
            entry["thread_id"] = int(thread) if thread else None
            continue
        if not entry["body"]:
            query_match = _QUERY_TIME.match(line)
            if query_match is not None:
                entry["query_time"] = float(query_match.group("query_time"))
                entry["lock_time"] = float(query_match.group("lock_time"))
                entry["rows_sent"] = int(query_match.group("rows_sent"))
                entry["rows_examined"] = int(query_match.group("rows_examined"))
                continue
            schema_match = _SCHEMA.match(line)
            if schema_match is not None:
                entry["schema"] = state["schema"] = schema_match.group(1)
                continue
            if line.startswith("# ") and not line.startswith(_ADMIN):
                # Another header field, such as those of log_slow_extra.
                continue
            if entry["started_at"] is None:
                use_match = _USE.match(line)
                if use_match is not None:
                    entry["schema"] = state["schema"] = use_match.group(1)
                    continue
                stamp_match = _SET_TIMESTAMP.match(line)
                if stamp_match is not None:
                    # Only the first: the statement itself can be SET timestamp.
                    entry["started_at"] = int(stamp_match.group(1))
                    continue
        _append(entry, line)

    if entry is not None:
        yield from _finish(entry, counts)


def _append(entry: Dict[str, Any], line: str) -> None:
    """Add a line to the statement, and note what is open at its end. Each
    line is scanned once, so a file is read in one pass."""
    entry["body"].append(line)
    entry["open"] = scan(line + "\n", entry["open"])[1]


def scan(text: str, state: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """The text outside strings and comments, and what is open at its end.

    state is what was open before text: None, a quote character, "/*", or
    "--" for a comment that runs to the end of the line. In the returned
    text, a string becomes '' and a comment a space, so neither can bring a
    table's name or a quote that opens nothing. A quoted name stays, because
    it is a name. Strings are read as MySQL reads them with the default
    sql_mode, where a double-quoted text is a string too. MySQL reads the
    text of a /*! or /*+ comment, so only its markers are dropped.
    """
    out = []
    i, n = 0, len(text)
    # A quoted name open before text started before it, so its backtick is
    # given back when it closes.
    opened, carried = 0, "`" if state == "`" else ""
    while i < n:
        if state is None:
            found = _SPECIAL.search(text, i)
            if found is None:
                out.append(text[i:])
                break
            start = found.start()
            out.append(text[i:start])
            token, i = found.group(), found.end()
            if token in _REST:
                state, opened = token, start
            elif token == "/*":
                if text.startswith(("!", "+"), i):
                    i += 1
                    while i < n and text[i].isdigit():
                        i += 1
                    out.append(" ")
                else:
                    state = "/*"
            elif token == "*/":
                # The end of a /*! or /*+ comment.
                out.append(" ")
            else:
                out.append(" ")
                state = "--"
        elif state == "/*":
            end = text.find("*/", i)
            if end < 0:
                break
            out.append(" ")
            state, i = None, end + 2
        elif state == "--":
            end = text.find("\n", i)
            if end < 0:
                break
            state, i = None, end
        else:
            rest = _REST[state].match(text, i)
            if rest is None:
                break
            end = rest.end()
            out.append(carried + text[opened:end] if state == "`" else "''")
            carried = ""
            state, i = None, end
    return "".join(out), state


def _new_entry(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "run": state["run"],
        "schema": state["schema"],
        "logged_at": None,
        "started_at": None,
        "user": None,
        "host": None,
        "thread_id": None,
        "query_time": None,
        "lock_time": None,
        "rows_sent": None,
        "rows_examined": None,
        "body": [],
        "open": None,
    }


def _finish(entry: Dict[str, Any], counts: Dict[str, int]) -> Iterator[Dict[str, Any]]:
    counts["entries"] += 1
    entry.pop("open")
    text = "\n".join(entry.pop("body")).strip()
    if text.startswith(_ADMIN):
        counts["administrator_commands"] += 1
        return
    if text.startswith(TOOL_MARK.strip()):
        counts["own_statements"] += 1
        return
    # The server ends each entry with ";" when the statement has none.
    if text.endswith(";"):
        text = text[:-1].rstrip()
    if not text:
        return
    yield {
        "log_time": _entry_time(entry.pop("logged_at"), entry.pop("started_at")),
        "sql": text,
        **entry,
    }


def _entry_time(logged_at: Optional[str], started_at: Optional[int]) -> Optional[str]:
    """The entry's time in UTC: the # Time line, else the SET timestamp."""
    if logged_at:
        try:
            stamp = datetime.fromisoformat(logged_at.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                return stamp.astimezone(timezone.utc).isoformat()
        except ValueError:
            pass
    if started_at is not None:
        return datetime.fromtimestamp(started_at, timezone.utc).isoformat()
    return None


def read_settings(connection) -> Dict[str, Any]:
    """The server's slow log settings."""
    row = rows(connection, SETTINGS_SQL)[0]
    return {
        "slow_query_log": str(row["slow_query_log"]) == "1",
        "long_query_time": float(row["long_query_time"] or 0),
        "min_examined_row_limit": int(row["min_examined_row_limit"] or 0),
        "log_output": str(row["log_output"] or "").upper().split(","),
    }


def read_table(
    connection, start: datetime, end: datetime, row_limit: int
) -> Dict[str, Any]:
    """The statements in mysql.slow_log from start to end, oldest first.

    The session reads times in UTC, so the bounds are UTC. This tool's own
    statements are left out by thread. With more than row_limit rows, the
    newest are read, so the window is shorter than asked. "rows" and "oldest"
    count every row read, protocol commands included, as the limit does.
    """
    found = rows(
        connection, TABLE_SQL, [_table_time(start), _table_time(end), row_limit]
    )
    return {
        "statements": [s for s in map(table_row, reversed(found)) if s],
        "rows": len(found),
        "oldest": _utc(found[-1]["start_time"]) if found else None,
    }


def table_row(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One mysql.slow_log row as a statement, or None for a protocol command."""
    text = row["sql_text"]
    if isinstance(text, (bytes, bytearray)):
        text = text.decode("utf-8", errors="replace")
    text = str(text or "").strip()
    if not text or text in PROTOCOL_COMMANDS or text.startswith(TOOL_MARK.strip()):
        return None
    match = _USER_HOST.match("# User@Host: " + str(row["user_host"] or ""))
    return {
        "log_time": _utc(row["start_time"]),
        "sql": text,
        "run": 0,
        "schema": row["db"] or None,
        "user": match.group("user") if match else None,
        "host": (match.group("ip") or match.group("name")) if match else None,
        "thread_id": int(row["thread_id"]) if row["thread_id"] is not None else None,
        "query_time": _seconds(row["query_time"]),
        "lock_time": _seconds(row["lock_time"]),
        "rows_sent": row["rows_sent"],
        "rows_examined": row["rows_examined"],
    }


def _table_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def _utc(value: Any) -> Optional[str]:
    """A TIMESTAMP read in a UTC session, as ISO 8601 with its offset."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        value = datetime.fromisoformat(str(value))
    return value.replace(tzinfo=timezone.utc).isoformat()


def _seconds(value: Any) -> Optional[float]:
    """A TIME column, which PyMySQL reads as a timedelta, in seconds."""
    if value is None:
        return None
    if isinstance(value, timedelta):
        return value.total_seconds()
    hours, minutes, seconds = str(value).split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
