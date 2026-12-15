"""
PlanetScale Discovery Tools - Unified CLI

Main command-line interface for database and cloud infrastructure discovery.
"""

import argparse
import os
import sys
import json
from pathlib import Path
from typing import Dict, Any, List

from .config.config_manager import (
    ConfigManager,
    apply_providers_override,
    resolve_modules,
)
from .cloud.discovery import CloudDiscoveryTool
from .common.base_analyzer import READ_FAILED
from .common.utils import setup_logging, generate_timestamp
from . import __version__


def create_main_parser() -> argparse.ArgumentParser:
    """Create the main argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "PlanetScale Discovery Tools - Comprehensive database "
            "and cloud infrastructure discovery"
        ),
        epilog="""
Examples:
  # Config-driven (recommended): runs whatever ./config.yaml declares.
  # Auto-discovers ./config.yaml when --config is omitted.
  ps-discovery
  ps-discovery --config full-config.yaml

  # Or run a specific scope directly:
  ps-discovery database --host localhost -d mydb -u postgres
  ps-discovery database --engine mysql --host localhost -u root -W
  ps-discovery cloud --config cloud-config.yaml
  ps-discovery both --config full-config.yaml

  # Generate a configuration template
  ps-discovery config-template --output config.yaml

Global options (--config, --engine, --providers, --output-dir, --log-level)
may be used with no subcommand: `ps-discovery --config config.yaml`.
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Shared run options on the top-level parser so a bare `ps-discovery`
    # (no subcommand) and `ps-discovery --config x` both parse.
    add_shared_run_args(parser)

    # Create subparsers. Not required: omitting a subcommand runs from config.
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Database discovery subcommand
    db_parser = subparsers.add_parser(
        "database", help="Database discovery (use --engine to select postgres or mysql)"
    )
    add_shared_run_args(db_parser, suppress_defaults=True)
    add_database_args(db_parser)

    # Cloud discovery subcommand
    cloud_parser = subparsers.add_parser("cloud", help="Cloud infrastructure discovery")
    add_shared_run_args(cloud_parser, suppress_defaults=True)
    add_cloud_args(cloud_parser)

    # Combined discovery subcommand
    both_parser = subparsers.add_parser(
        "both", help="Combined database and cloud discovery"
    )
    add_shared_run_args(both_parser, suppress_defaults=True)
    add_database_args(both_parser)
    add_cloud_args(both_parser)

    # Workload capture subcommand (opt-in; for Neki sharding design).
    # Registered from its own module, which is handed the two arg-group helpers
    # rather than importing them, to avoid a circular import.
    from planetscale_discovery.workload.cli_workload import add_workload_parser

    add_workload_parser(subparsers)

    # Configuration template subcommand
    config_parser = subparsers.add_parser(
        "config-template", help="Generate configuration template"
    )
    config_parser.add_argument(
        "--output",
        required=True,
        help="Output file for the configuration template (.yaml or .yml)",
    )
    config_parser.add_argument(
        "--providers",
        help="Comma-separated list of cloud providers to include (aws,gcp,azure,supabase,heroku,neon,render,planetscale,snowflake). If not specified, only database and output sections are generated.",
        default=None,
    )
    config_parser.add_argument(
        "--engines",
        help="Comma-separated list of database engines to include (postgres,mysql). Default: postgres.",
        default=None,
    )

    return parser


def add_shared_run_args(
    parser: argparse.ArgumentParser, suppress_defaults: bool = False
) -> None:
    """Add run options that are valid with or without a subcommand.

    These live on both the top-level parser and each run subparser. On the
    subparsers we use ``argparse.SUPPRESS`` as the default so that an option
    given at the top level (before the subcommand) is not clobbered by the
    subparser's default when the same option is omitted after the subcommand.
    """

    def default(value):
        return argparse.SUPPRESS if suppress_defaults else value

    group = parser.add_argument_group("Common Options")

    group.add_argument(
        "--config",
        "-c",
        type=str,
        default=default(None),
        help="Configuration file (YAML). Defaults to ./config.yaml if present.",
    )

    group.add_argument(
        "--output-dir",
        "-o",
        type=str,
        default=default(None),
        help="Output directory for reports (overrides output.output_dir from config)",
    )

    group.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=default("INFO"),
        help="Logging level",
    )

    group.add_argument(
        "--log-file", type=str, default=default(None), help="Log file path"
    )

    group.add_argument(
        "--local-summary",
        action="store_true",
        default=default(False),
        help="Generate a local markdown summary for debugging. This file stays on your machine and is not sent anywhere.",
    )

    group.add_argument(
        "--engine",
        choices=["postgres", "mysql"],
        default=default(None),
        help="Database engine to discover (overrides engine from config; defaults to postgres if unset)",
    )

    group.add_argument(
        "--providers",
        default=default(None),
        help=(
            "Comma-separated list of cloud providers (aws,gcp,azure,supabase,heroku,neon,render,planetscale,snowflake). "
            "Overrides the enabled providers in the config file."
        ),
    )


def add_database_args(parser: argparse.ArgumentParser) -> None:
    """Add common database connection arguments (shared by postgres and mysql)."""
    db_group = parser.add_argument_group("Database Discovery Options")

    db_group.add_argument("--host", help="Database server host")

    db_group.add_argument("--port", "-p", help="Database server port", type=int)

    db_group.add_argument("--database", "-d", help="Database name", required=False)

    db_group.add_argument("--username", "-u", help="Database username")

    db_group.add_argument(
        "--password", "-W", action="store_true", help="Prompt for password"
    )

    db_group.add_argument(
        "--analyzers",
        help="Comma-separated list of analyzers to run",
        default=None,
    )

    db_group.add_argument(
        "--ssl-mode",
        help=(
            "SSL mode. PostgreSQL/CockroachDB: disable, allow, prefer, require, "
            "verify-ca, verify-full. MySQL: disabled, preferred, required, "
            "verify-ca, verify-identity."
        ),
        default=None,
    )

    db_group.add_argument(
        "--mysql-ssl-ca",
        help="Path to CA certificate (required for verify-ca / verify-identity)",
        default=None,
    )

    db_group.add_argument(
        "--mysql-ssl-cert",
        help="Path to client certificate (optional, for mutual TLS)",
        default=None,
    )

    db_group.add_argument(
        "--mysql-ssl-key",
        help="Path to client private key (optional, for mutual TLS)",
        default=None,
    )

    db_group.add_argument(
        "--ssl-root-cert",
        help="Path to CA certificate for PostgreSQL/CockroachDB (sslrootcert)",
        default=None,
    )
    db_group.add_argument(
        "--ssl-cert",
        help="Path to client certificate for PostgreSQL/CockroachDB (sslcert)",
        default=None,
    )
    db_group.add_argument(
        "--ssl-key",
        help="Path to client key for PostgreSQL/CockroachDB (sslkey)",
        default=None,
    )


def add_cloud_args(parser: argparse.ArgumentParser) -> None:
    """Add cloud-specific arguments."""
    cloud_group = parser.add_argument_group("Cloud Discovery Options")

    cloud_group.add_argument(
        "--regions", help="Comma-separated list of regions to analyze"
    )

    cloud_group.add_argument(
        "--aws-profile", help="AWS profile to use for authentication"
    )

    cloud_group.add_argument("--gcp-project", help="GCP project ID")

    cloud_group.add_argument("--gcp-key", help="Path to GCP service account key file")

    cloud_group.add_argument("--azure-subscription", help="Azure subscription ID")

    cloud_group.add_argument(
        "--azure-resource-groups",
        help="Comma-separated list of Azure resource groups to scan "
        "(default: the whole subscription)",
    )

    cloud_group.add_argument(
        "--target-database",
        help="Target specific database identifier for focused analysis",
    )

    cloud_group.add_argument(
        "--heroku-api-key",
        help="Heroku API key for authentication",
    )

    cloud_group.add_argument(
        "--heroku-target-app",
        help="Target specific Heroku app for focused analysis",
    )

    cloud_group.add_argument(
        "--neon-api-key",
        help="Neon API key for authentication",
    )

    cloud_group.add_argument(
        "--neon-target-project",
        help="Target specific Neon project for focused analysis",
    )

    cloud_group.add_argument(
        "--neon-org-id",
        help="Filter Neon projects to a specific organization",
    )

    cloud_group.add_argument(
        "--render-api-key",
        help="Render API key for authentication",
    )

    cloud_group.add_argument(
        "--render-owner-id",
        help="Limit Render discovery to one workspace (owner ID)",
    )

    cloud_group.add_argument(
        "--render-target-database",
        help="Target a specific Render Postgres database (ID or name)",
    )

    cloud_group.add_argument(
        "--planetscale-service-token-id",
        help="PlanetScale service token ID for authentication",
    )

    cloud_group.add_argument(
        "--planetscale-service-token",
        help="PlanetScale service token for authentication",
    )

    cloud_group.add_argument(
        "--planetscale-organization",
        help="Filter PlanetScale discovery to a specific organization",
    )

    cloud_group.add_argument(
        "--planetscale-target-database",
        help="Target specific PlanetScale database for focused analysis",
    )

    cloud_group.add_argument(
        "--snowflake-account",
        help="Snowflake account locator for Postgres inventory",
    )

    cloud_group.add_argument(
        "--snowflake-user",
        help="Snowflake user for account inventory",
    )

    cloud_group.add_argument(
        "--snowflake-role",
        help="Snowflake role used for SHOW / DESCRIBE POSTGRES INSTANCE",
    )

    cloud_group.add_argument(
        "--snowflake-private-key-path",
        help="Path to the Snowflake key-pair private key (PEM)",
    )


VALID_DATABASE_ANALYZERS = [
    "config",
    "schema",
    "performance",
    "security",
    "features",
    "data_size",
]

VALID_MYSQL_ANALYZERS = [
    "config",
    "schema",
    "performance",
    "replication",
    "security",
    "features",
]


def run_database_discovery(config: Any, args: argparse.Namespace) -> Dict[str, Any]:
    """Run database discovery."""
    from .database.discovery import DatabaseDiscoveryTool

    # Override analyzer modules from CLI --analyzers flag
    analyzers = getattr(args, "analyzers", None)
    if analyzers:
        requested = analyzers.split(",")
        invalid = [a for a in requested if a not in VALID_DATABASE_ANALYZERS]
        if invalid:
            valid_list = ", ".join(VALID_DATABASE_ANALYZERS)
            print(
                f"Error: Invalid analyzer(s): {', '.join(invalid)}\n"
                f"Valid analyzers are: {valid_list}",
                file=sys.stderr,
            )
            sys.exit(1)
        config.database_analyzers = requested

    # Validate required database parameters
    if not config.database.database:
        raise ValueError("Database name is required for database discovery")

    if not config.database.username:
        raise ValueError("Username is required for database discovery")

    # Run database discovery
    db_tool = DatabaseDiscoveryTool(config)
    return db_tool.discover()


def run_mysql_discovery(config: Any, args: argparse.Namespace) -> Dict[str, Any]:
    """Run MySQL discovery."""
    from .database.mysql_discovery import MySQLDiscoveryTool

    # Override analyzer modules from CLI --analyzers flag
    analyzers = getattr(args, "analyzers", None)
    if analyzers:
        requested = analyzers.split(",")
        invalid = [a for a in requested if a not in VALID_MYSQL_ANALYZERS]
        if invalid:
            valid_list = ", ".join(VALID_MYSQL_ANALYZERS)
            print(
                f"Error: Invalid MySQL analyzer(s): {', '.join(invalid)}\n"
                f"Valid analyzers are: {valid_list}",
                file=sys.stderr,
            )
            sys.exit(1)
        config.mysql_analyzers = requested

    # Run MySQL discovery
    mysql_tool = MySQLDiscoveryTool(config)
    return mysql_tool.discover()


def run_cloud_discovery(config: Any, args: argparse.Namespace) -> Dict[str, Any]:
    """Run cloud discovery.

    Cloud-specific flags only exist on the cloud/both subparsers, so read them
    defensively — a config-driven run (no subcommand) won't have them.
    """
    # Override config with command line arguments. --providers is already
    # applied in main() before module resolution; re-applying here is harmless
    # and keeps this entry point usable on its own.
    providers_arg = getattr(args, "providers", None)
    if providers_arg:
        apply_providers_override(config, providers_arg.split(","))

    regions = getattr(args, "regions", None)
    if regions:
        regions = regions.split(",")
        if config.aws.enabled:
            config.aws.regions = regions
        if config.gcp.enabled:
            config.gcp.regions = regions
        if config.azure.enabled:
            config.azure.regions = regions

    if getattr(args, "aws_profile", None):
        config.aws.profile = args.aws_profile

    if getattr(args, "gcp_project", None):
        config.gcp.project_id = args.gcp_project

    if getattr(args, "gcp_key", None):
        config.gcp.service_account_key = args.gcp_key

    if getattr(args, "azure_subscription", None):
        config.azure.subscription_id = args.azure_subscription

    if getattr(args, "azure_resource_groups", None):
        config.azure.resource_groups = [
            group.strip()
            for group in args.azure_resource_groups.split(",")
            if group.strip()
        ]

    # Set target database for focused analysis
    if getattr(args, "target_database", None):
        config.target_database = args.target_database

    # Heroku-specific overrides
    if hasattr(args, "heroku_api_key") and args.heroku_api_key:
        config.heroku.api_key = args.heroku_api_key

    if hasattr(args, "heroku_target_app") and args.heroku_target_app:
        config.heroku.target_app = args.heroku_target_app

    # Neon-specific overrides
    if hasattr(args, "neon_api_key") and args.neon_api_key:
        config.neon.api_key = args.neon_api_key

    if hasattr(args, "neon_target_project") and args.neon_target_project:
        config.neon.target_project = args.neon_target_project

    if hasattr(args, "neon_org_id") and args.neon_org_id:
        config.neon.org_id = args.neon_org_id

    # Render-specific overrides
    if getattr(args, "render_api_key", None):
        config.render.api_key = args.render_api_key

    if getattr(args, "render_owner_id", None):
        config.render.owner_id = args.render_owner_id

    if getattr(args, "render_target_database", None):
        config.render.target_database = args.render_target_database

    # PlanetScale-specific overrides
    if (
        hasattr(args, "planetscale_service_token_id")
        and args.planetscale_service_token_id
    ):
        config.planetscale.service_token_id = args.planetscale_service_token_id

    if hasattr(args, "planetscale_service_token") and args.planetscale_service_token:
        config.planetscale.service_token = args.planetscale_service_token

    if hasattr(args, "planetscale_organization") and args.planetscale_organization:
        config.planetscale.organization = args.planetscale_organization

    if (
        hasattr(args, "planetscale_target_database")
        and args.planetscale_target_database
    ):
        config.planetscale.target_database = args.planetscale_target_database

    if getattr(args, "snowflake_account", None):
        config.snowflake.account = args.snowflake_account

    if getattr(args, "snowflake_user", None):
        config.snowflake.user = args.snowflake_user

    if getattr(args, "snowflake_role", None):
        config.snowflake.role = args.snowflake_role

    if getattr(args, "snowflake_private_key_path", None):
        config.snowflake.private_key_path = args.snowflake_private_key_path

    # Run cloud discovery
    cloud_tool = CloudDiscoveryTool(config)
    return cloud_tool.discover()


def _cockroach_inventory(analysis: Dict, db_results: Dict) -> Dict[str, Any]:
    """Shared CockroachDB table/size figures for markdown and the summary.

    A failed or unassessed size read is not quoted as 0 tables / 0 bytes.
    """
    catalog = list(analysis.get("schema", {}).get("database_catalog") or [])
    tables = analysis.get("schema", {}).get("table_analysis") or []
    current = (db_results.get("connection_info") or {}).get("current_database")
    if current:
        catalog = [db for db in catalog if db.get("database_name") == current]
    gaps = db_results.get("analysis_gaps") or []
    unread = any((row.get("read_status") or "ok") != "ok" for row in catalog) or any(
        gap.get("type") == "cockroach_unassessed" for gap in gaps
    )
    if unread:
        return {"available": False, "tables": None, "logical_size_bytes": None}
    logical = sum(int(db.get("size_bytes") or 0) for db in catalog)
    if not logical:
        logical = sum(int(t.get("total_size_bytes") or 0) for t in tables)
    return {
        "available": True,
        "tables": len(tables),
        "logical_size_bytes": logical,
    }


def _db_summary_lines_cockroach(
    analysis: Dict, conn_info: Dict, db_results: Dict
) -> List[str]:
    """Generate markdown lines for a CockroachDB discovery report."""
    lines = ["## Database", ""]
    flavor = db_results.get("flavor") or {}
    version_info = analysis.get("config", {}).get("version_info", {})
    product = flavor.get("version") or version_info.get("product_version") or "unknown"
    lines.append(f"- **Engine:** CockroachDB {product}")
    if conn_info.get("current_database"):
        lines.append(f"- **Database:** {conn_info['current_database']}")
    cluster = analysis.get("config", {}).get("cockroach_cluster", {})
    if cluster.get("node_count") is not None:
        lines.append(f"- **Nodes:** {cluster['node_count']}")
    rf = cluster.get("replication_factor_configured")
    if rf is not None:
        lines.append(f"- **Replication factor (configured):** {rf}")
    inventory = _cockroach_inventory(analysis, db_results)
    if not inventory["available"]:
        lines.append("- **Tables:** unavailable (see analysis gaps)")
        lines.append(
            "- **Logical size (1 copy, live_bytes):** unavailable (see analysis gaps)"
        )
    else:
        lines.append(f"- **Tables:** {inventory['tables']}")
        lines.append(
            "- **Logical size (1 copy, live_bytes):** "
            f"{_format_bytes(inventory['logical_size_bytes'])}"
        )
    features = analysis.get("features", {}).get("cockroach_features", {})
    if features:
        lines.append(
            "- **CockroachDB-only features:** "
            f"unique_rowid={len(features.get('unique_rowid') or [])}, "
            f"hash-sharded={len(features.get('hash_sharded_indexes') or [])}, "
            f"REGIONAL BY ROW={len(features.get('regional_by_row') or [])}, "
            f"column families={len(features.get('column_families') or [])}"
        )
    lines.append(
        "- **Migration note:** downtime COPY cutover only "
        "(text or CSV COPY (SELECT ...)). Do not use pgcopydb or pg_dump. "
        "Custom changefeed applier is not provided."
    )
    priv = analysis.get("config", {}).get("discovery_privileges") or {}
    missing = [g.get("privilege") for g in priv.get("gaps") or [] if g.get("privilege")]
    if missing:
        lines.append(f"- **Privilege gaps:** {', '.join(missing)}")
    over = cluster.get("over_replicated_zones") or []
    if over:
        lines.append(
            "- **Over-replicated zones:** "
            + ", ".join(
                f"{z.get('target')} ({z.get('num_replicas')} replicas / {z.get('node_count')} nodes)"
                for z in over
            )
        )
    lines.append("")
    return lines


def _db_summary_lines_postgres(analysis: Dict, conn_info: Dict) -> List[str]:
    """Generate markdown lines for PostgreSQL database summary."""
    lines = ["## Database", ""]

    config_results = analysis.get("config", {})
    if "version_info" in config_results:
        version_info = config_results["version_info"]
        major = version_info.get("major_version", "Unknown")
        lines.append(f"- **PostgreSQL Version:** {major}")

    if conn_info.get("current_database"):
        lines.append(f"- **Database:** {conn_info['current_database']}")

    schema_results = analysis.get("schema", {})
    if "database_catalog" in schema_results:
        db_count = len(schema_results["database_catalog"])
        lines.append(f"- **Databases:** {db_count}")

    if "table_analysis" in schema_results:
        table_count = len(schema_results["table_analysis"])
        total_size = sum(
            t.get("total_size_bytes", 0) for t in schema_results["table_analysis"]
        )
        lines.append(f"- **Tables:** {table_count}")
        if total_size > 0:
            lines.append(f"- **Total Size:** {_format_bytes(total_size)}")

    citus_results = analysis.get("citus", {})
    if "summary" in citus_results:
        citus_summary = citus_results["summary"]
        version = citus_results.get("version", {}).get("extension_version", "")
        counts = citus_summary.get("table_counts", {})
        lines.append(
            f"- **Citus:** {version}, {citus_summary.get('node_count', 0)} node(s)"
        )
        lines.append(
            "- **Citus Tables:** "
            + ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items()))
        )
        storage = citus_summary.get("cluster_storage_bytes")
        if storage is not None:
            lines.append(f"- **Cluster Storage:** {_format_bytes(storage)}")

    features_results = analysis.get("features", {})
    if "extensions_analysis" in features_results:
        extensions = features_results["extensions_analysis"].get(
            "installed_extensions", []
        )
        if extensions:
            ext_names = [e.get("extname", "") for e in extensions]
            lines.append(
                f"- **Extensions ({len(extensions)}):** {', '.join(ext_names)}"
            )

    security_results = analysis.get("security", {})
    if "user_role_analysis" in security_results:
        user_analysis = security_results["user_role_analysis"]
        if "summary" in user_analysis:
            summary = user_analysis["summary"]
            user_count = summary.get("user_count", 0)
            role_count = summary.get("role_count", 0)
            lines.append(f"- **Users:** {user_count}, **Roles:** {role_count}")

    perf_results = analysis.get("performance", {})
    if "connection_analysis" in perf_results:
        conn = perf_results["connection_analysis"]
        if "connection_summary" in conn:
            conn_summary = conn["connection_summary"]
            lines.append(
                f"- **Connections:** {conn_summary.get('total_connections', 0)} total, "
                f"{conn_summary.get('active_connections', 0)} active"
            )

    if (
        "replication_lag" in perf_results
        and "error" not in perf_results["replication_lag"]
    ):
        repl_info = perf_results["replication_lag"]
        is_standby = repl_info.get("is_standby", False)
        if is_standby:
            lines.append("- **Replication:** Standby (replica)")
        else:
            replica_count = repl_info.get("replication_summary", {}).get(
                "total_replicas", 0
            )
            if replica_count > 0:
                lines.append(
                    f"- **Replication:** Primary with {replica_count} replica(s)"
                )
            else:
                lines.append("- **Replication:** Primary (no active replicas)")

    lines.append("")
    return lines


def _db_summary_lines_mysql(analysis: Dict, conn_info: Dict) -> List[str]:
    """Generate markdown lines for MySQL database summary."""
    lines = ["## MySQL Database", ""]

    config_results = analysis.get("config", {})
    if "version_info" in config_results:
        version_info = config_results["version_info"]
        lines.append(
            f"- **MySQL Version:** {version_info.get('version_string', 'Unknown')} "
            f"({version_info.get('distribution', 'MySQL')})"
        )

    # Source platform
    cloud_platform = config_results.get("cloud_platform", {})
    platform = cloud_platform.get("platform", "")
    platform_labels = {
        "aws_rds": "Amazon RDS for MySQL",
        "aws_aurora": "Amazon Aurora MySQL",
        "gcp_cloudsql": "Google Cloud SQL for MySQL",
        "azure": "Azure Database for MySQL",
        "planetscale": "PlanetScale (Vitess)",
    }
    if platform in platform_labels:
        detail = cloud_platform.get("details", {}).get("aurora_version", "")
        label = f"Aurora {detail}" if detail else platform_labels[platform]
        lines.append(f"- **Source:** {label}")

    if conn_info.get("current_user"):
        lines.append(f"- **User:** {conn_info['current_user']}")

    schema_results = analysis.get("schema", {})
    db_list = schema_results.get("database_catalog", [])
    if db_list:
        lines.append(
            f"- **Databases:** {len(db_list)} ({', '.join(db_list[:10])}{'...' if len(db_list) > 10 else ''})"
        )

    tables = schema_results.get("table_analysis", [])
    if tables:
        total_size = sum(t.get("total_size_bytes", 0) for t in tables)
        lines.append(f"- **Tables:** {len(tables)}")
        if total_size > 0:
            lines.append(f"- **Total Size:** {_format_bytes(total_size)}")

    features = analysis.get("features", {})
    tech = features.get("technologies_detected", {})
    detected = [k for k, v in tech.items() if v is True]
    if detected:
        lines.append(f"- **Technologies:** {', '.join(detected)}")

    security = analysis.get("security", {})
    user_summary = security.get("user_summary", {})
    if "total_users" in user_summary:
        lines.append(f"- **Users:** {user_summary['total_users']}")

    replication = analysis.get("replication", {})
    if replication.get("binlog_format"):
        lines.append(f"- **Binlog Format:** {replication['binlog_format']}")

    retention = replication.get("binlog_retention", {})
    ret_hours = retention.get("retention_hours", 0)
    if ret_hours > 0:
        lines.append(f"- **Binlog Retention:** {ret_hours}h")

    if replication.get("replica_status"):
        lines.append("- **Replication:** Replica")

    lines.append("")
    return lines


def generate_summary_markdown(
    combined_results: Dict[str, Any], output_path: Path
) -> None:
    """Generate a single neutral summary markdown from combined results."""
    lines: List[str] = []

    # Header
    lines.extend(
        [
            "# Discovery Summary",
            "",
            f"**Generated:** {combined_results.get('timestamp', 'Unknown')}",
            f"**Tool Version:** {combined_results.get('discovery_version', 'Unknown')}",
            "",
            "---",
            "",
        ]
    )

    # Overview table - which modules ran
    lines.extend(["## Overview", ""])
    lines.extend(
        [
            "| Module | Status |",
            "|--------|--------|",
        ]
    )
    if combined_results.get("database_results"):
        lines.append("| Database | Completed |")
    if combined_results.get("cloud_results"):
        lines.append("| Cloud | Completed |")
    lines.append("")

    # Database section
    db_results = combined_results.get("database_results")
    if db_results:
        analysis = db_results.get("analysis_results", {})
        conn_info = db_results.get("connection_info", {})
        engine = db_results.get("engine", "postgres")

        if engine == "mysql":
            lines.extend(_db_summary_lines_mysql(analysis, conn_info))
        elif engine == "cockroachdb":
            lines.extend(_db_summary_lines_cockroach(analysis, conn_info, db_results))
        else:
            lines.extend(_db_summary_lines_postgres(analysis, conn_info))

    # Cloud section
    cloud_results = combined_results.get("cloud_results")
    if cloud_results:
        lines.extend(["## Cloud Infrastructure", ""])
        providers = cloud_results.get("providers", {})
        cloud_summary = cloud_results.get("summary", {})

        if cloud_summary.get("providers_discovered"):
            lines.append(
                f"- **Providers:** {', '.join(p.upper() for p in cloud_summary['providers_discovered'])}"
            )
        if cloud_summary.get("total_regions", 0) > 0:
            lines.append(f"- **Regions:** {cloud_summary['total_regions']}")
        if cloud_summary.get("total_databases", 0) > 0:
            lines.append(
                f"- **Database Instances:** {cloud_summary['total_databases']}"
            )
        if cloud_summary.get("total_clusters", 0) > 0:
            lines.append(f"- **Database Clusters:** {cloud_summary['total_clusters']}")
        lines.append("")

        # Per-provider detail
        for provider_name, provider_data in providers.items():
            provider_summary = provider_data.get("summary", {})
            resources = provider_data.get("resources", {})

            lines.append(f"### {provider_name.upper()}")
            lines.append("")

            if provider_name == "aws":
                # Collect all instances and clusters across regions
                all_rds = []
                all_aurora = []
                for region, rdata in resources.items():
                    for inst in rdata.get("rds_instances", []):
                        all_rds.append(inst)
                    for cl in rdata.get("aurora_clusters", []):
                        all_aurora.append(cl)

                if all_rds:
                    lines.extend(
                        [
                            "#### RDS Instances",
                            "",
                            "| Instance | Engine | Version | Class | Storage | Multi-AZ | Status |",
                            "|----------|--------|---------|-------|---------|----------|--------|",
                        ]
                    )
                    for inst in all_rds:
                        lines.append(
                            f"| {inst.get('db_instance_identifier', '')} "
                            f"| {inst.get('engine', '')} "
                            f"| {inst.get('engine_version', '')} "
                            f"| {inst.get('db_instance_class', '')} "
                            f"| {inst.get('allocated_storage', '')}GB {inst.get('storage_type', '')} "
                            f"| {'Yes' if inst.get('multi_az') else 'No'} "
                            f"| {inst.get('status', '')} |"
                        )
                    lines.append("")

                if all_aurora:
                    lines.extend(
                        [
                            "#### Aurora Clusters",
                            "",
                            "| Cluster | Engine | Version | Members | Multi-AZ | Storage | Status |",
                            "|---------|--------|---------|---------|----------|---------|--------|",
                        ]
                    )
                    for cl in all_aurora:
                        member_count = len(cl.get("cluster_members", []))
                        storage = cl.get("allocated_storage", "")
                        storage_str = f"{storage}GB" if storage else "Aurora managed"
                        lines.append(
                            f"| {cl.get('identifier', '')} "
                            f"| {cl.get('engine', '')} "
                            f"| {cl.get('engine_version', '')} "
                            f"| {member_count} "
                            f"| {'Yes' if cl.get('multi_az') else 'No'} "
                            f"| {storage_str} "
                            f"| {cl.get('status', '')} |"
                        )
                    lines.append("")

            elif provider_name == "gcp":
                all_sql = []
                all_alloydb = []
                for region, rdata in resources.items():
                    for inst in rdata.get("cloud_sql_instances", []):
                        all_sql.append(inst)
                    for cl in rdata.get("alloydb_clusters", []):
                        all_alloydb.append(cl)

                if all_sql:
                    lines.extend(
                        [
                            "#### Cloud SQL Instances",
                            "",
                            "| Instance | Database Version | Tier | Region | HA | Status |",
                            "|----------|-----------------|------|--------|----|--------|",
                        ]
                    )
                    for inst in all_sql:
                        settings = inst.get("settings", {})
                        lines.append(
                            f"| {inst.get('name', '')} "
                            f"| {inst.get('database_version', '')} "
                            f"| {settings.get('tier', '')} "
                            f"| {inst.get('region', '')} "
                            f"| {'Yes' if settings.get('availability_type') == 'REGIONAL' else 'No'} "
                            f"| {inst.get('state', '')} |"
                        )
                    lines.append("")

                if all_alloydb:
                    lines.extend(
                        [
                            "#### AlloyDB Clusters",
                            "",
                            "| Cluster | State | Region |",
                            "|---------|-------|--------|",
                        ]
                    )
                    for cl in all_alloydb:
                        lines.append(
                            f"| {cl.get('name', '')} "
                            f"| {cl.get('state', '')} "
                            f"| {cl.get('region', '')} |"
                        )
                    lines.append("")

            elif provider_name == "azure":
                all_pg = []
                all_mysql = []
                for region, rdata in resources.items():
                    for srv in rdata.get("postgresql_flexible_servers", []):
                        all_pg.append(srv)
                    for srv in rdata.get("mysql_flexible_servers", []):
                        all_mysql.append(srv)

                for label, servers in (
                    ("PostgreSQL Flexible Servers", all_pg),
                    ("MySQL Flexible Servers", all_mysql),
                ):
                    if not servers:
                        continue
                    lines.extend(
                        [
                            f"#### {label}",
                            "",
                            "| Server | Version | SKU | Tier | Storage | HA | Region | Status |",
                            "|--------|---------|-----|------|---------|----|--------|--------|",
                        ]
                    )
                    for srv in servers:
                        sku = srv.get("sku", {})
                        storage = srv.get("storage", {})
                        size = storage.get("storage_size_gb")
                        ha_mode = srv.get("high_availability", {}).get("mode", "")
                        lines.append(
                            f"| {srv.get('name', '')} "
                            f"| {srv.get('version_full') or srv.get('version', '')} "
                            f"| {sku.get('name', '')} "
                            f"| {sku.get('tier', '')} "
                            f"| {str(size) + 'GB' if size else ''} "
                            f"| {ha_mode if ha_mode and ha_mode != 'Disabled' else 'No'} "
                            f"| {srv.get('location', '')} "
                            f"| {srv.get('state', '')} |"
                        )
                    lines.append("")

            elif provider_name == "supabase":
                lines.append(
                    f"- **Projects:** {provider_summary.get('total_projects', 0)}"
                )
                lines.append("")

            elif provider_name == "heroku":
                lines.append(f"- **Apps:** {provider_summary.get('total_apps', 0)}")
                lines.append(
                    f"- **Databases:** {provider_summary.get('total_databases', 0)}"
                )
                plans = provider_summary.get("plans", {})
                if plans:
                    lines.append(
                        f"- **Plans:** {', '.join(f'{k} ({v})' for k, v in plans.items())}"
                    )
                lines.append("")

            elif provider_name == "neon":
                lines.append(
                    f"- **Projects:** {provider_summary.get('total_projects', 0)}"
                )
                lines.append(
                    f"- **Branches:** {provider_summary.get('total_branches', 0)}"
                )
                lines.append(
                    f"- **Endpoints:** {provider_summary.get('total_endpoints', 0)} "
                    f"({provider_summary.get('read_replicas', 0)} read replica(s))"
                )
                pg_versions = provider_summary.get("pg_versions", [])
                if pg_versions:
                    lines.append(
                        f"- **PostgreSQL versions:** {', '.join(str(v) for v in pg_versions)}"
                    )
                plan_tiers = provider_summary.get("plan_tiers", {})
                if plan_tiers:
                    lines.append(
                        f"- **Plans:** {', '.join(f'{k} ({v})' for k, v in plan_tiers.items())}"
                    )
                lines.append("")

            elif provider_name == "render":
                lines.append(
                    f"- **Workspaces:** {provider_summary.get('total_workspaces', 0)}"
                )
                lines.append(
                    f"- **Postgres databases:** {provider_summary.get('total_databases', 0)} "
                    f"({provider_summary.get('read_replicas', 0)} read replica(s))"
                )
                pg_versions = provider_summary.get("pg_versions", [])
                if pg_versions:
                    lines.append(
                        f"- **PostgreSQL versions:** {', '.join(str(v) for v in pg_versions)}"
                    )
                plans = provider_summary.get("plans", {})
                if plans:
                    lines.append(
                        f"- **Plans:** {', '.join(f'{k} ({v})' for k, v in plans.items())}"
                    )
                databases = provider_data.get("databases", [])
                if databases:
                    lines.extend(
                        [
                            "",
                            "| Database | Role | Plan | Version | Disk | HA | Pooling | Region | Status |",
                            "|----------|------|------|---------|------|----|---------|--------|--------|",
                        ]
                    )
                    for db in databases:
                        disk = db.get("disk_size_gb")
                        lines.append(
                            f"| {db.get('name', '')} "
                            f"| {db.get('role', '')} "
                            f"| {db.get('plan', '')} "
                            f"| {db.get('version', '')} "
                            f"| {str(disk) + 'GB' if disk else ''} "
                            f"| {'Yes' if db.get('high_availability_enabled') else 'No'} "
                            f"| {db.get('connection_pool') or ''} "
                            f"| {db.get('region', '')} "
                            f"| {db.get('status', '')} |"
                        )
                lines.append("")

            elif provider_name == "planetscale":
                lines.append(
                    f"- **Organizations:** {provider_summary.get('total_organizations', 0)}"
                )
                lines.append(
                    f"- **Postgres databases:** {provider_summary.get('total_databases', 0)}"
                )
                lines.append(
                    f"- **Branches:** {provider_summary.get('total_branches', 0)} "
                    f"({provider_summary.get('production_branches', 0)} production)"
                )
                storage_used = provider_summary.get("total_storage_bytes_used", 0)
                if storage_used:
                    lines.append(f"- **Storage used:** {_format_bytes(storage_used)}")
                cluster_sizes = provider_summary.get("cluster_sizes", {})
                if cluster_sizes:
                    lines.append(
                        f"- **Cluster sizes:** "
                        f"{', '.join(f'{k} ({v})' for k, v in cluster_sizes.items())}"
                    )
                lines.append("")

            elif provider_name == "snowflake":
                lines.append(
                    f"- **Postgres instances:** {provider_summary.get('instance_count', 0)}"
                )
                lines.append(
                    f"- **Primaries:** {provider_summary.get('primary_count', 0)}"
                )
                lines.append(
                    f"- **Read replicas:** {provider_summary.get('read_replica_count', 0)}"
                )
                all_instances = []
                for rdata in resources.values():
                    for inst in rdata.get("instances", []):
                        all_instances.append(inst)
                if all_instances:
                    lines.extend(
                        [
                            "",
                            "| Instance | Type | State | Compute | Region | CSP | Origin |",
                            "|----------|------|-------|---------|--------|-----|--------|",
                        ]
                    )
                    for inst in all_instances:
                        lines.append(
                            f"| {inst.get('name', '')} "
                            f"| {inst.get('type', '')} "
                            f"| {inst.get('state', '')} "
                            f"| {inst.get('compute_family') or ''} "
                            f"| {inst.get('region', '')} "
                            f"| {inst.get('csp', '')} "
                            f"| {inst.get('origin') or ''} |"
                        )
                lines.append("")

    # Gaps section
    gaps = []
    if db_results:
        gaps = db_results.get("analysis_gaps", [])

    if gaps:
        lines.extend(["## Information Not Collected", ""])
        for gap in gaps:
            reason = gap.get("error_message", "Unknown reason")
            module = gap.get("module", "unknown")
            description = gap.get("description", "")
            lines.append(f"- **{description}** ({module}): {reason}")
        lines.append("")

    # Errors section
    errors = []
    if cloud_results:
        errors.extend(cloud_results.get("errors", []))

    if errors:
        lines.extend(["## Errors", ""])
        for error in errors:
            lines.append(f"- {error.get('message', 'Unknown error')}")
        lines.append("")

    # Write the file
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        f.write("\n".join(lines))


def _format_bytes(bytes_value: int) -> str:
    """Format bytes value to human readable string."""
    if bytes_value == 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    unit_index = 0
    size = float(bytes_value)
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    return f"{size:.1f} {units[unit_index]}"


def _handle_database_error(e: Exception, logger: Any, engine: str = "postgres") -> None:
    """Print user-friendly database connection error messages."""
    from .database.citus import CitusClusterError

    error_str = str(e)

    # Checked first: a Citus remote error can contain "Connection refused",
    # which the next branch would blame on the coordinator's host and port.
    if isinstance(e, CitusClusterError):
        logger.error(
            f"Citus discovery stopped. Every node of the Citus cluster must be up "
            f"and must accept the discovery role, and the role needs the Citus "
            f"privileges listed in docs/citus.md. No database result was written.\n"
            f"  {error_str}"
        )
    elif any(
        s in error_str
        for s in ["could not connect to server", "Connection refused", "Can't connect"]
    ):
        logger.error(
            f"Could not connect to the database server.\n"
            f"  Check that the host and port are correct and the server is running.\n"
            f"  Details: {e}"
        )
    elif any(
        s in error_str for s in ["password authentication failed", "Access denied"]
    ):
        logger.error(
            f"Authentication failed.\n"
            f"  Check your username and password.\n"
            f"  Details: {e}"
        )
    elif "does not exist" in error_str or "Unknown database" in error_str:
        logger.error(
            f"Database not found.\n"
            f"  Verify the database name is correct.\n"
            f"  Details: {e}"
        )
    elif "timeout" in error_str.lower():
        logger.error(
            f"Connection timed out.\n"
            f"  Check network connectivity and firewall rules.\n"
            f"  Details: {e}"
        )
    elif engine == "mysql" and (
        "pymysql" in error_str.lower() or "No module named" in error_str
    ):
        logger.error(
            f"PyMySQL is not installed.\n"
            f"  Run ./setup.sh again and select MySQL.\n"
            f"  Details: {e}"
        )
    else:
        logger.error(f"Database discovery failed: {e}")


def main() -> None:
    """Main entry point for the unified CLI."""
    parser = create_main_parser()
    args = parser.parse_args()

    try:
        # Handle config template generation
        if args.command == "config-template":
            config_manager = ConfigManager()
            providers = args.providers.split(",") if args.providers else []
            engines = args.engines.split(",") if args.engines else ["postgres"]
            config_manager.save_config_template(
                args.output, providers=providers, engines=engines
            )
            print(f"Configuration template saved to {args.output}")
            return

        # Determine the config path. An explicit --config must exist (fail
        # loudly on a typo); otherwise auto-discover a config in the CWD.
        config_arg = getattr(args, "config", None)
        config_required = bool(config_arg)
        config_path = config_arg
        autodiscovered_path = None
        if not config_path:
            for candidate in ("config.yaml", "config.yml", "sample-config.yaml"):
                if Path(candidate).exists():
                    config_path = candidate
                    autodiscovered_path = candidate
                    break

        # Load configuration without validation (validation runs after the
        # module set is resolved).
        config_manager = ConfigManager(config_path)
        config = config_manager.load_config(
            validate=False, config_required=config_required
        )

        # Override global config with CLI args
        if args.output_dir:
            config.output.output_dir = args.output_dir
        config.log_level = args.log_level
        if args.log_file:
            config.log_file = args.log_file

        # Resolve effective engine: explicit --engine flag wins, otherwise keep config value
        engine_flag = getattr(args, "engine", None)
        if engine_flag:
            config.engine = engine_flag

        # Apply database CLI args to the appropriate engine config
        if hasattr(args, "engine"):
            db_cfg = config.mysql if config.engine == "mysql" else config.database
            if hasattr(args, "host") and args.host:
                db_cfg.host = args.host
            if hasattr(args, "port") and args.port:
                db_cfg.port = args.port
            if hasattr(args, "database") and args.database:
                db_cfg.database = args.database
            if hasattr(args, "username") and args.username:
                db_cfg.username = args.username
            if hasattr(args, "password") and args.password:
                import getpass

                db_cfg.password = getpass.getpass(f"{config.engine.title()} Password: ")
            if hasattr(args, "ssl_mode") and args.ssl_mode:
                db_cfg.ssl_mode = args.ssl_mode
            if getattr(args, "ssl_root_cert", None) and hasattr(
                db_cfg, "ssl_root_cert"
            ):
                db_cfg.ssl_root_cert = args.ssl_root_cert
            if getattr(args, "ssl_cert", None) and hasattr(db_cfg, "ssl_cert"):
                db_cfg.ssl_cert = args.ssl_cert
            if getattr(args, "ssl_key", None) and hasattr(db_cfg, "ssl_key"):
                db_cfg.ssl_key = args.ssl_key
            if config.engine == "mysql":
                if getattr(args, "mysql_ssl_ca", None):
                    config.mysql.ssl_ca = args.mysql_ssl_ca
                if getattr(args, "mysql_ssl_cert", None):
                    config.mysql.ssl_cert = args.mysql_ssl_cert
                if getattr(args, "mysql_ssl_key", None):
                    config.mysql.ssl_key = args.mysql_ssl_key

        # Set up logging
        logger = setup_logging(config.log_level, config.log_file)
        if autodiscovered_path:
            logger.info(f"Loaded configuration from ./{autodiscovered_path}")

        # Workload capture is not a discovery module: it manages its own session
        # state and writes its own bundle, so it is dispatched before module
        # resolution and returns its own exit code for a cron wrapper to read.
        if args.command == "workload":
            from planetscale_discovery.workload.cli_workload import handle_workload

            sys.exit(handle_workload(args, config, logger))

        # Combined results
        combined_results = {
            "discovery_version": __version__,
            "timestamp": generate_timestamp(),
            "database_results": None,
            "cloud_results": None,
            "summary": {},
        }

        # Apply the --providers override BEFORE resolving modules so inference
        # reflects providers enabled on the command line.
        providers_arg = getattr(args, "providers", None)
        if providers_arg:
            apply_providers_override(
                config, [p.strip() for p in providers_arg.split(",")]
            )

        # Applied before validate_config(), which requires a subscription ID
        # once Azure is enabled.
        if getattr(args, "azure_subscription", None):
            config.azure.subscription_id = args.azure_subscription

        # Resolve which modules to run. Precedence: explicit subcommand, then
        # the config file's `modules:`, then inference from config contents.
        modules = resolve_modules(config, args.command)
        config.modules = modules

        if not modules:
            print(
                "Nothing to discover.\n"
                "  No database connection is configured and no cloud provider is enabled.\n"
                "  Fix this by either:\n"
                "    - running ./setup.sh to generate and fill in config.yaml, or\n"
                "    - running 'ps-discovery config-template --output config.yaml' and editing it, or\n"
                "    - passing an explicit subcommand (database | cloud | both) with flags.",
                file=sys.stderr,
            )
            sys.exit(1)

        # Validate configuration against the resolved module set.
        config_manager.validate_config()

        # Run discovery based on the resolved modules and engine.
        if "database" in modules:
            engine_label = "MySQL" if config.engine == "mysql" else "PostgreSQL"
            logger.info(f"Starting {engine_label} discovery...")
            try:
                if config.engine == "mysql":
                    db_results = run_mysql_discovery(config, args)
                else:
                    db_results = run_database_discovery(config, args)
                combined_results["database_results"] = db_results
                detected = (db_results or {}).get("engine") or config.engine
                if detected == "cockroachdb":
                    flavor = (db_results or {}).get("flavor") or {}
                    version = flavor.get("version") or "unknown"
                    engine_label = f"CockroachDB {version}"
                    gaps = (db_results or {}).get("analysis_gaps") or []
                    high = [g for g in gaps if g.get("severity") == "high"]
                    if high:
                        logger.info(
                            f"{engine_label} discovery finished with {len(high)} high-severity "
                            f"information gap(s); failed checks are listed as gaps"
                        )
                    else:
                        logger.info(f"{engine_label} discovery finished")
            except Exception as e:
                _handle_database_error(e, logger, config.engine)
                # Fatal only when database is the sole module; when cloud also
                # runs, let it proceed.
                if modules == ["database"]:
                    print_collection_status(
                        collection_status(combined_results, config),
                        results_written=False,
                    )
                    sys.exit(1)

        if "cloud" in modules:
            logger.info("Starting cloud discovery...")
            try:
                cloud_results = run_cloud_discovery(config, args)
                combined_results["cloud_results"] = cloud_results
            except Exception as e:
                logger.error(f"Cloud discovery failed: {e}")
                if modules == ["cloud"]:
                    print_collection_status(
                        collection_status(combined_results, config),
                        results_written=False,
                    )
                    sys.exit(1)

        # Generate combined summary
        summary = generate_combined_summary(combined_results)
        summary["collection_status"] = status = collection_status(
            combined_results, config
        )
        combined_results["summary"] = summary
        if status["complete"]:
            logger.info("Discovery complete: every requested source was collected")
        else:
            problems = [
                f"{_source_label(s)} {s['status'].replace('_', ' ')}"
                + (f" ({s['detail']})" if s.get("detail") else "")
                for s in status["sources"]
                if s["status"] != "collected"
            ]
            logger.warning(f"Discovery incomplete: {'; '.join(problems)}")

        # Generate reports
        output_dir = Path(config.output.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # Save JSON results (always generated)
        ts = str(combined_results["timestamp"]).replace(":", "").replace("-", "")[:15]
        json_path = output_dir / f"planetscale_discovery_results_{ts}.json"
        with open(json_path, "w") as f:
            json.dump(combined_results, f, indent=2, default=str)
        os.chmod(json_path, 0o600)
        logger.info(f"JSON report saved to {json_path}")

        # Generate local summary markdown (debugging only)
        if args.local_summary:
            md_path = output_dir / f"ps_discovery_{ts}.md"
            generate_summary_markdown(combined_results, md_path)
            os.chmod(md_path, 0o600)
            logger.info(f"Summary report saved to {md_path}")

        # Print summary
        print_discovery_summary(summary)

    except KeyboardInterrupt:
        print("\nDiscovery interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def generate_combined_summary(results: Dict[str, Any]) -> Dict[str, Any]:
    """Generate combined discovery summary."""
    summary = {
        "discovery_type": "combined",
        "database_summary": {},
        "cloud_summary": {},
    }

    # Extract database summary
    if results.get("database_results"):
        db_results = results["database_results"]
        if "analysis_results" in db_results:
            analysis_gaps = db_results.get("analysis_gaps", [])
            analysis = db_results["analysis_results"]
            engine = db_results.get("engine", "postgres")

            if engine == "mysql":
                summary["database_summary"] = {
                    "engine": "mysql",
                    "tables_analyzed": len(
                        analysis.get("schema", {}).get("table_analysis", [])
                    ),
                    "databases_found": len(
                        analysis.get("schema", {}).get("database_catalog", [])
                    ),
                    "technologies_detected": sum(
                        1
                        for v in analysis.get("features", {})
                        .get("technologies_detected", {})
                        .values()
                        if v is True
                    ),
                    "analysis_gaps": len(analysis_gaps),
                }
            elif engine == "cockroachdb":
                inventory = _cockroach_inventory(analysis, db_results)
                summary["database_summary"] = {
                    "engine": "cockroachdb",
                    "flavor": db_results.get("flavor", {}).get("version"),
                    "tables_analyzed": inventory["tables"],
                    "logical_size_bytes": inventory["logical_size_bytes"],
                    "analysis_gaps": len(analysis_gaps),
                }
            else:
                summary["database_summary"] = {
                    "engine": "postgres",
                    "tables_analyzed": len(
                        analysis.get("schema", {}).get("table_analysis", [])
                    ),
                    "extensions_found": len(
                        analysis.get("features", {})
                        .get("extensions_analysis", {})
                        .get("installed_extensions", [])
                    ),
                    "users_analyzed": len(
                        analysis.get("security", {})
                        .get("user_role_analysis", {})
                        .get("users", [])
                    ),
                    "analysis_gaps": len(analysis_gaps),
                }
                citus_summary = analysis.get("citus", {}).get("summary")
                if citus_summary:
                    summary["database_summary"]["citus"] = citus_summary

    # Extract cloud summary
    if results.get("cloud_results"):
        cloud_results = results["cloud_results"]
        cloud_summary = cloud_results.get("summary", {})
        summary["cloud_summary"] = {
            "providers_analyzed": len(cloud_summary.get("providers_discovered", [])),
            "total_databases": cloud_summary.get("total_databases", 0),
            "total_clusters": cloud_summary.get("total_clusters", 0),
            "regions_analyzed": cloud_summary.get("total_regions", 0),
        }

    return summary


PROVIDER_LABELS = {
    "aws": "AWS",
    "gcp": "GCP",
    "azure": "Azure",
    "supabase": "Supabase",
    "heroku": "Heroku",
    "neon": "Neon",
    "render": "Render",
    "planetscale": "PlanetScale",
    "snowflake": "Snowflake",
}
ENGINE_LABELS = {
    "postgres": "PostgreSQL",
    "mysql": "MySQL",
    "cockroachdb": "CockroachDB",
}


def collection_status(results: Dict[str, Any], config: Any) -> Dict[str, Any]:
    """Check the results for every source the run was asked to collect, so a
    failed source is reported whatever its cause, instead of showing as zeros."""
    sources: List[Dict[str, Any]] = []
    modules = config.modules or []

    if "database" in modules:
        db = results.get("database_results") or {}
        analysis = db.get("analysis_results") or {}
        failed = [
            name
            for name, result in analysis.items()
            if isinstance(result, dict) and result.get("status") == "failed"
        ]
        source: Dict[str, Any] = {
            "source": "database",
            "engine": db.get("engine") or config.engine,
            "status": "collected",
        }
        # An empty result counts too: no module failed, and none ran.
        if len(failed) == len(analysis):
            source["status"] = "not_collected"
        elif failed:
            source["status"] = "incomplete"
            source["detail"] = (
                f"{len(failed)} of {len(analysis)} modules failed: {', '.join(failed)}"
            )
        sources.append(source)

    if "cloud" in modules:
        providers = (results.get("cloud_results") or {}).get("providers") or {}
        for name in PROVIDER_LABELS:
            if not getattr(config, name).enabled:
                continue
            data = providers.get(name)
            source = {"source": name, "status": "collected"}
            if not isinstance(data, dict) or "error" in data:
                source["status"] = "not_collected"
            else:
                metadata = data.get("metadata") or {}
                errors = (metadata.get("errors") or []) + [
                    warning
                    for warning in metadata.get("warnings") or []
                    if warning.get("code") == READ_FAILED
                ]
                if errors:
                    source["status"] = "incomplete"
                    source["detail"] = (
                        f"{len(errors)} error{'s' if len(errors) != 1 else ''}"
                    )
            sources.append(source)

    return {
        "complete": all(s["status"] == "collected" for s in sources),
        "sources": sources,
    }


def _source_label(source: Dict[str, Any]) -> str:
    if source["source"] == "database":
        return f"{ENGINE_LABELS.get(source['engine'], source['engine'])} database"
    return PROVIDER_LABELS[source["source"]]


def print_collection_status(status: Dict[str, Any], results_written: bool) -> None:
    """Print the header that says whether discovery collected everything asked for."""
    if status["complete"]:
        header = "DISCOVERY SUMMARY: COMPLETE"
    elif results_written:
        header = "DISCOVERY SUMMARY: INCOMPLETE"
    else:
        header = "DISCOVERY FAILED: NO RESULTS FILE WRITTEN"
    print("\n" + "=" * 60)
    print(header)
    print("=" * 60)

    tags = {
        "collected": "[OK]",
        "incomplete": "[INCOMPLETE]",
        "not_collected": "[NOT COLLECTED]",
    }
    for source in status["sources"]:
        label = _source_label(source)
        if source.get("detail"):
            label += f": {source['detail']}"
        print(f"  {tags[source['status']]:<15}  {label}")

    if not status["complete"] and results_written:
        print("\n  Do not send these results. The error messages above say")
        print("  what went wrong. Fix them and run ps-discovery again.")
    elif not status["complete"]:
        print("\n  The error messages above say what went wrong.")
        print("  Fix them and run ps-discovery again.")


def print_discovery_summary(summary: Dict[str, Any]) -> None:
    """Print discovery summary to console.

    Keyed off which results were produced rather than the invocation command,
    so it works the same whether the run was config-driven or used an explicit
    subcommand.
    """
    print_collection_status(summary["collection_status"], results_written=True)

    if summary.get("database_summary"):
        db_summary = summary["database_summary"]
        engine = db_summary.get("engine", "postgres")

        if engine == "mysql":
            print("\nMYSQL ANALYSIS:")
            print(f"   Tables Analyzed: {db_summary.get('tables_analyzed', 0)}")
            print(f"   Databases Found: {db_summary.get('databases_found', 0)}")
            print(
                f"   Technologies Detected: {db_summary.get('technologies_detected', 0)}"
            )
        elif engine == "cockroachdb":
            print("\nCOCKROACHDB ANALYSIS:")
            print(f"   Product: CockroachDB {db_summary.get('flavor') or 'unknown'}")
            tables = db_summary.get("tables_analyzed")
            logical = db_summary.get("logical_size_bytes")
            if tables is None or logical is None:
                print("   Tables Analyzed: unavailable (see analysis gaps)")
                print("   Logical live_bytes (1 copy): unavailable (see analysis gaps)")
            else:
                print(f"   Tables Analyzed: {tables}")
                print(f"   Logical live_bytes (1 copy): {logical}")
            print("   pg_dump: not working")
            print("   pgcopydb 0.18: not working at any step")
            print(
                "   Schema: SHOW CREATE ALL TYPES + SHOW CREATE ALL TABLES + SHOW TRIGGERS + information_schema.routines"
            )
            print(
                "   Path: downtime text/CSV COPY (SELECT ...) cutover. "
                "Custom changefeed applier is not provided."
            )
        else:
            print("\nDATABASE ANALYSIS:")
            print(f"   Tables Analyzed: {db_summary.get('tables_analyzed', 0)}")
            print(f"   Extensions Found: {db_summary.get('extensions_found', 0)}")
            print(f"   Users Analyzed: {db_summary.get('users_analyzed', 0)}")

        gap_count = db_summary.get("analysis_gaps", 0)
        if gap_count > 0:
            print(f"\n   Information Gaps: {gap_count}")
            print("   See reports for details")

    if summary.get("cloud_summary"):
        cloud_summary = summary["cloud_summary"]
        print("\nCLOUD ANALYSIS:")
        print(f"   Providers Analyzed: {cloud_summary.get('providers_analyzed', 0)}")
        print(f"   Database Instances: {cloud_summary.get('total_databases', 0)}")
        print(f"   Database Clusters: {cloud_summary.get('total_clusters', 0)}")
        print(f"   Regions Analyzed: {cloud_summary.get('regions_analyzed', 0)}")

    print("\n" + "=" * 60)


if __name__ == "__main__":
    main()
