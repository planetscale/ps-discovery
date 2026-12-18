"""The ``ps-discovery workload`` subcommand: init, collect, finalize, status.

Cron is the intended driver over a few days. Every collect writes its own
timestamped file and never modifies an existing one, so there is nothing to
lock. Nothing here writes into the discovery output.
"""

import argparse
import json
import signal
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from planetscale_discovery import __version__
from planetscale_discovery.config.config_manager import (
    WorkloadConfig,
    effective_ssl_mode,
    workload_log_errors,
)
from planetscale_discovery.workload.bundle import (
    bundle_dir_name,
    schemas_left_out,
    write_bundle,
)
from planetscale_discovery.workload.codes import label
from planetscale_discovery.workload.collect import (
    MCF_KEPT,
    STATUS_FAILED,
    WorkloadCollector,
    end_transaction,
    logged_step,
)
from planetscale_discovery.workload.distributions import (
    collect_distributions,
    resolve_targets,
    unreadable_targets,
)
from planetscale_discovery.workload.merge import merge_snapshots
from planetscale_discovery.workload.probe import CapabilityProbe
from planetscale_discovery.workload.schema_sql import quote_identifier
from planetscale_discovery.workload.store import WorkloadStore
from planetscale_discovery.workload.valuehash import refusal_reason

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_SESSION = 2
EXIT_CAP_REACHED = 3
EXIT_CAPABILITY = 5

WORKLOAD_COMMANDS = ("init", "collect", "finalize", "status")

ENGINE_POSTGRES = "postgres"
ENGINE_MYSQL = "mysql"

SOURCE_LIVE = "log_fdw"
# Packaging is sniffed from the file; this only selects the pgAudit parser.
TYPE_PGAUDIT = "pgaudit"

# The reuse boundary: the schema comes from the existing analyzer, not a new query.
CATALOG_MODULES = ["schema"]

# Applied to this tool's own connection only; never ALTER SYSTEM or ALTER ROLE.
SESSION_SETTINGS = (
    ("default_transaction_read_only", "on"),
    ("statement_timeout", None),
    ("lock_timeout", "1000"),
    ("idle_in_transaction_session_timeout", "30000"),
    ("jit", "off"),
    # Pinned: a role default naming pg_catalog late lets a planted table win.
    # pg_temp is named last, because a path without it searches it first for
    # tables, views and types. No space: the options string splits on spaces.
    ("search_path", "pg_catalog,pg_temp"),
)

EPILOG = """
Typical use, over two or three days:

  ps-discovery workload init     --session ./workload-session
  ps-discovery workload collect  --session ./workload-session
  ps-discovery workload finalize --session ./workload-session

  ps-discovery workload status   --session ./workload-session  (no connection)

  ps-discovery workload init --check                 (reports, changes nothing)
  ps-discovery workload init --cleanup               (drops what a kill left)

./config.yaml is found on its own. Pass --config only for a different file.

--session names a directory this tool creates and owns, holding the snapshots
and the captured schema. Give every command the same one. Name it whatever you
like. It is safe to delete once you have the bundle.

Each 'collect' takes one snapshot and exits; it does no scheduling of its own.
Two snapshots are the minimum, since a window needs two readings to difference.
'init' prints a crontab line that collects hourly.

Set 'capture_log: true' under database.workload to also read the server's query
log, which carries the transaction shapes and the literal values that
pg_stat_statements does not record. capture_log_type is required: 'statement'
needs no extension and reads statement: records, and 'pgaudit' reads pgaudit
records. If a log contains both record types, the capture consumes only the
configured record type and not both. The default source is a file you export and
name in capture_log_file. The tool reads whether that file is plain text, csvlog,
or a pgAudit JSON export. On RDS and Aurora, capture_log_source: log_fdw reads
the csv log over this connection instead, and each collect then watches it for
capture_log_seconds. 'init --check' reports whether this server can supply it.

Declare the columns your migration engineer names under 'distributions:' in
database.workload. Each collect records their most common values from pg_stats,
verbatim unless hash_values is true. 'init' checks each column and lists it.
"""


def _add_run_args(parser: argparse.ArgumentParser) -> None:
    """Run options that apply to a capture.

    Deliberately not the shared discovery set. That set carries ``--engine``,
    ``--providers``, ``--analyzers`` and four MySQL SSL options, none of which
    this command reads: capture is PostgreSQL only, it runs no analyzer, and it
    writes to ``--session`` rather than an output directory. Listing them in
    ``--help`` advertises support that does not exist.

    Defaults are suppressed so an option given before the subcommand survives.
    """
    group = parser.add_argument_group("Common Options")
    group.add_argument(
        "--config",
        "-c",
        type=str,
        default=argparse.SUPPRESS,
        help="Configuration file (YAML). Defaults to ./config.yaml if present.",
    )
    group.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=argparse.SUPPRESS,
        help="Logging level",
    )
    group.add_argument(
        "--log-file",
        type=str,
        default=argparse.SUPPRESS,
        help="Log file path",
    )


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    """PostgreSQL connection options, overriding the config file."""
    group = parser.add_argument_group("Database Connection Options")
    group.add_argument("--host", help="Database server host")
    group.add_argument("--port", "-p", type=int, help="Database server port")
    group.add_argument("--database", "-d", help="Database name")
    group.add_argument("--username", "-u", help="Database username")
    group.add_argument(
        "--password", "-W", action="store_true", help="Prompt for password"
    )


def add_workload_parser(subparsers) -> None:
    """Register the workload subcommand tree."""
    workload = subparsers.add_parser(
        "workload",
        help="Capture query workload for Neki sharding design (opt-in)",
        description=(
            "Capture a Postgres query workload over a few days and write the "
            "input files a sharding planner reads. Opt-in: nothing here runs "
            "as part of a normal discovery run."
        ),
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = workload.add_subparsers(dest="workload_command", required=True)

    for name, help_text in (
        ("init", "Check the server, store the schema, take the first snapshot"),
        ("collect", "Append one snapshot (safe from cron)"),
        ("finalize", "Difference the snapshots and write the bundle"),
        ("status", "Report on a session (no database connection needed)"),
    ):
        command = commands.add_parser(name, help=help_text)
        _add_run_args(command)
        command.add_argument(
            "--session",
            required=name != "init",
            help=(
                "Directory holding this capture's snapshots, any query log it "
                "read, and the schema, created by 'workload init'. Give every "
                "command the same one."
            ),
        )
        if name != "status":
            _add_connection_args(command)

        group = command.add_argument_group("Workload Options")
        if name == "init":
            group.add_argument(
                "--check",
                action="store_true",
                default=argparse.SUPPRESS,
                help=(
                    "Report what this server can supply and exit. Creates no "
                    "session and changes nothing. Needs no --session."
                ),
            )
            group.add_argument(
                "--json",
                action="store_true",
                default=argparse.SUPPRESS,
                help="With --check, emit the report as JSON, for sweeping an estate",
            )
            group.add_argument(
                "--cleanup",
                action="store_true",
                default=argparse.SUPPRESS,
                help=(
                    "Drop the objects an interrupted log_fdw collect left on "
                    "the server, then exit. Needs no --session."
                ),
            )
            group.add_argument(
                "--force",
                action="store_true",
                default=argparse.SUPPRESS,
                help="Re-initialize, moving any existing session aside",
            )
            group.add_argument(
                "--allow-replica",
                action="store_true",
                default=argparse.SUPPRESS,
                help="Collect from a standby, whose counters are local to it",
            )
        if name == "finalize":
            group.add_argument(
                "--out",
                type=str,
                default=argparse.SUPPRESS,
                help="Bundle directory (default: <session>/workload-<capture id>)",
            )
            group.add_argument(
                "--allow-partial",
                action="store_true",
                default=argparse.SUPPRESS,
                help="Report cumulative totals from a single snapshot",
            )


def handle_workload(args, config, logger) -> int:
    """Dispatch a workload subcommand. Returns the process exit code."""
    command = getattr(args, "workload_command", None)
    if command == "status":
        return _status(args, logger)

    # The workload flags carry no --engine, but a config file or a flag given
    # before the subcommand still can. MySQL reads performance_schema, so it
    # has its own probe, snapshot, merge and bundle.
    engine = _engine(config)
    workload = _workload_config(config)
    if not workload.enabled:
        logger.error(
            f"workload capture is disabled. Set {engine_section(engine)}."
            "workload.enabled: true in the config file to run this command."
        )
        return EXIT_USAGE

    if engine == ENGINE_MYSQL:
        from planetscale_discovery.workload.mysql import cli as mysql_cli

        mismatch = _session_engine_mismatch(args, engine)
        if mismatch:
            logger.error(mismatch)
            return EXIT_USAGE
        return mysql_cli.handle(command, args, config, workload, logger)

    # Discovery validation runs after this command has already exited, so a
    # bad source or type has to be rejected here or collect treats it as a file.
    log_errors = workload_log_errors(workload)
    if log_errors:
        for error in log_errors:
            logger.error(error)
        return EXIT_USAGE

    mismatch = _session_engine_mismatch(args, engine)
    if mismatch:
        logger.error(mismatch)
        return EXIT_USAGE

    if command == "init":
        return _init(args, config, logger)
    if command == "collect":
        return _collect(args, config, logger)
    if command == "finalize":
        return _finalize(args, config, logger)
    logger.error(f"unknown workload command {command!r}")
    return EXIT_USAGE


def _engine(config) -> str:
    if str(getattr(config, "engine", ENGINE_POSTGRES)).lower() == ENGINE_MYSQL:
        return ENGINE_MYSQL
    return ENGINE_POSTGRES


def engine_section(engine: str) -> str:
    """The config section that holds the engine's workload block."""
    return "mysql" if engine == ENGINE_MYSQL else "database"


def _workload_config(config) -> WorkloadConfig:
    """The workload block, or its defaults for a config that predates it."""
    section = engine_section(_engine(config))
    # Type-checked, or a stub config answers getattr for every field.
    candidate = getattr(getattr(config, section, None), "workload", None)
    workload = candidate if isinstance(candidate, WorkloadConfig) else WorkloadConfig()
    return workload


def _session_engine_mismatch(args, engine: str) -> Optional[str]:
    """Why a collect or finalize must not add to this session, or None.

    A MySQL session stores engine: mysql with its schema. A PostgreSQL session
    stores no engine, because it predates MySQL capture.
    """
    if getattr(args, "workload_command", None) not in ("collect", "finalize"):
        return None
    session = getattr(args, "session", None)
    store = WorkloadStore(session) if session else None
    if store is None or not store.schema_path.exists():
        return None
    try:
        stored = store.read_schema().get("engine") or ENGINE_POSTGRES
    except Exception:
        return None
    if stored == engine:
        return None
    return (
        f"the session at {session} holds a {stored} capture, and the config is "
        f"for {engine}. Use the config file that the session was started with."
    )


def _connect(config, logger):
    """Open the read-only collection connection."""
    import psycopg2
    from psycopg2.extras import RealDictCursor

    timeout = getattr(config.database, "statement_timeout", "300s")
    settings = [
        (name, timeout if value is None else value) for name, value in SESSION_SETTINGS
    ]
    params = dict(
        host=config.database.host,
        port=config.database.port,
        dbname=config.database.database,
        user=config.database.username,
        password=config.database.password,
        sslmode=effective_ssl_mode(config.database),
        connect_timeout=getattr(config.database, "connection_timeout", 30),
        application_name=f"ps-discovery-workload/{__version__}",
        cursor_factory=RealDictCursor,
    )
    for key, attr in (
        ("sslrootcert", "ssl_root_cert"),
        ("sslcert", "ssl_cert"),
        ("sslkey", "ssl_key"),
    ):
        if getattr(config.database, attr, None):
            params[key] = getattr(config.database, attr)

    # Startup parameters cover the very first query, so they are preferred.
    options = " ".join(f"-c {name}={value}" for name, value in settings)
    try:
        return psycopg2.connect(options=options, **params)
    except psycopg2.OperationalError as e:
        # A pooler permits only a small allowlist and fails the connection.
        if "unsupported startup parameter" not in str(e):
            raise
        logger.info(
            "a connection pooler rejected the session settings as startup "
            "parameters; reconnecting and applying them with SET"
        )

    connection = psycopg2.connect(**params)
    with connection.cursor() as cursor:
        for name, value in settings:
            try:
                # set_config parses the value as the options string does. SET
                # with a bound value quotes it, which makes search_path one
                # schema named "pg_catalog,pg_temp".
                cursor.execute(
                    "SELECT pg_catalog.set_config(%s, %s, false)", (name, str(value))
                )
            except Exception as e:  # pragma: no cover - pooler dependent
                logger.warning(f"could not set {name}: {e}")
        # Verified, because in transaction pooling a SET may not persist.
        cursor.execute("SHOW default_transaction_read_only")
        row = dict(cursor.fetchone())
        if str(list(row.values())[0]).lower() != "on":
            logger.warning(
                "default_transaction_read_only did not take on this connection, "
                "so the server-side write guard is not in place"
            )
    connection.commit()
    return connection


def _collect_schema(connection, config, logger) -> Dict[str, Any]:
    """Run the existing schema analyzer once, and keep its output."""
    from planetscale_discovery.database.discovery import PostgreSQLDiscovery

    discovery = PostgreSQLDiscovery(
        {
            "host": config.database.host,
            "port": config.database.port,
            "database": config.database.database,
            "user": config.database.username,
            "password": config.database.password,
            "sslmode": effective_ssl_mode(config.database),
        },
        statement_timeout=getattr(config.database, "statement_timeout", "300s"),
    )
    discovery.connection = connection
    end_transaction(connection)
    connection.autocommit = True
    try:
        with logged_step(logger, "collecting the schema"):
            results = discovery.run_analysis(CATALOG_MODULES, reuse_connection=True)
    finally:
        if not connection.closed:
            connection.autocommit = False
    return (results.get("analysis_results") or {}).get("schema") or {}


def _new_collector(connection, config, logger) -> WorkloadCollector:
    workload = _workload_config(config)
    return WorkloadCollector(
        connection,
        logger=logger,
        schemas=workload.schemas or getattr(config.database, "schemas", None),
        row_limit=workload.statement_row_limit,
        statement_text_max_chars=workload.statement_text_max_chars,
    )


def _init(args, config, logger) -> int:
    if getattr(args, "cleanup", False):
        return _cleanup(args, config, logger)
    if getattr(args, "check", False):
        return _check(args, config, logger)
    if not getattr(args, "session", None):
        logger.error(
            "give --session to initialize a capture, or --check to report on "
            "the server without creating one."
        )
        return EXIT_USAGE

    store = WorkloadStore(args.session)
    if store.exists() and not getattr(args, "force", False):
        logger.error(
            f"a session already exists at {args.session}. Use 'workload collect' "
            "to add a snapshot, or --force to start over."
        )
        return EXIT_USAGE
    if store.exists():
        moved = Path(f"{args.session}.bak-{time.strftime('%Y%m%dT%H%M%SZ')}")
        Path(args.session).rename(moved)
        logger.warning(f"moved the existing session to {moved}")

    connection = _connect(config, logger)
    try:
        with logged_step(logger, "checking what this server supports"):
            probe = CapabilityProbe(connection, logger=logger).run()
        end_transaction(connection)

        if not probe["can_collect_relations"]:
            logger.error(
                f"{label('insufficient_statistics_privileges')}: this role "
                "cannot read the statistics views, so nothing can be collected. "
                "Grant pg_monitor to the collecting role."
            )
            return EXIT_CAPABILITY

        # Fatal. A sharding scheme is planned from the query workload, and
        # pg_stat_statements is the only place that workload exists. Without it
        # there is nothing to plan against, so this stops rather than producing
        # a bundle that cannot be used.
        if not probe["can_collect_statements"]:
            pgss = probe["pg_stat_statements"]
            # The states are not interchangeable: one means the view cannot
            # be read, the other that it is read fine and holds nothing.
            problem = (
                "is recording nothing on this server"
                if pgss["state"] == "tracking_disabled"
                else "cannot be read on this server"
            )
            logger.error(
                f"{label(pgss['state'])}: pg_stat_statements is required, and "
                f"{problem}. Without it there is no record of the query "
                "workload, and a sharding scheme cannot be planned without one."
            )
            logger.error(f"  {pgss['remediation']}")
            return EXIT_CAPABILITY

        if probe["server"]["is_replica"] and not getattr(args, "allow_replica", False):
            logger.error(
                f"{label('replica_target')}: this server is a standby. Its "
                "counters reflect only what executed here, so capture the "
                "primary instead, or pass --allow-replica."
            )
            return EXIT_CAPABILITY

        for gap in probe["gaps"]:
            detail = gap["detail"]
            # Reached only when --allow-replica was given, since the check above
            # stops otherwise. Say why the capture is continuing.
            if gap["code"] == "replica_target":
                detail += ". Continuing because --allow-replica was given"
            logger.warning(f"{label(gap['code'])}: {detail}")

        workload = _workload_config(config)
        if workload.capture_log:
            with logged_step(logger, "checking whether the query log can be read"):
                _report_log_readiness(connection, workload, logger)
            end_transaction(connection)

        collector = _new_collector(connection, config, logger)
        fingerprint = _fingerprint_before_read(collector, logger)
        schema = _collect_schema(connection, config, logger)
        for gap in _scope_gaps(schema, config):
            logger.warning(f"{label(gap['code'])}: {gap['detail']}")
        status = _check_distributions(connection, schema, config, logger)
        end_transaction(connection)
        if status != EXIT_OK:
            return status

        store.create()
        with logged_step(logger, f"writing the schema to {store.schema_path}"):
            store.write_schema(schema)

        with logged_step(logger, "taking the baseline snapshot"):
            snapshot = collector.collect()
        _keep_init_schema(store, fingerprint, schema, snapshot)
        _report_snapshot(snapshot, store.append_snapshot(snapshot), logger)
        logger.info(f"session initialized at {args.session}")
        _print_cron_hint(args.session, workload)
        return EXIT_OK
    finally:
        connection.close()


def _scope_gaps(schema, config) -> List[Dict[str, Any]]:
    """A warning when the configured schemas leave out tables that hold rows.

    A statement on those tables is left out of workload.sql, and only the bundle
    README says so, days later. init can say it before the capture starts.
    """
    scope = _workload_config(config).schemas or getattr(
        config.database, "schemas", None
    )
    left_out = schemas_left_out(schema, scope)
    if not left_out:
        return []
    listed = ", ".join(f"{name} ({n} table(s))" for name, n in left_out.items())
    return [
        {
            "code": "schemas_exclude_tables",
            "detail": (
                "the configured schemas leave out tables that hold rows, or "
                f"that PostgreSQL has not analyzed yet: {listed}. Statements "
                "on those tables are left out of "
                "workload.sql. Add a schema to workload.schemas if your "
                "application uses it."
            ),
        }
    ]


def _report_log_readiness(connection, workload, logger) -> None:
    """Init report for capture_log. A missing type is already rejected."""
    if workload.capture_log_source != SOURCE_LIVE:
        if not workload.capture_log_file:
            logger.warning(
                f"capture_log is on and capture_log_source is "
                f"'{workload.capture_log_source}', which reads an exported "
                "log, but capture_log_file names no file. Every collect will "
                "stop with a usage error until it does. Export the window "
                "first; see docs/workload_capture.md."
            )
            return
        logger.info(
            f"capture_log is on, reading {workload.capture_log_type} records "
            f"from {workload.capture_log_file}"
        )
        return

    from planetscale_discovery.workload.burst import LogCaptureProbe

    log = LogCaptureProbe(connection, logger=logger).run()
    if log["tiers"]["collectable_over_sql"]:
        logger.info(
            "capture_log is on and this server's log is readable over this "
            f"connection; each collect will watch it for "
            f"{workload.capture_log_seconds}s"
        )
        return
    logger.warning(
        "capture_log is on, but this server's log cannot be read over this "
        "connection, so every collect will record a snapshot only. Run "
        "'workload init --check' for what would have to change, or export the "
        "log and set capture_log_type, capture_log_source, and capture_log_file."
    )


def _collect(args, config, logger) -> int:
    store = WorkloadStore(args.session)
    # Never auto-init: that session would have no baseline and no schema.
    if not store.exists():
        logger.error(
            f"no workload session at {args.session}. Run 'ps-discovery workload "
            f"init --session {args.session}' first, which takes the baseline "
            "snapshot that deltas are measured from."
        )
        return EXIT_NO_SESSION

    workload = _workload_config(config)
    snapshots = len(store.snapshot_paths())
    if snapshots >= workload.max_snapshots:
        logger.error(
            f"this session holds {snapshots} snapshots, at the max_snapshots "
            f"limit of {workload.max_snapshots}. Run 'workload finalize'."
        )
        return EXIT_CAP_REACHED
    megabytes = store.total_bytes() / (1024 * 1024)
    if megabytes >= workload.max_session_mb:
        logger.error(
            f"this session is {megabytes:.0f} MB, at the max_session_mb limit of "
            f"{workload.max_session_mb}. Run 'workload finalize'."
        )
        return EXIT_CAP_REACHED

    if workload.capture_log and workload.capture_log_source == SOURCE_LIVE:
        _capture_log_window(store, config, workload, logger)
        return EXIT_OK

    from_file = workload.capture_log
    snapshot = _snapshot(store, config, logger, optional=from_file)
    stopped = EXIT_OK
    if snapshot is not None and snapshot.get("status") == STATUS_FAILED:
        logger.error("the snapshot read nothing; its warnings above say why")
        stopped = EXIT_USAGE

    # The snapshot is stored, so an unreadable log is never a non-zero exit.
    if from_file:
        return _collect_exported_log(store, workload, logger) or stopped
    return stopped


def _snapshot(store, config, logger, optional: bool) -> Optional[Dict[str, Any]]:
    """Append one snapshot. When optional, a dead connection is a warning."""
    try:
        connection = _connect(config, logger)
    except Exception as exc:
        if not optional:
            raise
        logger.warning(
            f"no database connection, so this collect records the query log "
            f"only and takes no snapshot: {exc}"
        )
        return None
    try:
        collector = _new_collector(connection, config, logger)
        with logged_step(logger, "taking a snapshot"):
            snapshot = collector.collect()
        _keep_schema(store, connection, collector, snapshot, config, logger)
        _report_snapshot(snapshot, store.append_snapshot(snapshot), logger)
        _collect_distributions(store, connection, config, logger)
        return snapshot
    finally:
        connection.close()


COPY_SHARE = 4


def _fingerprint_before_read(collector, logger) -> Optional[str]:
    """The schema fingerprint, or None. The baseline snapshot reports a failure."""
    try:
        return collector.schema_fingerprint()
    except Exception as exc:
        logger.info(f"could not read the schema fingerprint before the read: {exc}")
        return None


def _keep_init_schema(store, fingerprint, schema, snapshot) -> None:
    """Keep the schema init read as the copy for its fingerprint.

    The same fingerprint before the read and at the baseline means the schema
    did not change while init read it. Otherwise the first collect reads it.
    """
    if not fingerprint or fingerprint != snapshot.get("schema_fingerprint"):
        return
    try:
        store.write_schema_copy(
            fingerprint, schema, "init", snapshot.get("captured_at_server")
        )
    except Exception as exc:
        snapshot["warnings"].append(
            {
                "code": "schema_copy_failed",
                "detail": f"keeping a copy of the schema that init read failed: {exc}",
            }
        )


def _keep_schema(store, connection, collector, snapshot, config, logger) -> None:
    """Read the full schema when the snapshot's fingerprint is new to the session.

    The session keeps one copy per fingerprint, so a schema that does not
    change is read once, by init. finalize renders the copy when it cannot
    connect. A failure adds a warning to the snapshot, and the next collect
    tries again, because the copy is still missing.
    """
    fingerprint = snapshot.get("schema_fingerprint")
    if not fingerprint or store.has_schema_copy(fingerprint):
        return

    def failed(detail: str) -> None:
        snapshot["warnings"].append({"code": "schema_copy_failed", "detail": detail})

    budget = _workload_config(config).max_session_mb * 1024 * 1024 // COPY_SHARE
    used = store.schema_copy_bytes()
    if used >= budget:
        failed(
            f"the schema changed, and the schema copies hold {used // 2**20} MB, "
            f"1/{COPY_SHARE} of max_session_mb, so this collect keeps no copy"
        )
        return

    logger.info("the schema fingerprint is new to this session; reading the schema")
    try:
        schema = _collect_schema(connection, config, logger)
        after = collector.schema_fingerprint()
    except Exception as exc:
        failed(f"the schema changed, and reading it failed: {exc}")
        return
    finally:
        end_transaction(connection)
    if not schema.get("table_analysis"):
        failed("the schema changed, and the schema analyzer returned no tables")
        return
    if after != fingerprint:
        failed("the schema changed again while it was read; the next collect reads it")
        return
    try:
        store.write_schema_copy(
            fingerprint, schema, "collect", snapshot.get("captured_at_server")
        )
    except Exception as exc:
        failed(f"the schema changed, and keeping the copy failed: {exc}")


def _report_snapshot(snapshot: Dict[str, Any], path, logger) -> None:
    for warning in snapshot.get("warnings") or []:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")
    logger.info(
        f"snapshot {path.name}: {snapshot['status']}, "
        f"{len(snapshot['statements'])} statements, "
        f"{len(snapshot['tables'])} tables, "
        f"{len(snapshot['indexes'])} indexes, {snapshot.get('duration_ms')}ms"
    )


def _declares_distributions(workload: WorkloadConfig) -> bool:
    return bool(workload.distributions_by_column or workload.distributions_explicit)


def _check_distributions(connection, schema, config, logger) -> int:
    """Say which values leave with the bundle, and stop init unless every
    declared column can be read from pg_stats."""
    # column_stats.json always carries them, declared columns or not.
    logger.info(
        f"column_stats: each collect captures up to {MCF_KEPT} of the most common values "
        "of every column this role can read in pg_stats, each as a SHA-256 hash "
        "with no salt, except a column whose name suggests a secret. A hash does "
        "not hide a value that is easy to guess, such as a status name or a small "
        "number."
    )
    workload = _workload_config(config)
    if not _declares_distributions(workload):
        return EXIT_OK
    targets, problems = resolve_targets(
        schema,
        workload.distributions_by_column,
        workload.distributions_explicit,
        workload.schemas or getattr(config.database, "schemas", None),
    )
    problems += [
        f"distributions: {t['schema']}.{t['table']}.{t['column']}: {reason}"
        for t in targets
        if (reason := refusal_reason(t["type"]))
    ]
    if problems:
        for problem in problems:
            logger.error(problem)
        logger.error("Correct database.workload.distributions, then run init again.")
        return EXIT_USAGE

    unreadable = unreadable_targets(connection, targets)
    if unreadable:
        logger.error(
            f"{len(unreadable)} declared column(s) are hidden from this role in "
            "pg_stats, so their values cannot be captured:"
        )
        role = quote_identifier(config.database.username)
        for t, reason in unreadable:
            logger.error(f"  {t['schema']}.{t['table']}.{t['column']}: {reason}")
            if reason.startswith("no SELECT"):
                logger.error(
                    f"    GRANT SELECT ({quote_identifier(t['column'])}) ON "
                    f"{quote_identifier(t['schema'])}."
                    f"{quote_identifier(t['table'])} TO {role};"
                )
        return EXIT_CAPABILITY

    form = "as hashes" if workload.distributions_hash_values else "VERBATIM"
    logger.info(
        f"distributions: each collect captures the most common values of these "
        f"{len(targets)} column(s), {form}:"
    )
    for t in targets:
        logger.info(f"  {t['schema']}.{t['table']}.{t['column']}")
    return EXIT_OK


def _collect_distributions(store, connection, config, logger) -> None:
    """The declared columns' pg_stats readings, stored for finalize. A
    failed read never fails the collect, nor replaces an earlier reading."""
    workload = _workload_config(config)
    if not _declares_distributions(workload):
        return
    try:
        doc = collect_distributions(
            connection,
            store.read_schema(),
            workload.distributions_by_column,
            workload.distributions_explicit,
            workload.schemas or getattr(config.database, "schemas", None),
            logger,
        )
    except Exception as exc:
        logger.warning(f"distributions: the read failed: {exc}")
        if store.read_distributions() is not None:
            return
        doc = {"columns": [], "notes": [f"distributions: the read failed: {exc}"]}
    store.write_distributions(doc)


def _capture_log_window(store, config, workload, logger) -> None:
    """Watch the log for capture_log_seconds, snapshot, then read the window."""
    from planetscale_discovery.workload.burst import STATUS_FAILED, BurstCollector

    seconds = workload.capture_log_seconds
    since = _utc_now()
    logger.info(f"watching the query log for {seconds}s")
    if _wait(seconds):
        logger.warning(
            "interrupted, so the log window is shorter than "
            f"{seconds}s. Storing what it holds"
        )
    until = _utc_now()

    # After the watch so its traffic is counted; before the read so a failed read keeps it.
    _snapshot(store, config, logger, optional=False)

    try:
        connection = _connect(config, logger)
    except Exception as exc:
        logger.warning(f"could not reconnect to read the query log: {exc}")
        return
    try:
        burst = BurstCollector(
            connection,
            config=vars(workload),
            logger=logger,
            already_read=store.log_files_read(),
            since=since,
            until=until,
        ).collect()
    except Exception as exc:
        logger.warning(f"the query log could not be read: {exc}")
        return
    finally:
        connection.close()

    if burst["status"] == STATUS_FAILED:
        logger.warning(
            "the query log could not be read, so this collect recorded a "
            "snapshot only. Run 'workload init --check' for what this server "
            "would need; log_fdw and csvlog are the usual gaps"
        )
        for warning in burst.get("warnings") or []:
            logger.warning(f"  {warning}")
        return
    # A collect that did not fail still carries warnings, including skipped files.
    for warning in burst.get("warnings") or []:
        logger.warning(warning)
    _report_burst(burst, store.append_burst(burst), logger)


def _collect_exported_log(store, workload, logger) -> int:
    """Read a log the operator exported. Opens no database connection."""
    from planetscale_discovery.workload.burst import (
        ObjectLoggingError,
        collect_csv_file,
        collect_pgaudit_file,
        collect_stderr_file,
        sampling,
        sniff_packaging,
    )

    path = workload.capture_log_file
    if not path:
        logger.error(
            f"capture_log_source is '{workload.capture_log_source}', which "
            "reads an exported log, but capture_log_file names no file."
        )
        return EXIT_USAGE

    # Encoding is a property of the file, not a config key.
    try:
        packaging = sniff_packaging(path)
    except (OSError, ValueError) as exc:
        logger.warning(
            f"could not read {path}, so this collect recorded a snapshot "
            f"only: {exc}"
        )
        return EXIT_OK
    logger.info(f"log packaging read from the file as {packaging}")
    # The JSON reader only understands a PgAuditEntry export.
    if packaging == "json" and workload.capture_log_type != TYPE_PGAUDIT:
        logger.warning(
            f"{path} is a JSON log export, which is read only when "
            "capture_log_type is pgaudit. No log window was recorded."
        )
        return EXIT_OK

    already_read = store.log_files_read()
    # Type selects the logger. Packaging selects the reader.
    try:
        if packaging == "json":
            burst = collect_pgaudit_file(
                path, json_export=True, already_read=already_read, logger=logger
            )
        elif packaging == "csv":
            burst = collect_csv_file(
                path,
                audit=workload.capture_log_type == TYPE_PGAUDIT,
                already_read=already_read,
            )
        elif workload.capture_log_type == TYPE_PGAUDIT:
            burst = collect_pgaudit_file(
                path, json_export=False, already_read=already_read, logger=logger
            )
        else:
            burst = collect_stderr_file(path, already_read=already_read, logger=logger)
    except ObjectLoggingError as exc:
        logger.warning(f"{path} cannot be used, so no log window was recorded: {exc}")
        return EXIT_OK
    except (OSError, ValueError) as exc:
        logger.warning(
            f"could not read {path}, so this collect recorded a snapshot "
            f"only: {exc}"
        )
        return EXIT_OK

    sample, _ = sampling(workload.capture_log_type, workload.capture_log_sample_rate)
    burst.update(sample)
    for warning in burst.get("warnings") or []:
        logger.warning(warning)
    # Storing a burst with no file read reports a used window covering nothing.
    if not burst.get("files_read"):
        logger.warning(
            f"no new log records were read: {path} was already read in this "
            "session, and re-reading it would double every count."
        )
        return EXIT_OK
    _report_burst(burst, store.append_burst(burst), logger)
    return EXIT_OK


def _report_burst(burst: Dict[str, Any], path, logger) -> None:
    summary = burst.get("sessions") or {}
    logger.info(
        f"query log {path.name}: {summary.get('statements', 0)} statements "
        f"across {summary.get('sessions', 0)} sessions, "
        f"{summary.get('closed_transactions', 0)} complete transactions"
    )
    rate = burst.get("sample_rate")
    if rate is not None and rate < 1:
        source = (
            "capture_log_sample_rate"
            if burst.get("sample_rate_source") == "config"
            else "the server's log_transaction_sample_rate"
        )
        logger.info(
            f"the log is a sample of {rate:g} of the server's transactions, "
            f"from {source}"
        )
    if summary.get("open_transactions"):
        logger.warning(
            f"{summary['open_transactions']} transaction(s) were still open at "
            "the edge of the window and are marked incomplete. A shape missing "
            "its write reads as read-only, so they are not counted as complete."
        )


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _wait(seconds: int) -> bool:
    """Sleep, returning True when a signal cut the wait short."""
    stopped = []

    def stop(signum, frame):
        stopped.append(signum)

    previous = [
        (number, signal.signal(number, stop))
        for number in (signal.SIGINT, signal.SIGTERM)
    ]
    try:
        deadline = time.monotonic() + seconds
        while not stopped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(1.0, remaining))
    finally:
        for number, handler in previous:
            signal.signal(number, handler)
    return bool(stopped)


def _finalize(args, config, logger) -> int:
    store = WorkloadStore(args.session)
    if not store.exists():
        logger.error(f"no workload session at {args.session}")
        return EXIT_NO_SESSION

    snapshots = store.read_snapshots()
    if not snapshots:
        logger.error("this session has no snapshots yet")
        return EXIT_NO_SESSION

    merged = merge_snapshots(
        snapshots, allow_partial=getattr(args, "allow_partial", False)
    )
    if not merged["usable"]:
        logger.error(merged["reason"])
        return EXIT_USAGE

    workload = _workload_config(config)
    # The directory is named for the capture, so two bundles from the same
    # session, or from different databases, cannot be confused once they are
    # unpacked side by side. --out still wins when the operator names one.
    out_dir = Path(
        getattr(args, "out", None) or store.directory / bundle_dir_name(merged)
    )
    distributions = store.read_distributions()
    if distributions is None and _declares_distributions(workload):
        note = "distributions: declared, but no collect reached the database"
        distributions = {"columns": [], "notes": [note]}
    schema, schema_read = _finalize_schema(store, merged, config, logger)
    manifest = write_bundle(
        out_dir,
        merged,
        schema,
        collector_version=__version__,
        target_schemas=workload.schemas or getattr(config.database, "schemas", None),
        bursts=store.read_bursts(),
        distributions=distributions,
        distributions_hash_values=workload.distributions_hash_values,
        schema_read=schema_read,
    )
    _print_summary(manifest, out_dir, capture_log=workload.capture_log)
    return EXIT_OK


def _finalize_schema(
    store, merged, config, logger
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The schema to render, and when it was read.

    A migration during the window leaves statements that the schema init read
    cannot describe. So finalize reads the schema again when it can connect.
    When it cannot, it renders the stored copy that matches the last snapshot's
    fingerprint, else the schema init read, and the bundle says which. The
    session directory is not changed.
    """
    stored, fallback = _stored_schema(store, merged, logger)
    try:
        connection = _connect(config, logger)
    except Exception as exc:
        logger.warning(
            "could not connect to read the schema again, so schema.sql is the "
            f"schema that {fallback['read']} read: {exc}"
        )
        return stored, {**fallback, "error": str(exc)}
    try:
        schema = _collect_schema(connection, config, logger)
        with connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp() AS now")
            read_at = str(dict(cursor.fetchone())["now"])
    except Exception as exc:
        logger.warning(
            "could not read the schema again, so schema.sql is the schema that "
            f"{fallback['read']} read: {exc}"
        )
        return stored, {**fallback, "error": str(exc)}
    finally:
        connection.close()
    # The analyzer returns an empty result rather than raise.
    if stored.get("table_analysis") and not schema.get("table_analysis"):
        error = "the schema analyzer returned no tables"
        logger.warning(
            f"{error}, so schema.sql is the schema that {fallback['read']} "
            "read. Check the role's privileges."
        )
        return stored, {**fallback, "error": error}
    return schema, {"read": "finalize", "at": read_at}


def _stored_schema(store, merged, logger) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The stored schema that best matches the end of the window, and its source.

    The copy for the last snapshot's fingerprint is the schema at the last
    snapshot. A session from an older version, a last snapshot with no
    fingerprint, or a copy that cannot be read, has only the schema init read.
    """
    window = merged.get("coverage") or {}
    fingerprint = merged.get("schema_fingerprint")
    copy = None
    if fingerprint:
        try:
            copy = store.read_schema_copy(fingerprint)
        except Exception as exc:
            logger.warning(
                "the stored copy of the schema at the last snapshot cannot be "
                f"read, so the schema that init read is the fallback: {exc}"
            )
    if isinstance(copy, dict) and copy.get("schema"):
        return copy["schema"], {
            "read": copy.get("read_by") or "collect",
            "at": copy.get("at"),
            "unchanged_through": window.get("window_end"),
        }
    # init reads the schema, then takes the baseline snapshot.
    return store.read_schema(), {"read": "init", "before": window.get("window_start")}


def _print_summary(
    manifest: Dict[str, Any], out_dir: Path, capture_log: bool = False
) -> None:
    print("")
    print(f"Bundle written to {out_dir}")
    if manifest["covered_seconds"]:
        minutes = manifest["covered_seconds"] / 60
        print(
            f"  measured over:  {minutes:,.0f} minutes of traffic, in "
            f"{manifest['coverage']['intervals_used']} interval(s)"
        )
    else:
        print("  measured over:  no window; these are lifetime totals")
    print(
        f"  queries:        {manifest['statements']['in_workload_sql']} kept "
        f"for planning, of {manifest['statements']['collected']} seen"
    )
    print(f"  times run:      {(manifest['totals'] or {}).get('calls', 0):,.0f}")
    read = manifest["schema"].get("read") or {}
    changes = manifest["schema"].get("changes")
    print(
        f"  schema:         {manifest['schema']['tables']} tables, "
        f"{manifest['schema']['views']} views"
        + (f", read at {read['read']}" if read.get("read") else "")
        + (f", changed {changes} time(s) during the window" if changes else "")
    )
    print(f"  row counts:     {manifest['cardinality']['table_count']} tables")
    if manifest.get("schemas"):
        print(f"  schemas:        {', '.join(manifest['schemas'])}")
    if manifest["schema"]["parse_failures"]:
        print(
            f"  ! {manifest['schema']['parse_failures']} schema statement(s) "
            "could not be re-read and were left out"
        )
    burst = manifest.get("burst") or {}
    if burst.get("used") or burst.get("outside_window"):
        print(
            f"  query log:      {burst['used']} window(s) used, "
            f"{burst['outside_window']} outside this capture"
        )
    distributions = manifest.get("distributions") or {}
    if distributions.get("taken"):
        print(f"  distributions:  {distributions['columns']} column(s) from pg_stats")
    # Printed even when no window was read: the logging is on either way.
    if capture_log:
        print("")
        print("  The capture is over, so turn the logging back off:")
        print("")
        print("    ALTER ROLE app RESET pgaudit.log;")
        print("    ALTER ROLE app RESET pgaudit.log_parameter;")
        print("")
        print("  Without pgAudit, reset log_min_duration_statement instead,")
        print("  and run 'workload init --cleanup' to drop the objects a")
        print("  log_fdw capture creates on the server.")
    if manifest["caveats"]:
        print("")
        print("  Worth knowing about these numbers:")
        for caveat in manifest["caveats"]:
            print(f"  ! {caveat}")
    print("")
    print("Next, compress the bundle and send the archive to your PlanetScale")
    print("migration engineer. They use it to plan the sharding scheme for a")
    print("migration to Neki.")
    print("")
    print(f"  tar -czf {out_dir.name}.tar.gz -C {out_dir.parent} {out_dir.name}")
    print("")
    print(f"See {out_dir / 'README.md'} for what the bundle holds.")


def _cleanup(args, config, logger) -> int:
    """Drop the log_fdw objects an interrupted collect left behind."""
    from planetscale_discovery.workload.burst import drop_leftovers

    connection = _connect(config, logger)
    try:
        result = drop_leftovers(connection, logger=logger)
    finally:
        connection.close()

    print("")
    if not result["found"]:
        print("Nothing to clean up. This server holds no objects from a capture.")
        print("")
        _print_customer_cleanup()
        return EXIT_OK

    for item in result["dropped"]:
        print(f"dropped {item['kind']} {item['name']}")
    for item in result["failed"]:
        print(f"could not drop {item['kind']} {item['name']}: {item['why']}")
    print("")
    print("The log_fdw extension is left installed. Drop it with")
    print("DROP EXTENSION log_fdw if you do not want it.")
    print("")
    _print_customer_cleanup()
    return EXIT_USAGE if result["failed"] else EXIT_OK


def _print_customer_cleanup() -> None:
    """Print the logging reset, which this tool never runs itself."""
    print("Turn the statement logging back off in your own console:")
    print("")
    print("  ALTER ROLE app RESET pgaudit.log;")
    print("  ALTER ROLE app RESET pgaudit.log_parameter;")
    print("")
    print("Without pgAudit, reset log_min_duration_statement instead. Then")
    print("confirm the log volume stops growing. See")
    print("docs/workload_capture.md#turn-the-logging-back-off.")
    print("")


def _check(args, config, logger) -> int:
    """Report what this server can supply. Creates nothing, changes nothing."""
    from planetscale_discovery.workload.burst import LogCaptureProbe, find_leftovers

    connection = _connect(config, logger)
    try:
        capability = CapabilityProbe(connection, logger=logger).run()
        log = LogCaptureProbe(connection, logger=logger).run()
        leftovers = find_leftovers(connection, logger=logger)
    finally:
        connection.close()

    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "capability": capability,
                    "log_capture": log,
                    "leftovers": leftovers,
                },
                indent=2,
                default=str,
            )
        )
        return EXIT_OK

    server = capability["server"]
    print("")
    print(
        f"server:    PostgreSQL {server['version_num']} on {log['provider']}, "
        f"database {server['database']}, role {server['role']}"
    )
    pgss = capability["pg_stat_statements"]
    print(f"aggregate: pg_stat_statements is {pgss['state']}")
    if pgss["state"] != "ok":
        print(f"           -> {pgss['remediation']}")

    print("")
    print("Query log capture: what this server can supply today")
    for name, label_text in (
        ("transaction_shapes", "which statements share a transaction"),
        ("unbiased_transactions", "whole transactions, not sampled statements"),
        ("access_skew", "the values queries carried"),
        ("collectable_over_sql", "the log readable over this connection"),
        ("coverage_against_aggregate", "log coverage measurable against totals"),
    ):
        mark = "yes" if log["tiers"][name] else "no "
        print(f"  {mark}  {label_text}")

    missing = [
        (name, req) for name, req in log["requirements"].items() if not req["available"]
    ]
    if missing:
        print("")
        print("What would have to change")
        for name, req in missing:
            print(f"  {name}: {req['detail']}")
            print(f"    -> {req['remediation']}")

    if log["notes"]:
        print("")
        print("Worth knowing")
        for note in log["notes"]:
            print(f"  ! {note['code']}: {note['detail']}")

    if log["retention"]["known"]:
        print("")
        print(f"Retention: {log['retention']['detail']}")

    pgaudit = log["pgaudit"]
    print("")
    print(f"pgAudit:   {pgaudit['state']} (set capture_log_type: pgaudit to read it)")
    for name, value in pgaudit["settings"].items():
        if value is not None:
            print(f"           {name} = {value}")
    if pgaudit["recommendation"]:
        print(f"           -> {pgaudit['recommendation']}")

    if leftovers:
        print("")
        print("Leftovers: an interrupted capture left these on the server")
        for item in leftovers:
            print(f"           {item['kind']} {item['name']}")
        print("           -> run 'workload init --cleanup' to drop them")

    print("")
    print("This command changed nothing. Every setting above is yours to")
    print("change, in your own console.")
    print("")
    return EXIT_OK


def _status(args, logger) -> int:
    store = WorkloadStore(args.session)
    status = store.status()
    if not status["initialized"]:
        logger.error(f"no workload session at {args.session}")
        return EXIT_NO_SESSION
    print(json.dumps(status, indent=2, default=str))
    return EXIT_OK


def _print_cron_hint(session: str, workload: WorkloadConfig) -> None:
    """Print a ready-to-paste crontab line."""
    # cron starts in the home directory, so a relative --session and the
    # auto-discovery of ./config.yaml both need the cd to resolve.
    workdir = Path.cwd()
    command = (
        "./ps-discovery" if (workdir / "ps-discovery").exists() else "ps-discovery"
    )
    watching = workload.capture_log and workload.capture_log_source == SOURCE_LIVE
    # Minute 17, not the top of the hour when every other agent wakes up.
    print("")
    if watching:
        print(
            f"Each 'collect' watches the query log for "
            f"{workload.capture_log_seconds}s, then takes one snapshot. To collect "
            "hourly, add"
        )
    elif workload.capture_log and workload.capture_log_source == "table":
        print(
            "Each 'collect' takes one snapshot, then reads mysql.slow_log for the "
            f"{workload.capture_log_seconds}s before it. To collect hourly, add"
        )
    elif workload.capture_log:
        print(
            f"Each 'collect' takes one snapshot and reads "
            f"{workload.capture_log_file}. Point that at the window you exported"
        )
        print("before each run. To collect hourly, add")
    else:
        print("Each 'collect' takes one snapshot and exits. To collect hourly, add")
    print("this to the crontab of a user that can write the session directory:")
    print("")
    print(
        f"  17 * * * * cd {workdir} && "
        f"{command} workload collect --session {session}"
    )
    print("")
    print("Two snapshots are the minimum, since a window needs two readings to")
    print("difference. Hourly for two or three days is the intended shape, and")
    print("it should span a peak: a workload measured only at 03:00 is not the")
    print("one you have to shard.")
    if watching:
        print("")
        print(
            f"Keep the interval longer than capture_log_seconds "
            f"({workload.capture_log_seconds}s), or the next collect starts"
        )
        print("before this one returns.")
    print("")
    print(f"Then: {command} workload finalize --session {session}")
