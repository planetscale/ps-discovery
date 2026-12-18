"""The flags `workload --help` shows must be flags this command reads.

The workload subcommands originally borrowed the shared discovery argument
helpers, which carry --engine {postgres,mysql}, --analyzers, --providers and
four MySQL SSL options. None of them reach a capture: it reads its engine from
the config file, it runs no analyzer and it writes to --session. A customer
reading that help saw options this command did not read, and passing --engine
mysql was accepted and then silently ignored.
"""

import argparse

import pytest

from planetscale_discovery.config.config_manager import WorkloadConfig
from planetscale_discovery.workload.cli_workload import (
    EXIT_USAGE,
    _finalize,
    _new_collector,
    add_workload_parser,
    handle_workload,
)

COMMANDS = ("init", "collect", "finalize", "status")

# Flags the shared discovery helpers add that a capture never reads.
IRRELEVANT = (
    "--engine",
    "--providers",
    "--analyzers",
    "--ssl-mode",
    "--mysql-ssl-ca",
    "--mysql-ssl-cert",
    "--mysql-ssl-key",
    "--local-summary",
    "--output-dir",
)


def parser():
    root = argparse.ArgumentParser(prog="ps-discovery")
    subparsers = root.add_subparsers(dest="command")
    add_workload_parser(subparsers)
    return root


def help_for(command):
    for action in parser()._subparsers._group_actions[0].choices["workload"]._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[command].format_help()
    raise AssertionError("workload subcommands not found")


class TestHelpShowsOnlyRelevantFlags:
    @pytest.mark.parametrize("command", COMMANDS)
    def test_no_irrelevant_flag_is_offered(self, command):
        text = help_for(command)
        for flag in IRRELEVANT:
            assert flag not in text, f"{command} --help still offers {flag}"

    @pytest.mark.parametrize("command", COMMANDS)
    def test_the_word_mysql_never_appears(self, command):
        assert "mysql" not in help_for(command).lower()

    @pytest.mark.parametrize("command", COMMANDS)
    def test_the_session_and_config_are_offered(self, command):
        text = help_for(command)
        assert "--session" in text
        assert "--config" in text

    @pytest.mark.parametrize("command", ("init", "collect", "finalize"))
    def test_a_capture_takes_connection_options(self, command):
        text = help_for(command)
        for flag in ("--host", "--port", "--database", "--username", "--password"):
            assert flag in text

    def test_status_needs_no_connection_options(self):
        """The help promises status runs without a database."""
        assert "--host" not in help_for("status")

    @pytest.mark.parametrize("command", COMMANDS)
    def test_the_flags_still_parse(self, command):
        args = parser().parse_args(["workload", command, "--session", "./wl"])
        assert args.session == "./wl"
        assert args.workload_command == command

    def test_engine_is_no_longer_accepted_after_the_subcommand(self):
        with pytest.raises(SystemExit):
            parser().parse_args(
                ["workload", "init", "--session", "./wl", "--engine", "mysql"]
            )


class TestMysqlIsDispatched:
    """A config file, or --engine before the subcommand, can say mysql.

    MySQL capture once did not exist, and a mysql engine was refused here. It
    now goes to the MySQL commands, with the workload block from mysql:.
    """

    class _Config:
        def __init__(self, engine):
            self.engine = engine

    class _Args:
        workload_command = "init"
        session = "./wl"

    def test_a_mysql_engine_reads_the_mysql_workload_block(self, mocker):
        logger = mocker.Mock()
        code = handle_workload(self._Args(), self._Config("mysql"), logger)
        assert code == EXIT_USAGE
        assert "mysql.workload.enabled" in logger.error.call_args[0][0]

    def test_it_is_not_silently_run_as_postgres(self, mocker):
        """It ran a PostgreSQL capture and exited 0, which looked like success."""
        logger = mocker.Mock()
        assert handle_workload(self._Args(), self._Config("mysql"), logger) != 0

    def test_an_enabled_mysql_workload_goes_to_the_mysql_commands(self, mocker):
        from planetscale_discovery.workload.mysql import cli as mysql_cli

        handle = mocker.patch.object(mysql_cli, "handle", return_value=0)
        config = self._Config("mysql")
        config.mysql = mocker.Mock(workload=WorkloadConfig(enabled=True))
        assert handle_workload(self._Args(), config, mocker.Mock()) == 0
        assert handle.call_args[0][0] == "init"

    def test_status_needs_no_engine(self, mocker):
        """status touches no database, so the engine cannot matter."""

        class Args:
            workload_command = "status"
            session = "/nonexistent-session"

        logger = mocker.Mock()
        assert handle_workload(Args(), self._Config("mysql"), logger) != EXIT_USAGE


class TestABadLogSourceIsRejected:
    """The bug: collect treated logfdw and stderr as a file and stored a burst."""

    class _Args:
        workload_command = "collect"
        session = "./wl"

    def _config(self, source):
        class Database:
            workload = WorkloadConfig(
                enabled=True,
                capture_log=True,
                capture_log_type="statement",
                capture_log_source=source,
            )

        class Config:
            engine = "postgres"
            database = Database()

        return Config()

    @pytest.mark.parametrize("source", ("logfdw", "stderr"))
    def test_collect_exits_before_a_session(self, mocker, source):
        store = mocker.patch(
            "planetscale_discovery.workload.cli_workload.WorkloadStore"
        )
        logger = mocker.Mock()

        code = handle_workload(self._Args(), self._config(source), logger)

        assert code == EXIT_USAGE
        assert "capture_log_source" in logger.error.call_args[0][0]
        store.assert_not_called()


class _FinalizeDatabase:
    workload = WorkloadConfig(schemas=None)
    schemas = ["public"]


class _FinalizeConfig:
    database = _FinalizeDatabase()
    engine = "postgres"


class TestFinalizeSchemaScoping:
    """target_schemas must match what the collector scoped snapshots to."""

    class _Args:
        session = "./wl"
        allow_partial = False
        out = None

    def _mock_store(self, mocker):
        store = mocker.Mock()
        store.exists.return_value = True
        store.read_snapshots.return_value = [{"status": "ok"}]
        store.read_schema.return_value = {}
        store.directory = mocker.Mock()
        store.directory.__truediv__ = mocker.Mock(return_value="out")
        mocker.patch(
            "planetscale_discovery.workload.cli_workload.WorkloadStore",
            return_value=store,
        )
        # finalize reads the schema again when it can connect. No test connects.
        mocker.patch(
            "planetscale_discovery.workload.cli_workload._connect",
            side_effect=OSError("no database in a unit test"),
        )
        return store

    def test_database_schemas_is_the_fallback(self, mocker):
        """workload.schemas unset, database.schemas set: finalize must use it."""
        self._mock_store(mocker)
        mocker.patch(
            "planetscale_discovery.workload.cli_workload.merge_snapshots",
            return_value={"usable": True},
        )
        write_bundle = mocker.patch(
            "planetscale_discovery.workload.cli_workload.write_bundle",
            return_value={},
        )
        mocker.patch(
            "planetscale_discovery.workload.cli_workload.bundle_dir_name",
            return_value="bundle",
        )
        mocker.patch("planetscale_discovery.workload.cli_workload._print_summary")
        _finalize(self._Args(), _FinalizeConfig(), mocker.Mock())
        assert write_bundle.call_args.kwargs["target_schemas"] == ["public"]

    @pytest.mark.parametrize(
        "declared, stored",
        [(["org_id"], {"columns": [], "notes": []}), (["org_id"], None), ([], None)],
    )
    def test_the_distributions_and_hash_mode_reach_the_writer(
        self, mocker, declared, stored
    ):
        """A verbatim capture hashed wrongly, a declaration never read and
        never named, or a caveat about a tier never declared would each
        misstate the bundle."""
        self._mock_store(mocker).read_distributions.return_value = stored
        patched = {
            name: mocker.patch(
                f"planetscale_discovery.workload.cli_workload.{name}",
                return_value=value,
            )
            for name, value in [
                ("merge_snapshots", {"usable": True}),
                ("write_bundle", {}),
                ("bundle_dir_name", "bundle"),
                ("_print_summary", None),
            ]
        }
        config = mocker.Mock()
        config.database.schemas = None
        config.database.workload = WorkloadConfig(
            distributions_by_column=declared, distributions_hash_values=False
        )
        _finalize(self._Args(), config, mocker.Mock())
        kwargs = patched["write_bundle"].call_args.kwargs
        assert kwargs["distributions_hash_values"] is False
        if stored is not None:
            assert kwargs["distributions"] is stored
        elif declared:
            assert "no collect reached" in kwargs["distributions"]["notes"][0]
        else:
            assert kwargs["distributions"] is None


class _RowLimitDatabase:
    workload = WorkloadConfig(statement_row_limit=5000)


class _RowLimitConfig:
    database = _RowLimitDatabase()


class TestNewCollectorRowLimit:
    def test_statement_row_limit_reaches_the_collector(self, mocker):
        collector = _new_collector(mocker.Mock(), _RowLimitConfig(), mocker.Mock())
        assert collector.row_limit == 5000


class TestLogCaptureSurface:
    """Log capture is config-driven, so it adds no subcommand and no flag."""

    def test_the_verbs_are_still_the_original_four(self):
        choices = parser()._subparsers._group_actions[0].choices["workload"]
        for action in choices._actions:
            if isinstance(action, argparse._SubParsersAction):
                assert tuple(action.choices) == COMMANDS
                return
        raise AssertionError("workload subcommands not found")

    @pytest.mark.parametrize("command", COMMANDS)
    def test_no_log_capture_setting_is_a_flag(self, command):
        """Config carries what the capture does; a flag targets one invocation."""
        text = help_for(command)
        for field in vars(WorkloadConfig()):
            assert "--" + field.replace("_", "-") not in text

    def test_check_reports_without_a_session(self):
        args = parser().parse_args(["workload", "init", "--check"])
        assert args.session is None
        assert args.check is True


class TestFinalizeReadsTheSchemaAgain:
    """A migration during the window left statements that the schema from init
    could not describe."""

    STORED = {
        "table_analysis": [
            {
                "schema_name": "public",
                "table_name": "orders",
                "columns": [{"column_name": "id"}],
            }
        ]
    }
    FRESH = {
        "table_analysis": [
            {
                "schema_name": "public",
                "table_name": "orders",
                "columns": [{"column_name": "id"}, {"column_name": "access_path"}],
            }
        ]
    }
    MERGED = {"coverage": {"window_start": "2026-09-30 17:23:00+00"}}

    def _store(self, mocker):
        store = mocker.Mock()
        store.read_schema.return_value = self.STORED
        return store

    def _connection(self, mocker):
        connection = mocker.MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"now": "2026-10-05 14:20:00+00"}
        mocker.patch(
            "planetscale_discovery.workload.cli_workload._connect",
            return_value=connection,
        )
        return connection

    def test_a_connection_reads_the_schema_again(self, mocker):
        from planetscale_discovery.workload.cli_workload import _finalize_schema

        connection = self._connection(mocker)
        mocker.patch(
            "planetscale_discovery.workload.cli_workload._collect_schema",
            return_value=self.FRESH,
        )
        schema, read = _finalize_schema(
            self._store(mocker), self.MERGED, mocker.Mock(), mocker.Mock()
        )
        assert schema is self.FRESH
        assert read["read"] == "finalize"
        assert read["at"] == "2026-10-05 14:20:00+00"
        connection.close.assert_called_once()

    def test_no_connection_falls_back_to_the_schema_from_init(self, mocker):
        from planetscale_discovery.workload.cli_workload import _finalize_schema

        mocker.patch(
            "planetscale_discovery.workload.cli_workload._connect",
            side_effect=OSError("connection refused"),
        )
        schema, read = _finalize_schema(
            self._store(mocker), self.MERGED, mocker.Mock(), mocker.Mock()
        )
        assert schema is self.STORED
        assert read == {
            "read": "init",
            "before": "2026-09-30 17:23:00+00",
            "error": "connection refused",
        }

    def test_an_empty_read_does_not_replace_the_schema_from_init(self, mocker):
        """The analyzer returns an empty result, not an error, when a
        privilege is missing."""
        from planetscale_discovery.workload.cli_workload import _finalize_schema

        self._connection(mocker)
        mocker.patch(
            "planetscale_discovery.workload.cli_workload._collect_schema",
            return_value={},
        )
        schema, read = _finalize_schema(
            self._store(mocker), self.MERGED, mocker.Mock(), mocker.Mock()
        )
        assert schema is self.STORED
        assert read["read"] == "init"
