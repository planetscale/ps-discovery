"""MySQL capture_log: the slow log reader, the windows, and burst.csv."""

import csv
import gzip
import io
import json
import time
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from planetscale_discovery.config.config_manager import MySQLConfig, WorkloadConfig
from planetscale_discovery.workload.cli_workload import handle_workload
from planetscale_discovery.workload.mysql import bundle, burst, capture, slowlog
from planetscale_discovery.workload.mysql import cli as mysql_cli
from planetscale_discovery.workload.store import WorkloadStore
from tests.fixtures.database_responses import MySQLFakeConnection
from tests.unit.test_workload_mysql import live_server, merged_with
from tests.unit.test_workload_mysql_histograms import reading as histogram_reading

# Modeled on MySQL 8.0.46 with long_query_time = 0. Two server starts, a use
# line, a multi-line statement, protocol commands, a statement that is itself
# SET timestamp, and a log_slow_extra header field.
SLOW_LOG = """\
/usr/sbin/mysqld, Version: 8.0.46 (MySQL Community Server - GPL). started with:
Tcp port: 3306  Unix socket: /var/run/mysqld/mysqld.sock
Time                 Id Command    Argument
# Time: 2026-11-29T21:16:50.900676Z
# User@Host: root[root] @ localhost []  Id:    10
# Query_time: 0.000060  Lock_time: 0.000000 Rows_sent: 1  Rows_examined: 1
use shop;
SET timestamp=1795987010;
# administrator command: Init DB;
# Time: 2026-11-29T21:16:50.953884Z
# User@Host: root[root] @ localhost []  Id:    10
# Query_time: 0.000031  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1795987010;
BEGIN;
# Time: 2026-11-29T22:16:50.954308+01:00
# User@Host: app[app] @  [10.0.0.5]  Id:    11
# Query_time: 0.002000  Lock_time: 0.000004 Rows_sent: 0  Rows_examined: 1 Thread_id: 11 Errno: 0
SET timestamp=1795987010;
INSERT INTO orders (note) VALUES ('it''s got a
newline and # Time: inside');
# Time: 2026-11-29T21:16:50.957115Z
# User@Host: root[root] @ localhost []  Id:    10
# Query_time: 0.000040  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1795987010;
SET timestamp=5;
# User@Host: root[root] @ localhost []  Id:    10
# Query_time: 0.000040  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1795987011;
COMMIT;
/usr/sbin/mysqld, Version: 8.0.46 (MySQL Community Server - GPL). started with:
Tcp port: 3306  Unix socket: /var/run/mysqld/mysqld.sock
Time                 Id Command    Argument
# Time: 2026-11-29T21:20:00.000001Z
# User@Host: app[app] @  [10.0.0.5]  Id:    10
# Query_time: 0.000100  Lock_time: 0.000001 Rows_sent: 3  Rows_examined: 3
SET timestamp=1795987200;
SELECT * FROM shop.orders WHERE id = 7;
# Time: 2026-11-29T21:20:00.000002Z
# User@Host: root[root] @ localhost []  Id:    12
# Query_time: 0.000100  Lock_time: 0.000001 Rows_sent: 1  Rows_examined: 0
SET timestamp=1795987200;
/* ps-discovery */ SHOW CREATE TABLE `shop`.`orders`;
# Time: 2026-11-29T21:20:00.000003Z
# User@Host: app[app] @  [10.0.0.5]  Id:    10
# Query_time: 0.000001  Lock_time: 0.000000 Rows_sent: 0  Rows_examined: 0
SET timestamp=1795987200;
# administrator command: Quit;
"""


def read(text=SLOW_LOG):
    counts = {}
    return list(slowlog.read_file(io.StringIO(text), counts)), counts


# ---------------------------------------------------------------------------
# reading a file
# ---------------------------------------------------------------------------


def entry(sql, second=0, thread=10):
    return (
        f"# Time: 2026-11-29T21:16:{second:02d}.000000Z\n"
        f"# User@Host: app[app] @  [10.0.0.5]  Id:    {thread}\n"
        "# Query_time: 0.000060  Lock_time: 0.000000 Rows_sent: 1  "
        "Rows_examined: 1\n"
        "SET timestamp=1795987010;\n"
        f"{sql}\n"
    )


class TestScan:
    @pytest.mark.parametrize(
        "sql",
        [
            "/* don't use the index */ SELECT * FROM orders WHERE id = 1;",
            "SELECT * FROM orders -- don't cache\n;",
            "SELECT * FROM orders # don't cache\n;",
            "SELECT `user's_id` FROM orders;",
        ],
        ids=["block comment", "dash comment", "hash comment", "quoted name"],
    )
    def test_a_quote_outside_a_string_opens_nothing(self, sql):
        """Catches one apostrophe in a comment or a name taking every later
        entry of the file into one statement."""
        rows, _ = read(entry(sql) + entry("SELECT 2;", 1) + entry("SELECT 3;", 2))
        assert [r["sql"] for r in rows] == [sql.rstrip(";\n"), "SELECT 2", "SELECT 3"]

    def test_a_comment_marker_inside_a_string_opens_nothing(self):
        """Catches /* inside a value read as a comment that never ends."""
        sql = "SELECT '/* not a comment', 'a -- b' FROM orders;"
        rows, _ = read(entry(sql) + entry("SELECT 2;", 1))
        assert [r["sql"] for r in rows] == [sql[:-1], "SELECT 2"]

    def test_a_string_stays_open_over_several_lines(self):
        """Catches each line scanned as if nothing were open before it, which
        ends the string after its second line."""
        sql = (
            "INSERT INTO orders (note) VALUES ('a\nb\n# Time: 2026-11-29T00:00:00Z\n')"
        )
        rows, _ = read(entry(sql + ";") + entry("SELECT 2;", 1))
        assert [r["sql"] for r in rows] == [sql, "SELECT 2"]

    def test_a_comment_over_lines_keeps_its_lines(self):
        """Catches a line of a comment that starts with # Time: read as a new
        entry."""
        sql = "SELECT 1 /*\n# Time: 2026-11-29T00:00:00Z\n*/ FROM orders;"
        rows, _ = read(entry(sql) + entry("SELECT 2;", 1))
        assert [r["sql"] for r in rows] == [sql[:-1], "SELECT 2"]

    def test_each_line_is_scanned_once(self, mocker):
        """Catches the whole statement scanned again for each line, which
        makes a long export take the square of its length."""
        scanned = []
        real = slowlog.scan

        def count(text, state=None):
            scanned.append(text)
            return real(text, state)

        mocker.patch.object(slowlog, "scan", side_effect=count)
        lines = ["INSERT INTO orders VALUES ('a", "b", "c');"]
        read(entry("\n".join(lines)))
        assert scanned == [line + "\n" for line in lines]

    @pytest.mark.parametrize(
        "text, code, state",
        [
            ("SELECT 'a' FROM t", "SELECT '' FROM t", None),
            ('SELECT "a" FROM t', "SELECT '' FROM t", None),
            ("SELECT 'it''s' FROM t", "SELECT '' FROM t", None),
            ("SELECT 'a\\' b' FROM t", "SELECT '' FROM t", None),
            ("SELECT `a``b` FROM t", "SELECT `a``b` FROM t", None),
            ("SELECT 1 /* c */ FROM t", "SELECT 1   FROM t", None),
            ("SELECT 1 -- c\nFROM t", "SELECT 1  \nFROM t", None),
            ("SELECT 1 # c\nFROM t", "SELECT 1  \nFROM t", None),
            ("SELECT 5--1 FROM t", "SELECT 5--1 FROM t", None),
            ("/*!40101 SET autocommit=0 */", "  SET autocommit=0  ", None),
            ("SELECT 'a", "SELECT ", "'"),
            ("SELECT `a", "SELECT ", "`"),
            ("SELECT 1 /* c", "SELECT 1 ", "/*"),
            ("SELECT 1 -- c", "SELECT 1  ", "--"),
        ],
    )
    def test_strings_and_comments_are_taken_out(self, text, code, state):
        assert slowlog.scan(text) == (code, state)

    def test_an_optimizer_hint_keeps_its_text(self):
        """Catches a /*+ hint dropped as a comment: MySQL reads its text."""
        assert slowlog.scan("SELECT /*+ NO_INDEX(t i) */ * FROM t") == (
            "SELECT   NO_INDEX(t i)   * FROM t",
            None,
        )

    def test_a_quoted_name_over_two_calls_keeps_its_backtick(self):
        """Catches a name split across calls given back with no opening
        backtick."""
        first, state = slowlog.scan("SELECT * FROM `ta")
        assert (first, state) == ("SELECT * FROM ", "`")
        assert slowlog.scan("ble` WHERE x", state) == ("`ble` WHERE x", None)

    def test_a_quoted_name_over_lines_keeps_its_lines(self):
        """Catches a line inside a backquoted name that starts with # Time:
        read as a new entry."""
        sql = "SELECT `a\n# Time: 2026-11-29T00:00:00Z\nb` FROM orders"
        rows, _ = read(entry(sql + ";") + entry("SELECT 2;", 1))
        assert [r["sql"] for r in rows] == [sql, "SELECT 2"]

    @pytest.mark.parametrize(
        "state, text, code, after",
        [
            ("'", "b' FROM t", "'' FROM t", None),
            ("/*", "c */ FROM t", "  FROM t", None),
            ("--", "c\nFROM t", "\nFROM t", None),
        ],
    )
    def test_a_scan_continues_what_was_open(self, state, text, code, after):
        """Catches a line read as code when the line before left a string or
        a comment open."""
        assert slowlog.scan(text, state) == (code, after)


class TestReadFile:
    def test_an_entry_keeps_its_fields(self):
        rows, _ = read()
        assert rows[1] == {
            "log_time": "2026-11-29T21:16:50.954308+00:00",
            "sql": "INSERT INTO orders (note) VALUES ('it''s got a\n"
            "newline and # Time: inside')",
            "run": 1,
            "schema": "shop",
            "user": "app",
            "host": "10.0.0.5",
            "thread_id": 11,
            "query_time": 0.002,
            "lock_time": 0.000004,
            "rows_sent": 0,
            "rows_examined": 1,
        }

    def test_protocol_commands_are_left_out_and_counted(self):
        rows, counts = read()
        assert all("administrator command" not in r["sql"] for r in rows)
        assert counts == {
            "entries": 8,
            "administrator_commands": 2,
            "own_statements": 1,
            "runs": 2,
        }

    def test_this_tool_s_own_statements_are_left_out(self):
        """Catches this tool's SHOW CREATE TABLE kept, since it names a table."""
        rows, _ = read()
        assert not any("ps-discovery" in r["sql"] for r in rows)

    def test_the_statements_in_order(self):
        rows, _ = read()
        assert [r["sql"].split("\n")[0] for r in rows] == [
            "BEGIN",
            "INSERT INTO orders (note) VALUES ('it''s got a",
            "SET timestamp=5",
            "COMMIT",
            "SELECT * FROM shop.orders WHERE id = 7",
        ]

    def test_a_use_line_names_the_database_of_later_entries_on_any_thread(self):
        """Catches a database read per entry, when the server writes it on change."""
        rows, _ = read()
        assert [r["schema"] for r in rows[:4]] == ["shop"] * 4

    def test_a_server_start_begins_a_new_run_with_no_database(self):
        """Catches thread 10 after a restart taken for thread 10 before it."""
        rows, _ = read()
        assert [(r["run"], r["thread_id"]) for r in rows] == [
            (1, 10),
            (1, 11),
            (1, 10),
            (1, 10),
            (2, 10),
        ]
        assert rows[4]["schema"] is None

    def test_only_the_first_set_timestamp_is_the_server_s(self):
        """Catches a statement that is itself SET timestamp read as the header."""
        rows, _ = read()
        assert rows[2]["sql"] == "SET timestamp=5"

    def test_a_user_host_line_with_no_time_line_starts_an_entry(self):
        rows, _ = read()
        assert rows[3]["sql"] == "COMMIT"
        # No # Time line: the time is the SET timestamp, in UTC.
        assert rows[3]["log_time"] == "2026-11-29T21:16:51+00:00"

    def test_a_time_with_an_offset_is_written_in_utc(self):
        rows, _ = read()
        assert rows[1]["log_time"] == "2026-11-29T21:16:50.954308+00:00"

    def test_percona_s_schema_line_names_the_database(self):
        text = (
            "# Time: 2026-11-29T21:00:00Z\n"
            "# User@Host: app[app] @  [10.0.0.5]  Id:    3\n"
            "# Schema: crm  Last_errno: 0  Killed: 0\n"
            "# Query_time: 0.1  Lock_time: 0.0  Rows_sent: 1  Rows_examined: 1\n"
            "# Bytes_sent: 64  Tmp_tables: 0  Tmp_disk_tables: 0\n"
            "SET timestamp=1795986000;\n"
            "SELECT 1 FROM leads;\n"
        )
        rows, _ = read(text)
        assert rows[0]["schema"] == "crm"
        # Another header field is not part of the statement.
        assert rows[0]["sql"] == "SELECT 1 FROM leads"

    @pytest.mark.parametrize(
        "set_line",
        [
            "SET insert_id=5,timestamp=1795987010;",
            "SET last_insert_id=4,insert_id=5,timestamp=1795987010;",
            "SET last_insert_id=4,timestamp=1795987010;",
        ],
    )
    def test_the_set_line_with_insert_ids_is_the_server_s(self, set_line):
        """Catches SET insert_id=... kept as part of an INSERT's text."""
        text = (
            "# Time: 2026-11-29T21:16:50.957217Z\n"
            "# User@Host: app[app] @  [10.0.0.5]  Id:    11\n"
            "# Query_time: 0.001  Lock_time: 0.0  Rows_sent: 0  Rows_examined: 0\n"
            f"{set_line}\n"
            "INSERT INTO orders (note) VALUES ('x');\n"
        )
        rows, _ = read(text)
        assert rows[0]["sql"] == "INSERT INTO orders (note) VALUES ('x')"
        assert rows[0]["log_time"] == "2026-11-29T21:16:50.957217+00:00"

    def test_a_string_over_lines_keeps_a_line_that_starts_like_a_header(self):
        """Catches a value with a line starting "# Time:" split into two entries."""
        text = (
            "# Time: 2026-11-29T21:16:50.957217Z\n"
            "# User@Host: app[app] @  [10.0.0.5]  Id:    11\n"
            "# Query_time: 0.001  Lock_time: 0.0  Rows_sent: 0  Rows_examined: 0\n"
            "SET timestamp=1795987010;\n"
            "INSERT INTO logs (body) VALUES ('first line\n"
            "# Time: 2026-11-29T00:00:00Z\n"
            "# User@Host: someone');\n"
            "# Time: 2026-11-29T21:16:51.000001Z\n"
            "# User@Host: app[app] @  [10.0.0.5]  Id:    11\n"
            "# Query_time: 0.001  Lock_time: 0.0  Rows_sent: 0  Rows_examined: 0\n"
            "SET timestamp=1795987011;\n"
            "COMMIT;\n"
        )
        rows, counts = read(text)
        assert [r["sql"] for r in rows] == [
            "INSERT INTO logs (body) VALUES ('first line\n"
            "# Time: 2026-11-29T00:00:00Z\n"
            "# User@Host: someone')",
            "COMMIT",
        ]
        assert counts["entries"] == 2

    def test_a_line_before_the_first_entry_is_skipped(self):
        """An export cut in the middle of an entry starts with its tail."""
        rows, _ = read("FROM orders WHERE id = 1;\n" + SLOW_LOG)
        assert rows[0]["sql"] == "BEGIN"


# ---------------------------------------------------------------------------
# reading the table
# ---------------------------------------------------------------------------

TABLE_ROW = {
    "start_time": datetime(2026, 11, 29, 21, 16, 51, 223620),
    "user_host": "app[app] @  [10.0.0.5]",
    "query_time": timedelta(microseconds=209),
    "lock_time": timedelta(microseconds=3),
    "rows_sent": 3,
    "rows_examined": 3,
    "db": "shop",
    "thread_id": 11,
    "sql_text": b"SELECT id, status FROM orders WHERE customer_id = 1",
}


class TestReadTable:
    def test_a_row_becomes_a_statement(self):
        assert slowlog.table_row(TABLE_ROW) == {
            "log_time": "2026-11-29T21:16:51.223620+00:00",
            "sql": "SELECT id, status FROM orders WHERE customer_id = 1",
            "run": 0,
            "schema": "shop",
            "user": "app",
            "host": "10.0.0.5",
            "thread_id": 11,
            "query_time": 0.000209,
            "lock_time": 0.000003,
            "rows_sent": 3,
            "rows_examined": 3,
        }

    @pytest.mark.parametrize(
        "command", [b"Prepare", b"Close stmt", b"Quit", b"Init DB"]
    )
    def test_a_protocol_command_is_no_statement(self, command):
        assert slowlog.table_row({**TABLE_ROW, "sql_text": command}) is None

    def test_this_tool_s_own_statement_is_no_statement(self):
        marked = {
            **TABLE_ROW,
            "sql_text": b"/* ps-discovery */ SHOW CREATE TABLE `shop`.`orders`",
        }
        assert slowlog.table_row(marked) is None

    def test_an_empty_database_is_none(self):
        assert slowlog.table_row({**TABLE_ROW, "db": ""})["schema"] is None

    def test_the_window_is_read_newest_first_and_returned_oldest_first(self):
        later = {
            **TABLE_ROW,
            "start_time": datetime(2026, 11, 29, 21, 17),
            "thread_id": 12,
        }
        connection = MySQLFakeConnection([("FROM mysql.slow_log", [later, TABLE_ROW])])
        start = datetime(2026, 11, 29, 21, 10, tzinfo=timezone.utc)
        end = datetime(2026, 11, 29, 21, 20, tzinfo=timezone.utc)

        found = slowlog.read_table(connection, start, end, 500)

        assert [s["thread_id"] for s in found["statements"]] == [11, 12]
        assert found["rows"] == 2
        assert found["oldest"] == "2026-11-29T21:16:51.223620+00:00"
        sql, params = connection.executed[0]
        flat = " ".join(sql.split())
        assert "WHERE start_time > %s AND start_time <= %s" in flat
        assert "AND thread_id <> CONNECTION_ID()" in flat
        assert "ORDER BY start_time DESC LIMIT %s" in flat
        assert params == (
            "2026-11-29 21:10:00.000000",
            "2026-11-29 21:20:00.000000",
            500,
        )

    def test_the_settings_are_read(self):
        connection = MySQLFakeConnection(
            [
                (
                    "@@slow_query_log",
                    [
                        {
                            "slow_query_log": 1,
                            "long_query_time": "0.000000",
                            "min_examined_row_limit": 0,
                            "log_output": "FILE,TABLE",
                        }
                    ],
                )
            ]
        )
        assert slowlog.read_settings(connection) == {
            "slow_query_log": True,
            "long_query_time": 0.0,
            "min_examined_row_limit": 0,
            "log_output": ["FILE", "TABLE"],
        }


# ---------------------------------------------------------------------------
# framing and scope
# ---------------------------------------------------------------------------


class TestFraming:
    @pytest.mark.parametrize(
        "sql, tag",
        [
            ("BEGIN", "BEGIN"),
            ("begin work", "BEGIN"),
            ("START TRANSACTION", "BEGIN"),
            ("START TRANSACTION READ ONLY", "BEGIN"),
            ("SET autocommit = 0", "BEGIN"),
            ("SET @@SESSION.autocommit=OFF", "BEGIN"),
            ("COMMIT", "COMMIT"),
            ("commit work", "COMMIT"),
            ("SET autocommit=1", "COMMIT"),
            ("ROLLBACK", "ROLLBACK"),
            ("ROLLBACK TO SAVEPOINT a", None),
            ("SET autocommit = 0, sql_mode = ''", "BEGIN"),
            ("SELECT * FROM orders", None),
            ("BEGINNING", None),
        ],
    )
    def test_each_statement_s_tag(self, sql, tag):
        assert burst.framing_tag(sql) == tag

    @pytest.mark.parametrize(
        "sql, tag",
        [
            ("/* trace_id=abc */ BEGIN", "BEGIN"),
            ("-- app\nCOMMIT", "COMMIT"),
            ("/* a */ /* b */ ROLLBACK", "ROLLBACK"),
            ("/*!40101 SET autocommit=0 */", "BEGIN"),
        ],
    )
    def test_a_leading_comment_is_read_past(self, sql, tag):
        """Catches a tracing library's comment hiding a BEGIN or a COMMIT."""
        assert burst.framing_tag(sql) == tag

    @pytest.mark.parametrize(
        "sql, setting",
        [
            ("SET autocommit = 0, sql_mode = ''", False),
            ("SET sql_mode = 'a,b', autocommit = ON", True),
            ("SET @@autocommit := 0", False),
            ("SET SESSION autocommit=1;", True),
            ("SET @autocommit = 0", None),
            ("SET GLOBAL autocommit = 0", None),
            ("SET sql_mode = 'autocommit = 0'", None),
            ("SELECT 1", None),
            ("SELECT x, autocommit = 1", None),
        ],
    )
    def test_the_autocommit_a_set_assigns(self, sql, setting):
        """Catches autocommit set among other assignments, or with :=, read
        as no change, which drops each COMMIT of a chained session."""
        assert burst.autocommit_set(slowlog.scan(sql)[0]) is setting


CAPTURED = {("shop", "orders"), ("crm", "leads")}


def stmt(sql, session="1.1.10", schema="shop", n=0):
    return {
        "sql": sql,
        "session_id": session,
        "schema": schema,
        "log_time": f"2026-11-29T21:16:{n:02d}+00:00",
    }


def kept(rows, captured=None):
    return [
        r["sql"] for r in burst.select(rows, CAPTURED if captured is None else captured)
    ]


class TestSelect:
    def test_a_transaction_keeps_its_frame_and_its_kept_statements(self):
        """Catches a BEGIN or COMMIT dropped around a kept statement, which
        the planner needs to frame the transaction."""
        rows = [
            stmt("BEGIN"),
            stmt("SELECT @@tx_isolation"),
            stmt("UPDATE orders SET status = 'paid' WHERE id = 1"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [
            "BEGIN",
            "UPDATE orders SET status = 'paid' WHERE id = 1",
            "COMMIT",
        ]

    def test_a_transaction_naming_no_captured_table_is_left_out(self):
        """Catches a BEGIN and a COMMIT kept with nothing between them, which
        the planner reads as a transaction of its own."""
        rows = [stmt("BEGIN"), stmt("SELECT * FROM audit"), stmt("COMMIT")]
        assert kept(rows) == []

    def test_back_to_back_transactions_naming_no_captured_table_leave_nothing(
        self,
    ):
        """Catches a BEGIN written because the transaction before it opened,
        though nothing in it was kept: it commits nothing the reader holds."""
        rows = [
            stmt("BEGIN"),
            stmt("SELECT * FROM audit"),
            stmt("BEGIN"),
            stmt("SELECT * FROM audit WHERE id = 2"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == []

    def test_a_statement_outside_a_transaction_stands_alone(self):
        rows = [
            stmt("SELECT 1"),
            stmt("SELECT * FROM orders"),
            stmt("SET NAMES utf8mb4"),
        ]
        assert kept(rows) == ["SELECT * FROM orders"]

    def test_sessions_are_framed_apart(self):
        """Catches another session's statements kept inside a transaction."""
        rows = [
            stmt("BEGIN", session="a"),
            stmt("SELECT * FROM audit", session="b"),
            stmt("UPDATE orders SET status = 'x'", session="a"),
            stmt("COMMIT", session="a"),
        ]
        assert [r["session_id"] for r in burst.select(rows, CAPTURED)] == [
            "a",
            "a",
            "a",
        ]

    def test_an_open_transaction_keeps_its_opener(self):
        rows = [stmt("BEGIN"), stmt("DELETE FROM orders")]
        assert kept(rows) == ["BEGIN", "DELETE FROM orders"]

    def test_a_later_opener_replaces_a_held_one(self):
        """Catches the opener of an empty transaction written with the next
        one: the planner would frame BEGIN alone."""
        rows = [
            stmt("BEGIN"),
            stmt("SELECT * FROM audit"),
            stmt("START TRANSACTION"),
            stmt("UPDATE orders SET note = 'a'"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [
            "START TRANSACTION",
            "UPDATE orders SET note = 'a'",
            "COMMIT",
        ]

    def test_an_opener_after_a_kept_statement_is_kept(self):
        """Catches the BEGIN that ends a transaction implicitly dropped, which
        leaves the planner with a transaction it never closes."""
        rows = [
            stmt("BEGIN"),
            stmt("UPDATE orders SET note = 'a'"),
            stmt("BEGIN"),
            stmt("UPDATE orders SET note = 'b'"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [r["sql"] for r in rows]

    def test_a_transaction_a_begin_committed_is_not_read_as_rolled_back(self):
        """Catches the BEGIN that commits a kept transaction held back: the
        next transaction's ROLLBACK would then close the first one, and the
        planner would take its writes as rolled back."""
        rows = [
            stmt("BEGIN"),
            stmt("UPDATE orders SET note = 'a'"),
            stmt("BEGIN"),
            stmt("SELECT * FROM audit"),
            stmt("ROLLBACK"),
        ]
        assert kept(rows) == [
            "BEGIN",
            "UPDATE orders SET note = 'a'",
            "BEGIN",
            "ROLLBACK",
        ]

    def test_a_begin_after_statements_outside_a_transaction_is_held(self):
        """Catches an empty BEGIN and COMMIT written after an autocommit
        statement: the reader drops statements that ran outside a
        transaction at the next BEGIN, so the BEGIN commits nothing."""
        rows = [
            stmt("SELECT * FROM orders WHERE id = 1"),
            stmt("BEGIN"),
            stmt("SELECT * FROM other.audit WHERE id = 2", schema="other"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == ["SELECT * FROM orders WHERE id = 1"]

    def test_autocommit_off_inside_a_transaction_is_part_of_it(self):
        """Catches SET autocommit = 0 inside an open transaction taken as an
        opener that commits it."""
        rows = [
            stmt("BEGIN"),
            stmt("UPDATE orders SET note = 'a'"),
            stmt("SET autocommit = 0"),
            stmt("UPDATE orders SET note = 'b'"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [
            "BEGIN",
            "UPDATE orders SET note = 'a'",
            "UPDATE orders SET note = 'b'",
            "COMMIT",
        ]

    def test_a_transaction_with_no_opener_ends_at_its_commit(self):
        """Pins the case where SET autocommit = 0 opened a transaction that
        named no captured table: the next one logs no BEGIN, and the reader
        frames its statements up to the COMMIT as one transaction, as it does
        from the whole log."""
        rows = [
            stmt("SET autocommit = 0"),
            stmt("SELECT * FROM other.audit WHERE id = 1", schema="other"),
            stmt("COMMIT"),
            stmt("INSERT INTO orders (id) VALUES (1)"),
            stmt("UPDATE orders SET note = 'a' WHERE id = 1"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [
            "INSERT INTO orders (id) VALUES (1)",
            "UPDATE orders SET note = 'a' WHERE id = 1",
            "COMMIT",
        ]

    def test_a_close_with_nothing_open_is_left_out(self):
        """Catches a COMMIT kept with no kept statement or opener before it."""
        rows = [stmt("COMMIT"), stmt("SELECT * FROM orders"), stmt("ROLLBACK")]
        assert kept(rows) == ["SELECT * FROM orders", "ROLLBACK"]

    def test_a_close_after_a_kept_statement_is_kept(self):
        """Catches the COMMIT of a transaction with no BEGIN, as with autocommit
        off, dropped."""
        rows = [stmt("UPDATE orders SET note = 'a'"), stmt("COMMIT")]
        assert kept(rows) == ["UPDATE orders SET note = 'a'", "COMMIT"]

    def test_a_statement_on_another_table_is_left_out_of_a_kept_transaction(self):
        """Catches a statement on a table the capture did not take kept with
        its values: the planner cannot place it."""
        rows = [
            stmt("BEGIN"),
            stmt("UPDATE orders SET note = 'a'"),
            stmt("INSERT INTO audit (note) VALUES ('secret')"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == ["BEGIN", "UPDATE orders SET note = 'a'", "COMMIT"]

    @pytest.mark.parametrize(
        "sql, schema, keeps",
        [
            ("SELECT * FROM shop.orders", None, True),
            ("SELECT * FROM `shop`.`orders`", None, True),
            ("SELECT * FROM other.orders", "shop", False),
            ("SELECT * FROM orders", "crm", False),
            ("SELECT * FROM leads", "crm", True),
        ],
    )
    def test_a_table_is_matched_with_its_database(self, sql, schema, keeps):
        """Catches other.orders kept because shop.orders was captured."""
        assert bool(burst.select([stmt(sql, schema=schema)], CAPTURED)) is keeps

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO audit_log (note) VALUES ('renamed shop.orders to x')",
            'INSERT INTO audit_log (note) VALUES ("renamed shop.orders to x")',
            "INSERT INTO audit_log (note) VALUES ('it''s shop.orders')",
        ],
    )
    def test_a_name_inside_a_string_value_is_no_reference(self, sql):
        """Catches another database's values kept because a value names a table."""
        assert burst.select([stmt(sql, schema="audit")], CAPTURED) == []

    def test_a_name_next_to_a_string_value_still_counts(self):
        sql = "UPDATE shop.orders SET note = 'from audit.log' WHERE id = 1"
        assert len(burst.select([stmt(sql, schema="audit")], CAPTURED)) == 1

    def test_the_session_names_the_window_the_run_and_the_thread(self):
        assert burst.session_id(3, {"run": 2, "thread_id": 41}) == "3.2.41"

    def test_a_statement_with_no_thread_is_a_session_of_its_own(self):
        """Catches every statement with no thread id framed as one connection."""
        assert burst.session_id(3, {"run": 2, "thread_id": None}, 7) == "3.2.n7"
        assert burst.session_id(3, {"run": 2, "thread_id": None}, 8) == "3.2.n8"

    def test_a_comment_with_a_quote_hides_no_name(self):
        """Catches the quote in a comment pairing with a value's quote, which
        takes the table's name out of the statement."""
        sql = "/* user's orders */ SELECT * FROM shop.orders WHERE status = 'open'"
        assert len(burst.select([stmt(sql, schema=None)], CAPTURED)) == 1

    def test_a_qualified_name_can_start_with_a_digit(self):
        """Catches shop.2024_orders, a valid unquoted name, read as a column."""
        sql = "SELECT * FROM shop.2024_orders"
        assert burst.select([stmt(sql, schema="crm")], {("shop", "2024_orders")})

    def test_with_autocommit_off_each_commit_ends_a_transaction(self):
        """Catches the second transaction's COMMIT dropped, because no BEGIN
        opened it."""
        rows = [
            stmt("SET autocommit = 0"),
            stmt("INSERT INTO orders (note) VALUES ('a')"),
            stmt("COMMIT"),
            stmt("INSERT INTO orders (note) VALUES ('b')"),
            stmt("UPDATE orders SET note = 'c' WHERE id = 1"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [r["sql"] for r in rows]

    def test_autocommit_off_among_other_assignments_opens(self):
        """Catches SET autocommit = 0, sql_mode = '' read as no opener."""
        rows = [
            stmt("SET autocommit = 0, sql_mode = ''"),
            stmt("INSERT INTO orders (note) VALUES ('a')"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [r["sql"] for r in rows]

    def test_with_autocommit_off_a_transaction_without_a_table_is_left_out(self):
        """Catches the COMMIT of a transaction that named no captured table."""
        rows = [
            stmt("SET autocommit = 0"),
            stmt("INSERT INTO orders (note) VALUES ('a')"),
            stmt("COMMIT"),
            stmt("SELECT * FROM audit"),
            stmt("COMMIT"),
        ]
        assert kept(rows) == [r["sql"] for r in rows[:3]]

    def test_autocommit_on_again_closes(self):
        rows = [
            stmt("SET autocommit = 0"),
            stmt("INSERT INTO orders (note) VALUES ('a')"),
            stmt("SET autocommit = 1"),
            stmt("SELECT * FROM audit"),
            stmt("SELECT * FROM orders"),
        ]
        assert kept(rows) == [
            "SET autocommit = 0",
            "INSERT INTO orders (note) VALUES ('a')",
            "SET autocommit = 1",
            "SELECT * FROM orders",
        ]

    def test_an_opener_is_held_per_session(self):
        """Catches one session's held opener written before another's
        statement."""
        rows = [
            stmt("SET autocommit = 0", session="a"),
            stmt("COMMIT", session="a"),
            stmt("SELECT * FROM audit", session="b"),
            stmt("SELECT * FROM orders", session="b"),
        ]
        assert kept(rows) == ["SELECT * FROM orders"]

    def test_kept_statements_stay_in_log_order(self):
        """Catches burst.csv rows grouped by session instead of by time."""
        rows = [
            stmt("SELECT * FROM orders WHERE id = 1", session="a"),
            stmt("SELECT * FROM orders WHERE id = 2", session="b"),
            stmt("SELECT * FROM orders WHERE id = 3", session="a"),
        ]
        assert kept(rows) == [r["sql"] for r in rows]


def window(start, end, statements=(), engine="mysql", **extra):
    return {
        "kind": "burst",
        "engine": engine,
        "source": "table",
        "status": "ok",
        "window_start": f"2026-11-29T{start}+00:00",
        "window_end": f"2026-11-29T{end}+00:00",
        "statements": list(statements),
        "counts": {"entries": len(statements)},
        "settings": None,
        "row_cap_reached": False,
        "warnings": [],
        **extra,
    }


def logged(sql, thread=10, run=0, schema="shop", second=0):
    return {
        "log_time": f"2026-11-29T10:30:{second:02d}.000001+00:00",
        "sql": sql,
        "run": run,
        "schema": schema,
        "user": "app",
        "host": "10.0.0.5",
        "thread_id": thread,
        "query_time": 0.000208,
        "lock_time": 0.000003,
        "rows_sent": 1,
        "rows_examined": 1,
    }


START, END = "2026-11-29T10:00:00+00:00", "2026-11-29T11:00:00+00:00"


def inline(window_):
    """A test window's statements, which it holds itself."""
    return window_.get("statements") or []


def build(bursts, out_dir, start=START, end=END, captured=None):
    return burst.build(
        bursts,
        start,
        end,
        CAPTURED if captured is None else captured,
        inline,
        Path(out_dir) / "burst.csv",
    )


def csv_rows(out_dir):
    """burst.csv's rows, as a reader of the file gets them."""
    path = Path(out_dir) / "burst.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


class TestWindows:
    def test_windows_inside_outside_and_unreadable(self):
        inside = window("10:20:00", "10:30:00")
        overlapping = window("09:55:00", "10:05:00")
        outside = window("11:30:00", "11:40:00")
        postgres = window("10:20:00", "10:30:00", engine="postgres")
        found = burst.windows_in_capture(
            [outside, inside, {"status": "unreadable"}, overlapping, postgres],
            START,
            END,
        )
        assert found == ([overlapping, inside], [outside], 1)

    def test_build_numbers_windows_by_start_and_counts(self, tmp_path):
        first = window(
            "10:10:00",
            "10:20:00",
            [
                logged("SELECT * FROM orders WHERE id = 1"),
                logged("SELECT 1", thread=12),
            ],
            counts={"entries": 3, "administrator_commands": 1},
        )
        second = window(
            "10:30:00", "10:40:00", [logged("DELETE FROM orders WHERE id = 2")]
        )
        built = build([second, first], tmp_path)
        assert [r["session_id"] for r in csv_rows(tmp_path)] == ["1.0.10", "2.0.10"]
        assert built["coverage"] == {
            "windows": [
                {
                    "window": 1,
                    "source": "table",
                    "start": "2026-11-29T10:10:00+00:00",
                    "end": "2026-11-29T10:20:00+00:00",
                    "statements_read": 2,
                    "statements_kept": 1,
                    "row_cap_reached": False,
                    "settings": None,
                },
                {
                    "window": 2,
                    "source": "table",
                    "start": "2026-11-29T10:30:00+00:00",
                    "end": "2026-11-29T10:40:00+00:00",
                    "statements_read": 1,
                    "statements_kept": 1,
                    "row_cap_reached": False,
                    "settings": None,
                },
            ],
            "windows_outside_capture": 0,
            "windows_unreadable": 0,
            "statements_read": 3,
            "statements_kept": 2,
            "statements_left_out": 1,
            "protocol_commands_left_out": 1,
            "sessions": 2,
            "windows_overlapping": 0,
            "statements_in_overlaps": 0,
        }

    def test_overlapping_windows_keep_each_statement_once(self, tmp_path):
        """Catches every statement in an overlap counted once per window."""
        first = window(
            "10:10:00",
            "10:20:00",
            [logged("SELECT * FROM orders WHERE id = 1", second=15)],
        )
        # The next collect came 5 minutes later and read 10 minutes back.
        second = window(
            "10:15:00",
            "10:25:00",
            [
                logged("SELECT * FROM orders WHERE id = 1", second=15),
                {
                    **logged("DELETE FROM orders WHERE id = 2"),
                    "log_time": "2026-11-29T10:22:00+00:00",
                },
            ],
        )
        first["statements"][0]["log_time"] = "2026-11-29T10:16:00+00:00"
        second["statements"][0]["log_time"] = "2026-11-29T10:16:00+00:00"
        built = build([second, first], tmp_path)
        assert [r["query"] for r in csv_rows(tmp_path)] == [
            "SELECT * FROM orders WHERE id = 1",
            "DELETE FROM orders WHERE id = 2",
        ]
        assert built["coverage"]["windows_overlapping"] == 1
        assert built["coverage"]["statements_in_overlaps"] == 1
        # The statement read twice is read, and kept, once.
        assert {
            key: built["coverage"][key]
            for key in ("statements_read", "statements_kept", "statements_left_out")
        } == {"statements_read": 2, "statements_kept": 2, "statements_left_out": 0}
        assert [
            (w["statements_read"], w["statements_kept"])
            for w in built["coverage"]["windows"]
        ] == [(1, 1), (1, 1)]
        assert (
            "W233 log_windows_overlap: 1 query log windows overlap an earlier "
            "window, because collects ran closer together than "
            "capture_log_seconds. The 1 statements in the overlaps are kept once."
            in bundle.log_caveats(built)
        )

    @pytest.mark.parametrize(
        "stamp, rows",
        [
            ("10:16:00", 1),
            ("10:20:00", 1),
            ("10:20:00.000001", 2),
        ],
        ids=["before the end", "at the end", "after the end"],
    )
    def test_the_earlier_window_holds_its_end(self, tmp_path, stamp, rows):
        """Catches a statement at the earlier window's end written twice: a
        window covers (start, end], so its end belongs to it."""
        at = f"2026-11-29T{stamp}+00:00"
        statement = {**logged("SELECT * FROM orders WHERE id = 1"), "log_time": at}
        first = window("10:10:00", "10:20:00", [statement])
        second = window("10:15:00", "10:25:00", [statement])
        build([second, first], tmp_path)
        assert len(csv_rows(tmp_path)) == rows

    def test_an_overlap_with_no_statement_says_so(self):
        """Catches "The 0 statements in the overlaps are kept once"."""
        built = {
            "coverage": {
                "windows_outside_capture": 0,
                "windows_unreadable": 0,
                "windows_overlapping": 1,
                "statements_in_overlaps": 0,
            },
            "warnings": [],
        }
        assert bundle.log_caveats(built) == [
            "W233 log_windows_overlap: 1 query log windows overlap an earlier "
            "window, because collects ran closer together than "
            "capture_log_seconds. No statement was in the overlaps."
        ]

    def test_statements_with_no_thread_are_framed_apart(self, tmp_path):
        """Catches every statement with no thread id put in one session, which
        keeps another connection's statement inside a transaction."""
        build(
            [
                window(
                    "10:10:00",
                    "10:40:00",
                    [
                        logged("BEGIN", thread=None, second=1),
                        logged("SELECT * FROM audit", thread=None, second=2),
                        logged("UPDATE orders SET note = 'x'", thread=None, second=3),
                        logged("COMMIT", thread=None, second=4),
                    ],
                )
            ],
            tmp_path,
        )
        assert [(r["session_id"], r["query"]) for r in csv_rows(tmp_path)] == [
            ("1.0.n2", "UPDATE orders SET note = 'x'")
        ]

    def test_no_kept_statement_means_no_csv(self, tmp_path):
        built = build([window("10:10:00", "10:20:00", [logged("SELECT 1")])], tmp_path)
        assert built["written"] is False
        assert not (tmp_path / "burst.csv").exists()


class TestBurstCsv:
    def test_the_columns_and_a_row(self):
        row = {**logged("SELECT * FROM orders WHERE id = 7"), "session_id": "1.0.10"}
        text = burst.render_burst_csv([row])
        assert list(csv.reader(io.StringIO(text))) == [
            [
                "timestamp",
                "session_id",
                "user",
                "schema",
                "query",
                "query_time",
                "lock_time",
                "rows_sent",
                "rows_examined",
            ],
            [
                "2026-11-29T10:30:00.000001Z",
                "1.0.10",
                "app",
                "shop",
                "SELECT * FROM orders WHERE id = 7",
                "0.000208",
                "0.000003",
                "1",
                "1",
            ],
        ]

    def test_a_cell_that_starts_a_formula_is_escaped(self):
        row = {**logged("=HYPERLINK(1)"), "session_id": "1.0.10"}
        assert "'=HYPERLINK(1)" in burst.render_burst_csv([row])


# ---------------------------------------------------------------------------
# collect-side windows
# ---------------------------------------------------------------------------


class TestFromFile:
    def test_a_file_is_one_window(self, tmp_path):
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        statements = []
        found = burst.from_file(str(path), [], statements.append)
        assert found["window_start"] == "2026-11-29T21:16:50.953884+00:00"
        assert found["window_end"] == "2026-11-29T21:20:00.000001+00:00"
        assert len(statements) == 5
        assert "statements" not in found
        assert found["files_read"] == [
            {"file": str(path), "bytes": len(SLOW_LOG), "statements": 5}
        ]
        assert found["counts"]["administrator_commands"] == 2

    def test_a_file_read_earlier_is_not_read_again(self, tmp_path):
        """Catches every statement counted twice."""
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        statements = []
        already = [str(tmp_path / "." / "slow.log")]
        assert burst.from_file(str(path), already, statements.append) is None
        assert statements == []

    def test_a_file_with_no_entry_is_refused(self, tmp_path):
        path = tmp_path / "general.log"
        path.write_text("2026-11-29T21:00:00Z 10 Query SELECT 1\n")
        with pytest.raises(ValueError, match="no slow log entry"):
            burst.from_file(str(path), [], [].append)

    def test_a_file_over_the_size_limit_is_refused(self, tmp_path, mocker):
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        mocker.patch("os.path.getsize", return_value=burst.MAX_FILE_BYTES + 1)
        with pytest.raises(ValueError, match="Export a shorter window"):
            burst.from_file(str(path), [], [].append)


def slow_table(rows):
    return MySQLFakeConnection([("FROM mysql.slow_log", rows)])


SETTINGS = {
    "slow_query_log": True,
    "long_query_time": 0.0,
    "min_examined_row_limit": 0,
    "log_output": ["FILE", "TABLE"],
}
END_TIME = datetime(2026, 11, 29, 21, 20, tzinfo=timezone.utc)


class TestFromTable:
    def test_the_window_is_the_seconds_before_the_snapshot(self):
        statements = []
        found = burst.from_table(
            slow_table([TABLE_ROW]), END_TIME, 600, None, SETTINGS, statements.append
        )
        assert len(statements) == 1
        assert found["window_start"] == "2026-11-29T21:10:00+00:00"
        assert found["window_end"] == "2026-11-29T21:20:00+00:00"
        assert found["settings"] == SETTINGS
        assert found["row_cap_reached"] is False
        assert found["warnings"] == []

    def test_a_full_window_starts_at_its_oldest_row_and_warns(self):
        """Catches a capped window reported as covering every second asked."""
        later = {**TABLE_ROW, "start_time": datetime(2026, 11, 29, 21, 19)}
        found = burst.from_table(
            slow_table([later, TABLE_ROW]),
            END_TIME,
            600,
            None,
            SETTINGS,
            [].append,
            row_limit=2,
        )
        assert found["window_start"] == "2026-11-29T21:16:51.223620+00:00"
        assert found["row_cap_reached"] is True
        assert [w["code"] for w in found["warnings"]] == ["slow_log_row_cap"]

    def test_the_cap_counts_protocol_commands_too(self):
        """Catches a capped window that holds a Prepare row reported as complete.

        The oldest row read is the Prepare, so the window starts there, not at
        the oldest statement.
        """
        statement = {**TABLE_ROW, "start_time": datetime(2026, 11, 29, 21, 19)}
        prepare = {**TABLE_ROW, "sql_text": b"Prepare"}
        statements = []
        found = burst.from_table(
            slow_table([statement, prepare]),
            END_TIME,
            600,
            None,
            SETTINGS,
            statements.append,
            row_limit=2,
        )
        assert found["row_cap_reached"] is True
        assert found["window_start"] == "2026-11-29T21:16:51.223620+00:00"
        assert [s["log_time"] for s in statements] == ["2026-11-29T21:19:00+00:00"]
        assert [w["code"] for w in found["warnings"]] == ["slow_log_row_cap"]

    def test_a_restart_inside_the_window_starts_a_new_run(self):
        """Catches a thread id reused after the restart joined to the old one."""
        before = {**TABLE_ROW, "start_time": datetime(2026, 11, 29, 21, 12)}
        after = {**TABLE_ROW, "start_time": datetime(2026, 11, 29, 21, 18)}
        started = datetime(2026, 11, 29, 21, 15, tzinfo=timezone.utc)
        statements = []
        burst.from_table(
            slow_table([after, before]),
            END_TIME,
            600,
            started,
            SETTINGS,
            statements.append,
        )
        assert [s["run"] for s in statements] == [0, 1]


class TestSettingsWarnings:
    def test_good_settings_give_no_warning(self):
        assert burst.settings_warnings(SETTINGS, burst.SOURCE_TABLE) == []

    def test_the_slow_log_off(self):
        found = burst.settings_warnings(
            {**SETTINGS, "slow_query_log": False}, burst.SOURCE_FILE
        )
        assert [w["code"] for w in found] == ["slow_log_off"]

    @pytest.mark.parametrize(
        "setting, value, words",
        [
            ("long_query_time", 0.5, "that ran 0.5s or longer"),
            ("min_examined_row_limit", 100, "that read 100 rows or more"),
        ],
    )
    def test_a_threshold_holds_only_some_statements(self, setting, value, words):
        found = burst.settings_warnings({**SETTINGS, setting: value}, burst.SOURCE_FILE)
        assert [w["code"] for w in found] == ["slow_log_partial"]
        assert words in found[0]["detail"]

    def test_the_table_source_needs_table_output(self):
        file_only = {**SETTINGS, "log_output": ["FILE"]}
        assert burst.settings_warnings(file_only, burst.SOURCE_FILE) == []
        found = burst.settings_warnings(file_only, burst.SOURCE_TABLE)
        assert [w["code"] for w in found] == ["slow_log_table_unavailable"]


# ---------------------------------------------------------------------------
# the bundle
# ---------------------------------------------------------------------------


SCHEMA_SHOP = {
    "tables": [
        {"schema": "shop", "name": "orders", "create": "CREATE TABLE `orders` (id int)"}
    ]
}


def shop_window(statements, **extra):
    """A window inside merged_with()'s capture, 2026-11-26 10:00 to 11:00."""
    return {
        **window("10:10:00", "10:20:00", statements, **extra),
        "window_start": "2026-11-26T10:10:00+00:00",
        "window_end": "2026-11-26T10:20:00+00:00",
    }


class TestBundle:
    def build(self, out_dir, statements, **extra):
        return build(
            [shop_window(statements, **extra)],
            out_dir,
            "2026-11-26T10:00:00+00:00",
            "2026-11-26T11:00:00+00:00",
            bundle.captured_tables(SCHEMA_SHOP),
        )

    def test_burst_csv_is_written_with_the_windows(self, tmp_path):
        log = self.build(
            tmp_path, [logged("UPDATE orders SET status = 'paid' WHERE id = 1")]
        )
        bundle.write_bundle(
            tmp_path, merged_with(), SCHEMA_SHOP, "9.9.9", "finalize", log
        )
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            [*bundle.FILES, "burst.csv"]
        )
        assert "status = 'paid'" in (tmp_path / "burst.csv").read_text()
        coverage = json.loads((tmp_path / "coverage.json").read_text())
        assert coverage["log"]["statements_kept"] == 1

    def test_the_readme_says_burst_csv_holds_values(self, tmp_path):
        """Catches values that leave with the bundle and that the README hides."""
        log = self.build(
            tmp_path, [logged("UPDATE orders SET status = 'paid' WHERE id = 1")]
        )
        bundle.write_bundle(
            tmp_path, merged_with(), SCHEMA_SHOP, "9.9.9", "finalize", log
        )
        readme = (tmp_path / "README.md").read_text()
        assert (
            "in burst.csv only, the text of the statements in the slow log with "
            "their literal values" in readme
        )
        assert "## burst.csv" in readme
        assert "no value from a table" not in readme

    def test_the_readme_names_both_files_that_hold_values(self, tmp_path):
        log = self.build(
            tmp_path, [logged("UPDATE orders SET status = 'paid' WHERE id = 1")]
        )
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            SCHEMA_SHOP,
            "9.9.9",
            "finalize",
            log,
            histograms=histogram_reading(),
        )
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            [*bundle.FILES, "burst.csv", "histograms.tsv"]
        )
        readme = (tmp_path / "README.md").read_text()
        assert (
            "two files hold values: burst.csv, the text of the statements in the "
            "slow log with their literal values, and histograms.tsv, the "
            "histograms of the declared columns with their values. No other file "
            "holds a value." in readme
        )
        assert "## burst.csv" in readme
        assert "## histograms.tsv" in readme

    def test_window_caveats_reach_the_readme(self, tmp_path):
        """Catches log caveats computed and never written."""
        partial = {"code": "slow_log_partial", "detail": "the slow log holds only some"}
        outside = {
            **shop_window([]),
            "window_start": "2026-11-27T10:00:00+00:00",
            "window_end": "2026-11-27T10:10:00+00:00",
        }
        log = build(
            [
                shop_window(
                    [logged("UPDATE orders SET status = 'x'")], warnings=[partial]
                ),
                outside,
            ],
            tmp_path,
            "2026-11-26T10:00:00+00:00",
            "2026-11-26T11:00:00+00:00",
            bundle.captured_tables(SCHEMA_SHOP),
        )
        bundle.write_bundle(
            tmp_path, merged_with(), SCHEMA_SHOP, "9.9.9", "finalize", log
        )
        readme = (tmp_path / "README.md").read_text()
        assert "- W229 slow_log_partial: the slow log holds only some." in readme
        assert "- W215 burst_outside_window: 1 query log windows fall outside" in readme

    def test_no_kept_statement_writes_no_burst_csv(self, tmp_path):
        log = self.build(tmp_path, [logged("SELECT 1")])
        bundle.write_bundle(
            tmp_path, merged_with(), SCHEMA_SHOP, "9.9.9", "finalize", log
        )
        assert not (tmp_path / "burst.csv").exists()
        assert "no value from a table" in (tmp_path / "README.md").read_text()

    def test_window_warnings_are_caveats_once_each(self, tmp_path):
        partial = {"code": "slow_log_partial", "detail": "the slow log holds only some"}
        log = build(
            [
                shop_window([], warnings=[partial]),
                {
                    **shop_window([], warnings=[partial]),
                    "window_start": "2026-11-26T10:30:00+00:00",
                },
                {
                    **shop_window([]),
                    "window_start": "2026-11-27T10:00:00+00:00",
                    "window_end": "2026-11-27T10:10:00+00:00",
                },
            ],
            tmp_path,
            "2026-11-26T10:00:00+00:00",
            "2026-11-26T11:00:00+00:00",
            set(),
        )
        assert bundle.log_caveats(log) == [
            "W215 burst_outside_window: 1 query log windows fall outside the "
            "capture's first and last snapshots, so burst.csv leaves them out.",
            "W229 slow_log_partial: the slow log holds only some (in 2 windows).",
        ]


# ---------------------------------------------------------------------------
# streaming: no window and no burst.csv is held in memory
# ---------------------------------------------------------------------------

WINDOW_META = {
    "engine": "mysql",
    "window_start": "2026-11-29T10:10:00+00:00",
    "window_end": "2026-11-29T10:20:00+00:00",
    "files_read": [{"file": "/tmp/slow.log", "bytes": 1, "statements": 2}],
}


def session_store(tmp_path):
    store = WorkloadStore(str(tmp_path / "s"))
    store.create()
    return store


class TestSpool:
    def test_statements_are_stored_beside_their_window(self, tmp_path):
        """Catches the statements written into the window's own file, which
        every read of the session's windows then loads."""
        store = session_store(tmp_path)
        spool = store.spool()
        spool.write(logged("SELECT * FROM orders WHERE id = 1"))
        spool.write(logged("SELECT * FROM orders WHERE id = 2"))
        store.append_burst(dict(WINDOW_META), spool)

        [stored] = store.read_bursts()
        assert "statements" not in stored
        assert stored["statement_count"] == 2
        assert [s["sql"] for s in store.read_statements(stored)] == [
            "SELECT * FROM orders WHERE id = 1",
            "SELECT * FROM orders WHERE id = 2",
        ]
        assert sorted(p.name for p in store.bursts_dir.iterdir()) == [
            "burst-20261129T101000.json.gz",
            "burst-20261129T101000.statements.jsonl.gz",
        ]

    def test_the_files_read_need_no_statement(self, tmp_path, mocker):
        """Catches collect reading every earlier window's statements to find
        the files already read."""
        store = session_store(tmp_path)
        spool = store.spool()
        spool.write(logged("SELECT 1"))
        store.append_burst(dict(WINDOW_META), spool)
        reads = mocker.spy(store, "read_statements")

        assert store.log_files_read() == ["/tmp/slow.log"]
        reads.assert_not_called()

    def test_a_discarded_spool_leaves_no_file(self, tmp_path):
        """Catches a failed read's statements left in the session."""
        store = session_store(tmp_path)
        spool = store.spool()
        spool.write(logged("SELECT 1"))
        spool.discard()
        assert list(store.bursts_dir.iterdir()) == []

    def test_the_statements_count_toward_the_session_size(self, tmp_path):
        """Catches max_session_mb blind to the files that hold the values."""
        store = session_store(tmp_path)
        before = store.total_bytes()
        spool = store.spool()
        for n in range(200):
            spool.write(logged(f"SELECT * FROM orders WHERE note = 'x{n}'"))
        store.append_burst(dict(WINDOW_META), spool)
        [statements] = store.statement_paths()
        [window_file] = store.burst_paths()
        assert store.total_bytes() == (
            before + statements.stat().st_size + window_file.stat().st_size
        )

    def test_the_spool_is_owner_only(self, tmp_path):
        """Catches statement text with values readable by other users."""
        store = session_store(tmp_path)
        spool = store.spool()
        spool.write(logged("SELECT 1"))
        store.append_burst(dict(WINDOW_META), spool)
        [statements] = store.statement_paths()
        assert statements.stat().st_mode & 0o777 == 0o600


class TestStreaming:
    def test_a_file_is_given_to_the_sink_as_it_is_read(self, tmp_path, mocker):
        """Catches the whole file read into a list before it is stored."""
        consumed = []

        def lazy(handle, counts):
            counts["entries"] = 2
            for n in range(2):
                consumed.append(n)
                yield logged(f"SELECT {n}")

        mocker.patch.object(slowlog, "read_file", lazy)
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        seen = []
        burst.from_file(str(path), [], lambda statement: seen.append(len(consumed)))
        assert seen == [1, 2]

    def test_finalize_writes_each_row_as_it_reads_it(self, tmp_path, mocker):
        """Catches a window's statements, or burst.csv, held in memory."""
        consumed = []

        def statements_of(window_):
            # finalize reads a window twice: once to check it, then to write.
            consumed.clear()
            for n in range(2):
                consumed.append(n)
                yield logged(f"SELECT * FROM orders WHERE id = {n}", second=n)

        written = []
        real = burst.CsvFile.write

        def write(self, row):
            written.append(len(consumed))
            real(self, row)

        mocker.patch.object(burst.CsvFile, "write", write)
        burst.build(
            [window("10:10:00", "10:20:00")],
            START,
            END,
            CAPTURED,
            statements_of,
            tmp_path / "burst.csv",
        )
        assert written == [1, 2]
        assert [r["query"] for r in csv_rows(tmp_path)] == [
            "SELECT * FROM orders WHERE id = 0",
            "SELECT * FROM orders WHERE id = 1",
        ]

    def test_burst_csv_is_owner_only(self, tmp_path):
        """Catches statement values in a file other users can read."""
        build(
            [window("10:10:00", "10:20:00", [logged("SELECT * FROM orders")])], tmp_path
        )
        assert (tmp_path / "burst.csv").stat().st_mode & 0o777 == 0o600
        assert sorted(p.name for p in tmp_path.iterdir()) == ["burst.csv"]

    def test_an_earlier_burst_csv_is_removed_when_nothing_is_kept(self, tmp_path):
        """Catches a previous finalize's burst.csv left in the bundle."""
        (tmp_path / "burst.csv").write_text("stale")
        build([window("10:10:00", "10:20:00", [logged("SELECT 1")])], tmp_path)
        assert not (tmp_path / "burst.csv").exists()

    def test_a_failed_build_leaves_no_file(self, tmp_path):
        """Catches half a burst.csv left when writing it fails."""
        reads = []

        def failing(window_):
            reads.append(1)
            yield logged("SELECT * FROM orders")
            if len(reads) > 1:
                raise OSError("disk full")

        with pytest.raises(OSError):
            burst.build(
                [window("10:10:00", "10:20:00")],
                START,
                END,
                CAPTURED,
                failing,
                tmp_path / "burst.csv",
            )
        assert list(tmp_path.iterdir()) == []

    def test_rows_reach_the_file_before_the_end(self, tmp_path):
        """Catches burst.csv held in memory until the last row: the file
        grows while rows are written."""
        out = burst.CsvFile(tmp_path / "burst.csv")
        with out:
            for n in range(2000):
                out.write(
                    {
                        **logged(f"SELECT * FROM orders WHERE id = {n}"),
                        "session_id": "1.0.10",
                    }
                )
            assert out._tmp.stat().st_size > 64 * 1024
        assert (tmp_path / "burst.csv").stat().st_size > 64 * 1024

    def test_a_window_that_cannot_be_read_is_left_out_whole(self, tmp_path):
        """Catches finalize stopped by a damaged statements file, or half a
        window written before the damage."""

        def damaged(window_):
            if window_["window_start"].startswith("2026-11-29T10:10"):
                yield logged("UPDATE orders SET note = 'kept from the first part'")
                raise EOFError("Compressed file ended before the end-of-stream marker")
            yield logged("SELECT * FROM orders WHERE id = 2")

        built = burst.build(
            [window("10:10:00", "10:20:00"), window("10:30:00", "10:40:00")],
            START,
            END,
            CAPTURED,
            damaged,
            tmp_path / "burst.csv",
        )
        assert [r["query"] for r in csv_rows(tmp_path)] == [
            "SELECT * FROM orders WHERE id = 2"
        ]
        assert built["coverage"]["windows_unreadable"] == 1
        assert [w["start"] for w in built["coverage"]["windows"]] == [
            "2026-11-29T10:30:00+00:00"
        ]

    @pytest.mark.parametrize("damage", ["missing", "truncated", "not gzip", "not json"])
    def test_each_kind_of_damage_leaves_the_window_out(self, tmp_path, damage):
        """Catches a damage the check does not catch, which stops finalize."""
        store = session_store(tmp_path)
        spool = store.spool()
        for n in range(500):
            spool.write(logged(f"SELECT * FROM orders WHERE note = 'n{n}'"))
        store.append_burst(dict(WINDOW_META), spool)
        [statements] = store.statement_paths()
        data = statements.read_bytes()
        if damage == "missing":
            statements.unlink()
        elif damage == "truncated":
            statements.write_bytes(data[: len(data) // 2])
        elif damage == "not gzip":
            statements.write_bytes(b"not a gzip file at all")
        else:
            statements.write_bytes(gzip.compress(b'{"sql": "SELECT 1"}\nnot json\n'))
        built = burst.build(
            store.read_bursts(),
            START,
            END,
            CAPTURED,
            store.read_statements,
            tmp_path / "burst.csv",
        )
        assert built["coverage"]["windows_unreadable"] == 1
        assert not (tmp_path / "burst.csv").exists()


class TestStorageStreams:
    def test_the_spool_reaches_its_file_before_it_is_kept(self, tmp_path):
        """Catches the spool held in memory until keep(): its file grows as
        statements are written."""
        store = session_store(tmp_path)
        spool = store.spool()
        for n in range(20000):
            spool.write(
                logged(f"SELECT * FROM orders WHERE note = 'value {n} {n * 7919}'")
            )
        assert spool.path.stat().st_size > 64 * 1024
        spool.discard()

    def test_statements_are_read_one_at_a_time(self, tmp_path):
        """Catches the statements file read whole before the first one is
        given: the first statement of a file cut short is still read."""
        store = session_store(tmp_path)
        spool = store.spool()
        for n in range(20000):
            spool.write(
                logged(f"SELECT * FROM orders WHERE note = 'value {n} {n * 7919}'")
            )
        store.append_burst(dict(WINDOW_META), spool)
        [statements] = store.statement_paths()
        data = statements.read_bytes()
        statements.write_bytes(data[: len(data) // 2])
        [stored] = store.read_bursts()
        first = next(iter(store.read_statements(stored)))
        assert first["sql"] == "SELECT * FROM orders WHERE note = 'value 0 0'"

    def test_a_window_with_its_statements_inside_is_still_read(self, tmp_path):
        """Catches a session from before the spool, whose windows hold their
        statements, read as empty after an upgrade."""
        store = session_store(tmp_path)
        store.append_burst(
            {**WINDOW_META, "statements": [logged("UPDATE orders SET note = 'old'")]}
        )
        built = burst.build(
            store.read_bursts(),
            START,
            END,
            CAPTURED,
            store.read_statements,
            tmp_path / "burst.csv",
        )
        assert built["coverage"]["statements_kept"] == 1
        assert [r["query"] for r in csv_rows(tmp_path)] == [
            "UPDATE orders SET note = 'old'"
        ]

    def test_a_killed_collect_s_spool_is_removed_by_the_next(self, tmp_path):
        """Catches the spool of a killed collect left in the session for ever."""
        store = session_store(tmp_path)
        orphan = store.spool()
        orphan.write(logged("SELECT 1"))
        orphan._close()
        hour_ago = time.time() - 3700
        os.utime(orphan.path, (hour_ago, hour_ago))
        running = store.spool()
        running.write(logged("SELECT 2"))
        running._close()

        store.spool().discard()
        assert store.spool_paths() == [running.path]

    def test_a_spool_counts_toward_the_session_size(self, tmp_path):
        """Catches a killed collect's statements outside max_session_mb."""
        store = session_store(tmp_path)
        before = store.total_bytes()
        spool = store.spool()
        spool.write(logged("SELECT 1"))
        spool._close()
        assert store.total_bytes() == before + spool.path.stat().st_size


# ---------------------------------------------------------------------------
# the commands
# ---------------------------------------------------------------------------


def config(workload):
    return SimpleNamespace(
        engine="mysql", mysql=MySQLConfig(database="shop", workload=workload)
    )


def args(command, session, **flags):
    return SimpleNamespace(workload_command=command, session=str(session), **flags)


SLOW_SETTINGS_ROW = {
    "slow_query_log": 1,
    "long_query_time": "0.000000",
    "min_examined_row_limit": 0,
    "log_output": "FILE,TABLE",
}


def logging_server(
    slow_rows=(), settings=SLOW_SETTINGS_ROW, table_error=None, now=None, uptime=None
):
    """The tier 1 fake, answering the slow log settings and table too."""
    server = live_server()
    handlers = []
    for marker, answer in server.handlers:
        if marker == "UTC_TIMESTAMP(6)" and (now or uptime):
            head = {**answer[0]}
            head.update({k: v for k, v in (("now", now), ("uptime", uptime)) if v})
            answer = [head]
        handlers.append((marker, answer))
    server.handlers = [
        ("@@slow_query_log", [settings]),
        ("FROM mysql.slow_log", table_error or list(slow_rows)),
        *handlers,
    ]
    return server


@pytest.fixture
def logger(mocker):
    return mocker.Mock()


class TestCommands:
    @pytest.mark.parametrize(
        "change",
        [
            {"capture_log_source": "log_fdw"},
            {"capture_log_type": "pgaudit"},
            {"capture_log_sample_rate": 0.5},
            {"capture_log_seconds": 5},
        ],
    )
    def test_settings_a_mysql_capture_cannot_use_are_refused(
        self, change, logger, tmp_path, mocker
    ):
        connect = mocker.patch.object(capture, "connect")
        workload = WorkloadConfig(enabled=True, capture_log=True, **change)
        code = handle_workload(args("init", tmp_path / "s"), config(workload), logger)
        assert code == mysql_cli.EXIT_USAGE
        connect.assert_not_called()

    def test_init_says_which_values_leave(self, logger, tmp_path, mocker, capsys):
        """Catches burst.csv's values left out of the init output."""
        mocker.patch.object(capture, "connect", return_value=logging_server())
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        assert (
            handle_workload(args("init", tmp_path / "s"), config(workload), logger) == 0
        )
        printed = capsys.readouterr().out
        assert (
            "capture_log is on: finalize writes burst.csv, which holds the text of "
            "each statement in the slow log with its literal values." in printed
        )
        assert "reads mysql.slow_log for the 600s before it" in printed

    def test_init_warns_about_a_partial_slow_log(self, logger, tmp_path, mocker):
        server = logging_server(
            settings={**SLOW_SETTINGS_ROW, "long_query_time": "1.0"}
        )
        mocker.patch.object(capture, "connect", return_value=server)
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        handle_workload(args("init", tmp_path / "s"), config(workload), logger)
        warnings = [c[0][0] for c in logger.warning.call_args_list]
        assert any(w.startswith("W229 slow_log_partial:") for w in warnings)

    def test_init_warns_when_the_table_cannot_be_read(self, logger, tmp_path, mocker):
        server = logging_server(table_error=Exception("SELECT command denied"))
        mocker.patch.object(capture, "connect", return_value=server)
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        handle_workload(args("init", tmp_path / "s"), config(workload), logger)
        warnings = [c[0][0] for c in logger.warning.call_args_list]
        assert any(
            w.startswith(
                "W230 slow_log_table_unavailable: mysql.slow_log cannot be read"
            )
            for w in warnings
        )

    def test_check_reports_the_slow_log(self, logger, mocker, capsys):
        mocker.patch.object(capture, "connect", return_value=logging_server())
        workload = WorkloadConfig(enabled=True, capture_log=True)
        handle_workload(
            SimpleNamespace(workload_command="init", session=None, check=True),
            config(workload),
            logger,
        )
        printed = json.loads(capsys.readouterr().out)
        assert printed["slow_log"]["settings"]["long_query_time"] == 0.0

    def _session(self, tmp_path, mocker, workload):
        mocker.patch.object(capture, "connect", return_value=logging_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        handle_workload(args("init", session), config(workload), mocker.Mock())
        return session

    def test_collect_reads_the_file_without_a_connection(
        self, logger, tmp_path, mocker
    ):
        """Catches a file window lost because the database was unreachable:
        an exported file needs no connection."""
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_file=str(path)
        )
        session = self._session(tmp_path, mocker, workload)
        store = WorkloadStore(str(session))
        before = len(store.snapshot_paths())
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        code = handle_workload(args("collect", session), config(workload), logger)
        assert code == 0
        assert len(store.snapshot_paths()) == before
        assert len(store.burst_paths()) == 1
        assert logger.warning.call_args_list[0][0][0] == (
            "no database connection, so this collect records the query log "
            "only and takes no snapshot: down"
        )

    def test_without_a_connection_an_unreadable_file_records_nothing(
        self, logger, tmp_path, mocker
    ):
        """Catches "recorded a snapshot only" when no snapshot was taken."""
        workload = WorkloadConfig(
            enabled=True,
            capture_log=True,
            capture_log_file=str(tmp_path / "missing.log"),
        )
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        code = handle_workload(args("collect", session), config(workload), logger)
        assert code == 0
        assert WorkloadStore(str(session)).burst_paths() == []
        assert "so this collect recorded nothing" in logger.warning.call_args[0][0]

    def test_collect_without_capture_log_needs_a_connection(
        self, logger, tmp_path, mocker
    ):
        """Catches the default config, capture_log off with source file, taken
        for a file collect: a dead database exited 0 and read a file named
        None."""
        workload = WorkloadConfig(enabled=True)
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        read_file = mocker.patch.object(burst, "from_file")
        with pytest.raises(ConnectionError):
            handle_workload(args("collect", session), config(workload), logger)
        read_file.assert_not_called()

    def test_finalize_names_windows_with_no_snapshots_around_them(
        self, logger, tmp_path, mocker
    ):
        """Catches windows stored while the server was down left unnamed, with
        a remedy that cannot work until the server is reachable."""
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_file=str(path)
        )
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        handle_workload(args("collect", session), config(workload), logger)
        code = handle_workload(args("finalize", session), config(workload), logger)
        assert code == mysql_cli.EXIT_USAGE
        assert logger.error.call_args[0][0] == (
            "The session holds 1 query log window(s), which are kept. burst.csv "
            "places them between the capture's first and last snapshots, and a "
            "collect takes a snapshot only when it can connect to the server. "
            "Run 'workload collect' when the server is reachable, then finalize "
            "again."
        )

    def test_collect_from_the_table_needs_a_connection(self, logger, tmp_path, mocker):
        """Catches a dead connection hidden when the window needs it."""
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        with pytest.raises(ConnectionError):
            handle_workload(args("collect", session), config(workload), logger)

    def test_connect_marks_discovery_s_own_statement(self, mocker):
        """Catches SELECT VERSION(), CURRENT_USER(), DATABASE() unmarked,
        which a file read of the slow log keeps when a table is named
        version or database."""
        made = mocker.patch(
            "planetscale_discovery.database.mysql_discovery.MySQLDiscovery"
        )
        made.return_value.connect.return_value = True
        made.return_value.connection = live_server()
        capture.connect(MySQLConfig(database="shop"), mocker.Mock())
        assert made.call_args[0][0]["statement_prefix"] == "/* ps-discovery */ "

    def test_collect_stores_a_file_window_once(self, logger, tmp_path, mocker):
        path = tmp_path / "slow.log"
        path.write_text(SLOW_LOG)
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_file=str(path)
        )
        session = self._session(tmp_path, mocker, workload)
        store = WorkloadStore(str(session))

        assert handle_workload(args("collect", session), config(workload), logger) == 0
        assert len(store.burst_paths()) == 1
        assert handle_workload(args("collect", session), config(workload), logger) == 0
        assert len(store.burst_paths()) == 1
        assert "reading it again would count each statement twice" in (
            logger.warning.call_args[0][0]
        )
        # The window and its statements, and no spool of the second collect.
        assert len(list(store.bursts_dir.iterdir())) == 2

    def test_collect_with_no_file_stops_before_connecting(
        self, logger, tmp_path, mocker
    ):
        workload = WorkloadConfig(enabled=True, capture_log=True)
        session = self._session(tmp_path, mocker, workload)
        connect = mocker.patch.object(capture, "connect")
        code = handle_workload(args("collect", session), config(workload), logger)
        assert code == mysql_cli.EXIT_USAGE
        connect.assert_not_called()

    def test_collect_reads_the_table_after_the_snapshot(self, logger, tmp_path, mocker):
        """Catches a window that ends outside the interval its snapshot closes."""
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        server = logging_server(slow_rows=[TABLE_ROW])
        mocker.patch.object(capture, "connect", return_value=server)

        assert handle_workload(args("collect", session), config(workload), logger) == 0

        statements = server.statements()
        snapshot_at = next(
            i for i, s in enumerate(statements) if "UTC_TIMESTAMP(6)" in s
        )
        table_at = next(
            i for i, s in enumerate(statements) if "FROM mysql.slow_log" in s
        )
        assert snapshot_at < table_at
        [path] = WorkloadStore(str(session)).burst_paths()
        with gzip.open(path, "rt") as handle:
            stored = json.load(handle)
        # live_server's clock reads 12:00:00, and the window ends there.
        assert stored["window_end"] == "2026-11-26T12:00:00+00:00"
        assert stored["window_start"] == "2026-11-26T11:50:00+00:00"
        assert "statements" not in stored
        assert len(list(WorkloadStore(str(session)).read_statements(stored))) == 1

    def test_a_table_that_cannot_be_read_costs_only_the_window(
        self, logger, tmp_path, mocker
    ):
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        server = logging_server(table_error=Exception("SELECT command denied"))
        mocker.patch.object(capture, "connect", return_value=server)
        store = WorkloadStore(str(session))
        before = len(store.snapshot_paths())

        try:
            code = handle_workload(args("collect", session), config(workload), logger)
        except Exception:
            code = None
        assert code == 0
        assert len(store.snapshot_paths()) == before + 1
        assert store.burst_paths() == []
        # The spool of the failed read is gone too.
        assert not store.bursts_dir.exists() or list(store.bursts_dir.iterdir()) == []

    def test_a_restart_inside_a_table_window_is_found_from_the_snapshot(
        self, logger, tmp_path, mocker
    ):
        """Catches thread 11 before and after a restart joined into one session.

        The snapshot reads 12:00:00 and an uptime of 100 s, so the server
        started at 11:58:20, inside the window from 11:50.
        """
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        before = {**TABLE_ROW, "start_time": datetime(2026, 11, 26, 11, 55)}
        after = {**TABLE_ROW, "start_time": datetime(2026, 11, 26, 11, 59)}
        server = logging_server(slow_rows=[after, before], uptime="100")
        mocker.patch.object(capture, "connect", return_value=server)
        handle_workload(args("collect", session), config(workload), logger)
        [path] = WorkloadStore(str(session)).burst_paths()
        with gzip.open(path, "rt") as handle:
            stored = json.load(handle)
        statements = WorkloadStore(str(session)).read_statements(stored)
        assert [s["run"] for s in statements] == [0, 1]

    def test_a_file_that_cannot_be_read_costs_only_the_window(
        self, logger, tmp_path, mocker
    ):
        workload = WorkloadConfig(
            enabled=True,
            capture_log=True,
            capture_log_file=str(tmp_path / "missing.log"),
        )
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", return_value=logging_server())
        store = WorkloadStore(str(session))
        before = len(store.snapshot_paths())
        try:
            code = handle_workload(args("collect", session), config(workload), logger)
        except Exception:
            code = None
        assert code == 0
        assert len(store.snapshot_paths()) == before + 1
        assert store.burst_paths() == []
        assert list(store.bursts_dir.iterdir()) == []
        assert (
            "so this collect recorded a snapshot only" in logger.warning.call_args[0][0]
        )

    def test_the_settings_warnings_are_stored_with_the_window(
        self, logger, tmp_path, mocker
    ):
        """Catches a partial slow log reported at collect and lost by finalize."""
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        partial = {**SLOW_SETTINGS_ROW, "long_query_time": "1.0"}
        server = logging_server(slow_rows=[TABLE_ROW], settings=partial)
        mocker.patch.object(capture, "connect", return_value=server)
        handle_workload(args("collect", session), config(workload), logger)
        [path] = WorkloadStore(str(session)).burst_paths()
        with gzip.open(path, "rt") as handle:
            stored = json.load(handle)
        assert [w["code"] for w in stored["warnings"]] == ["slow_log_partial"]

    def test_finalize_writes_burst_csv_and_the_reminder(
        self, logger, tmp_path, mocker, capsys
    ):
        workload = WorkloadConfig(
            enabled=True, capture_log=True, capture_log_source="table"
        )
        session = self._session(tmp_path, mocker, workload)
        # init's snapshot read 12:00:00. This collect reads 13:00:00, an hour
        # later, so its window from 12:50 sits inside the capture.
        row = {
            **TABLE_ROW,
            "start_time": datetime(2026, 11, 26, 12, 55),
            "sql_text": b"UPDATE orders SET status = 'paid' WHERE id = 1",
        }
        server = logging_server(
            slow_rows=[row], now="2026-11-26 13:00:00", uptime="3700"
        )
        mocker.patch.object(capture, "connect", return_value=server)
        handle_workload(args("collect", session), config(workload), logger)
        out = tmp_path / "bundle"
        code = handle_workload(
            args("finalize", session, out=str(out)), config(workload), logger
        )
        assert code == 0
        assert "status = 'paid'" in (out / "burst.csv").read_text()
        printed = capsys.readouterr().out
        assert "burst.csv:      1 statements with their values" in printed
        assert "This tool changed no server setting." in printed
