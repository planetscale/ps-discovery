"""search_path is pinned so a planted table cannot shadow a catalog read.

pg_temp is named last. A path that does not name it searches it first for
tables, views and types, so a temporary table left on a pooled connection
hides a catalog view of the same name.
"""

import logging
from unittest.mock import MagicMock, patch

import psycopg2

from planetscale_discovery.database.discovery import PostgreSQLDiscovery
from planetscale_discovery.workload import cli_workload
from planetscale_discovery.workload.cli_workload import SESSION_SETTINGS


def _config():
    database = MagicMock(
        host="h",
        port=5432,
        database="d",
        username="u",
        password="p",
        statement_timeout="300s",
        connection_timeout=30,
        ssl_root_cert=None,
        ssl_cert=None,
        ssl_key=None,
    )
    return MagicMock(database=database)


class TestWorkloadConnection:
    def test_search_path_is_a_session_setting(self):
        assert ("search_path", "pg_catalog,pg_temp") in SESSION_SETTINGS

    def test_it_reaches_the_libpq_options_string(self):
        options = " ".join(f"-c {n}={v}" for n, v in SESSION_SETTINGS if v)
        assert "search_path=pg_catalog,pg_temp" in options.split(" "), options

    def test_the_connection_names_pg_temp_last(self, mocker):
        """Catches pg_temp left off the path, where PostgreSQL searches it
        before pg_catalog."""
        mocker.patch.object(cli_workload, "effective_ssl_mode", return_value="prefer")
        with patch("psycopg2.connect", return_value=MagicMock()) as connect:
            cli_workload._connect(_config(), logging.getLogger("test"))

        options = connect.call_args.kwargs["options"].split(" ")
        assert "search_path=pg_catalog,pg_temp" in options, options

    def test_a_pooler_fallback_sets_the_path_as_a_list(self, mocker):
        """Catches SET with a bound value, which quotes it into one schema
        named "pg_catalog,pg_temp" and leaves pg_temp searched first."""
        mocker.patch.object(cli_workload, "effective_ssl_mode", return_value="prefer")
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"default_transaction_read_only": "on"}
        rejected = psycopg2.OperationalError("unsupported startup parameter: options")
        with patch("psycopg2.connect", side_effect=[rejected, connection]):
            cli_workload._connect(_config(), logging.getLogger("test"))

        calls = [c.args for c in cursor.execute.call_args_list]
        assert (
            "SELECT pg_catalog.set_config(%s, %s, false)",
            ("search_path", "pg_catalog,pg_temp"),
        ) in calls, calls


class TestAnalyzerConnection:
    """run_analysis opens its own connection, so it needs its own pin."""

    def test_the_analyzer_connection_pins_search_path(self, mocker):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        mocker.patch(
            "planetscale_discovery.database.discovery.psycopg2.connect",
            return_value=connection,
        )
        discovery = PostgreSQLDiscovery({"host": "h", "database": "d", "user": "u"})
        discovery.connection = MagicMock()
        discovery.run_analysis([])

        issued = [str(c.args[0]) for c in cursor.execute.call_args_list]
        assert any("search_path = pg_catalog" in s for s in issued), issued

    def test_the_analyzer_connection_names_pg_temp_last(self, mocker):
        """Catches pg_temp left off the path, where PostgreSQL searches it
        before pg_catalog."""
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        mocker.patch(
            "planetscale_discovery.database.discovery.psycopg2.connect",
            return_value=connection,
        )
        discovery = PostgreSQLDiscovery({"host": "h", "database": "d", "user": "u"})
        discovery.connection = MagicMock()
        discovery.run_analysis([])

        issued = [str(c.args[0]) for c in cursor.execute.call_args_list]
        assert "SET search_path = pg_catalog, pg_temp" in issued, issued
