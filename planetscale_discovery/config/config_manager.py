"""
Configuration management for PlanetScale Discovery Tools.
"""

import logging
import os
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple
from dataclasses import dataclass, field

from ..common.utils import load_config_file

logger = logging.getLogger(__name__)


@dataclass
class DataSizeConfig:
    """Data size analysis configuration."""

    enabled: bool = False
    sample_percent: int = 10
    max_table_size_gb: int = 10
    target_tables: List[str] = field(default_factory=list)
    target_schemas: List[str] = field(default_factory=lambda: ["public"])
    check_column_types: List[str] = field(
        default_factory=lambda: ["text", "bytea", "json", "jsonb", "character varying"]
    )
    size_thresholds: Dict[str, int] = field(
        default_factory=lambda: {"1kb": 1024, "64kb": 65536}
    )


@dataclass
class WorkloadConfig:
    """Query workload capture for Neki sharding design.

    Opt-in and off by default. Nested under ``database`` because it targets the
    same server; a capture against a different host needs its own config file.
    """

    enabled: bool = False
    # None means every non-system schema, matching the rest of the tool. An
    # explicit list narrows it.
    schemas: Optional[List[str]] = None
    # Volume caps for an unattended multi-day session.
    max_snapshots: int = 500
    max_session_mb: int = 512
    statement_text_max_chars: int = 8192
    statement_row_limit: int = 20000
    capture_log: bool = False
    capture_log_seconds: int = 600
    # None until capture_log is on, so a discovery run does not have to set it.
    capture_log_type: Optional[str] = None
    # file writes nothing; log_fdw is the only source that creates server objects.
    capture_log_source: str = "file"
    capture_log_file: Optional[str] = None
    # The share of transactions the log holds, as log_transaction_sample_rate
    # set it. None reads log_fdw's from the server and a file's as complete.
    capture_log_sample_rate: Optional[float] = None
    # The distribution tier, off unless declared: pg_stats for these columns,
    # verbatim unless hash_values is true, which hashes them at finalize.
    distributions_by_column: List[str] = field(default_factory=list)
    distributions_explicit: List[Any] = field(default_factory=list)
    distributions_hash_values: bool = False


# Source is where the log is read. Type is what was logged. Encoding is sniffed.
_LOG_SOURCES: Tuple[str, ...] = ("file", "log_fdw")
_LOG_TYPES: Tuple[str, ...] = ("statement", "pgaudit")


def workload_log_errors(workload: WorkloadConfig) -> List[str]:
    """Bad source or type. handle_workload must call this: it exits before validate_config()."""
    errors: List[str] = []
    source = workload.capture_log_source
    if source not in _LOG_SOURCES:
        errors.append(
            "database.workload.capture_log_source must be one of "
            f"{', '.join(_LOG_SOURCES)}, got {source!r}"
        )
    log_type = workload.capture_log_type
    if log_type is not None and log_type not in _LOG_TYPES:
        errors.append(
            "database.workload.capture_log_type must be one of "
            f"{', '.join(_LOG_TYPES)}, got {log_type!r}"
        )
    if workload.capture_log and not log_type:
        errors.append(
            "database.workload.capture_log_type is required when "
            "capture_log is true. Set it to statement or pgaudit."
        )
    rate = workload.capture_log_sample_rate
    if rate is not None and (
        isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or not 0 < rate <= 1
    ):
        errors.append(
            "database.workload.capture_log_sample_rate must be a number above 0 "
            f"and at most 1, the log_transaction_sample_rate the log was "
            f"written with, got {rate!r}"
        )
    elif rate is not None and log_type == "pgaudit":
        errors.append(
            "database.workload.capture_log_sample_rate applies to "
            "capture_log_type: statement only. pgAudit logs every statement "
            "it audits, so leave it unset."
        )
    return errors


@dataclass
class DatabaseConfig:
    """Database connection configuration."""

    host: str = "localhost"
    port: int = 5432
    database: str = ""
    username: str = ""
    password: str = ""
    ssl_mode: str = "prefer"
    ssl_root_cert: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    connection_timeout: int = 30
    # Server-side cap on any single analyzer query. Applied to the shared
    # analyzer connection, so a slow catalog read cannot hang a discovery run.
    statement_timeout: str = "300s"
    data_size: DataSizeConfig = field(default_factory=DataSizeConfig)
    workload: WorkloadConfig = field(default_factory=WorkloadConfig)
    excluded_databases: List[str] = field(default_factory=list)
    # None means every non-system schema. Used by the workload collectors;
    # the schema analyzer excludes system schemas the same way.
    schemas: Optional[List[str]] = None


# libpq's sslmode values, weakest first. Only the last two check the server.
SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
VERIFYING_SSL_MODES = ("verify-ca", "verify-full")


def effective_ssl_mode(database: Any) -> str:
    """The sslmode to connect with: the stronger of ``ssl_mode`` and PGSSLMODE.

    ``ssl_mode`` comes from the config file or ``--ssl-mode`` and defaults to
    ``prefer``. It is passed to libpq explicitly, which makes libpq ignore
    PGSSLMODE, so PGSSLMODE is merged here: a mode set in the environment is
    never weakened by a config file that leaves ``ssl_mode`` unset.

    The mode is logged, with a warning when a CA or client certificate is set
    but the mode does not verify the server.
    """
    mode = getattr(database, "ssl_mode", None) or "prefer"
    env_mode = os.environ.get("PGSSLMODE")
    for name, value in (("ssl_mode", mode), ("PGSSLMODE", env_mode)):
        if value and value not in SSL_MODES:
            raise ValueError(
                f"{name}={value!r} is not a valid sslmode. "
                f"Use one of: {', '.join(SSL_MODES)}"
            )
    if env_mode and SSL_MODES.index(env_mode) > SSL_MODES.index(mode):
        mode = env_mode

    certificates = (
        getattr(database, "ssl_root_cert", None) or os.environ.get("PGSSLROOTCERT"),
        getattr(database, "ssl_cert", None) or os.environ.get("PGSSLCERT"),
        getattr(database, "ssl_key", None) or os.environ.get("PGSSLKEY"),
    )
    if any(certificates) and mode not in VERIFYING_SSL_MODES:
        logger.warning(
            f"A CA or client certificate is set, but sslmode={mode} does not "
            "check the server's host name and may not check its certificate, "
            "so the connection can be intercepted. Set ssl_mode: verify-full "
            "(or --ssl-mode verify-full)."
        )
    logger.info(f"Connecting to PostgreSQL with sslmode={mode}")
    return mode


@dataclass
class MySQLConfig:
    """MySQL connection configuration."""

    host: str = "localhost"
    port: int = 3306
    database: str = ""
    username: str = "root"
    password: str = ""
    ssl_mode: str = "disabled"
    ssl_ca: Optional[str] = None
    ssl_cert: Optional[str] = None
    ssl_key: Optional[str] = None
    connection_timeout: int = 30
    # mysql.workload: query workload capture on a MySQL server.
    workload: WorkloadConfig = field(default_factory=WorkloadConfig)


@dataclass
class AWSConfig:
    """AWS provider configuration."""

    enabled: bool = False
    regions: List[str] = field(default_factory=list)
    profile: Optional[str] = None
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = None
    session_token: Optional[str] = None
    role_arn: Optional[str] = None
    external_id: Optional[str] = None
    resources: Dict[str, List[str]] = field(default_factory=dict)
    discover_all: bool = True


@dataclass
class GCPConfig:
    """GCP provider configuration."""

    enabled: bool = False
    project_id: str = ""
    regions: List[str] = field(default_factory=list)
    service_account_key: Optional[str] = None
    application_default: bool = False
    resources: Dict[str, List[str]] = field(default_factory=dict)
    discover_all: bool = True


@dataclass
class AzureConfig:
    """Azure provider configuration."""

    enabled: bool = False
    subscription_id: str = ""
    # Empty means the whole subscription.
    resource_groups: List[str] = field(default_factory=list)
    # Filter on each resource's own location. Empty means all regions.
    regions: List[str] = field(default_factory=list)
    tenant_id: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    resources: Dict[str, List[str]] = field(default_factory=dict)
    discover_all: bool = True


@dataclass
class SupabaseConfig:
    """Supabase provider configuration."""

    enabled: bool = False
    access_token: Optional[str] = None
    project_ref: Optional[str] = None
    organization_id: Optional[str] = None
    discover_all: bool = True


@dataclass
class HerokuConfig:
    """Heroku provider configuration."""

    enabled: bool = False
    api_key: Optional[str] = None
    target_app: Optional[str] = None
    discover_all: bool = True


@dataclass
class NeonConfig:
    """Neon provider configuration."""

    enabled: bool = False
    api_key: Optional[str] = None
    target_project: Optional[str] = None
    org_id: Optional[str] = None
    discover_all: bool = True


@dataclass
class RenderConfig:
    """Render provider configuration."""

    enabled: bool = False
    api_key: Optional[str] = None
    owner_id: Optional[str] = None
    target_database: Optional[str] = None
    discover_all: bool = True


@dataclass
class PlanetScaleConfig:
    """PlanetScale provider configuration."""

    enabled: bool = False
    service_token_id: Optional[str] = None
    service_token: Optional[str] = None
    organization: Optional[str] = None
    target_database: Optional[str] = None
    discover_all: bool = True


@dataclass
class SnowflakeConfig:
    enabled: bool = False
    account: str = ""
    user: Optional[str] = None
    role: Optional[str] = None
    authentication: str = "key_pair"
    private_key_path: Optional[str] = None
    private_key_passphrase: Optional[str] = None
    password: Optional[str] = None
    discover_all: bool = True
    resources: Dict[str, List[str]] = field(default_factory=dict)
    use_secondary_roles: bool = False


@dataclass
class OutputConfig:
    """Output configuration."""

    output_dir: str = "./discovery_output"


@dataclass
class DiscoveryConfig:
    """Main discovery configuration."""

    engine: str = "postgres"  # "postgres" or "mysql"
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    mysql: MySQLConfig = field(default_factory=MySQLConfig)
    aws: AWSConfig = field(default_factory=AWSConfig)
    gcp: GCPConfig = field(default_factory=GCPConfig)
    azure: AzureConfig = field(default_factory=AzureConfig)
    supabase: SupabaseConfig = field(default_factory=SupabaseConfig)
    heroku: HerokuConfig = field(default_factory=HerokuConfig)
    neon: NeonConfig = field(default_factory=NeonConfig)
    render: RenderConfig = field(default_factory=RenderConfig)
    planetscale: PlanetScaleConfig = field(default_factory=PlanetScaleConfig)
    snowflake: SnowflakeConfig = field(default_factory=SnowflakeConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    # None means "unspecified" — the config file did not declare `modules:`.
    # resolve_modules() then infers what to run from the config contents.
    modules: Optional[List[str]] = None
    log_level: str = "INFO"
    log_file: Optional[str] = None
    target_database: Optional[str] = None


def resolve_modules(
    config: DiscoveryConfig, command: Optional[str] = None
) -> List[str]:
    """Resolve which discovery modules to run.

    The config file is the source of truth; the CLI subcommand is an optional
    override. Precedence (first match wins):

    1. Explicit subcommand: ``database`` -> ["database"], ``cloud`` -> ["cloud"],
       ``both`` -> ["database", "cloud"].
    2. Explicit ``modules:`` declared in the config file (``config.modules`` is
       not None).
    3. Inference from config contents: include "cloud" if any cloud provider is
       enabled; include "database" if the active engine's connection looks
       configured.

    Returns a list that is a subset of {"database", "cloud"}, ordered
    [database, cloud]. An empty result means nothing is configured to run and
    the caller should error politely.
    """
    # 1. Explicit subcommand wins.
    if command == "database":
        return ["database"]
    if command == "cloud":
        return ["cloud"]
    if command == "both":
        return ["database", "cloud"]

    # 2. Explicit modules from the config file.
    if config.modules is not None:
        order = {"database": 0, "cloud": 1}
        return sorted((m for m in config.modules if m in order), key=lambda m: order[m])

    # 3. Infer from config contents.
    modules: List[str] = []

    if _database_is_configured(config):
        modules.append("database")

    if any(
        provider.enabled
        for provider in (
            config.aws,
            config.gcp,
            config.azure,
            config.supabase,
            config.heroku,
            config.neon,
            config.render,
            config.planetscale,
            config.snowflake,
        )
    ):
        modules.append("cloud")

    return modules


def apply_providers_override(config: DiscoveryConfig, providers: List[str]) -> None:
    enabled = {name.strip().lower() for name in providers if name and name.strip()}
    config.aws.enabled = "aws" in enabled
    config.gcp.enabled = "gcp" in enabled
    config.azure.enabled = "azure" in enabled
    config.supabase.enabled = "supabase" in enabled
    config.heroku.enabled = "heroku" in enabled
    config.neon.enabled = "neon" in enabled
    config.render.enabled = "render" in enabled
    config.planetscale.enabled = "planetscale" in enabled
    config.snowflake.enabled = "snowflake" in enabled


def _database_is_configured(config: DiscoveryConfig) -> bool:
    """Return True if the active engine's connection looks meaningfully set.

    PostgreSQL: a database name is required (matches the run requirement in
    cli.run_database_discovery). MySQL: an empty database means "all databases",
    so a non-default host is the reliable signal that a connection was set up.
    """
    if config.engine == "mysql":
        return bool(config.mysql.database) or config.mysql.host != "localhost"
    return bool(config.database.database)


class ConfigManager:
    """Configuration manager for discovery tools."""

    def __init__(self, config_path: Optional[str] = None):
        """Initialize configuration manager."""
        self.config_path = config_path
        self.config: Optional[DiscoveryConfig] = None

    def load_config(
        self,
        config_path: Optional[str] = None,
        validate: bool = True,
        config_required: bool = False,
    ) -> DiscoveryConfig:
        """Load configuration from file or environment.

        When ``config_required`` is True and a config path is set but the file
        does not exist, raise instead of silently falling back to environment
        variables/defaults. This is used when the user explicitly passed
        ``--config`` so a typo'd path fails loudly rather than running with an
        unexpected configuration.
        """
        if config_path:
            self.config_path = config_path

        if config_required and self.config_path and not Path(self.config_path).exists():
            raise ValueError(f"Configuration file not found: {self.config_path}")

        if self.config_path and Path(self.config_path).exists():
            # Load from file
            config_data = load_config_file(self.config_path)
            try:
                self.config = self._parse_config_dict(config_data)
            except Exception as e:
                docs_base = "https://github.com/planetscale/ps-discovery/blob/main"
                raise ValueError(
                    f"Failed to parse configuration file '{self.config_path}': {e}\n"
                    "\n"
                    "Hint: Check that all config sections have valid values. "
                    "Empty sections (e.g. 'credentials:' with no value) should "
                    "be removed or filled in.\n"
                    "\n"
                    "Quick fix: Run 'ps-discovery config-template' to "
                    "generate a valid example configuration.\n"
                    "\n"
                    "Provider setup guides:\n"
                    f"  AWS:      {docs_base}/docs/providers/aws.md\n"
                    f"  GCP:      {docs_base}/docs/providers/gcp.md\n"
                    f"  Azure:    {docs_base}/docs/providers/azure.md\n"
                    f"  Supabase: {docs_base}/docs/providers/supabase.md\n"
                    f"  Heroku:   {docs_base}/docs/providers/heroku.md\n"
                    f"  Neon:     {docs_base}/docs/providers/neon.md\n"
                    f"  Render:   {docs_base}/docs/providers/render.md\n"
                    f"  PlanetScale: {docs_base}/docs/providers/planetscale.md\n"
                    f"  Snowflake: {docs_base}/docs/providers/snowflake.md"
                ) from e
        else:
            # Load from environment or use defaults
            self.config = self._load_from_environment()

        if validate:
            self._validate_config()
        return self.config

    def _parse_workload(self, data: Any, where: str) -> WorkloadConfig:
        """A workload block, from database.workload or mysql.workload."""
        # Only the nested distributions block sets the distributions_* fields.
        workload_data = {
            k: v for k, v in (data or {}).items() if not k.startswith("distributions_")
        }
        dist = workload_data.pop("distributions", None) or {}
        if not isinstance(dist, dict):
            raise ValueError(
                f"{where}.distributions must be a mapping "
                "(by_column / explicit / hash_values)"
            )
        workload_data.update({f"distributions_{k}": v for k, v in dist.items()})
        workload = self._apply_dict(WorkloadConfig(), workload_data)
        for key in ("distributions_by_column", "distributions_explicit"):
            value = getattr(workload, key)
            if not isinstance(value, list):  # a lone entry is one entry
                setattr(workload, key, [value] if value else [])
        return workload

    @staticmethod
    def _apply_dict(target: Any, data: Optional[Dict[str, Any]]) -> Any:
        """Copy known keys from a config dict onto a dataclass instance.

        Only fields the dataclass already declares are copied, so an unknown key
        is ignored rather than silently creating an attribute nothing reads.
        Keeping this in one place is what stops a new field from being added to
        the dataclass and then forgotten in the parser -- which is how
        ``data_size`` ended up parseable but absent from the config template.
        """
        for key, value in (data or {}).items():
            if hasattr(target, key):
                setattr(target, key, value)
        return target

    def _parse_config_dict(self, config_data: Dict[str, Any]) -> DiscoveryConfig:
        """Parse configuration dictionary into DiscoveryConfig."""
        # Parse database config
        db_config = DatabaseConfig()
        if "database" in config_data:
            db_data = config_data["database"] or {}
            db_config.host = db_data.get("host", db_config.host)
            db_config.port = db_data.get("port", db_config.port)
            db_config.database = db_data.get("database", db_config.database)
            db_config.username = db_data.get("username", db_config.username)
            db_config.password = db_data.get("password", db_config.password)
            db_config.ssl_mode = db_data.get("ssl_mode", db_config.ssl_mode)
            db_config.ssl_root_cert = db_data.get(
                "ssl_root_cert",
                db_data.get("sslrootcert", db_config.ssl_root_cert),
            )
            db_config.ssl_cert = db_data.get(
                "ssl_cert", db_data.get("sslcert", db_config.ssl_cert)
            )
            db_config.ssl_key = db_data.get(
                "ssl_key", db_data.get("sslkey", db_config.ssl_key)
            )
            db_config.connection_timeout = db_data.get(
                "connection_timeout", db_config.connection_timeout
            )
            db_config.statement_timeout = db_data.get(
                "statement_timeout", db_config.statement_timeout
            )
            db_config.excluded_databases = db_data.get(
                "excluded_databases", db_config.excluded_databases
            )
            db_config.schemas = db_data.get("schemas", db_config.schemas)

            if "workload" in db_data:
                db_config.workload = self._parse_workload(
                    db_data["workload"], "database.workload"
                )

            # Parse data_size config
            if "data_size" in db_data:
                ds_data = db_data["data_size"] or {}
                data_size_config = DataSizeConfig()
                data_size_config.enabled = ds_data.get(
                    "enabled", data_size_config.enabled
                )
                data_size_config.sample_percent = ds_data.get(
                    "sample_percent", data_size_config.sample_percent
                )
                data_size_config.max_table_size_gb = ds_data.get(
                    "max_table_size_gb", data_size_config.max_table_size_gb
                )
                data_size_config.target_tables = ds_data.get(
                    "target_tables", data_size_config.target_tables
                )
                data_size_config.target_schemas = ds_data.get(
                    "target_schemas", data_size_config.target_schemas
                )
                data_size_config.check_column_types = ds_data.get(
                    "check_column_types", data_size_config.check_column_types
                )
                data_size_config.size_thresholds = ds_data.get(
                    "size_thresholds", data_size_config.size_thresholds
                )
                db_config.data_size = data_size_config

        # Parse MySQL config
        mysql_config = MySQLConfig()
        if "mysql" in config_data:
            my_data = config_data["mysql"] or {}
            mysql_config.host = my_data.get("host", mysql_config.host)
            mysql_config.port = my_data.get("port", mysql_config.port)
            mysql_config.database = my_data.get("database", mysql_config.database)
            mysql_config.username = my_data.get("username", mysql_config.username)
            mysql_config.password = my_data.get("password", mysql_config.password)
            mysql_config.ssl_mode = my_data.get("ssl_mode", mysql_config.ssl_mode)
            mysql_config.ssl_ca = my_data.get("ssl_ca", mysql_config.ssl_ca)
            mysql_config.ssl_cert = my_data.get("ssl_cert", mysql_config.ssl_cert)
            mysql_config.ssl_key = my_data.get("ssl_key", mysql_config.ssl_key)
            mysql_config.connection_timeout = my_data.get(
                "connection_timeout", mysql_config.connection_timeout
            )
            if "workload" in my_data:
                mysql_config.workload = self._parse_workload(
                    my_data["workload"], "mysql.workload"
                )

        # Parse AWS config
        aws_config = AWSConfig()
        if "providers" in config_data and "aws" in (config_data["providers"] or {}):
            aws_data = config_data["providers"]["aws"] or {}
            aws_config.enabled = aws_data.get("enabled", aws_config.enabled)
            aws_config.regions = aws_data.get("regions", aws_config.regions)
            aws_config.discover_all = aws_data.get(
                "discover_all", aws_config.discover_all
            )
            aws_config.resources = aws_data.get("resources", aws_config.resources)

            # Parse credentials
            if "credentials" in aws_data:
                creds = aws_data["credentials"] or {}
                aws_config.profile = creds.get("profile")
                aws_config.access_key_id = creds.get("access_key_id")
                aws_config.secret_access_key = creds.get("secret_access_key")
                aws_config.session_token = creds.get("session_token")
                aws_config.role_arn = creds.get("role_arn")
                aws_config.external_id = creds.get("external_id")

        # Parse GCP config
        gcp_config = GCPConfig()
        if "providers" in config_data and "gcp" in (config_data["providers"] or {}):
            gcp_data = config_data["providers"]["gcp"] or {}
            gcp_config.enabled = gcp_data.get("enabled", gcp_config.enabled)
            gcp_config.project_id = gcp_data.get("project_id", gcp_config.project_id)
            gcp_config.regions = gcp_data.get("regions", gcp_config.regions)
            gcp_config.discover_all = gcp_data.get(
                "discover_all", gcp_config.discover_all
            )
            gcp_config.resources = gcp_data.get("resources", gcp_config.resources)

            # Parse credentials
            if "credentials" in gcp_data:
                creds = gcp_data["credentials"] or {}
                gcp_config.service_account_key = creds.get("service_account_key")
                gcp_config.application_default = creds.get("application_default", False)

        # Parse Azure config
        azure_config = AzureConfig()
        if "providers" in config_data and "azure" in (config_data["providers"] or {}):
            azure_data = config_data["providers"]["azure"] or {}
            azure_config.enabled = azure_data.get("enabled", azure_config.enabled)
            azure_config.subscription_id = azure_data.get(
                "subscription_id", azure_config.subscription_id
            )
            azure_config.resource_groups = azure_data.get(
                "resource_groups", azure_config.resource_groups
            )
            azure_config.regions = azure_data.get("regions", azure_config.regions)
            azure_config.discover_all = azure_data.get(
                "discover_all", azure_config.discover_all
            )
            azure_config.resources = azure_data.get("resources", azure_config.resources)

            # Parse credentials
            if "credentials" in azure_data:
                creds = azure_data["credentials"] or {}
                azure_config.tenant_id = creds.get("tenant_id")
                azure_config.client_id = creds.get("client_id")
                azure_config.client_secret = creds.get("client_secret")

        # Parse Supabase config
        supabase_config = SupabaseConfig()
        if "providers" in config_data and "supabase" in (
            config_data["providers"] or {}
        ):
            supabase_data = config_data["providers"]["supabase"] or {}
            supabase_config.enabled = supabase_data.get(
                "enabled", supabase_config.enabled
            )
            supabase_config.access_token = supabase_data.get("access_token")
            supabase_config.project_ref = supabase_data.get("project_ref")
            supabase_config.organization_id = supabase_data.get("organization_id")
            supabase_config.discover_all = supabase_data.get(
                "discover_all", supabase_config.discover_all
            )

        # Parse Heroku config
        heroku_config = HerokuConfig()
        if "providers" in config_data and "heroku" in (config_data["providers"] or {}):
            heroku_data = config_data["providers"]["heroku"] or {}
            heroku_config.enabled = heroku_data.get("enabled", heroku_config.enabled)
            heroku_config.api_key = heroku_data.get("api_key")
            heroku_config.target_app = heroku_data.get("target_app")
            heroku_config.discover_all = heroku_data.get(
                "discover_all", heroku_config.discover_all
            )

        # Parse Neon config
        neon_config = NeonConfig()
        if "providers" in config_data and "neon" in (config_data["providers"] or {}):
            neon_data = config_data["providers"]["neon"] or {}
            neon_config.enabled = neon_data.get("enabled", neon_config.enabled)
            neon_config.api_key = neon_data.get("api_key")
            neon_config.target_project = neon_data.get("target_project")
            neon_config.org_id = neon_data.get("org_id")
            neon_config.discover_all = neon_data.get(
                "discover_all", neon_config.discover_all
            )

        # Parse Render config
        render_config = RenderConfig()
        if "providers" in config_data and "render" in (config_data["providers"] or {}):
            render_data = config_data["providers"]["render"] or {}
            render_config.enabled = render_data.get("enabled", render_config.enabled)
            render_config.api_key = render_data.get("api_key")
            render_config.owner_id = render_data.get("owner_id")
            render_config.target_database = render_data.get("target_database")
            render_config.discover_all = render_data.get(
                "discover_all", render_config.discover_all
            )

        # Parse PlanetScale config
        planetscale_config = PlanetScaleConfig()
        if "providers" in config_data and "planetscale" in (
            config_data["providers"] or {}
        ):
            ps_data = config_data["providers"]["planetscale"] or {}
            planetscale_config.enabled = ps_data.get(
                "enabled", planetscale_config.enabled
            )
            planetscale_config.service_token_id = ps_data.get("service_token_id")
            planetscale_config.service_token = ps_data.get("service_token")
            planetscale_config.organization = ps_data.get("organization")
            planetscale_config.target_database = ps_data.get("target_database")
            planetscale_config.discover_all = ps_data.get(
                "discover_all", planetscale_config.discover_all
            )

        snowflake_config = SnowflakeConfig()
        if "providers" in config_data and "snowflake" in (
            config_data["providers"] or {}
        ):
            sf_data = config_data["providers"]["snowflake"] or {}
            snowflake_config.enabled = sf_data.get("enabled", snowflake_config.enabled)
            snowflake_config.account = sf_data.get("account", snowflake_config.account)
            snowflake_config.user = sf_data.get("user", snowflake_config.user)
            snowflake_config.role = sf_data.get("role", snowflake_config.role)
            snowflake_config.authentication = sf_data.get(
                "authentication", snowflake_config.authentication
            )
            snowflake_config.private_key_path = sf_data.get(
                "private_key_path", snowflake_config.private_key_path
            )
            for env_only_key, env_name in (
                ("password", "SNOWFLAKE_PASSWORD"),
                ("private_key_passphrase", "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"),
            ):
                if env_only_key in sf_data:
                    logger.warning(
                        f"providers.snowflake.{env_only_key} is ignored. "
                        f"Remove it from the config file and set {env_name}."
                    )
            snowflake_config.discover_all = sf_data.get(
                "discover_all", snowflake_config.discover_all
            )
            snowflake_config.resources = sf_data.get(
                "resources", snowflake_config.resources
            )
            snowflake_config.use_secondary_roles = sf_data.get(
                "use_secondary_roles", snowflake_config.use_secondary_roles
            )

        # Parse output config
        output_config = OutputConfig()
        if "output" in config_data:
            output_data = config_data["output"] or {}
            output_config.output_dir = output_data.get(
                "output_dir", output_config.output_dir
            )

        return DiscoveryConfig(
            engine=config_data.get("engine", "postgres"),
            database=db_config,
            mysql=mysql_config,
            aws=aws_config,
            gcp=gcp_config,
            azure=azure_config,
            supabase=supabase_config,
            heroku=heroku_config,
            neon=neon_config,
            render=render_config,
            planetscale=planetscale_config,
            snowflake=snowflake_config,
            output=output_config,
            # Absent key -> None (unspecified); resolve_modules() will infer.
            modules=config_data.get("modules"),
            log_level=config_data.get("log_level", "INFO"),
            log_file=config_data.get("log_file"),
            target_database=config_data.get("target_database"),
        )

    def _load_from_environment(self) -> DiscoveryConfig:
        """Load configuration from environment variables."""
        # Database configuration
        db_config = DatabaseConfig(
            host=os.getenv("PGHOST", "localhost"),
            port=int(os.getenv("PGPORT", "5432")),
            database=os.getenv("PGDATABASE", ""),
            username=os.getenv("PGUSER", ""),
            password=os.getenv("PGPASSWORD", ""),
            ssl_mode=os.getenv("PGSSLMODE", "prefer"),
            ssl_root_cert=os.getenv("PGSSLROOTCERT"),
            ssl_cert=os.getenv("PGSSLCERT"),
            ssl_key=os.getenv("PGSSLKEY"),
        )

        # MySQL configuration
        mysql_config = MySQLConfig(
            host=os.getenv("MYSQL_HOST", "localhost"),
            port=int(os.getenv("MYSQL_PORT", "3306")),
            database=os.getenv("MYSQL_DATABASE", ""),
            username=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            ssl_mode=os.getenv("MYSQL_SSL_MODE", "disabled"),
            ssl_ca=os.getenv("MYSQL_SSL_CA"),
            ssl_cert=os.getenv("MYSQL_SSL_CERT"),
            ssl_key=os.getenv("MYSQL_SSL_KEY"),
        )

        # AWS configuration
        aws_config = AWSConfig(
            enabled=os.getenv("AWS_ENABLED", "false").lower() == "true",
            regions=(
                os.getenv("AWS_REGIONS", "").split(",")
                if os.getenv("AWS_REGIONS")
                else []
            ),
            access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
            secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
            session_token=os.getenv("AWS_SESSION_TOKEN"),
            profile=os.getenv("AWS_PROFILE"),
        )

        # GCP configuration
        gcp_config = GCPConfig(
            enabled=os.getenv("GCP_ENABLED", "false").lower() == "true",
            project_id=os.getenv("GCP_PROJECT_ID", ""),
            regions=(
                os.getenv("GCP_REGIONS", "").split(",")
                if os.getenv("GCP_REGIONS")
                else []
            ),
            service_account_key=os.getenv("GOOGLE_APPLICATION_CREDENTIALS"),
            application_default=os.getenv("GCP_USE_ADC", "false").lower() == "true",
        )

        # AZURE_TENANT_ID, AZURE_CLIENT_ID and AZURE_CLIENT_SECRET are the
        # names DefaultAzureCredential reads natively.
        azure_config = AzureConfig(
            enabled=os.getenv("AZURE_ENABLED", "false").lower() == "true",
            subscription_id=os.getenv("AZURE_SUBSCRIPTION_ID", ""),
            resource_groups=(
                os.getenv("AZURE_RESOURCE_GROUPS", "").split(",")
                if os.getenv("AZURE_RESOURCE_GROUPS")
                else []
            ),
            regions=(
                os.getenv("AZURE_REGIONS", "").split(",")
                if os.getenv("AZURE_REGIONS")
                else []
            ),
            tenant_id=os.getenv("AZURE_TENANT_ID"),
            client_id=os.getenv("AZURE_CLIENT_ID"),
            client_secret=os.getenv("AZURE_CLIENT_SECRET"),
        )

        # Supabase configuration
        supabase_config = SupabaseConfig(
            enabled=os.getenv("SUPABASE_ENABLED", "false").lower() == "true",
            access_token=os.getenv("SUPABASE_ACCESS_TOKEN"),
            project_ref=os.getenv("SUPABASE_PROJECT_REF"),
            organization_id=os.getenv("SUPABASE_ORGANIZATION_ID"),
        )

        # Heroku configuration
        heroku_config = HerokuConfig(
            enabled=os.getenv("HEROKU_ENABLED", "false").lower() == "true",
            api_key=os.getenv("HEROKU_API_KEY"),
            target_app=os.getenv("HEROKU_TARGET_APP"),
        )

        # Neon configuration
        neon_config = NeonConfig(
            enabled=os.getenv("NEON_ENABLED", "false").lower() == "true",
            api_key=os.getenv("NEON_API_KEY"),
            target_project=os.getenv("NEON_TARGET_PROJECT"),
            org_id=os.getenv("NEON_ORG_ID"),
        )

        # Render configuration
        render_config = RenderConfig(
            enabled=os.getenv("RENDER_ENABLED", "false").lower() == "true",
            api_key=os.getenv("RENDER_API_KEY"),
            owner_id=os.getenv("RENDER_OWNER_ID"),
            target_database=os.getenv("RENDER_TARGET_DATABASE"),
        )

        # PlanetScale configuration
        planetscale_config = PlanetScaleConfig(
            enabled=os.getenv("PLANETSCALE_ENABLED", "false").lower() == "true",
            service_token_id=os.getenv("PLANETSCALE_SERVICE_TOKEN_ID"),
            service_token=os.getenv("PLANETSCALE_SERVICE_TOKEN"),
            organization=os.getenv("PLANETSCALE_ORGANIZATION"),
            target_database=os.getenv("PLANETSCALE_TARGET_DATABASE"),
        )

        snowflake_config = SnowflakeConfig(
            enabled=os.getenv("SNOWFLAKE_ENABLED", "false").lower() == "true",
            account=os.getenv("SNOWFLAKE_ACCOUNT", ""),
            user=os.getenv("SNOWFLAKE_USER"),
            role=os.getenv("SNOWFLAKE_ROLE"),
            authentication=(
                os.getenv("SNOWFLAKE_AUTHENTICATION")
                or os.getenv("SNOWFLAKE_AUTHENTICATOR")
                or "key_pair"
            ),
            private_key_path=os.getenv("SNOWFLAKE_PRIVATE_KEY_PATH"),
            private_key_passphrase=os.getenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"),
            password=os.getenv("SNOWFLAKE_PASSWORD"),
        )

        # Output configuration
        output_config = OutputConfig(
            output_dir=os.getenv("DISCOVERY_OUTPUT_DIR", "./discovery_output"),
        )

        return DiscoveryConfig(
            engine=os.getenv("DISCOVERY_ENGINE", "postgres"),
            database=db_config,
            mysql=mysql_config,
            aws=aws_config,
            gcp=gcp_config,
            azure=azure_config,
            supabase=supabase_config,
            heroku=heroku_config,
            neon=neon_config,
            render=render_config,
            planetscale=planetscale_config,
            snowflake=snowflake_config,
            output=output_config,
            log_level=os.getenv("LOG_LEVEL", "INFO"),
            log_file=os.getenv("LOG_FILE"),
            target_database=os.getenv("TARGET_DATABASE"),
        )

    # Numeric bounds, as dotted paths into the config dataclasses. Checked
    # regardless of whether the owning feature is enabled: a bad number in a
    # disabled block is still a bug, and the user would rather hear about it now
    # than the first time they turn the feature on.
    _NUMERIC_RANGES: Dict[str, Tuple[float, float]] = {
        "database.port": (1, 65535),
        "database.connection_timeout": (1, 3600),
        "mysql.port": (1, 65535),
        "mysql.connection_timeout": (1, 3600),
        # Never validated before. A typo here means table scans on production.
        "database.data_size.sample_percent": (1, 100),
        "database.data_size.max_table_size_gb": (1, 100000),
        # Workload capture. These bound an unattended multi-day session, so a
        # bad value is discovered days later unless it is caught here.
        "database.workload.max_snapshots": (2, 100000),
        "database.workload.max_session_mb": (1, 1000000),
        "database.workload.statement_text_max_chars": (256, 1048576),
        "database.workload.statement_row_limit": (1, 1000000),
        "database.workload.capture_log_seconds": (10, 3600),
    }

    # Values restricted to a fixed set, as dotted paths.
    # Source and type are not here: a workload command never reaches validate_config().
    _ENUMS: Dict[str, Tuple[str, ...]] = {}

    def _resolve_path(self, path: str) -> Any:
        """Walk a dotted path into the loaded config. Returns None if absent."""
        current: Any = self.config
        for part in path.split("."):
            current = getattr(current, part, None)
            if current is None:
                return None
        return current

    def _validate_numeric_ranges(self, errors: List[str]) -> None:
        """Bound-check every entry in _NUMERIC_RANGES, appending to errors."""
        for path, (low, high) in self._NUMERIC_RANGES.items():
            value = self._resolve_path(path)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(
                    f"{path} must be a number, got {type(value).__name__}: {value!r}"
                )
                continue
            if not (low <= value <= high):
                errors.append(f"{path} must be between {low} and {high}, got {value}")

    def _validate_workload_log(self, errors: List[str]) -> None:
        """Require a log type when capture is on, and reject a bad source or type."""
        config = self.config
        if config is None:
            return
        errors.extend(workload_log_errors(config.database.workload))

    def _validate_enums(self, errors: List[str]) -> None:
        """Check every entry in _ENUMS, appending to errors."""
        for path, allowed in self._ENUMS.items():
            value = self._resolve_path(path)
            if value is None:
                continue
            if value not in allowed:
                errors.append(
                    f"{path} must be one of {', '.join(allowed)}, got {value!r}"
                )

    def _validate_config(self) -> None:
        """Validate configuration settings."""
        if not self.config:
            raise ValueError("Configuration not loaded")

        errors = []

        self._validate_numeric_ranges(errors)
        self._validate_enums(errors)
        # Required only when capture_log is on; an explicit bad type still fails when it is off.
        self._validate_workload_log(errors)

        # Validate engine
        valid_engines = {"postgres", "mysql"}
        if self.config.engine not in valid_engines:
            errors.append(
                f"Invalid engine: {self.config.engine}. "
                f"Valid engines are: {', '.join(sorted(valid_engines))}"
            )

        # Validate modules. At runtime main() sets config.modules to the
        # resolved list before validating; `or []` only guards direct callers
        # that load with validate=True before modules have been resolved.
        modules = self.config.modules or []
        valid_modules = {"database", "cloud"}
        for module in modules:
            if module not in valid_modules:
                errors.append(f"Invalid module: {module}")

        # Validate database config if database module enabled
        if "database" in modules and self.config.engine == "postgres":
            if not self.config.database.database:
                errors.append("Database name is required for PostgreSQL discovery")

        # Validate cloud providers if cloud module enabled
        if "cloud" in modules:
            if not (
                self.config.aws.enabled
                or self.config.gcp.enabled
                or self.config.azure.enabled
                or self.config.supabase.enabled
                or self.config.heroku.enabled
                or self.config.neon.enabled
                or self.config.render.enabled
                or self.config.planetscale.enabled
                or self.config.snowflake.enabled
            ):
                errors.append(
                    "At least one cloud provider must be enabled for cloud discovery.\n"
                    "  Enable a provider in your config file (e.g. providers.aws.enabled: true)\n"
                    "  or pass --providers on the command line (e.g. --providers heroku).\n"
                    "  Supported providers: aws, gcp, azure, supabase, heroku, neon, "
                    "render, planetscale, snowflake"
                )

            # Azure has no ambient subscription default, and the SDK's own
            # failure for a missing one is opaque.
            if self.config.azure.enabled and not self.config.azure.subscription_id:
                errors.append(
                    "Azure discovery requires a subscription ID.\n"
                    "  Set providers.azure.subscription_id in your config file,\n"
                    "  pass --azure-subscription, or export AZURE_SUBSCRIPTION_ID."
                )

        if errors:
            raise ValueError("Configuration validation failed:\n" + "\n".join(errors))

    def save_config_template(
        self, output_path: str, providers: List[str] = None, engines: List[str] = None
    ) -> None:
        """Save a configuration template file.

        Args:
            output_path: Path where the template should be saved
            providers: List of cloud providers to include (aws, gcp, azure,
                      supabase, heroku, neon, render, planetscale,
                      snowflake).
                      If None or empty, no cloud provider sections are generated.
            engines: List of database engines to include (postgres, mysql).
                    Defaults to ["postgres"].
        """
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if providers is None:
            providers = []
        if engines is None:
            engines = ["postgres"]

        # Normalize names
        providers = [p.strip().lower() for p in providers]
        engines = [e.strip().lower() for e in engines]

        # A run targets a single engine. Default to mysql only when it is the
        # sole selection; otherwise postgres.
        selected_engine = "mysql" if engines == ["mysql"] else "postgres"

        if output_path.suffix.lower() in [".yaml", ".yml"]:
            template_yaml = f"""# PlanetScale Discovery Configuration
# Generated for your selected providers
#
# Fill in the values below, then run:  ps-discovery

# Database engine to analyze: postgres or mysql
engine: {selected_engine}
"""

            # Add database engine sections
            if "postgres" in engines:
                template_yaml += """
# PostgreSQL connection settings
database:
  host: localhost
  port: 5432
  database: your_database_name
  username: your_username
  password: your_password
  ssl_mode: prefer  # Options: disable, allow, prefer, require, verify-ca, verify-full
  # CockroachDB secure clusters need verify-full plus the CA (and usually a client cert).
  # Do not rely on PGSSLROOTCERT alone — set these here or pass --ssl-root-cert / --ssl-cert / --ssl-key.
  # ssl_root_cert: /path/to/ca.crt      # libpq sslrootcert
  # ssl_cert: /path/to/client.crt       # libpq sslcert
  # ssl_key: /path/to/client.key        # libpq sslkey
  # excluded_databases:  # Additional databases to skip (rdsadmin is always excluded)
  #   - some_internal_db
  # schemas:  # Leave unset to analyze every non-system schema
  #   - public

  # Optional: query workload capture, for PlanetScale Neki sharding design.
  # Off by default. Nothing here runs during a normal discovery run -- it is
  # driven by `ps-discovery workload init | collect | finalize`.
  #
  # It captures pg_stat_statements and table/index activity over time and
  # writes the input files a sharding planner reads. It reads only catalogs and
  # statistics views, never a user table, never runs ANALYZE, and never resets
  # any statistics.
  # See docs/workload_capture.md before enabling this on a production primary.
  # workload:
  #   enabled: true             # Required. Every workload command stops without it
  #   schemas:                  # Leave unset for every non-system schema
  #     - public
  #   max_snapshots: 500        # 168 = one week hourly
  #   max_session_mb: 512       # Hard stop; the session refuses to grow past it
  #   capture_log: false        # Also read the query log. Puts literal values
  #                             # in the bundle; see docs/workload_capture.md
  #   capture_log_type:         # Required when capture_log is true.
  #                             # statement (no extension) or pgaudit
  #   capture_log_seconds: 600  # log_fdw only: each collect watches this long
  #                             # (10 to 3600). Keep the schedule longer
  #   capture_log_source: file  # file or log_fdw. file reads capture_log_file;
  #                             # the file's encoding is read from the file
  #   capture_log_file:         # The exported log, for every source but log_fdw
  #   capture_log_sample_rate:  # The log_transaction_sample_rate the log was
  #                             # written with. Unset: log_fdw reads it from
  #                             # the server, and a file is read as complete
  #   distributions:            # The columns your migration engineer names
  #     by_column:              # Every table carrying this column name
  #       - organization_id
  #     explicit:               # Or one [schema.]table.column, or a mapping
  #       - public.issues.status
  #     hash_values: false      # Values ship VERBATIM; true ships hashes
"""

            if "mysql" in engines:
                template_yaml += """
# MySQL connection settings (set engine: mysql above to use this block)
mysql:
  host: localhost
  port: 3306
  database: ""  # Leave empty to discover all databases
  username: root
  password: your_password
  ssl_mode: disabled  # Options: disabled, preferred, required, verify-ca, verify-identity
  # For verify-ca / verify-identity, ssl_ca is required.
  # ssl_ca: /path/to/server-ca.pem
  # ssl_cert: /path/to/client-cert.pem   # optional, for mutual TLS
  # ssl_key: /path/to/client-key.pem     # optional, for mutual TLS
"""

            # Add cloud provider sections if any were specified
            if providers:
                template_yaml += "\n# Cloud provider settings\nproviders:\n"

                if "aws" in providers:
                    template_yaml += """  aws:
    enabled: true
    regions:
      - us-west-2
      - us-east-1
    credentials:
      # Use AWS CLI profile (recommended)
      profile: default
      # Or use access keys (not recommended for production):
      # access_key_id: your_access_key
      # secret_access_key: your_secret_key
    discover_all: true  # Discover all RDS/Aurora instances in specified regions
    # Or specify specific resources:
    # resources:
    #   rds_instances:
    #     - my-rds-instance
    #   aurora_clusters:
    #     - my-aurora-cluster

"""

                if "gcp" in providers:
                    template_yaml += """  gcp:
    enabled: true
    project_id: your-gcp-project-id
    regions:
      - us-central1
      - us-west1
    credentials:
      # Path to service account key JSON file
      service_account_key: /path/to/service-account-key.json
      # Or use application default credentials:
      # application_default: true
    discover_all: true  # Discover all Cloud SQL/AlloyDB instances
    # Or specify specific resources:
    # resources:
    #   cloud_sql_instances:
    #     - my-cloudsql-instance
    #   alloydb_clusters:
    #     - my-alloydb-cluster

"""

                if "azure" in providers:
                    template_yaml += """  azure:
    enabled: true
    subscription_id: your-azure-subscription-id
    # Optional: filter by each resource's own location.
    # Leave empty or omit to discover every region.
    regions:
      - eastus
      - westeurope
    # Optional: narrow the scan to specific resource groups
    # resource_groups:
    #   - my-database-rg
    credentials:
      # Service principal (recommended for automation). Create one with:
      #   az ad sp create-for-rbac --name planetscale-discovery \\
      #     --role Reader --scopes /subscriptions/<subscription-id>
      tenant_id: your-tenant-id
      client_id: your-client-id
      client_secret: your-client-secret
      # Or omit all three to use ambient credentials from `az login`,
      # a managed identity, or the AZURE_* environment variables.
    discover_all: true  # Discover all Flexible Servers in the subscription
    # Or specify specific resources:
    # resources:
    #   postgresql_flexible_servers:
    #     - my-postgres-server
    #   mysql_flexible_servers:
    #     - my-mysql-server

"""

                if "supabase" in providers:
                    template_yaml += """  supabase:
    enabled: true
    # Get your access token from: https://app.supabase.com/account/tokens
    access_token: your_supabase_access_token
    # Optional: specify organization ID to filter projects
    # organization_id: your-org-id

"""

                if "heroku" in providers:
                    template_yaml += """  heroku:
    enabled: true
    # Get your API key from: https://dashboard.heroku.com/account
    # Or set HEROKU_API_KEY environment variable
    api_key: your_heroku_api_key
    # Optional: analyze a specific app only
    # target_app: my-app-name
    discover_all: true  # Discover all apps with Heroku Postgres add-ons

"""

                if "neon" in providers:
                    template_yaml += """  neon:
    enabled: true
    # Get your API key from: https://console.neon.tech/app/settings/api-keys
    # Or set NEON_API_KEY environment variable
    api_key: your_neon_api_key
    # Optional: analyze a specific project only
    # target_project: project-id-here
    # Optional: filter to a specific organization
    # org_id: your-org-id
    discover_all: true  # Discover all Neon projects

"""

                if "render" in providers:
                    template_yaml += """  render:
    enabled: true
    # Create an API key at: https://dashboard.render.com/u/settings?add-api-key
    # Or set RENDER_API_KEY environment variable
    api_key: your_render_api_key
    # Optional: limit to one workspace (otherwise all workspaces the key can see)
    # owner_id: tea-xxxxxxxxxxxxxxxxxxxx
    # Optional: analyze one database (ID or name) and its read replicas
    # target_database: dpg-xxxxxxxxxxxxxxxxxxxx-a
    discover_all: true  # Discover all Render Postgres databases

"""

                if "planetscale" in providers:
                    template_yaml += """  planetscale:
    enabled: true
    # Create a service token at: https://app.planetscale.com/settings/service-tokens
    # Grant read_organization and read_databases on the organization, and
    # read_branch on the databases.
    # Or set PLANETSCALE_SERVICE_TOKEN_ID and PLANETSCALE_SERVICE_TOKEN
    service_token_id: your_service_token_id
    service_token: your_service_token
    # Optional: limit to one organization (otherwise all readable orgs)
    # organization: your-org-slug
    # Optional: analyze a specific database only
    # target_database: my-database
    discover_all: true  # Discover all Postgres databases.

"""

                if "snowflake" in providers:
                    template_yaml += """  snowflake:
    enabled: true
    # Account locator. Or set SNOWFLAKE_ACCOUNT
    account: ""
    # Service user. Or set SNOWFLAKE_USER
    user: ""
    role: PS_DISCOVERY  # needs OPERATE on every instance, replicas included
    # Key pair on a TYPE = SERVICE user (recommended), or sso if the account
    # has SAML SSO. Snowflake is retiring password-only sign-in. If the
    # account still allows a password, set SNOWFLAKE_PASSWORD. Do not put
    # the password in this file.
    authentication: key_pair
    # Or set SNOWFLAKE_PRIVATE_KEY_PATH.
    # Passphrase: SNOWFLAKE_PRIVATE_KEY_PASSPHRASE (environment only)
    private_key_path: ""
    discover_all: true
    # Optional: limit to named instances when discover_all is false
    # resources:
    #   postgres_instances:
    #     - your_primary_instance
    #     - your_replica_instance

"""

            # Add output and logging settings
            template_yaml += """
# Output settings
output:
  output_dir: ./discovery_output

# Logging settings
log_level: INFO  # Options: DEBUG, INFO, WARNING, ERROR
# log_file: discovery.log  # Uncomment to write logs to file
"""

            with open(output_path, "w") as f:
                f.write(template_yaml)
        else:
            raise ValueError(
                f"Unsupported config template extension: {output_path.suffix}. "
                "Use a .yaml or .yml output path."
            )

    def get_config(self) -> DiscoveryConfig:
        """Get current configuration."""
        if not self.config:
            self.load_config()
        return self.config

    def validate_config(self) -> None:
        """Public method to validate configuration."""
        self._validate_config()
