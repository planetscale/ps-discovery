"""The MySQL side of ``ps-discovery workload``: init, collect and finalize.

The command flow, the session store and the exit codes are the PostgreSQL
ones. ``status`` needs no connection and no engine, so it is shared.
"""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from planetscale_discovery import __version__
from planetscale_discovery.config.config_manager import WorkloadConfig
from planetscale_discovery.workload.codes import label
from planetscale_discovery.workload.mysql import burst, capture, histograms, slowlog
from planetscale_discovery.workload.mysql.bundle import (
    bundle_dir_name,
    captured_tables,
    write_bundle,
)
from planetscale_discovery.workload.mysql.merge import merge_snapshots
from planetscale_discovery.workload.store import StatementSpool, WorkloadStore

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NO_SESSION = 2
EXIT_CAP_REACHED = 3
EXIT_CAPABILITY = 5

ENGINE = "mysql"

# What the operator does about each condition that stops init.
REMEDIES = {
    "performance_schema_off": (
        "Set performance_schema = ON in the server's configuration (on RDS and "
        "Aurora, the parameter group; on Cloud SQL, the database flag) and "
        "restart the server."
    ),
    "statement_digests_off": (
        "Turn them on in performance_schema.setup_consumers and "
        "setup_instruments, or set them in the server's configuration so that "
        "they last after a restart. docs/workload_capture.md gives the commands."
    ),
    "digests_unreadable": ("Grant the capture user SELECT ON performance_schema.*."),
    "vtgate": (
        "Connect to a MySQL server directly, not through vtgate. On a sharded "
        "keyspace, the workload is the statements of every shard's server."
    ),
}


def unsupported(workload: WorkloadConfig) -> List[str]:
    """The workload settings that a MySQL capture does not support."""
    problems = []
    if workload.capture_log_source not in burst.LOG_SOURCES:
        problems.append(
            "mysql.workload.capture_log_source must be file or table, got "
            f"{workload.capture_log_source!r}."
        )
    if workload.capture_log_type not in (None, burst.LOG_TYPE):
        problems.append(
            "mysql.workload.capture_log_type must be slow_log, or unset, got "
            f"{workload.capture_log_type!r}. A MySQL capture reads the slow log."
        )
    if workload.capture_log_sample_rate is not None:
        problems.append(
            "mysql.workload.capture_log_sample_rate does not apply to MySQL, "
            "whose slow log is not sampled. Remove it."
        )
    if not 10 <= workload.capture_log_seconds <= 3600:
        problems.append(
            "mysql.workload.capture_log_seconds must be from 10 to 3600, got "
            f"{workload.capture_log_seconds!r}."
        )
    if workload.distributions_hash_values:
        problems.append(
            "mysql.workload.distributions.hash_values does not apply to MySQL. The "
            "planner hashes histogram values when it reads them, and reads no "
            "hashed histogram. Remove it."
        )
    return problems


def handle(command: str, args, config, workload: WorkloadConfig, logger) -> int:
    problems = unsupported(workload)
    if problems:
        for problem in problems:
            logger.error(problem)
        return EXIT_USAGE
    if command == "init":
        return _init(args, config, workload, logger)
    if command == "collect":
        return _collect(args, config, workload, logger)
    if command == "finalize":
        return _finalize(args, config, workload, logger)
    logger.error(f"unknown workload command {command!r}")
    return EXIT_USAGE


def configured_databases(config, workload: WorkloadConfig) -> List[str]:
    """mysql.workload.schemas, else mysql.database, else none: every database."""
    if workload.schemas:
        return list(workload.schemas)
    return [config.mysql.database] if config.mysql.database else []


def _init(args, config, workload: WorkloadConfig, logger) -> int:
    if getattr(args, "cleanup", False):
        logger.info(
            "a MySQL capture creates nothing on the server, so there is nothing "
            "to clean up"
        )
        return EXIT_OK
    if getattr(args, "check", False):
        return _check(args, config, workload, logger)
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

    connection = capture.connect(config.mysql, logger)
    try:
        probed = _probe(connection, logger)
        if probed is None or _stops(probed, args, logger):
            return EXIT_CAPABILITY
        if workload.capture_log:
            _report_log_readiness(connection, workload, logger)

        databases = capture.scope_databases(
            connection, configured_databases(config, workload)
        )
        schema = capture.read_schema(connection, databases)
        if not schema["tables"]:
            logger.warning(
                f"{label('no_tables_in_scope')}: no base table was found in "
                f"{', '.join(databases) or 'any database'}, so no statement "
                "can name a captured table"
            )
        for failed in schema["failed"]:
            logger.warning(
                f"SHOW CREATE TABLE failed for {failed['schema']}.{failed['name']}: "
                f"{failed['error']}"
            )

        reading = None
        if _declares_histograms(workload):
            code, reading = _check_histograms(connection, databases, workload, logger)
            if code != EXIT_OK:
                return code

        # Taken before the session exists, because a condition that stops init
        # writes no session.
        snapshot = capture.take_snapshot(connection, workload.statement_text_max_chars)
        if snapshot["status"] != capture.STATUS_OK:
            _report_warnings(snapshot, logger)
            return EXIT_CAPABILITY

        # Only the probe reads the instruments, so the bundle's W227 caveat
        # comes from the baseline.
        snapshot["untimed_instruments"] = list(probed["untimed"])
        if store.exists():
            moved = Path(f"{args.session}.bak-{time.strftime('%Y%m%dT%H%M%SZ')}")
            Path(args.session).rename(moved)
            logger.warning(f"moved the existing session to {moved}")
        store.create()
        store.write_schema(schema)
        path = store.append_snapshot(snapshot)
        if reading is not None:
            # The baseline's reading, so a session has one before any collect.
            store.write_distributions({**reading, "notes": []})
        _report_warnings(snapshot, logger)
        logger.info(f"baseline snapshot {path.name}")
        logger.info(f"session initialized at {args.session}")

        from planetscale_discovery.workload.cli_workload import _print_cron_hint

        _print_cron_hint(args.session, workload)
        return EXIT_OK
    finally:
        connection.close()


def _probe(connection, logger) -> Optional[Dict[str, Any]]:
    """The probe, or None when the server's settings cannot be read at all."""
    try:
        return capture.probe(connection)
    except Exception as e:
        logger.error(
            f"could not read the server's settings: {e}. Workload capture "
            "needs MySQL 8.0 or later. MariaDB is not supported."
        )
        return None


def _stops(probed: Dict[str, Any], args, logger) -> bool:
    """Report the probe. True when init must stop."""
    for fatal in probed["fatal"]:
        logger.error(f"{label(fatal['code'])}: {fatal['detail']}")
        logger.error(f"  {REMEDIES[fatal['code']]}")
    if probed["fatal"]:
        return True
    if probed["server"]["read_only"] and not getattr(args, "allow_replica", False):
        logger.error(
            f"{label('replica_target')}: this server is read-only, as a replica "
            "is. Its digest table counts only the statements that ran here, so "
            "capture the primary instead, or pass --allow-replica."
        )
        return True
    for warning in probed["warnings"]:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")
    return False


def _check(args, config, workload: WorkloadConfig, logger) -> int:
    """Report what the server supports, and create nothing."""
    connection = capture.connect(config.mysql, logger)
    try:
        probed = _probe(connection, logger)
        if probed is not None and workload.capture_log:
            probed["slow_log"] = _log_settings(connection, workload)
    finally:
        connection.close()
    if probed is None:
        return EXIT_CAPABILITY
    print(json.dumps(probed, indent=2, default=str))
    for warning in (probed.get("slow_log") or {}).get("warnings") or []:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")
    for fatal in probed["fatal"]:
        logger.error(f"{label(fatal['code'])}: {fatal['detail']}")
        logger.error(f"  {REMEDIES[fatal['code']]}")
    for warning in probed["warnings"]:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")
    return EXIT_CAPABILITY if probed["fatal"] else EXIT_OK


def _declares_histograms(workload: WorkloadConfig) -> bool:
    return bool(workload.distributions_by_column or workload.distributions_explicit)


def _check_histograms(
    connection, databases, workload: WorkloadConfig, logger
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """Stop init unless each declared column can be captured, and name them.
    The reading is the baseline's, when init can go on."""
    try:
        targets, problems = histograms.resolve(
            connection,
            databases,
            workload.distributions_by_column,
            workload.distributions_explicit,
        )
        if not problems:
            doc = histograms.read(connection, targets)
    except Exception as e:
        logger.error(
            f"distributions: the histograms cannot be read: {e}. Histograms need "
            "MySQL 8.0 or later, in information_schema.COLUMN_STATISTICS."
        )
        return EXIT_CAPABILITY, None
    if problems:
        for problem in problems:
            logger.error(problem)
        logger.error("Correct mysql.workload.distributions, then run init again.")
        return EXIT_USAGE, None
    logger.info(
        "distributions: init and each collect capture the histogram of these "
        f"{len(targets)} column(s), with its values VERBATIM:"
    )
    for target in targets:
        logger.info(f"  {histograms.name(target)}")
    if doc["missing"]:
        _warn_missing(doc["missing"], logger)
    return EXIT_OK, doc


def _warn_missing(missing: List[Dict[str, str]], logger) -> None:
    logger.warning(
        f"{label('histogram_missing')}: {len(missing)} declared column(s) have no "
        f"histogram yet: {', '.join(histograms.name(m) for m in missing)}. This "
        "tool never creates one, because a histogram changes the optimizer's "
        "plans. To create them, run:"
    )
    for command in histograms.analyze_commands(missing):
        logger.warning(f"  {command}")


def _collect_histograms(store: WorkloadStore, connection, workload, logger) -> None:
    """The declared columns' histograms, stored for finalize. A failed read
    never fails the collect, nor replaces an earlier reading."""
    try:
        databases = store.read_schema().get("databases") or []
        targets, problems = histograms.resolve(
            connection,
            databases,
            workload.distributions_by_column,
            workload.distributions_explicit,
        )
        doc = histograms.read(connection, targets)
        doc["notes"] = problems
    except Exception as e:
        logger.warning(f"distributions: the histogram read failed: {e}")
        if store.read_distributions() is not None:
            return
        # The note ships in coverage.json, so it names the failure and holds
        # no text from the server. The error is in the collect's own output.
        doc = {
            "engine": "mysql",
            "source": histograms.SOURCE,
            "columns": [],
            "missing": [],
            "notes": [
                f"distributions: the histogram read failed ({type(e).__name__}), "
                "so there is no histogram. The collect's output gives the error."
            ],
        }
    store.write_distributions(doc)


def _log_settings(connection, workload: WorkloadConfig) -> Dict[str, Any]:
    """The slow log settings and what they mean, or why they could not be read."""
    source = workload.capture_log_source
    try:
        settings = slowlog.read_settings(connection)
    except Exception as e:
        return {"error": str(e), "warnings": []}
    warnings = burst.settings_warnings(settings, source)
    if source == burst.SOURCE_TABLE:
        try:
            capture.rows(connection, "SELECT 1 FROM mysql.slow_log LIMIT 0")
        except Exception as e:
            warnings.append(
                {
                    "code": "slow_log_table_unavailable",
                    "detail": f"mysql.slow_log cannot be read: {e}. Grant the "
                    "capture role SELECT ON mysql.slow_log",
                }
            )
    return {"settings": settings, "warnings": warnings}


def _report_log_readiness(connection, workload: WorkloadConfig, logger) -> None:
    """Say which values leave with the bundle, and whether the log can be read."""
    print("")
    print(
        "capture_log is on: finalize writes burst.csv, which holds the text of "
        "each statement in the slow log with its literal values."
    )
    if workload.capture_log_source == burst.SOURCE_FILE:
        if workload.capture_log_file:
            logger.info(
                f"each collect reads the slow log file {workload.capture_log_file}, "
                "once in this session"
            )
        else:
            logger.warning(
                "capture_log_source is file, but capture_log_file names no file. "
                "Every collect will stop with a usage error until it does."
            )
    else:
        logger.info(
            "each collect reads mysql.slow_log for the "
            f"{workload.capture_log_seconds}s before its snapshot"
        )
    found = _log_settings(connection, workload)
    if "error" in found:
        logger.warning(f"could not read the slow log settings: {found['error']}")
    for warning in found["warnings"]:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")


def _collect(args, config, workload: WorkloadConfig, logger) -> int:
    store = WorkloadStore(args.session)
    if not store.exists():
        logger.error(
            f"no workload session at {args.session}. Run 'ps-discovery workload "
            f"init --session {args.session}' first, which takes the baseline "
            "snapshot that intervals are measured from."
        )
        return EXIT_NO_SESSION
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

    reads_log = workload.capture_log
    if reads_log and workload.capture_log_source == burst.SOURCE_FILE:
        if not workload.capture_log_file:
            logger.error(
                "capture_log_source is file, which reads an exported slow log, "
                "but capture_log_file names no file."
            )
            return EXIT_USAGE

    reads_file = reads_log and workload.capture_log_source == burst.SOURCE_FILE
    try:
        connection = capture.connect(config.mysql, logger)
    except Exception as e:
        if not reads_file:
            raise
        # An exported file needs no connection, so its window is still read.
        logger.warning(
            "no database connection, so this collect records the query log "
            f"only and takes no snapshot: {e}"
        )
        _file_window(store, workload, logger, snapshot_taken=False)
        return EXIT_OK
    try:
        snapshot = capture.take_snapshot(connection, workload.statement_text_max_chars)
        # After the snapshot, so the window ends inside the interval it closes.
        if (
            reads_log
            and workload.capture_log_source == burst.SOURCE_TABLE
            and snapshot["status"] == capture.STATUS_OK
        ):
            _table_window(store, connection, snapshot, workload, logger)
        # A failed snapshot can mean a lost connection, and a failed read
        # would add nothing to the reading the session already holds.
        if _declares_histograms(workload) and snapshot["status"] == capture.STATUS_OK:
            _collect_histograms(store, connection, workload, logger)
    finally:
        connection.close()
    path = store.append_snapshot(snapshot)
    _report_warnings(snapshot, logger)
    if reads_file:
        _file_window(store, workload, logger)
    if snapshot["status"] != capture.STATUS_OK:
        logger.error(f"snapshot {path.name} read nothing; its warnings above say why")
        return EXIT_USAGE
    logger.info(f"snapshot {path.name}")
    return EXIT_OK


def _store_window(
    store: WorkloadStore, window: Dict[str, Any], spool: StatementSpool, logger
) -> None:
    """Store a query log window, with its statements beside it."""
    stored = store.append_burst(window, spool)
    logger.info(
        f"query log window {stored.name}: {spool.count} statements from "
        f"{window['window_start']} to {window['window_end']}"
    )
    _report_warnings(window, logger)


def _table_window(
    store: WorkloadStore,
    connection,
    snapshot: Dict[str, Any],
    workload: WorkloadConfig,
    logger,
) -> None:
    """mysql.slow_log for the capture_log_seconds before the snapshot."""
    spool = store.spool()
    try:
        settings = slowlog.read_settings(connection)
        end = datetime.fromisoformat(snapshot["captured_at_server"])
        started = end - timedelta(seconds=snapshot["server"]["uptime"])
        window = burst.from_table(
            connection,
            end,
            workload.capture_log_seconds,
            started,
            settings,
            spool.write,
        )
    except Exception as e:
        spool.discard()
        logger.warning(
            f"{label('slow_log_table_unavailable')}: mysql.slow_log could not be "
            f"read, so this collect recorded a snapshot only: {e}"
        )
        return
    window["warnings"] = (
        burst.settings_warnings(settings, burst.SOURCE_TABLE) + window["warnings"]
    )
    _store_window(store, window, spool, logger)


def _file_window(
    store: WorkloadStore, workload: WorkloadConfig, logger, snapshot_taken=True
) -> None:
    """The exported slow log, unless an earlier collect read it. Its
    statements go to the session as they are read."""
    path = str(workload.capture_log_file)
    spool = store.spool()
    try:
        window = burst.from_file(path, store.log_files_read(), spool.write)
    except (OSError, ValueError) as e:
        spool.discard()
        logger.warning(
            f"could not read {path}, so this collect recorded "
            f"{'a snapshot only' if snapshot_taken else 'nothing'}: {e}"
        )
        return
    if window is None:
        spool.discard()
        logger.warning(
            f"no query log was read: an earlier collect in this session read "
            f"{path}, and reading it again would count each statement twice."
        )
        return
    _store_window(store, window, spool, logger)


def _finalize(args, config, workload: WorkloadConfig, logger) -> int:
    store = WorkloadStore(args.session)
    if not store.exists():
        logger.error(f"no workload session at {args.session}")
        return EXIT_NO_SESSION
    merged = merge_snapshots(store.read_snapshots())
    if not merged["usable"]:
        logger.error(merged["reason"])
        windows = len(store.burst_paths())
        if windows:
            # A collect that cannot connect still stores a file's window.
            logger.error(
                f"The session holds {windows} query log window(s), which are "
                "kept. burst.csv places them between the capture's first and "
                "last snapshots, and a collect takes a snapshot only when it "
                "can connect to the server. Run 'workload collect' when the "
                "server is reachable, then finalize again."
            )
        return EXIT_USAGE

    stored = store.read_schema()
    try:
        connection = capture.connect(config.mysql, logger)
        try:
            schema = capture.read_schema(connection, stored.get("databases") or [])
        finally:
            connection.close()
        source = "finalize"
    except Exception as e:
        logger.warning(
            f"could not read the schema again, so schema.sql is the schema from "
            f"init, read at {stored.get('read_at')}: {e}"
        )
        schema, source = stored, "init"

    out_dir = Path(
        getattr(args, "out", None) or store.directory / bundle_dir_name(merged)
    )
    reading = store.read_distributions()
    tier = reading if reading and reading.get("engine") == "mysql" else None
    log = None
    bursts = store.read_bursts()
    if bursts:
        out_dir.mkdir(parents=True, exist_ok=True)
        log = burst.build(
            bursts,
            merged["start"],
            merged["end"],
            captured_tables(schema),
            store.read_statements,
            out_dir / "burst.csv",
        )
    result = write_bundle(
        out_dir, merged, schema, __version__, source, log, histograms=tier
    )
    coverage = result["coverage"]
    print("")
    print(f"Bundle written to {out_dir}")
    print(
        f"  measured over:  {merged['covered_seconds'] / 60:,.0f} minutes of "
        f"traffic, in {len(merged['intervals'])} interval(s)"
    )
    print(
        f"  statements:     {result['included_statements']} in workload.csv, "
        f"{sum(e['statements'] for e in coverage['excluded'].values())} left out"
    )
    print(f"  times run:      {coverage['digest_calls']:,}")
    print(f"  schema:         {len(schema.get('tables') or [])} tables")
    if log is not None:
        counted = log["coverage"]
        print(
            f"  burst.csv:      {counted['statements_kept']} statements with their "
            f"values, from {len(counted['windows'])} window(s); "
            f"{counted['statements_left_out']} left out"
        )
    if tier is not None:
        print(f"  histograms.tsv: {len(tier['columns'])} column(s), with their values")
    for caveat in result["caveats"]:
        print(f"  ! {caveat}")
    if log is not None:
        print("")
        print(
            "This tool changed no server setting. If you changed slow_query_log, "
            "long_query_time, min_examined_row_limit or log_output for this "
            "capture, set them back now."
        )
    return EXIT_OK


def _report_warnings(snapshot: Dict[str, Any], logger) -> None:
    for warning in snapshot.get("warnings") or []:
        logger.warning(f"{label(warning['code'])}: {warning['detail']}")
