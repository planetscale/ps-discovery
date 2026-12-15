"""The statements section of neki_capture/neki_capture.sql masks literals.

CI runs no PostgreSQL server, so these tests read the script's text and
assert the SQL that gives each masking behavior. What the SQL does on a server
is checked by tests/integration/test_neki_capture.py, which needs a server:
run it on PostgreSQL 12 and 18 after a change to any SQL asserted here.
"""

import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "neki_capture" / "neki_capture.sql"


def statements_section():
    """The statements query, from its comment to its closing semicolon."""
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("-- Statement text is kept only for SELECT")
    end = text.index(") q;\n\\set attempted :attempted,statements") + len(") q;")
    return text[start:end]


def flat(text):
    return " ".join(text.split())


@pytest.mark.parametrize(
    "sql",
    [
        # A quoted identifier, an E string, a U& string, a B, X or N string, a
        # $$ string that may hold a lone $, a parameter, a word, a number with
        # its exponent, a run of spaces, a parenthesis or comma, other
        # punctuation, or one character.
        r"""'("(?:[^"]|"")*"|[Ee]''(?:[^''\\]|''''|\\.)*''|[Uu]&''(?:[^'']|'''')*''|"""
        r"""(?:[BbXxNn])?''(?:[^''\\]|'''')*''|\$\$(?:[^$]|\$(?!\$))*\$\$|\$[0-9]+|"""
        r"""[[:alpha:]_][\w$]*|[0-9]\w*(?:\.\w*)?(?:(?<=[eE])[+-]\w+)?|"""
        r"""\.[0-9]\w*(?:(?<=[eE])[+-]\w+)?|\s+|[(),]|[^\w\s"''$(),.]+|.)'""",
        r"""CASE WHEN x.m[1] ~ '^([EeBbXxNn]|[Uu]&)?''.*''$' OR x.m[1] ~ '^\$\$'
            THEN 'literal'""",
        "WHEN x.m[1] IN ('''', '\"', '$') THEN 'stray'",
        "regexp_matches(CASE WHEN f.masking THEN f.text END,",
        """max(sig.i * 2 + coalesce(sig.w = 'by' AND sig.prev IN ('order', 'group'),
                                    false)::int)
           FILTER (WHERE sig.tok = '(' OR sig.w IN ('by', 'select', 'from',
               'where', 'having', 'window', 'limit', 'offset', 'fetch', 'for',
               'union', 'intersect', 'except', 'returning', 'values', 'set', 'on',
               'using', 'into', 'with', 'rows', 'range', 'groups', 'over'))
           OVER (PARTITION BY sig.depth ORDER BY sig.i
                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) % 2 = 1 AS listed""",
        """max(sig.i * 2 + coalesce(sig.prev IN ('numeric', 'decimal', 'dec', 'varchar',
               'char', 'character', 'varying', 'bpchar', 'nchar', 'bit', 'varbit',
               'time', 'timetz', 'timestamp', 'timestamptz', 'interval', 'float'),
                                    false)::int)
           FILTER (WHERE sig.tok = '(')
           OVER (PARTITION BY sig.depth ORDER BY sig.i) % 2 = 1 AS modifier""",
        """AND ((ctx.listed AND ctx.prev IN ('by', ',')
                AND (ctx.next IS NULL OR ctx.next IN (',', ')', ';')
                     OR ctx.next ~ '^[a-z_]'))
            OR ctx.modifier)""",
        """tok.class IN ('literal', 'number') AND kept.i IS NULL AS mask
           FROM tok LEFT JOIN kept ON kept.i = tok.i""",
        """count(*) FILTER (WHERE marked.mask) OVER (ORDER BY marked.i) AS n,
           (SELECT coalesce(max(substr(p.tok, 2)::numeric), 0) FROM tok p
            WHERE p.class = 'param') AS base""",
        r"""THEN CASE WHEN before ~ '[\w$]$' THEN ' ' ELSE '' END || '$' || (base + n)""",
        "SELECT coalesce(bool_or(class = 'stray'), false) AS unsafe,",
        r"""regexp_replace(s.query, '("(?:[^"]|"")*"|[Ee]''(?:[^''\\]|''''|\\.)*''|"""
        r"""''(?:[^'']|'''')*''|\$\$(?:[^$]|\$(?!\$))*\$\$)|/\*(?:[^*]|\*+[^*/])*\*+/|"""
        r"""--[^\n]*', '\1', 'g')
            <> regexp_replace(regexp_replace(s.query, '/\*(?:[^*]|\*+[^*/])*\*+/', '',
                                             'g'),
                              '--[^\n]*', '', 'g') AS fused""",
        r"""WHEN b.fused OR t.text ~ '''|\$($|[^0-9])' THEN 'literal'""",
        """d.reason IN ('literal', 'number') AND NOT b.fused
           AND sum(length(t.text)) FILTER (WHERE d.reason IN ('literal', 'number'))
           OVER (ORDER BY coalesce(to_jsonb(s)->>'total_exec_time',
                                   to_jsonb(s)->>'total_time')::float8 DESC,
                          s.queryid) <= 1000000 AS masking""",
        """CASE WHEN NOT f.masking THEN f.reason WHEN m.unsafe THEN 'literal' END""",
        """'query', CASE WHEN fin.reason IS NULL THEN btrim(coalesce(m.text, f.text)) END""",
        """CASE WHEN fin.reason IS NULL AND m.literals + m.numbers > 0
           THEN jsonb_build_object('masked', jsonb_build_object(
               'literal', m.literals, 'number', m.numbers))""",
    ],
    ids=[
        "tokens",
        "string_is_literal",
        "lone_quote_is_stray",
        "budget_bounds_the_tokens",
        "order_or_group_by_list",
        "type_modifier",
        "kept_integer",
        "kept_by_join",
        "one_numbering_after_highest_parameter",
        "space_after_a_word",
        "stray_is_unsafe",
        "comment_marker_inside_quotes",
        "any_dollar_but_a_parameter",
        "budget_by_execution_time",
        "drop_reason",
        "clean_text_kept",
        "masked_field",
    ],
)
def test_the_statements_query_holds_the_masking_sql(sql):
    """Catches a change to the SQL that masks a statement's literals, made
    without the live tests that check what it does."""
    assert flat(sql) in flat(statements_section())


def test_the_statements_query_parses():
    """Catches a syntax error, which gets the whole statements section refused
    on a live server while every text assertion passes."""
    parser = pytest.importorskip("pglast.parser")
    sql = re.sub(r":pgss\.", "public.", statements_section())

    try:
        parser.parse_sql(sql)
    except parser.ParseError as error:
        pytest.fail(f"the statements query does not parse: {error}")
