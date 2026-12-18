"""
Unit tests for MySQLDiscovery orchestrator — SSL handling and
analysis-gap extraction.
"""

import logging
import pytest
import socket
from ssl import CERT_NONE, SSLSocket
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from planetscale_discovery.database.mysql_discovery import MySQLDiscovery


@pytest.fixture
def base_params():
    return {
        "host": "db.example.com",
        "port": 3306,
        "user": "ps",
        "password": "secret",
        "database": "app",
    }


class TestSSLHandling:
    """Verify ssl_mode is mapped to PyMySQL params correctly."""

    def _capture_connect_params(self, params):
        captured = {}

        def fake_connect(**kwargs):
            captured.update(kwargs)
            conn = MagicMock()
            conn._sock = MagicMock(spec=SSLSocket)
            cursor = MagicMock()
            cursor.fetchone.return_value = ("8.0.34", "ps@%", "app")
            conn.cursor.return_value = cursor
            return conn

        fake_pymysql = MagicMock()
        fake_pymysql.connect.side_effect = fake_connect

        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            discovery = MySQLDiscovery(params)
            assert discovery.connect() is True
        return captured

    def test_a_statement_prefix_marks_the_connect_statement(self, base_params):
        """Catches the prefix a slow log reader filters on left off."""
        cursor = MagicMock()
        cursor.fetchone.return_value = ("8.0.34", "ps@%", "app")
        fake_pymysql = MagicMock()
        fake_pymysql.connect.return_value.cursor.return_value = cursor
        params = {**base_params, "statement_prefix": "/* ps-discovery */ "}
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            assert MySQLDiscovery(params).connect() is True
        assert [c.args for c in cursor.execute.call_args_list] == [
            ("/* ps-discovery */ SET SESSION information_schema_stats_expiry = 0",),
            ("/* ps-discovery */ SELECT VERSION(), CURRENT_USER(), DATABASE()",),
        ]
        assert "statement_prefix" not in fake_pymysql.connect.call_args.kwargs

    def test_ssl_disabled_sets_ssl_disabled(self, base_params):
        base_params["ssl_mode"] = "disabled"
        captured = self._capture_connect_params(base_params)
        assert captured.get("ssl_disabled") is True
        assert "ssl" not in captured

    def test_ssl_empty_defaults_to_disabled(self, base_params):
        # No ssl_mode at all
        captured = self._capture_connect_params(base_params)
        assert captured.get("ssl_disabled") is True

    def _pymysql_connection(self, params):
        """What PyMySQL itself makes of the params, with no server.

        Asserting on the params alone passed while ``required`` connected
        without TLS: PyMySQL ignores an empty ssl dict.
        """
        pymysql = pytest.importorskip("pymysql")
        captured = self._capture_connect_params(params)
        return pymysql.connections.Connection(defer_connect=True, **captured)

    def test_ssl_required_requires_tls_without_verification(self, base_params):
        # Catches ssl={}, which PyMySQL ignores, so the connection was plaintext.
        base_params["ssl_mode"] = "required"
        conn = self._pymysql_connection(base_params)
        assert conn.ssl is True
        assert conn._ssl_required is True
        assert conn.ctx.verify_mode == CERT_NONE
        assert conn.ctx.check_hostname is False

    def test_ssl_preferred_tries_tls_and_may_fall_back(self, base_params):
        # Catches a preferred mode that never tries TLS, or that refuses a
        # server with no TLS, which is the behavior of required.
        base_params["ssl_mode"] = "preferred"
        conn = self._pymysql_connection(base_params)
        assert conn.ssl is True
        assert conn._ssl_required is False
        assert conn.ctx.verify_mode == CERT_NONE

    def _connect_without_tls(self, params):
        """connect() when PyMySQL returns a connection without TLS. PyMySQL
        before 1.2.0 can do that even with an ssl dict."""
        conn = MagicMock()
        conn._sock = MagicMock(spec=socket.socket)
        conn.cursor.return_value.fetchone.return_value = ("8.0.34", "ps@%", "app")
        fake_pymysql = MagicMock()
        fake_pymysql.connect.return_value = conn
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            discovery = MySQLDiscovery(params)
            return discovery.connect(), discovery, conn

    # A literal list, not the production constant: narrowing the constant must
    # fail this test, not shrink it.
    # MySQL's spellings too, so the check must read the normalised mode.
    @pytest.mark.parametrize(
        "mode",
        ["required", "verify-ca", "verify-identity", "REQUIRED", "VERIFY_IDENTITY"],
    )
    def test_mode_that_requires_tls_refuses_a_plaintext_connection(
        self, base_params, mode
    ):
        # Catches an old PyMySQL that drops TLS without an error.
        base_params["ssl_mode"] = mode
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        connected, discovery, conn = self._connect_without_tls(base_params)
        assert connected is False
        assert discovery.connection is None
        conn.close.assert_called_once()

    def test_preferred_accepts_a_plaintext_connection(self, base_params):
        base_params["ssl_mode"] = "preferred"
        connected, discovery, conn = self._connect_without_tls(base_params)
        assert connected is True
        assert discovery.connection is conn

    @pytest.mark.parametrize("mode", [None, "disabled"])
    def test_a_mode_without_tls_accepts_a_plaintext_connection(self, base_params, mode):
        # Catches a socket check that reaches past the modes that require TLS.
        # The other tests of these modes always hand back a TLS socket.
        if mode is not None:
            base_params["ssl_mode"] = mode
        connected, discovery, conn = self._connect_without_tls(base_params)
        assert connected is True
        assert discovery.connection is conn

    @pytest.mark.parametrize(
        "version, mode, warned",
        [
            ((1, 1, 2, "final"), "required", True),
            ((1, 1, 2, "final"), "preferred", True),
            ((1, 1, 2, "final"), "disabled", False),
            ((1, 2, 0, "final"), "required", False),
        ],
    )
    def test_an_old_pymysql_is_named_when_tls_matters(
        self, base_params, caplog, version, mode, warned
    ):
        # The floor constrains a fresh install only. An old install still runs.
        base_params["ssl_mode"] = mode
        fake_pymysql = MagicMock()
        fake_pymysql.VERSION = version
        conn = fake_pymysql.connect.return_value
        conn._sock = MagicMock(spec=SSLSocket)
        conn.cursor.return_value.fetchone.return_value = ("8.0.34", "ps@%", "app")
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            MySQLDiscovery(base_params).connect()
        assert ("older than 1.2.0" in caplog.text) is warned

    def test_verify_ca_requires_ssl_ca(self, base_params):
        base_params["ssl_mode"] = "verify-ca"
        # No ssl_ca provided — connection should fail
        fake_pymysql = MagicMock()
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            discovery = MySQLDiscovery(base_params)
            assert discovery.connect() is False
        # And pymysql.connect should not have been called
        fake_pymysql.connect.assert_not_called()

    def test_verify_identity_requires_ssl_ca(self, base_params):
        base_params["ssl_mode"] = "verify-identity"
        fake_pymysql = MagicMock()
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            discovery = MySQLDiscovery(base_params)
            assert discovery.connect() is False
        fake_pymysql.connect.assert_not_called()

    def test_verify_ca_with_ssl_ca_sets_ssl_dict(self, base_params):
        base_params["ssl_mode"] = "verify-ca"
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        captured = self._capture_connect_params(base_params)
        ssl = captured.get("ssl")
        assert ssl["ca"] == "/etc/ssl/ca.pem"
        assert ssl["check_hostname"] is False
        assert "cert" not in ssl
        assert "key" not in ssl

    def test_verify_identity_sets_check_hostname(self, base_params):
        base_params["ssl_mode"] = "verify-identity"
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        captured = self._capture_connect_params(base_params)
        ssl = captured.get("ssl")
        assert ssl["ca"] == "/etc/ssl/ca.pem"
        assert ssl["check_hostname"] is True

    def test_mutual_tls_includes_cert_and_key(self, base_params):
        base_params["ssl_mode"] = "verify-identity"
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        base_params["ssl_cert"] = "/etc/ssl/client.pem"
        base_params["ssl_key"] = "/etc/ssl/client.key"
        captured = self._capture_connect_params(base_params)
        ssl = captured.get("ssl")
        assert ssl["cert"] == "/etc/ssl/client.pem"
        assert ssl["key"] == "/etc/ssl/client.key"

    @pytest.mark.parametrize(
        "mode",
        ["garbage", "require", "verify-full", "VERIFY_FULL", "required ", True, False],
    )
    def test_an_unknown_ssl_mode_is_refused_before_connecting(
        self, base_params, mode, caplog
    ):
        """Catches an unrecognised mode, often a misspelt strict one, being
        downgraded to a connection without TLS."""
        base_params["ssl_mode"] = mode
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        fake_pymysql = MagicMock()
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            assert MySQLDiscovery(base_params).connect() is False
        fake_pymysql.connect.assert_not_called()
        assert (
            "Use one of: disabled, preferred, required, verify-ca, verify-identity"
            in caplog.text
        )

    @pytest.mark.parametrize(
        "mode, check_hostname",
        [("VERIFY_IDENTITY", True), ("Verify-Identity", True), ("VERIFY_CA", False)],
    )
    def test_mysql_spellings_of_a_strict_mode_keep_it_strict(
        self, base_params, mode, check_hostname
    ):
        """Catches MySQL's own spelling of a strict mode being refused or
        weakened instead of read as the mode it names."""
        base_params["ssl_mode"] = mode
        base_params["ssl_ca"] = "/etc/ssl/ca.pem"
        ssl = self._capture_connect_params(base_params).get("ssl")
        assert ssl["ca"] == "/etc/ssl/ca.pem"
        assert ssl["check_hostname"] is check_hostname

    def test_mysql_spelling_of_required_requires_tls(self, base_params):
        """Catches REQUIRED being read as anything weaker than required."""
        base_params["ssl_mode"] = "REQUIRED"
        captured = self._capture_connect_params(base_params)
        assert captured.get("ssl") == {"check_hostname": False, "verify_mode": False}
        assert "ssl_disabled" not in captured


class TestUnknownSslModeFromEachSource:
    """A misspelt strict mode never reaches PyMySQL, wherever it was set."""

    def _discover(self, config):
        from planetscale_discovery.database.mysql_discovery import (
            MySQLDiscoveryTool,
        )

        fake_pymysql = MagicMock()
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            with pytest.raises(ConnectionError):
                MySQLDiscoveryTool(config).discover()
        return fake_pymysql

    def test_the_yaml_key(self, tmp_path, monkeypatch):
        """Catches ssl_mode from the config file reaching the driver."""
        from planetscale_discovery.config.config_manager import ConfigManager

        monkeypatch.delenv("MYSQL_SSL_MODE", raising=False)
        path = tmp_path / "config.yaml"
        path.write_text("engine: mysql\nmysql:\n  host: db\n  ssl_mode: require\n")
        config = ConfigManager(str(path)).load_config(validate=False)
        assert config.mysql.ssl_mode == "require"
        self._discover(config).connect.assert_not_called()

    def test_mysql_ssl_mode(self, tmp_path, monkeypatch):
        """Catches MYSQL_SSL_MODE reaching the driver."""
        from planetscale_discovery.config.config_manager import ConfigManager

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("MYSQL_SSL_MODE", "verify-full")
        config = ConfigManager(None).load_config(validate=False)
        assert config.mysql.ssl_mode == "verify-full"
        self._discover(config).connect.assert_not_called()

    def test_the_ssl_mode_flag(self, tmp_path, monkeypatch):
        """Catches --ssl-mode reaching the driver."""
        from planetscale_discovery.cli import main

        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("MYSQL_SSL_MODE", raising=False)
        fake_pymysql = MagicMock()
        argv = [
            "ps-discovery",
            "database",
            "--engine",
            "mysql",
            "--host",
            "db",
            "--ssl-mode",
            "VERIFY-FULL",
        ]
        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            with patch("sys.argv", argv):
                with pytest.raises(SystemExit):
                    main()
        fake_pymysql.connect.assert_not_called()


class TestScanForErrors:
    """Verify _scan_for_errors catches partial failures."""

    @pytest.fixture
    def discovery(self, base_params):
        return MySQLDiscovery(base_params)

    def test_catches_error_without_status_field(self, discovery):
        discovery._extract_analysis_gaps(
            "security", {"ssl_status": {"error": "permission denied"}}
        )
        assert len(discovery.results["analysis_gaps"]) == 1
        gap = discovery.results["analysis_gaps"][0]
        assert gap["module"] == "security"
        assert gap["type"] == "analysis_error"
        assert "ssl_status" in gap["description"]
        assert gap["error_message"] == "permission denied"

    def test_catches_error_with_note(self, discovery):
        discovery._extract_analysis_gaps(
            "security",
            {
                "user_summary": {
                    "error": "denied",
                    "note": "mysql.user may not be accessible",
                }
            },
        )
        assert len(discovery.results["analysis_gaps"]) == 1
        assert discovery.results["analysis_gaps"][0]["error_message"] == "denied"

    def test_recurses_into_lists(self, discovery):
        discovery._extract_analysis_gaps(
            "performance",
            {
                "snapshots": [
                    {"value": 1},
                    {"error": "second snapshot failed"},
                ]
            },
        )
        assert len(discovery.results["analysis_gaps"]) == 1
        gap = discovery.results["analysis_gaps"][0]
        assert "snapshots[1]" in gap["description"]

    def test_does_not_recurse_into_error_subtree(self, discovery):
        # A nested error inside an error subtree would have produced two
        # gaps under the old recurse-everywhere behavior; we want just one.
        discovery._extract_analysis_gaps(
            "config",
            {
                "settings": {
                    "error": "outer",
                    "inner": {"error": "should not show up"},
                }
            },
        )
        assert len(discovery.results["analysis_gaps"]) == 1
        assert discovery.results["analysis_gaps"][0]["error_message"] == "outer"

    def test_a_coded_error_names_its_path_as_the_section(self, discovery):
        """Catches the gap of a failed query that an analyzer reported in its
        results without the code and section."""
        discovery._extract_analysis_gaps(
            "security",
            {
                "ssl_status": {"error": "denied", "code": "query_failed"},
                "grant_summary": {"error": "parse failed"},
            },
        )

        gaps = discovery.results["analysis_gaps"]
        assert [(g.get("code"), g.get("section")) for g in gaps] == [
            ("query_failed", "ssl_status"),
            (None, None),
        ]
        assert "code" not in gaps[1] and "section" not in gaps[1]

    def test_no_gaps_when_no_errors(self, discovery):
        discovery._extract_analysis_gaps(
            "schema", {"tables": [{"name": "users"}, {"name": "orders"}]}
        )
        assert discovery.results["analysis_gaps"] == []


class TestCollectAnalyzerIssues:
    """Analyzer-recorded errors must reach the report.

    An analyzer that loses a whole section returns an empty list, so without
    this the report can't tell "query rejected" from "nothing to report".
    """

    @pytest.fixture
    def discovery(self, base_params):
        return MySQLDiscovery(base_params)

    def test_analyzer_errors_become_gaps(self, discovery):
        analyzer = SimpleNamespace(
            errors=[
                {
                    "message": "Query execution failed: SELECT generation_expression",
                    "exception": "Unknown column 'generation_expression'",
                    "exception_type": "ProgrammingError",
                }
            ],
            warnings=[],
        )

        discovery._collect_analyzer_issues("schema", analyzer)

        assert len(discovery.results["analysis_gaps"]) == 1
        gap = discovery.results["analysis_gaps"][0]
        assert gap["module"] == "schema"
        assert gap["type"] == "analysis_error"
        assert gap["severity"] == "medium"
        assert "generation_expression" in gap["error_message"]

    def test_analyzer_warnings_become_low_severity_gaps(self, discovery):
        analyzer = SimpleNamespace(
            errors=[],
            warnings=[{"message": "Could not check whether `restricted` has tables"}],
        )

        discovery._collect_analyzer_issues("schema", analyzer)

        gap = discovery.results["analysis_gaps"][0]
        assert gap["type"] == "analysis_warning"
        assert gap["severity"] == "low"

    def test_clean_analyzer_produces_no_gaps(self, discovery):
        discovery._collect_analyzer_issues(
            "schema", SimpleNamespace(errors=[], warnings=[])
        )
        assert discovery.results["analysis_gaps"] == []

    def test_a_failed_query_gap_carries_its_code_and_section(self, discovery):
        """Catches a reader left to parse the SQL in the message to find the
        section that a failed query left empty."""
        analyzer = SimpleNamespace(
            errors=[
                {
                    "message": "Query execution failed: SELECT trigger_name ...",
                    "exception": "SELECT command denied to user",
                    "code": "query_failed",
                    "section": "trigger_analysis",
                },
                {
                    "message": "Failed to get routine parameters: denied",
                    "exception": "denied",
                    "code": "query_failed",
                    "section": "routine_analysis",
                },
                {"message": "Failed to get version info: bad version string"},
            ],
            warnings=[
                {
                    "message": "SSL status unavailable: denied",
                    "code": "query_failed",
                    "section": "ssl_status",
                },
                {"message": "Processlist shows 3 of 40 connected threads"},
            ],
        )

        discovery._collect_analyzer_issues("schema", analyzer)

        gaps = discovery.results["analysis_gaps"]
        assert [(g.get("code"), g.get("section")) for g in gaps] == [
            ("query_failed", "trigger_analysis"),
            ("query_failed", "routine_analysis"),
            (None, None),
            ("query_failed", "ssl_status"),
            (None, None),
        ]
        assert "code" not in gaps[2] and "section" not in gaps[2]
        assert "code" not in gaps[4] and "section" not in gaps[4]
        assert gaps[0]["description"] == (
            "Query execution failed: SELECT trigger_name ..."
        )


class TestDatabaseScope:
    """mysql.database limits schema discovery to that one database.

    These run the real schema and feature analyzers and record every statement
    they send, so a query that ignores the setting is caught wherever it lives.
    """

    def _run(self, params):
        executed = []
        cursor = MagicMock()
        cursor.execute.side_effect = lambda query, args=None: executed.append(
            (" ".join(query.split()), args)
        )
        connection = MagicMock()
        connection.cursor.return_value = cursor

        discovery = MySQLDiscovery(params)
        discovery.connection = connection
        discovery.run_analysis(["schema", "features"])
        return executed

    def test_configured_database_is_the_only_one_queried(self, base_params):
        # Before the fix, every non-system database on the server was scanned.
        executed = self._run(base_params)

        assert not any(q.startswith("SHOW DATABASES") for q, _ in executed)
        info_schema = [(q, a) for q, a in executed if "information_schema." in q]
        assert info_schema
        for query, args in info_schema:
            assert args == ("app",), query
            assert "NOT IN" not in query, query
            # Fails on a second %s or a stray % (LIKE 'x%') in a bound query.
            query % ("'app'",)

    def test_empty_database_covers_every_non_system_database(self, base_params):
        executed = self._run({**base_params, "database": ""})

        assert any(q.startswith("SHOW DATABASES") for q, _ in executed)
        # The TRIGGER privilege check reads the user's grants, not a database.
        assert any("information_schema.user_privileges" in q for q, _ in executed)
        info_schema = [
            (q, a)
            for q, a in executed
            if "information_schema." in q
            and "information_schema.user_privileges" not in q
        ]
        assert info_schema
        for query, args in info_schema:
            assert args is None, query
            assert "NOT IN ('" in query, query


class TestFreshStatistics:
    """information_schema reads table statistics from the storage engine.

    MySQL 8.0 and later cache TABLE_ROWS, DATA_LENGTH and INDEX_LENGTH for up
    to a day by default. On MySQL 8.4, a table loaded with 5,003 rows read 33
    from the cache, and 5,003 after the SET below.
    """

    # The literal text, not the production constant, so a changed value or
    # scope fails here. Only a live server can show the effect of the setting.
    SET_SQL = "SET SESSION information_schema_stats_expiry = 0"

    def _run(self, base_params, version, refuse_set=False):
        """Connect with a fake PyMySQL and run the schema analysis.

        Returns whether connect() succeeded, the results, and every statement
        sent, in order. With refuse_set, the server refuses any SET, as MySQL
        5.7 and MariaDB refuse this variable.
        """
        executed = []

        def execute(query, args=None):
            sql = " ".join(query.split())
            executed.append(sql)
            if refuse_set and sql.upper().startswith("SET "):
                raise Exception(
                    '(1193, "Unknown system variable '
                    "'information_schema_stats_expiry'\")"
                )

        cursor = MagicMock()
        cursor.execute.side_effect = execute
        cursor.fetchone.return_value = (version, "ps@%", "app")
        cursor.fetchall.return_value = []
        conn = MagicMock()
        conn.cursor.return_value = cursor
        fake_pymysql = MagicMock()
        fake_pymysql.connect.return_value = conn

        with patch.dict("sys.modules", {"pymysql": fake_pymysql}):
            discovery = MySQLDiscovery(base_params)
            connected = discovery.connect()
        results = discovery.run_analysis(["schema"]) if connected else None
        return connected, results, executed

    def test_the_session_sets_the_cache_expiry_to_zero_before_any_read(
        self, base_params
    ):
        """Catches row counts and sizes read from a cache up to a day old."""
        connected, _, executed = self._run(base_params, "8.4.3")

        assert connected is True
        assert self.SET_SQL in executed
        first_read = next(
            i for i, sql in enumerate(executed) if "information_schema." in sql
        )
        assert executed.index(self.SET_SQL) < first_read

    @pytest.fixture
    def module_log(self, caplog, monkeypatch):
        """Every record from mysql_discovery, after any earlier test.

        setup_logging() turns off propagation at the planetscale_discovery
        logger, so once a test has run main(), the root handler that caplog
        reads gets nothing. Its handler goes on the module's logger instead,
        with propagation off there too, so a record is not seen twice.
        """
        name = "planetscale_discovery.database.mysql_discovery"
        logger = logging.getLogger(name)
        caplog.set_level(logging.DEBUG, logger=name)
        monkeypatch.setattr(logger, "propagate", False)
        logger.addHandler(caplog.handler)
        yield caplog
        logger.removeHandler(caplog.handler)

    def test_a_refused_set_neither_stops_discovery_nor_records_a_gap(
        self, base_params, module_log
    ):
        """Catches MySQL 5.7 or MariaDB failing discovery, or reporting a gap,
        for a cache they do not have."""
        _, accepted, _ = self._run(base_params, "8.4.3")
        connected, refused, executed = self._run(
            base_params, "5.7.44-log", refuse_set=True
        )

        assert connected is True
        # The statements after the SET still ran.
        assert refused["connection_info"]["version_string"] == "5.7.44-log"
        assert any("information_schema.tables" in sql for sql in executed)
        assert refused["analysis_gaps"] == accepted["analysis_gaps"]
        levels = [
            r.levelno
            for r in module_log.records
            if "information_schema_stats_expiry" in r.getMessage()
        ]
        assert levels == [logging.DEBUG]
