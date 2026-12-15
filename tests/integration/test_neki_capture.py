"""neki_capture.sql masks the literals left in a statement's text.

Run against a scratch server, with a role that can create a database:

    NEKI_CAPTURE_DSN="host=localhost port=5432 dbname=postgres user=postgres" \\
        python -m pytest tests/integration/test_neki_capture.py

Each test creates a database with a table shaped like pg_stat_statements,
holding the statement texts it checks, and runs the whole script with that
table in place of the view. A literal left in a stored text is rare and cannot
be made on purpose through pg_stat_statements, so the table holds the texts.
The extension is created for the script's check, but it does not have to be
loaded. Every test skips without the DSN or psql.
"""

import json
import os
import re
import shutil
import subprocess  # nosec B404
import uuid
from contextlib import closing
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")

from psycopg2.extensions import make_dsn  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.db]

DSN = os.environ.get("NEKI_CAPTURE_DSN")
PSQL = shutil.which("psql")
SCRIPT = Path(__file__).resolve().parents[2] / "neki_capture" / "neki_capture.sql"
BUDGET = 1_000_000

if not DSN or not PSQL:
    pytest.skip(
        "set NEKI_CAPTURE_DSN and put psql on the PATH", allow_module_level=True
    )


@pytest.fixture
def database():
    """A new database with the extension and an empty fake.pg_stat_statements,
    dropped after the test."""
    name = f"neki_capture_{uuid.uuid4().hex[:12]}"
    with closing(psycopg2.connect(DSN)) as admin:
        admin.autocommit = True
        admin.cursor().execute(f'CREATE DATABASE "{name}"')
        dsn = make_dsn(DSN, dbname=name)
        try:
            with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
                cur.execute("CREATE EXTENSION pg_stat_statements")
                cur.execute("CREATE SCHEMA fake")
            yield dsn
        finally:
            admin.cursor().execute(f'DROP DATABASE "{name}"')


def capture(dsn, tmp_path, statements, time_column="total_exec_time"):
    """Runs the script on the given (queryid, text, time) rows and returns
    {queryid: row} from the snapshot's statements line.

    time_column is total_exec_time from PostgreSQL 13 and total_time before.
    """
    with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
        cur.execute(f"""CREATE TABLE fake.pg_stat_statements (
                    userid oid, dbid oid, toplevel bool, queryid bigint,
                    query text, calls bigint, {time_column} float8)""")
        for queryid, text, time in statements:
            # userid 1 is not the capture role, which the script leaves out.
            cur.execute(
                """INSERT INTO fake.pg_stat_statements
                   SELECT 1, oid, true, %s, %s, 1, %s FROM pg_database
                   WHERE datname = current_database()""",
                (queryid, text, time),
            )

    # The view's two reads, and not pg_stat_statements_info.
    script, reads = re.subn(
        r":pgss\.pg_stat_statements\b", "fake.pg_stat_statements", SCRIPT.read_text()
    )
    assert reads == 2
    run = tmp_path / "neki_capture.sql"
    run.write_text(script)
    result = subprocess.run(  # nosec B603
        [PSQL, "-X", dsn, "-f", str(run)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    (snapshot,) = tmp_path.glob("neki-snapshot-*.jsonl")
    for line in snapshot.read_text().splitlines():
        section = json.loads(line)
        if section["section"] == "statements":
            return {int(row["queryid"]): row for row in section["rows"]}
    raise AssertionError("no statements line: " + result.stderr)


def summary(row):
    """The fields the masking sets: the text, the drop reason and the counts."""
    return (row["query"], row["dropped"], row.get("masked"))


@pytest.mark.parametrize(
    "text",
    ["SELECT a FROM t WHERE id = $1", "SELECT a$b FROM t WHERE id = $1"],
    ids=["normalized", "dollar_in_identifier"],
)
def test_a_text_with_nothing_to_mask_is_kept_as_written(database, tmp_path, text):
    """Catches a text with no literal written as null, the common case, and an
    identifier with a $ read as a dollar quote."""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (text, None, None)


def test_strings_numbers_and_parameters_share_one_numbering(database, tmp_path):
    """Catches strings and numbers numbered apart, which writes $2 twice."""
    text = "SELECT $$a$$, 1, 'b' FROM t WHERE x = $1"
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        "SELECT $2, $3, $4 FROM t WHERE x = $1",
        None,
        {"literal": 2, "number": 1},
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "SELECT a /* x */, b /* y */ FROM t WHERE c = 1 -- z",
            "SELECT a  , b   FROM t WHERE c = $1",
        ),
        (
            "/*controller='users',action='show'*/ SELECT a FROM t WHERE id = $1",
            "SELECT a FROM t WHERE id = $1",
        ),
    ],
    ids=["two_comments", "tag_with_quotes"],
)
def test_a_comment_outside_quotes_is_stripped(database, tmp_path, text, expected):
    """Catches a comment pattern that runs from the first comment to the last,
    which reads two comments as a marker inside quotes and drops the text."""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1])[:2] == (expected, None)


@pytest.mark.parametrize(
    "text",
    [
        """SELECT "a/*" , 'x*/SECRET 123/*y' , "b*/c" FROM t2""",
        """SELECT "a/*" , 'x*/SECRET/*y' , "b*/c" FROM t2""",
        "SELECT E'it\\'s /* x' , y, 'z */' FROM t",
        'SELECT "a--b" FROM t',
    ],
    ids=["digits", "words", "escape_string", "identifier"],
)
def test_a_comment_marker_inside_quotes_drops_the_text(database, tmp_path, text):
    """Catches a comment stripped across quotes, which joins a string's
    content into a quoted identifier, as "a SECRET 123 c", and keeps it."""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (None, "literal", None)


@pytest.mark.parametrize(
    "text",
    [
        "SELECT a, b FROM t GROUP BY 1, 2 ORDER BY 2 DESC NULLS LAST, 1",
        "SELECT a FROM t ORDER BY 1;",
    ],
    ids=["lists", "semicolon"],
)
def test_a_whole_order_by_or_group_by_integer_stays_as_written(
    database, tmp_path, text
):
    """Catches a column position masked as a value, which changes the query."""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (text, None, None)


def test_a_type_modifier_stays_as_written(database, tmp_path):
    """Catches a type modifier masked as a value, which no parser accepts."""
    text = "SELECT x::numeric(19,4), CAST(y AS character varying(40)) FROM t"
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (text, None, None)


def test_a_number_is_masked_after_the_highest_parameter(database, tmp_path):
    """Catches a mask numbered from $1, which collides with a parameter."""
    text = "SELECT * FROM t WHERE a = $3 AND b = 7 AND c = $1 LIMIT 10"
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        "SELECT * FROM t WHERE a = $3 AND b = $4 AND c = $1 LIMIT $5",
        None,
        {"literal": 0, "number": 2},
    )


def test_each_form_of_number_is_masked_whole(database, tmp_path):
    """Catches a number split into a mask and a rest, which keeps part of the
    value, as x1F from 0x1F or -3 from 1.5e-3."""
    text = "SELECT 1.5e-3, .5, 0x1F, 1_000, -5, 2e+7 FROM t"
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        "SELECT $1, $2, $3, $4, -$5, $6 FROM t",
        None,
        {"literal": 0, "number": 6},
    )


def test_each_kind_of_string_is_masked(database, tmp_path):
    """Catches a string form the tokens do not read, which drops the text or
    keeps a value, and a typed literal masked into one word, as date$1."""
    text = (
        "SELECT 'a''b', E'it\\'s', U&'d\\0061t', B'0101', X'1F', N'abc', $$x$$,"
        " date'2020-01-01', interval '1 day', $$x$1$$ FROM t"
    )
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        "SELECT $1, $2, $3, $4, $5, $6, $7, date $8, interval $9, $10 FROM t",
        None,
        {"literal": 10, "number": 0},
    )


def test_a_number_that_is_not_a_position_or_a_modifier_is_masked(database, tmp_path):
    """Catches a value kept as a position: in a list after a subquery's ORDER
    BY, at the start or the end of an expression, after PARTITION BY, or as a
    function argument."""
    text = (
        "SELECT round(x, 2), f(x) OVER (PARTITION BY 1) FROM t"
        " WHERE y IN (SELECT z FROM u ORDER BY 1) AND w IN (3, 4)"
        " ORDER BY 6 * a, a + 5, 2"
    )
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        "SELECT round(x, $1), f(x) OVER (PARTITION BY $2) FROM t"
        " WHERE y IN (SELECT z FROM u ORDER BY 1) AND w IN ($3, $4)"
        " ORDER BY $5 * a, a + $6, 2",
        None,
        {"literal": 0, "number": 6},
    )


@pytest.mark.parametrize(
    "text",
    [
        "SELECT 'a\\'b\\'c' FROM t",
        "SELECT $fn$x$fn$ FROM t",
        "SELECT 'open FROM t",
        "SELECT $é$secret data$é$ FROM t",
    ],
    ids=["backslash", "tagged_dollar_quote", "unterminated", "non_ascii_tag"],
)
def test_a_quote_no_rule_reads_drops_the_text_as_literal(database, tmp_path, text):
    """Catches a text kept when a quote is left that no token reads, which can
    keep part of a value as SQL, as b in 'a\\'b\\'c'."""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (None, "literal", None)


def test_a_utility_or_hidden_statement_keeps_its_drop(database, tmp_path):
    """Catches masking a statement dropped for its kind or hidden from the
    role, which would write a utility statement's text."""
    rows = capture(
        database,
        tmp_path,
        [
            (1, "CREATE ROLE app PASSWORD 'secret'", 1.0),
            (2, "<insufficient privilege>", 1.0),
        ],
    )
    assert summary(rows[1]) == (None, "kind", None)
    assert summary(rows[2]) == (None, "hidden", None)


def test_a_quoted_identifier_keeps_its_digits_and_quotes(database, tmp_path):
    """Catches a quoted identifier read as a string or a number."""
    text = """SELECT "col 1", "it's", "a""b" FROM t1 WHERE c = 'v'"""
    rows = capture(database, tmp_path, [(1, text, 1.0)])
    assert summary(rows[1]) == (
        """SELECT "col 1", "it's", "a""b" FROM t1 WHERE c = $1""",
        None,
        {"literal": 1, "number": 0},
    )


# Longer than the budget alone, so it is never masked, and the run stays fast.
LONG = "SELECT 1" + " " * BUDGET


@pytest.mark.parametrize("time_column", ["total_exec_time", "total_time"])
def test_masking_takes_the_most_execution_time_first(database, tmp_path, time_column):
    """Catches masking in another order, or one that reads only the
    PostgreSQL 13 name of the time column."""
    rows = capture(
        database,
        tmp_path,
        [(1, LONG, 10.0), (2, "SELECT 2", 20.0)],
        time_column=time_column,
    )
    assert summary(rows[2]) == ("SELECT $1", None, {"literal": 0, "number": 1})
    assert summary(rows[1]) == (None, "number", None)


def test_a_statement_past_the_budget_keeps_its_drop(database, tmp_path):
    """Catches masking with no budget, which can run the statements query past
    the script's statement timeout and lose every statement."""
    rows = capture(database, tmp_path, [(1, LONG, 30.0), (2, "SELECT 'x'", 20.0)])
    assert summary(rows[1]) == (None, "number", None)
    assert summary(rows[2]) == (None, "literal", None)
