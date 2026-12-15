"""Read a MySQL server for workload capture: the probe, the schema, a snapshot.

Each read is of performance_schema, of the server's variables, of
information_schema, or SHOW CREATE TABLE. Nothing reads a table's rows.
QUERY_SAMPLE_TEXT is never read, because it holds a statement with its literal
values. The digest text goes through redact_sql() before it is stored.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from planetscale_discovery import __version__
from planetscale_discovery.common.sanitize import redact_sql
from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
    SYSTEM_DATABASES,
    _quote_identifier,
)

STATUS_OK = "ok"
STATUS_FAILED = "failed"

# The digest table counts nothing unless each of these consumers is on.
DIGEST_CONSUMERS = (
    "global_instrumentation",
    "thread_instrumentation",
    "statements_digest",
)

# A statement is counted only when its instrument is on. These are the
# statements a sharding scheme is planned from: each kind workload.csv keeps
# has an instrument of its own, and so does each multi-table and SELECT form.
DML_INSTRUMENTS = (
    "statement/sql/select",
    "statement/sql/insert",
    "statement/sql/insert_select",
    "statement/sql/update",
    "statement/sql/update_multi",
    "statement/sql/delete",
    "statement/sql/delete_multi",
    "statement/sql/replace",
    "statement/sql/replace_select",
)

# Statements that the digest table cannot describe, counted by event name.
EVENT_COUNTS = {
    # A prepared statement run over the binary protocol has no digest row.
    "statement/com/Execute": "binary_protocol_executions",
    # EXECUTE s USING @a has a digest, but its text names no table.
    "statement/sql/execute_sql": "sql_executes",
    # A statement inside a stored program, such as a procedure, has no digest.
    "statement/sp/stmt": "stored_program_statements",
}

# A digest text cut at max_digest_length can end with "...", but MySQL does not
# always add it, and a copy cut at performance_schema_max_digest_length never
# has it. So a text at this share of the length limit or more, in bytes as the
# limit is, may be cut too.
CUT_SHARE = 0.9
CUT_MARKER = "..."

# Every statement this tool sends starts with this comment. The slow log keeps
# it, so the slow log readers can leave this tool's own statements out.
TOOL_MARK = "/* ps-discovery */ "

# Applied to this tool's own session only. Nothing here changes the server.
SESSION_STATEMENTS = (
    "SET SESSION TRANSACTION READ ONLY",
    # first_seen is a TIMESTAMP. In UTC, it compares with UTC_TIMESTAMP().
    "SET SESSION time_zone = '+00:00'",
    "SET SESSION lock_wait_timeout = 5",
    "SET SESSION max_execution_time = 300000",
)

DIGEST_SQL = """
    SELECT
        schema_name,
        digest,
        digest_text,
        count_star AS calls,
        sum_timer_wait AS timer_wait,
        sum_rows_sent AS rows_sent,
        sum_rows_examined AS rows_examined,
        first_seen
    FROM performance_schema.events_statements_summary_by_digest
"""


def connect(mysql_config, logger: logging.Logger):
    """Open the read-only collection connection, as discovery opens its own."""
    from planetscale_discovery.database.mysql_discovery import MySQLDiscovery

    discovery = MySQLDiscovery(
        {
            "host": mysql_config.host,
            "port": mysql_config.port,
            "user": mysql_config.username,
            "password": mysql_config.password,
            "database": mysql_config.database,
            "ssl_mode": mysql_config.ssl_mode,
            "ssl_ca": mysql_config.ssl_ca,
            "ssl_cert": mysql_config.ssl_cert,
            "ssl_key": mysql_config.ssl_key,
            "connect_timeout": mysql_config.connection_timeout,
            # So the slow log reader knows the statement discovery runs at
            # connect as this tool's own.
            "statement_prefix": TOOL_MARK,
        }
    )
    if not discovery.connect():
        raise ConnectionError("could not connect to MySQL. The log above says why")
    connection = discovery.connection
    cursor = connection.cursor()
    try:
        for statement in SESSION_STATEMENTS:
            try:
                cursor.execute(TOOL_MARK + statement)
            except Exception as e:
                logger.warning(f"could not run {statement!r} on this session: {e}")
    finally:
        cursor.close()
    return connection


def rows(connection, sql: str, params: Optional[Sequence[Any]] = None):
    """The rows of one query, as dicts keyed by the column aliases."""
    cursor = connection.cursor()
    try:
        if params:
            cursor.execute(TOOL_MARK + sql, tuple(params))
        else:
            cursor.execute(TOOL_MARK + sql)
        names = [d[0] for d in cursor.description or []]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
    finally:
        cursor.close()


def _in(values: Sequence[Any]) -> str:
    return ", ".join(["%s"] * len(values))


def is_vtgate(version: Any, version_comment: Any) -> bool:
    """Whether the server is Vitess's vtgate.

    vtgate gives @@version the suffix -Vitess, unless an operator sets another
    version. It answers @@version_comment with its own build string, such as
    "Version: 22.0.0 (Git revision 1a2b3c branch 'main') built on ...", which
    no MySQL server gives.
    """
    if "vitess" in str(version or "").lower():
        return True
    comment = str(version_comment or "")
    return comment.startswith("Version: ") and "(Git revision " in comment


def probe(connection) -> Dict[str, Any]:
    """What the server supports. A fatal entry means init must stop."""
    # Alone, because vtgate answers these two itself, and can send a query
    # with any other setting to a shard.
    server = rows(
        connection,
        "SELECT @@version AS version, @@version_comment AS version_comment",
    )[0]
    if is_vtgate(server["version"], server["version_comment"]):
        return {
            "server": {"version": server["version"], "read_only": False},
            "settings": {},
            "fatal": [
                {
                    "code": "vtgate",
                    "detail": "the server is Vitess's vtgate, which sends a "
                    "performance_schema read to one shard, so the digest table "
                    "it returns holds the statements of that shard only",
                }
            ],
            "warnings": [],
            "untimed": [],
        }
    variables = rows(
        connection,
        """
        SELECT
            @@version AS version,
            @@server_uuid AS server_uuid,
            @@read_only AS read_only,
            @@performance_schema AS performance_schema,
            @@max_digest_length AS max_digest_length,
            @@performance_schema_max_digest_length AS ps_max_digest_length,
            @@performance_schema_digests_size AS digests_size
        """,
    )[0]
    result: Dict[str, Any] = {
        "server": {
            "version": variables["version"],
            "read_only": str(variables["read_only"]) == "1",
        },
        "settings": _settings(variables),
        "fatal": [],
        "warnings": [],
        "untimed": [],
    }
    if str(variables["performance_schema"]) != "1":
        result["fatal"].append(
            {
                "code": "performance_schema_off",
                "detail": "performance_schema is off. Turning it on needs a "
                "server restart",
            }
        )
        return result

    try:
        consumers = {
            r["name"]: r["enabled"]
            for r in rows(
                connection,
                "SELECT name, enabled FROM performance_schema.setup_consumers "
                f"WHERE name IN ({_in(DIGEST_CONSUMERS)})",
                DIGEST_CONSUMERS,
            )
        }
        instruments = {
            r["name"]: r
            for r in rows(
                connection,
                "SELECT name, enabled, timed FROM performance_schema.setup_instruments "
                f"WHERE name IN ({_in(DML_INSTRUMENTS)})",
                DML_INSTRUMENTS,
            )
        }
        overflow = rows(
            connection,
            "SELECT COUNT(*) AS digests, "
            "SUM(CASE WHEN digest IS NULL THEN count_star ELSE 0 END) AS overflow "
            "FROM performance_schema.events_statements_summary_by_digest",
        )[0]
        lost = rows(
            connection,
            "SELECT variable_value AS value FROM performance_schema.global_status "
            "WHERE variable_name = 'Performance_schema_digest_lost'",
        )
    except Exception as e:
        result["fatal"].append(
            {
                "code": "digests_unreadable",
                "detail": f"performance_schema cannot be read by this role: {e}",
            }
        )
        return result

    off = [
        f"the consumer {name}"
        for name in DIGEST_CONSUMERS
        if str(consumers.get(name)).upper() != "YES"
    ] + [
        f"the instrument {name}"
        for name in DML_INSTRUMENTS
        if str((instruments.get(name) or {}).get("enabled")).upper() != "YES"
    ]
    if off:
        result["fatal"].append(
            {
                "code": "statement_digests_off",
                "detail": f"{', '.join(off)} in performance_schema is off, so "
                "the digest table does not count those statements",
            }
        )
        return result

    untimed = [
        name
        for name in DML_INSTRUMENTS
        if str(instruments[name].get("timed")).upper() != "YES"
    ]
    result["untimed"] = untimed
    if untimed:
        result["warnings"].append(
            {
                "code": "statement_timing_off",
                "detail": f"the instruments {', '.join(untimed)} count "
                "statements but do not time them, so their total time is 0",
            }
        )
    lost_count = int(lost[0]["value"]) if lost else 0
    overflow_calls = int(overflow.get("overflow") or 0)
    if lost_count or overflow_calls:
        result["warnings"].append(
            {
                "code": "digest_table_full",
                "detail": f"the digest table is full at "
                f"{variables['digests_size']} rows. Since it was last emptied, "
                f"{max(lost_count, overflow_calls)} statements had no row of "
                "their own",
            }
        )
    return result


def _settings(variables: Dict[str, Any]) -> Dict[str, int]:
    return {
        "max_digest_length": int(variables["max_digest_length"]),
        "performance_schema_max_digest_length": int(variables["ps_max_digest_length"]),
        "performance_schema_digests_size": int(variables["digests_size"]),
    }


def scope_databases(connection, configured: Sequence[str]) -> List[str]:
    """The databases whose tables go into schema.sql.

    The configured list when there is one, else every database that is not a
    system database.
    """
    if configured:
        return list(configured)
    names = [
        r["name"]
        for r in rows(
            connection,
            "SELECT schema_name AS name FROM information_schema.schemata "
            "ORDER BY schema_name",
        )
    ]
    return [name for name in names if name.lower() not in SYSTEM_DATABASES]


def read_schema(connection, databases: Sequence[str]) -> Dict[str, Any]:
    """SHOW CREATE TABLE for each base table in the databases.

    A table whose definition cannot be read is listed under failed, and the
    rest are still read.
    """
    schema: Dict[str, Any] = {
        "engine": "mysql",
        "databases": list(databases),
        "read_at": now_utc(),
        "tables": [],
        "failed": [],
    }
    if not databases:
        return schema
    names = rows(
        connection,
        "SELECT table_schema AS db, table_name AS name FROM information_schema.tables "
        f"WHERE table_type = 'BASE TABLE' AND table_schema IN ({_in(databases)}) "
        "ORDER BY table_schema, table_name",
        databases,
    )
    for row in names:
        db, name = row["db"], row["name"]
        try:
            shown = rows(
                connection,
                f"SHOW CREATE TABLE {_quote_identifier(db)}.{_quote_identifier(name)}",
            )
            create = shown[0]["Create Table"]
        except Exception as e:
            schema["failed"].append({"schema": db, "name": name, "error": str(e)})
            continue
        schema["tables"].append({"schema": db, "name": name, "create": create})
    return schema


def take_snapshot(connection, text_max_chars: int) -> Dict[str, Any]:
    """One reading of the digest table and the counts by event name.

    A snapshot whose digest read fails is stored as failed, and merging skips
    it. A failed read of the counts by event name leaves event_counts None.
    """
    snapshot: Dict[str, Any] = {
        "engine": "mysql",
        "status": STATUS_OK,
        "collector_version": __version__,
        "captured_at_client": now_utc(),
        "warnings": [],
    }
    try:
        # The clock and the uptime in one statement: a stall between two reads
        # would move the server's start time, and look like a restart.
        head = rows(
            connection,
            """
            SELECT
                UTC_TIMESTAMP(6) AS now,
                (SELECT variable_value FROM performance_schema.global_status
                    WHERE variable_name = 'Uptime') AS uptime,
                (SELECT variable_value FROM performance_schema.global_status
                    WHERE variable_name = 'Performance_schema_digest_lost')
                    AS digest_lost,
                @@server_uuid AS server_uuid,
                @@version AS version,
                @@max_digest_length AS max_digest_length,
                @@performance_schema_max_digest_length AS ps_max_digest_length,
                @@performance_schema_digests_size AS digests_size
            """,
        )[0]
        digests = rows(connection, DIGEST_SQL)
    except Exception as e:
        snapshot["status"] = STATUS_FAILED
        snapshot["warnings"].append(
            {
                "code": "statement_read_failed",
                "detail": f"the digest table could not be read: {e}",
            }
        )
        return snapshot

    try:
        counted = rows(
            connection,
            "SELECT event_name, count_star AS calls FROM "
            "performance_schema.events_statements_summary_global_by_event_name "
            f"WHERE event_name IN ({_in(list(EVENT_COUNTS))})",
            list(EVENT_COUNTS),
        )
        event_counts: Optional[Dict[str, int]] = {
            EVENT_COUNTS[r["event_name"]]: int(r["calls"] or 0) for r in counted
        }
    except Exception as e:
        event_counts = None
        snapshot["warnings"].append(
            {
                "code": "statement_read_failed",
                "detail": "the statement counts by event name could not be read, "
                f"so the statements without a digest are not counted: {e}",
            }
        )

    settings = _settings(head)
    limit = min(
        settings["max_digest_length"],
        settings["performance_schema_max_digest_length"],
    )
    snapshot.update(
        {
            "captured_at_server": _utc_iso(head["now"]),
            "server": {
                "server_uuid": head["server_uuid"],
                "version": head["version"],
                "uptime": int(head["uptime"] or 0),
            },
            "settings": settings,
            "digest_lost": int(head["digest_lost"] or 0),
            "event_counts": event_counts,
            "digests": [_digest(row, limit, text_max_chars) for row in digests],
        }
    )
    return snapshot


def _digest(row: Dict[str, Any], limit: int, text_max_chars: int) -> Dict[str, Any]:
    """One digest row, with its text redacted and its counters as integers."""
    entry: Dict[str, Any] = {
        "schema": row["schema_name"],
        "digest": row["digest"],
        "calls": int(row["calls"] or 0),
        "timer_wait_ps": int(row["timer_wait"] or 0),
        "rows_sent": int(row["rows_sent"] or 0),
        "rows_examined": int(row["rows_examined"] or 0),
        "first_seen": None if row["first_seen"] is None else str(row["first_seen"]),
    }
    text = row["digest_text"]
    if text is None:
        # The overflow row: statements counted after the table filled.
        return entry
    redacted = redact_sql(text) or ""
    entry["possibly_cut"] = (
        text.rstrip().endswith(CUT_MARKER)
        or len(text.encode("utf-8")) >= CUT_SHARE * limit
    )
    if len(redacted) > text_max_chars:
        redacted = redacted[:text_max_chars]
        entry["possibly_cut"] = True
    entry["text_redacted"] = redacted
    return entry


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_iso(value: Any) -> str:
    """The server's UTC_TIMESTAMP() as ISO 8601 with its offset."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc).isoformat()
    return datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc).isoformat()
