"""Tests for SQL literal redaction."""

import pytest

from planetscale_discovery.common.sanitize import (
    FALLBACK_PLACEHOLDER,
    mask_secret_settings,
    redact_sql,
    statement_kind,
)


class TestRedactSql:
    @pytest.mark.parametrize(
        "sql,expected",
        [
            (
                "UPDATE t SET x=1 WHERE email = 'alice@example.com'",
                "UPDATE t SET x=$1 WHERE email = $2",
            ),
            # A -- inside a literal is not a comment.
            (
                "UPDATE t SET x=1 WHERE email = 'alice--bob@example.com'",
                "UPDATE t SET x=$1 WHERE email = $2",
            ),
            (
                "SELECT * FROM t WHERE note = 'has -- dashes' AND id = 5",
                "SELECT * FROM t WHERE note = $1 AND id = $2",
            ),
            (
                "SELECT 1 WHERE s = 'a/*b' AND t = 'c*/d'",
                "SELECT $1 WHERE s = $2 AND t = $3",
            ),
            # '' is an escaped quote, not the end of the literal.
            ("SELECT * FROM t WHERE s = 'it''s ok'", "SELECT * FROM t WHERE s = $1"),
            ("-- note\nSELECT 1", "SELECT $1"),
            ("SELECT /* hi */ 1 FROM t", "SELECT $1 FROM t"),
            # A credential is a string literal like any other.
            ("CREATE ROLE app PASSWORD 'hunter2'", "CREATE ROLE app PASSWORD $1"),
        ],
    )
    def test_literals_become_placeholders(self, sql, expected):
        assert redact_sql(sql) == expected

    def test_output_is_valid_postgres(self):
        """? is not a PostgreSQL placeholder, so redacted text must use $N."""
        parser = pytest.importorskip("pglast.parser")
        for sql in (
            "SELECT a FROM t ORDER BY 1",
            "SELECT * FROM t WHERE b = 'x'",
            "SELECT 'lit' FROM t",
            "INSERT INTO t (a, b) VALUES ('x', 2)",
        ):
            parser.parse_sql(redact_sql(sql))

    def test_existing_placeholders_are_not_reused(self):
        """Server-normalized text already uses $1; ours continue after it."""
        out = redact_sql("SELECT * FROM t WHERE a = $1 AND b = 'x'")
        assert out == "SELECT * FROM t WHERE a = $1 AND b = $2"

    def test_server_normalized_text_is_unchanged(self):
        sql = "SELECT * FROM orders WHERE tenant_id = $1 AND status = $2"
        assert redact_sql(sql) == sql

    def test_identifiers_and_structure_survive(self):
        out = redact_sql("SELECT id FROM public.orders JOIN t ON t.id = orders.id")
        assert "public.orders" in out
        assert "JOIN" in out

    @pytest.mark.parametrize("sql", ["", "   ", None])
    def test_empty_input_returns_none(self, sql):
        assert redact_sql(sql) is None

    def test_no_input_literal_survives_a_corpus(self):
        secret = "sup3rsecret-value"
        for template in (
            "SELECT * FROM t WHERE a = '{v}'",
            "INSERT INTO t (a) VALUES ('{v}')",
            "UPDATE t SET a = '{v}' WHERE b = 1",
            "DELETE FROM t WHERE a = '{v}'",
            "CREATE ROLE r PASSWORD '{v}'",
            "SELECT * FROM t WHERE a = '{v}' -- trailing",
            "CREATE ROLE r PASSWORD $${v}$$",
            "DO $$ BEGIN UPDATE t SET a = '{v}'; END $$",
        ):
            assert secret not in (redact_sql(template.format(v=secret)) or "")

    def test_dollar_quoted_password_is_redacted(self):
        assert "hunter2" not in redact_sql("CREATE ROLE app PASSWORD $$hunter2$$")

    def test_dollar_quoted_function_body_is_redacted(self):
        out = redact_sql("DO $$ BEGIN UPDATE t SET a='x'; END $$")
        assert "'x'" not in out
        assert "END" not in out

    def test_unparseable_input_fails_closed(self, monkeypatch):
        """Returning the input on failure would defeat the point."""
        import planetscale_discovery.common.sanitize as module

        def boom(*args, **kwargs):
            raise RuntimeError("tokenizer exploded")

        monkeypatch.setattr(module.lexer, "tokenize", boom)
        assert redact_sql("SELECT 'secret'") == FALLBACK_PLACEHOLDER

    @pytest.mark.parametrize(
        "sql,expected",
        [
            ("SELECT * FROM t WHERE a = 'secret", "SELECT * FROM t WHERE a = $1"),
            (
                "SELECT * FROM t WHERE a = 'x' AND b = 'sec ret",
                "SELECT * FROM t WHERE a = $1 AND b = $2",
            ),
            ("SELECT * FROM t WHERE a IN ('it''s", "SELECT * FROM t WHERE a IN ($1$2"),
            ("SELECT 1 /* user 'secret' id=42", "SELECT $1"),
            ("SELECT 1/*secret", "SELECT $1"),
        ],
    )
    def test_text_cut_inside_a_literal_or_comment_is_dropped(self, sql, expected):
        assert redact_sql(sql) == expected

    def test_division_by_a_star_is_not_a_comment(self):
        assert redact_sql("SELECT a / 2 * 3 FROM t") == "SELECT a / $1 * $2 FROM t"

    def test_statement_over_the_sqlparse_token_limit_keeps_its_shape(self):
        rows = ", ".join(f"({i}, 'secret-{i}')" for i in range(3000))
        out = redact_sql(f"INSERT INTO t (a, b) VALUES {rows}")
        assert out.startswith("INSERT INTO t (a, b) VALUES ($1, $2), ($3, $4)")
        assert out.endswith("($5999, $6000)")
        assert "secret" not in out


class TestNumbersTheLexerReadsAsNames:
    """sqlparse reads 1_000_000, 0b101 and 0o17 as names, so they passed
    through verbatim."""

    @pytest.mark.parametrize("number", ["1_000_000", "0b101", "0o17", "0x_1f"])
    def test_a_postgresql_16_number_is_redacted(self, number):
        assert redact_sql(f"UPDATE t SET b = {number} WHERE id = 5") == (
            "UPDATE t SET b = $1 WHERE id = $2"
        )

    def test_a_number_split_into_several_tokens_is_one_placeholder(self):
        assert redact_sql("SELECT 1_000.000_1, x1_0 FROM t1") == (
            "SELECT $1, x1_0 FROM t1"
        )


class TestDollarQuotesInsideOtherText:
    """A $$ inside a string or a comment paired with a later one, and the text
    after the pair was read as code."""

    @pytest.mark.parametrize(
        "sql, redacted",
        [
            ("SELECT 'x $$ y' /* c $$ d */ , 'SECOND SECRET'", "SELECT $1 , $2"),
            ("SELECT E'it\\'s $$' , 'SECOND SECRET' /* $$ */", "SELECT $1 , $2"),
            ("SELECT \"$$col\", 'SECOND SECRET' /* $$ */", 'SELECT "$$col", $1'),
            ("SELECT 1 -- $$\n, 'SECOND SECRET' -- $$", "SELECT $1 , $2"),
        ],
        ids=["string-and-comment", "escape-string", "identifier", "line-comment"],
    )
    def test_a_later_string_is_still_redacted(self, sql, redacted):
        assert redact_sql(sql) == redacted

    def test_a_dollar_sign_inside_an_identifier_opens_nothing(self):
        assert redact_sql("SELECT a$$b, 'secret' FROM t$$") == (
            "SELECT a$$b, $1 FROM t$$"
        )


class TestQuotedIdentifiersSurvive:
    """A double-quoted identifier is a name, not data."""

    @pytest.mark.parametrize(
        "sql",
        [
            'SELECT "public"."orders" FROM x',
            'SELECT d.datname as "Name" FROM pg_database d',
            'SELECT "od--d" FROM t',
            'SELECT $1 FROM ONLY "public"."t" x WHERE "c" OPERATOR(pg_catalog.=) $2',
        ],
    )
    def test_quoted_identifiers_are_preserved(self, sql):
        out = redact_sql(sql)
        for quoted in [w for w in sql.split() if w.startswith('"')]:
            assert quoted.rstrip(",") in out, f"{quoted} was redacted: {out}"

    def test_a_literal_beside_a_quoted_identifier_is_still_redacted(self):
        out = redact_sql('SELECT "col" FROM t WHERE "col" = \'secret\'')
        assert '"col"' in out
        assert "secret" not in out


class TestStatementKind:
    @pytest.mark.parametrize(
        "sql,kind",
        [
            ("SELECT 1", "SELECT"),
            ("UPDATE t SET a = 1", "UPDATE"),
            ("INSERT INTO t VALUES (1)", "INSERT"),
            ("DELETE FROM t", "DELETE"),
            ("CREATE INDEX i ON t (a)", "CREATE"),
            ("-- note\n/* more */ select 1", "SELECT"),
            ("WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x", "INSERT"),
            ("WITH RECURSIVE x AS (SELECT 1) SELECT * FROM x", "SELECT"),
            ("WITH x AS (SELECT 1); UPDATE t SET a = 1", "UNKNOWN"),
            ("(SELECT 1) UNION (SELECT 2)", "UNKNOWN"),
        ],
    )
    def test_leading_keyword(self, sql, kind):
        assert statement_kind(sql) == kind

    @pytest.mark.parametrize("sql", ["", "   ", None])
    def test_no_input(self, sql):
        assert statement_kind(sql) is None

    def test_statement_over_the_sqlparse_token_limit(self):
        rows = ", ".join(f"(${i})" for i in range(1, 6000))
        assert statement_kind(f"INSERT INTO t (a) VALUES {rows}") == "INSERT"


class TestMySQLDigestRowsMarker:
    """MySQL marks a multi-row INSERT in a digest with a comment."""

    def test_the_marker_is_kept(self):
        """Catches a multi-row INSERT read as a single-row one."""
        assert (
            redact_sql("INSERT INTO `t` VALUES (...) /* , ... */")
            == "INSERT INTO `t` VALUES (...) /* , ... */"
        )

    def test_any_other_comment_is_still_dropped(self):
        assert redact_sql("SELECT a /* user=bob */ FROM t") == "SELECT a FROM t"

    def test_a_comment_like_the_marker_with_a_value_is_dropped(self):
        assert redact_sql("SELECT a /* , 'x' */ FROM t") == "SELECT a FROM t"


class TestMaskSecretSettings:
    @pytest.mark.parametrize(
        "name",
        [
            "primary_conninfo",
            "ssl_passphrase_command",
            "ssl_key_file",
            "krb_server_keyfile",
            "myext.admin_password",
            "myext.client_secret",
            "myext.api_token",
            "MyExt.API_Token",
        ],
    )
    def test_a_string_setting_named_for_a_secret_is_masked(self, name):
        """Catches a word dropped from the names that are masked, or a name
        matched only in lower case."""
        row = {"name": name, "vartype": "string", "setting": "s3cret"}

        assert mask_secret_settings([row]) == [
            {"name": name, "vartype": "string", "setting": "[masked]"}
        ]

    def test_every_value_column_is_masked_and_an_empty_one_stays_empty(self):
        """Catches boot_val or reset_val printing the secret, or an empty
        value shown as masked, which would read as a setting that is set."""
        row = {
            "name": "ssl_passphrase_command",
            "vartype": "string",
            "setting": "echo pass-s3cret",
            "boot_val": "",
            "reset_val": "echo pass-s3cret",
            "source": "command line",
        }
        file_row = {
            "name": "ssl_key_file",
            "vartype": "string",
            "setting": "server.key",
            "boot_val": "server.key",
            "reset_val": "server.key",
            "source": "default",
        }

        assert mask_secret_settings([row, file_row]) == [
            {
                "name": "ssl_passphrase_command",
                "vartype": "string",
                "setting": "[masked]",
                "boot_val": "",
                "reset_val": "[masked]",
                "source": "command line",
            },
            {
                "name": "ssl_key_file",
                "vartype": "string",
                "setting": "[masked]",
                "boot_val": "[masked]",
                "reset_val": "[masked]",
                "source": "default",
            },
        ]

    @pytest.mark.parametrize(
        "name,vartype,setting",
        [
            ("password_encryption", "enum", "scram-sha-256"),
            ("ssl_passphrase_command_supports_reload", "bool", "off"),
            ("max_index_keys", "integer", "32"),
            ("myext.token_ratio", "real", "0.5"),
        ],
    )
    def test_a_setting_that_is_not_a_string_stays_readable(
        self, name, vartype, setting
    ):
        """Catches the type check dropped, which hides password_encryption."""
        row = {"name": name, "vartype": vartype, "setting": setting}

        assert mask_secret_settings([row]) == [
            {"name": name, "vartype": vartype, "setting": setting}
        ]

    def test_a_string_setting_with_another_name_stays_readable(self):
        """Catches a name pattern that masks every string setting."""
        row = {"name": "archive_command", "vartype": "string", "setting": "wal-g"}

        assert mask_secret_settings([row]) == [
            {"name": "archive_command", "vartype": "string", "setting": "wal-g"}
        ]

    def test_a_row_without_a_vartype_is_masked_by_its_name(self):
        """Catches a query that leaves out vartype printing the secret."""
        rows = [
            {"name": "primary_conninfo", "setting": "password=s3cret"},
            {"name": "max_connections", "setting": "100"},
        ]

        assert mask_secret_settings(rows) == [
            {"name": "primary_conninfo", "setting": "[masked]"},
            {"name": "max_connections", "setting": "100"},
        ]
