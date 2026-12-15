"""
Tests for Database Discovery Tool
"""

import pytest
from unittest.mock import MagicMock, patch, Mock
from planetscale_discovery.database.discovery import (
    DatabaseDiscoveryTool,
    PostgreSQLDiscovery,
)
from planetscale_discovery.config.config_manager import DiscoveryConfig, DatabaseConfig


class TestDatabaseDiscoveryTool:
    """Tests for DatabaseDiscoveryTool wrapper"""

    def test_instantiation(self):
        """Test tool can be instantiated"""
        config = DiscoveryConfig()
        tool = DatabaseDiscoveryTool(config)
        assert tool is not None
        assert tool.config == config

    @patch("planetscale_discovery.database.discovery.PostgreSQLDiscovery")
    def test_discover_creates_postgresql_discovery(self, mock_discovery_class):
        """Test discover creates PostgreSQLDiscovery instance"""
        config = DiscoveryConfig()
        config.database = DatabaseConfig(
            host="testhost",
            port=5433,
            database="testdb",
            username="testuser",
            password="testpass",
        )

        mock_instance = MagicMock()
        mock_instance.connect.return_value = True
        mock_instance.run_analysis.return_value = {"test": "results"}
        mock_discovery_class.return_value = mock_instance

        tool = DatabaseDiscoveryTool(config)
        result = tool.discover()

        # Verify PostgreSQLDiscovery was created with correct config
        mock_discovery_class.assert_called_once()
        call_args = mock_discovery_class.call_args[0][0]
        assert call_args["host"] == "testhost"
        assert call_args["port"] == 5433
        assert call_args["database"] == "testdb"

        # Verify methods were called
        mock_instance.connect.assert_called_once()
        mock_instance.run_analysis.assert_called_once()
        assert result == {"test": "results"}

    @patch("planetscale_discovery.database.discovery.PostgreSQLDiscovery")
    def test_discover_raises_on_connection_failure(self, mock_discovery_class):
        """Test discover raises error when connection fails"""
        config = DiscoveryConfig()
        config.database = DatabaseConfig(database="testdb")

        mock_instance = MagicMock()
        mock_instance.connect.return_value = False
        mock_discovery_class.return_value = mock_instance

        tool = DatabaseDiscoveryTool(config)

        with pytest.raises(ConnectionError, match="Failed to connect"):
            tool.discover()


class TestPostgreSQLDiscovery:
    """Tests for PostgreSQLDiscovery"""

    def test_instantiation(self):
        """Test PostgreSQLDiscovery can be created"""
        params = {"host": "localhost", "port": 5432, "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        assert discovery is not None
        assert discovery.connection_params == params
        assert discovery.connection is None
        assert "timestamp" in discovery.results
        assert "connection_info" in discovery.results

    @patch("psycopg2.connect")
    def test_connect_success(self, mock_connect):
        """Test successful database connection"""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = Mock(return_value=mock_cursor)
        mock_cursor.__exit__ = Mock(return_value=None)
        mock_cursor.fetchone.return_value = {
            "version": "PostgreSQL 14.0",
            "current_database": "testdb",
            "current_user": "testuser",
        }
        mock_conn.cursor.return_value = mock_cursor
        mock_connect.return_value = mock_conn

        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        result = discovery.connect()

        assert result is True
        assert discovery.connection is not None
        assert (
            discovery.results["connection_info"]["version_string"] == "PostgreSQL 14.0"
        )
        assert discovery.results["connection_info"]["current_database"] == "testdb"

    @patch("psycopg2.connect")
    def test_connect_failure(self, mock_connect):
        """Test failed database connection"""
        mock_connect.side_effect = Exception("Connection refused")

        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        result = discovery.connect()

        assert result is False
        assert discovery.connection is None

    def test_run_analysis_without_connection(self):
        """Test run_analysis fails without connection"""
        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        with pytest.raises(RuntimeError, match="No database connection"):
            discovery.run_analysis()

    @patch("psycopg2.connect")
    def test_run_analysis_with_modules(self, mock_connect):
        """Test run_analysis with specific modules"""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = Mock(return_value=mock_cursor)
        mock_cursor.__exit__ = Mock(return_value=None)
        mock_conn.cursor.return_value = mock_cursor

        # Mock analyzer
        with patch(
            "planetscale_discovery.database.discovery.ConfigAnalyzer"
        ) as mock_analyzer_class:
            mock_analyzer = MagicMock()
            mock_analyzer.analyze.return_value = {"test": "config_results"}
            mock_analyzer_class.return_value = mock_analyzer

            mock_connect.return_value = mock_conn

            params = {"host": "localhost", "database": "testdb"}
            discovery = PostgreSQLDiscovery(params)
            discovery.connection = mock_conn

            results = discovery.run_analysis(modules=["config"])

            assert "config" in results["analysis_results"]
            assert results["analysis_results"]["config"]["test"] == "config_results"

    @patch("psycopg2.connect")
    def test_run_analysis_handles_module_failure(self, mock_connect):
        """Test run_analysis handles module failures gracefully"""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = Mock(return_value=mock_cursor)
        mock_cursor.__exit__ = Mock(return_value=None)
        mock_conn.cursor.return_value = mock_cursor

        # Mock analyzer that raises exception
        with patch(
            "planetscale_discovery.database.discovery.SchemaAnalyzer"
        ) as mock_analyzer_class:
            mock_analyzer = MagicMock()
            mock_analyzer.analyze.side_effect = Exception("Analysis failed")
            mock_analyzer_class.return_value = mock_analyzer

            mock_connect.return_value = mock_conn

            params = {"host": "localhost", "database": "testdb"}
            discovery = PostgreSQLDiscovery(params)
            discovery.connection = mock_conn

            results = discovery.run_analysis(modules=["schema"])

            # Should have error in results
            assert "schema" in results["analysis_results"]
            assert "error" in results["analysis_results"]["schema"]
            assert len(results["analysis_gaps"]) > 0

    @patch("psycopg2.connect")
    def test_run_analysis_warns_unknown_module(self, mock_connect):
        """Test run_analysis warns about unknown modules"""
        mock_conn = MagicMock()
        mock_connect.return_value = mock_conn

        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)
        discovery.connection = mock_conn

        results = discovery.run_analysis(modules=["nonexistent_module"])

        # Should complete without error, but module not in results
        assert "nonexistent_module" not in results["analysis_results"]

    def test_add_analysis_gap(self):
        """Test adding analysis gaps"""
        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        discovery._add_analysis_gap(
            module="test_module",
            gap_type="test_gap",
            description="Test description",
            error_msg="Test error",
            severity="high",
        )

        assert len(discovery.results["analysis_gaps"]) == 1
        gap = discovery.results["analysis_gaps"][0]
        assert gap["module"] == "test_module"
        assert gap["type"] == "test_gap"
        assert gap["severity"] == "high"

    def test_extract_analysis_gaps_non_dict(self):
        """Test extract gaps handles non-dict results"""
        params = {"host": "localhost", "database": "testdb"}
        discovery = PostgreSQLDiscovery(params)

        # Should not raise error
        discovery._extract_analysis_gaps("test", "not a dict")
        discovery._extract_analysis_gaps("test", None)
        discovery._extract_analysis_gaps("test", [1, 2, 3])

    @patch("psycopg2.connect")
    def test_run_analysis_all_modules(self, mock_connect):
        """Test run_analysis with all default modules"""
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.__enter__ = Mock(return_value=mock_cursor)
        mock_cursor.__exit__ = Mock(return_value=None)
        mock_conn.cursor.return_value = mock_cursor

        # Mock all analyzers
        with (
            patch(
                "planetscale_discovery.database.discovery.ConfigAnalyzer"
            ) as mock_config,
            patch(
                "planetscale_discovery.database.discovery.SchemaAnalyzer"
            ) as mock_schema,
            patch(
                "planetscale_discovery.database.discovery.PerformanceAnalyzer"
            ) as mock_perf,
            patch(
                "planetscale_discovery.database.discovery.SecurityAnalyzer"
            ) as mock_security,
            patch(
                "planetscale_discovery.database.discovery.FeatureAnalyzer"
            ) as mock_features,
        ):

            for mock_analyzer_class in [
                mock_config,
                mock_schema,
                mock_perf,
                mock_security,
                mock_features,
            ]:
                mock_analyzer = MagicMock()
                mock_analyzer.analyze.return_value = {"test": "data"}
                mock_analyzer_class.return_value = mock_analyzer

            mock_connect.return_value = mock_conn

            params = {"host": "localhost", "database": "testdb"}
            discovery = PostgreSQLDiscovery(params)
            discovery.connection = mock_conn

            results = discovery.run_analysis()

            # All modules should be in results
            assert "config" in results["analysis_results"]
            assert "schema" in results["analysis_results"]
            assert "performance" in results["analysis_results"]
            assert "security" in results["analysis_results"]
            assert "features" in results["analysis_results"]


class TestStatementTimeoutPlumbing:
    """The statement_timeout config knob must actually reach the server.

    Before this was fixed, run_analysis read "statement_timeout" out of
    connection_params, but nothing ever put it there, so the value was always
    the 300s default and the setting was unreachable. Worse, had it been
    present, psycopg2.connect() would have rejected it as an unknown keyword.
    """

    def test_timeout_is_not_passed_to_libpq(self):
        params = {
            "host": "localhost",
            "database": "testdb",
            "statement_timeout": "45s",
        }
        discovery = PostgreSQLDiscovery(params)

        assert "statement_timeout" not in discovery.connection_params
        assert discovery.statement_timeout == "45s"

    def test_explicit_argument_sets_timeout(self):
        discovery = PostgreSQLDiscovery(
            {"host": "localhost", "database": "testdb"},
            statement_timeout="90s",
        )
        assert discovery.statement_timeout == "90s"

    def test_default_timeout_preserved(self):
        discovery = PostgreSQLDiscovery({"host": "localhost", "database": "testdb"})
        assert discovery.statement_timeout == "300s"

    def test_configured_timeout_is_applied_to_the_connection(self):
        """The value must be issued as a SET on the analyzer connection."""
        with patch("planetscale_discovery.database.discovery.psycopg2.connect") as conn:
            cursor = MagicMock()
            analyzer_conn = MagicMock()
            analyzer_conn.cursor.return_value.__enter__ = MagicMock(return_value=cursor)
            analyzer_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            conn.return_value = analyzer_conn

            discovery = PostgreSQLDiscovery(
                {"host": "localhost", "database": "testdb"},
                statement_timeout="15s",
            )
            discovery.connection = MagicMock()
            discovery.run_analysis(modules=[])

            cursor.execute.assert_any_call("SET statement_timeout = %s", ("15s",))

    def test_config_field_flows_from_discovery_tool(self):
        """DatabaseConfig.statement_timeout must reach PostgreSQLDiscovery."""
        config = DiscoveryConfig()
        config.database = DatabaseConfig(database="testdb", statement_timeout="20s")
        tool = DatabaseDiscoveryTool(config)

        with patch(
            "planetscale_discovery.database.discovery.PostgreSQLDiscovery"
        ) as discovery_cls:
            discovery_cls.return_value.connect.return_value = False
            try:
                tool.discover()
            except ConnectionError:
                pass

        _, kwargs = discovery_cls.call_args
        assert kwargs["statement_timeout"] == "20s"

    def test_ssl_root_cert_flows_from_discovery_tool(self):
        """DatabaseConfig.ssl_root_cert must reach psycopg2 as sslrootcert."""
        config = DiscoveryConfig()
        config.database = DatabaseConfig(
            database="testdb",
            ssl_root_cert="/certs/ca.crt",
        )
        tool = DatabaseDiscoveryTool(config)

        with patch(
            "planetscale_discovery.database.discovery.PostgreSQLDiscovery"
        ) as discovery_cls:
            discovery_cls.return_value.connect.return_value = False
            try:
                tool.discover()
            except ConnectionError:
                pass

        args, _kwargs = discovery_cls.call_args
        assert args[0]["sslrootcert"] == "/certs/ca.crt"


class TestCitusWiring:
    """Citus detection runs only for callers that opt in, and stops the run."""

    def run(self, discovery, modules):
        with patch("planetscale_discovery.database.discovery.psycopg2.connect") as conn:
            conn.return_value = MagicMock()
            discovery.connection = MagicMock()
            return discovery.run_analysis(modules)

    def test_the_discovery_tool_opts_in(self):
        """Catches the normal discovery path never detecting Citus."""
        config = DiscoveryConfig()
        config.database = DatabaseConfig(database="testdb")
        with patch(
            "planetscale_discovery.database.discovery.PostgreSQLDiscovery"
        ) as discovery_cls:
            discovery_cls.return_value.connect.return_value = True
            DatabaseDiscoveryTool(config).discover()
        _, kwargs = discovery_cls.call_args
        assert kwargs["citus_detection"] is True

    def test_other_callers_never_detect(self):
        """Catches a Citus query reaching workload capture's transaction."""
        with patch("planetscale_discovery.database.discovery.detect_citus") as detect:
            self.run(PostgreSQLDiscovery({"host": "h", "database": "d"}), [])
        detect.assert_not_called()

    def test_no_citus_module_without_the_extension(self):
        """Catches the citus module or the preflight run on a server without the
        extension.
        """
        discovery = PostgreSQLDiscovery(
            {"host": "h", "database": "d"}, citus_detection=True
        )
        with (
            patch(
                "planetscale_discovery.database.discovery.detect_citus",
                return_value=None,
            ),
            patch("planetscale_discovery.database.discovery.preflight") as preflight,
        ):
            results = self.run(discovery, None)
        preflight.assert_not_called()
        assert "citus" not in results["analysis_results"]
        assert "citus" not in results["connection_info"]

    def test_the_citus_module_and_context_are_added_when_detected(self):
        """Catches an analyzer run without the Citus context on a Citus database, or the
        citus module left out.
        """
        ctx = MagicMock()
        ctx.connection_info.return_value = {"node_role": "coordinator"}
        discovery = PostgreSQLDiscovery(
            {"host": "h", "database": "d"}, citus_detection=True
        )
        with (
            patch(
                "planetscale_discovery.database.discovery.detect_citus",
                return_value=ctx,
            ),
            patch("planetscale_discovery.database.discovery.preflight"),
            patch("planetscale_discovery.database.discovery.SchemaAnalyzer") as schema,
            patch("planetscale_discovery.database.discovery.CitusAnalyzer") as module,
        ):
            schema.return_value.analyze.return_value = {}
            schema.return_value.errors = []
            schema.return_value.warnings = []
            module.return_value.analyze.return_value = {}
            module.return_value.errors = []
            module.return_value.warnings = []
            results = self.run(discovery, ["schema"])
        assert schema.call_args.kwargs["config"]["citus"] is ctx
        assert module.call_args.kwargs["config"]["citus"] is ctx
        assert "citus" in results["analysis_results"]
        assert results["connection_info"]["citus"] == {"node_role": "coordinator"}

    def test_a_citus_error_in_an_analyzer_stops_the_run(self):
        """Catches a shard read failure recorded as a module failure."""
        from planetscale_discovery.database.citus import CitusClusterError

        ctx = MagicMock()
        ctx.connection_info.return_value = {}
        discovery = PostgreSQLDiscovery(
            {"host": "h", "database": "d"}, citus_detection=True
        )
        with (
            patch(
                "planetscale_discovery.database.discovery.detect_citus",
                return_value=ctx,
            ),
            patch("planetscale_discovery.database.discovery.preflight"),
            patch("planetscale_discovery.database.discovery.SchemaAnalyzer") as schema,
        ):
            schema.return_value.analyze.side_effect = CitusClusterError("node down")
            with pytest.raises(CitusClusterError):
                self.run(discovery, ["schema"])

    def test_a_failed_preflight_stops_before_any_analyzer(self):
        """Catches analyzers that run after the preflight failed, which spends a full
        run before stopping.
        """
        from planetscale_discovery.database.citus import CitusClusterError

        discovery = PostgreSQLDiscovery(
            {"host": "h", "database": "d"}, citus_detection=True
        )
        with (
            patch(
                "planetscale_discovery.database.discovery.detect_citus",
                return_value=MagicMock(),
            ),
            patch(
                "planetscale_discovery.database.discovery.preflight",
                side_effect=CitusClusterError("worker unreachable"),
            ),
            patch("planetscale_discovery.database.discovery.SchemaAnalyzer") as schema,
        ):
            with pytest.raises(CitusClusterError):
                self.run(discovery, ["schema"])
        schema.assert_not_called()


class TestCollectAnalyzerIssues:
    def test_an_error_code_and_section_reach_the_gap(self):
        """Catches the PostgreSQL collector dropping the code and section that
        an analyzer recorded, which the MySQL collector keeps."""
        from types import SimpleNamespace

        discovery = PostgreSQLDiscovery({"host": "h", "database": "d"})
        analyzer = SimpleNamespace(
            errors=[
                {
                    "message": "Query execution failed: SELECT oprname ...",
                    "exception": "permission denied for table pg_operator",
                    "code": "query_failed",
                    "section": "operator_analysis",
                },
                {"message": "Failed to get operator analysis"},
            ],
            warnings=[
                {
                    "message": "Could not read pg_stat_replication",
                    "code": "query_failed",
                    "section": "replication_status",
                },
                {"message": "Statistics are stale"},
            ],
        )

        discovery._collect_analyzer_issues("schema", analyzer)

        gaps = discovery.results["analysis_gaps"]
        assert [(g.get("code"), g.get("section")) for g in gaps] == [
            ("query_failed", "operator_analysis"),
            (None, None),
            ("query_failed", "replication_status"),
            (None, None),
        ]
        assert "code" not in gaps[1] and "section" not in gaps[1]
        assert "code" not in gaps[3] and "section" not in gaps[3]
