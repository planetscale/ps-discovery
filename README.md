# PlanetScale Discovery Tools

Discovery tools for analyzing PostgreSQL and MySQL/Vitess database environments and cloud infrastructure. These tools provide a complete picture of your source environment including database configuration, schema structure, performance characteristics, and cloud infrastructure topology.

## Overview

The PlanetScale Discovery Tools consist of two main components:

1. **Database Discovery** - Comprehensive database environment analysis for PostgreSQL and MySQL/Vitess
2. **Cloud Discovery** - Multi-cloud database infrastructure analysis (AWS RDS/Aurora, GCP Cloud SQL/AlloyDB, Azure Database for PostgreSQL/MySQL, Supabase, Heroku Postgres, Neon, Render Postgres, PlanetScale Postgres, Snowflake Postgres)

Both tools can be used independently or together for a complete environment assessment.

## Quick Start

Agents must follow instructions in `AGENTS.md`.

### 1. Extract and Run Setup

```bash
# Download and extract the release
unzip ps-discovery-2.5.0.zip
cd ps-discovery-2.5.0

# Run the interactive setup script
./setup.sh
```

The setup script will:
- Verify your Python version (3.10 to 3.14)
- Create a virtual environment
- Install required dependencies (PostgreSQL support included by default)
- Prompt you to optionally install MySQL and cloud provider dependencies
- Generate a customized `config.yaml` based on your selections

### 2. Configure Your Credentials

Edit `config.yaml` with your database and cloud credentials:

```bash
nano config.yaml
```

**PostgreSQL configuration:**
- **Database section**: Set `host`, `port`, `database`, `username`, and `password`

**MySQL configuration (if installed):**
- **MySQL section**: Set `host`, `port`, `username`, and `password`. The `database` field can be left empty to discover all databases.

**Optional cloud configuration (if you installed cloud providers):**
- **AWS**: Configure your AWS profile or access keys and regions
- **GCP**: Set `project_id`, `service_account_key` path, and regions
- **Azure**: Set `subscription_id`, then either run `az login` or set `tenant_id`, `client_id` and `client_secret`
- **Supabase**: Set your `access_token` from [app.supabase.com/account/tokens](https://app.supabase.com/account/tokens)
- **Heroku**: Set your `api_key` from [dashboard.heroku.com/account](https://dashboard.heroku.com/account) or set `HEROKU_API_KEY` env var
- **Neon**: Set your `api_key` from [console.neon.tech/app/settings/api-keys](https://console.neon.tech/app/settings/api-keys) or set `NEON_API_KEY` env var
- **Render**: Set your `api_key` from [dashboard.render.com/u/settings?add-api-key](https://dashboard.render.com/u/settings?add-api-key) or set `RENDER_API_KEY` env var
- **PlanetScale**: Set `service_token_id` and `service_token` from [app.planetscale.com/settings/service-tokens](https://app.planetscale.com/settings/service-tokens) or set `PLANETSCALE_SERVICE_TOKEN_ID` and `PLANETSCALE_SERVICE_TOKEN` env vars
- **Snowflake**: Set `account`, `user`, `role`, and `private_key_path` (or `SNOWFLAKE_ACCOUNT` / `SNOWFLAKE_USER` / `SNOWFLAKE_PRIVATE_KEY_PATH`). Use key pair on a service user, or `authentication: sso`. Snowflake is retiring password-only sign-in. If the account still allows a password, set `SNOWFLAKE_PASSWORD`. Do not put the password in the config file. The role needs `OPERATE` on every Postgres instance, replicas included; see the [Snowflake Setup Guide](docs/providers/snowflake.md#required-permissions). Do not enable AWS/GCP for Snowflake-hosted hostnames.

### 3. Run Discovery

`ps-discovery` reads everything it needs from your config file:

```bash
# Run using ./config.yaml in the current directory
./ps-discovery

# Or point at a specific config file
./ps-discovery --config config.yaml
```

No virtual environment activation required — the wrapper script handles it automatically.

### 4. Review Results

Results are saved to `./discovery_output/` by default:

- **`planetscale_discovery_results_<timestamp>.json`** - Complete structured data containing all discovery information

If you're working with the PlanetScale team, send the JSON report file to your point of contact. The JSON report does not contain any actual data from your database — only metadata about structure, configuration, and infrastructure.

## Database Engine Support

The discovery tool has two engine settings, `postgres` and `mysql`. Set the engine in your config file with the top-level `engine:` key. The `--engine` flag remains available as an explicit command-line override. CockroachDB runs under `engine: postgres`.

| Engine | Config / Flag | Analyzers | Documentation |
|--------|------|-----------|---------------|
| **PostgreSQL** (default) | `engine: postgres` / `--engine postgres` | config, schema, performance, security, features, data_size | See [PostgreSQL Privileges](#required-postgresql-privileges) below |
| **MySQL/Vitess** | `engine: mysql` / `--engine mysql` | config, schema, performance, replication, security, features | [MySQL Setup Guide](docs/mysql.md) |

PostgreSQL databases that use the Citus extension have initial, limited
support. No setting is needed: when the `citus` extension is installed, it is
detected, and regular tables are discovered next to the tables that Citus
manages. When the database holds Citus tables, every active primary node of the
cluster must be reachable during the run. See
[Citus Extension Support](docs/citus.md).

CockroachDB clusters have initial support under `engine: postgres`. No setting
is needed: discovery detects CockroachDB from `version()` and reads its own
catalogs. It needs a read-only role with CockroachDB system privileges, and
secure clusters need the TLS mode and the cluster CA. See
[CockroachDB Support](docs/cockroachdb.md).

### Quick Examples

```bash
# PostgreSQL (default engine — no flag needed)
ps-discovery database --host db.example.com -d mydb -u postgres -W

# MySQL
ps-discovery database --engine mysql --host db.example.com -u root -W

# MySQL on PlanetScale
ps-discovery database --engine mysql --host aws.connect.psdb.cloud -u username -W --ssl-mode required
```

## Required PostgreSQL Privileges

Create a dedicated discovery user with the necessary read-only privileges:

```sql
-- Create a dedicated user for database discovery
CREATE USER planetscale_discovery WITH PASSWORD 'secure_password_here';

-- Grant basic connection and usage permissions
GRANT CONNECT ON DATABASE your_database TO planetscale_discovery;
GRANT USAGE ON SCHEMA public TO planetscale_discovery;
GRANT USAGE ON SCHEMA information_schema TO planetscale_discovery;

-- Grant read access to all tables and views
GRANT SELECT ON ALL TABLES IN SCHEMA public TO planetscale_discovery;
GRANT SELECT ON ALL TABLES IN SCHEMA information_schema TO planetscale_discovery;
GRANT SELECT ON ALL TABLES IN SCHEMA pg_catalog TO planetscale_discovery;

-- Grant permissions for system catalogs and statistics
GRANT SELECT ON pg_stat_database TO planetscale_discovery;
GRANT SELECT ON pg_stat_user_tables TO planetscale_discovery;
GRANT SELECT ON pg_stat_user_indexes TO planetscale_discovery;
GRANT SELECT ON pg_stat_activity TO planetscale_discovery;
GRANT SELECT ON pg_stat_replication TO planetscale_discovery;
GRANT SELECT ON pg_settings TO planetscale_discovery;
GRANT SELECT ON pg_database TO planetscale_discovery;
GRANT SELECT ON pg_user TO planetscale_discovery;
GRANT SELECT ON pg_roles TO planetscale_discovery;
GRANT SELECT ON pg_user_mappings TO planetscale_discovery;

-- For foreign data wrapper analysis
GRANT SELECT ON pg_foreign_server TO planetscale_discovery;
GRANT SELECT ON pg_foreign_data_wrapper TO planetscale_discovery;

-- For advanced performance analysis. Skip this line if the extension is not
-- installed, or it will fail with "relation pg_stat_statements does not exist"
GRANT SELECT ON pg_stat_statements TO planetscale_discovery;

-- For replication analysis
GRANT SELECT ON pg_stat_wal_receiver TO planetscale_discovery;
GRANT SELECT ON pg_stat_subscription TO planetscale_discovery;

-- For PostgreSQL 10+ enhanced privileges (recommended)
GRANT pg_read_all_stats TO planetscale_discovery;
GRANT pg_read_all_settings TO planetscale_discovery;

-- Required for workload capture (see below)
GRANT pg_monitor TO planetscale_discovery;
```

On a database with the Citus extension, run the SQL above on the coordinator.
No additional SQL is needed by default. With
`citus.enable_create_role_propagation` on, which is the default, the role is
created on every node. The discovery role also reads the `pg_dist_*` metadata
tables, and on a database with Citus tables it calls
`run_command_on_all_nodes()`. Both are granted to `PUBLIC` by default. A missing
`SELECT` on a `pg_dist_*` table stops the run. On a database with Citus tables,
so does a missing `EXECUTE` on `run_command_on_all_nodes()`, or a node that does
not accept the discovery role. See
[Citus Extension Support](docs/citus.md#requirements).

Alternatively, you can use an existing superuser account for complete analysis.

Query workload capture needs `pg_monitor` and a readable `pg_stat_statements`.
It reads no user table, so it needs no `SELECT` on your data. See
[Workload Capture](docs/workload_capture.md#before-you-start) for a smaller
role and for how to enable `pg_stat_statements`.

## Required MySQL Privileges

For a detailed MySQL setup guide including PlanetScale/Vitess specifics, see [MySQL Setup Guide](docs/mysql.md).

The minimum privileges needed for MySQL discovery:

```sql
-- Create a dedicated discovery user
CREATE USER 'planetscale_discovery'@'%' IDENTIFIED BY 'secure_password_here';

-- Grant read-only access to metadata
GRANT SELECT ON *.* TO 'planetscale_discovery'@'%';
GRANT PROCESS ON *.* TO 'planetscale_discovery'@'%';
GRANT REPLICATION CLIENT ON *.* TO 'planetscale_discovery'@'%';
```

For PlanetScale databases, your existing database credentials are sufficient — the tool automatically detects and handles PlanetScale/Vitess environments.

## Configuration File Format

### PostgreSQL Configuration

```yaml
engine: postgres

database:
  host: localhost
  port: 5432
  database: mydb
  username: postgres
  password: secret
  ssl_mode: require

output:
  output_dir: ./reports
```

### CockroachDB Configuration

Use the PostgreSQL `database:` block. CockroachDB advertises `server_version_num=130000`; discovery reads `version()` and switches to native catalogs. Secure clusters need `ssl_mode: verify-full` plus the cluster certificate authority (CA) file, and usually a client certificate. Setting only the CA, for example only `PGSSLROOTCERT`, is not enough.

```yaml
engine: postgres

database:
  host: crdb.example.com
  port: 26257
  database: app_db
  username: discovery_ro
  ssl_mode: verify-full
  ssl_root_cert: /path/to/ca.crt      # libpq sslrootcert
  ssl_cert: /path/to/client.crt       # libpq sslcert
  ssl_key: /path/to/client.key        # libpq sslkey
```

CLI flags: `--ssl-mode verify-full --ssl-root-cert --ssl-cert --ssl-key`. Env aliases: `PGSSLMODE`, `PGSSLROOTCERT`, `PGSSLCERT`, `PGSSLKEY`. With a config file, the stronger of `ssl_mode` and `PGSSLMODE` applies; the certificate variables apply when the config key and flag are unset.

Minimum grants for `discovery_ro`: CONNECT/USAGE/SELECT per database and schema, plus `VIEWACTIVITYREDACTED`, `VIEWCLUSTERSETTING`, `VIEWJOB`. Set `default_transaction_read_only=on`. A missing privilege is an analysis gap, never a silent zero (without `VIEWJOB`, `SHOW JOBS` returns 0 rows).

Schema comes from `SHOW CREATE ALL TYPES`, `SHOW CREATE ALL TABLES`, `SHOW TRIGGERS`, and `information_schema.routines`. The supported migration path is a planned downtime cutover that copies each table once with text or CSV `COPY (SELECT ...)`. Do not use pgcopydb or pg_dump. A custom changefeed applier is not provided.

`defaultdb` and `postgres` are analyzed only when they are the connected database; `system` is always skipped. Run discovery once per application database, and include `defaultdb` if the application uses it.

See [CockroachDB Support](docs/cockroachdb.md).

### MySQL Configuration

```yaml
engine: mysql

mysql:
  host: localhost
  port: 3306
  database: ""  # Leave empty to discover all databases
  username: root
  password: secret
  ssl_mode: disabled  # Options: disabled, preferred, required, verify-ca, verify-identity

output:
  output_dir: ./reports
```

### Combined Configuration (Database + Cloud)

```yaml
engine: postgres

database:
  host: localhost
  port: 5432
  database: mydb
  username: postgres
  password: secret

providers:
  aws:
    enabled: true
    regions:
      - us-east-1
  gcp:
    enabled: false
  azure:
    enabled: false
  supabase:
    enabled: false
  heroku:
    enabled: false
  neon:
    enabled: false
  render:
    enabled: false
  planetscale:
    enabled: false
  snowflake:
    enabled: false

output:
  output_dir: ./reports
```

You can also generate a configuration template. The generated file includes the `engine:` key and is ready to run with `./ps-discovery --config config.yaml`:

```bash
# PostgreSQL config (default)
ps-discovery config-template --output config.yaml

# MySQL config
ps-discovery config-template --output config.yaml --engines mysql

# Both engines with cloud providers
ps-discovery config-template --output config.yaml --engines postgres,mysql --providers aws
```

## Cloud Provider Setup

| Provider | Resources Analyzed | Documentation |
|----------|-------------------|---------------|
| **AWS** | RDS instances, Aurora clusters, VPC networking | [AWS Setup Guide](docs/providers/aws.md) |
| **GCP** | Cloud SQL instances, AlloyDB clusters, VPC networks | [GCP Setup Guide](docs/providers/gcp.md) |
| **Azure** | PostgreSQL/MySQL Flexible Servers, VNets, network security groups | [Azure Setup Guide](docs/providers/azure.md) |
| **Supabase** | Managed PostgreSQL projects, connection pooling | [Supabase Setup Guide](docs/providers/supabase.md) |
| **Heroku** | Postgres add-ons, PgBouncer pooling, followers | [Heroku Setup Guide](docs/providers/heroku.md) |
| **Neon** | Serverless Postgres projects, branches, endpoints | [Neon Setup Guide](docs/providers/neon.md) |
| **Render** | Render Postgres databases, read replicas, plans, HA | [Render Setup Guide](docs/providers/render.md) |
| **PlanetScale** | Postgres databases, branches, cluster sizing (Postgres only) | [PlanetScale Setup Guide](docs/providers/planetscale.md) |
| **Snowflake** | Snowflake Postgres instances (SHOW / DESCRIBE inventory) | [Snowflake Setup Guide](docs/providers/snowflake.md) |

## Query Workload Capture (optional, for Neki sharding design)

[PlanetScale Neki](https://neki.dev) spreads your data across shards by a shard
key. A good shard key keeps most queries on one shard. To choose that key, the
PlanetScale migration team must know how your application uses the database.
This includes which queries run, how often they run, which columns they filter
on, and which tables each transaction writes together.

The schema from a discovery run does not show this. Workload capture measures
it over a few days and writes a bundle. The migration team plans the sharding
scheme from that bundle.

Workload capture is optional and separate from a discovery run. It reads
catalogs and statistics views only. It reads no user table, runs no `ANALYZE`
and takes no table locks.

### Levels of data

Each level adds to the level before it. More levels give the migration team a
more accurate sharding plan.

| Level | Source | What it adds | Required |
|-------|--------|--------------|----------|
| 1 | `pg_stat_statements` and the statistics views | Each query shape, how often it runs and what it costs. Table activity, table sizes and column value distributions. | Yes |
| 2 | Statement log or pgAudit records, read from the standard server log | Which tables each transaction writes together. How unevenly the values of a candidate shard key are accessed. | No, but recommended |

Level 1 alone gives a complete bundle, and the bundle names what level 2 would
add. To add level 2, set `capture_log: true` under `database.workload`, and set
`capture_log_type` to `statement` or `pgaudit`. `statement` needs no extension.
When a log holds both record types, the capture reads only the configured type.
`capture_log_source` is `file` by default, which reads a log that you export and
name in `capture_log_file`. On RDS and Aurora, `log_fdw` reads the log over the
tool's connection. See
[Capturing transaction shapes and values](docs/workload_capture.md#capturing-transaction-shapes-and-values).

Level 2 records literal values from your queries in `burst.csv`. Review that
file before the bundle leaves your organization.

### Steps

1. Switch the capture on in your config file. Without this setting, the
   commands stop with exit code 1. Also declare the columns your PlanetScale
   migration engineer names, normally the candidate shard keys:

   ```yaml
   database:
     workload:
       enabled: true
       distributions:
         by_column:
           - organization_id
         explicit:
           - public.issues.status
   ```

   The capture records the most common values of each declared column, from
   the statistics PostgreSQL keeps for its query planner. A sharding scheme is
   planned from where those values fall. The values ship as they are, and the
   bundle README lists each column. The capture role needs `SELECT` on each
   declared column. See
   [Recording the common values of chosen columns](docs/workload_capture.md#recording-the-common-values-of-chosen-columns).

2. Check the server. `init --check` reports what the server can supply for
   each level and what you must change. It creates no session and changes
   nothing.

   ```bash
   ./ps-discovery workload init --check
   ```

3. Start the session. `init` checks the requirements, stores the schema and
   takes the first snapshot. It stops with exit code 5 if `pg_stat_statements`
   cannot be read, the role does not have `pg_monitor`, or the role cannot
   read a declared column. For a column it cannot read, it prints the `GRANT`
   to run.

   ```bash
   ./ps-discovery workload init --session ./workload-session
   ```

4. Collect snapshots. `init` prints a crontab line that runs `collect` every
   hour. Run it for two to three days, over a traffic peak.

   ```bash
   ./ps-discovery workload collect --session ./workload-session
   ```

5. Write the bundle. `finalize` prints the command that compresses it. Send the
   archive to your PlanetScale migration engineer.

   ```bash
   ./ps-discovery workload finalize --session ./workload-session
   ```

After you send the archive, delete the session directory. If you used level 2,
also reset the statement logging and delete the log files you exported.
`finalize` prints the reset commands. With `log_fdw`, run
`./ps-discovery workload init --cleanup` to drop the objects the capture made.
See [Turn the logging back off](docs/workload_capture.md#turn-the-logging-back-off).

For the role setup, the capture period, the permissions and the message codes,
see [Workload Capture](docs/workload_capture.md). For the bundle contents, see
[Workload Bundle Format](docs/workload-bundle.md).

## Security & Data Privacy

This tool reads no table of yours. A discovery run collects metadata only. A
workload capture also collects the values described below.

**What is collected:** Schema metadata (table names, column types, constraints), database configuration (version, settings, extensions), usage statistics (table sizes, row counts, cache ratios), infrastructure topology (cloud resources, networking), and user/role names.

**What is NOT collected:** Table contents, customer records, application code, or credentials, apart from the case that **PostgreSQL server settings** describes. Passwords are used only for connection and are never stored in output. Literal values from queries are not collected either, unless you turn on `capture_log`.

**Schema definitions.** Schema metadata includes the text of definitions written into your schema: view, function, procedure, trigger and rule bodies, CHECK constraints, index, policy and partition expressions, each column's and domain's default, each column's generated expression, and each aggregate's initial value. A definition can hold a literal that its author wrote, such as `DEFAULT 'pending'`. None of it is a value read from a row. The migration team needs this text to hand your schema back to you with a sharding design applied.

**Query text.** Where the tool reports a statement — a long-running transaction, or the two sides of a lock — it records the statement with literal values replaced by `$N` placeholders, so `SELECT * FROM orders WHERE email = $1` rather than the address itself. Comments are removed. This captures the shape of a query rather than the data in it. Review the report before sharing it outside your organization.

**PostgreSQL server settings.** The report shows the value of a string setting as `[masked]` when the setting's name contains `password`, `passphrase`, `secret`, `key`, `token` or `conninfo`. A standby's `primary_conninfo`, for example, can hold a replication password. A bool, integer, real or enum setting cannot hold a credential, so `password_encryption` stays readable. The tool masks a setting by its name only. A credential written into another setting, for example a key set in the environment of an `archive_command`, is reported as written. Review those settings before you share the report.

**A workload capture records values from your data in these files.** The bundle README names each one:

- `distributions.json` holds the most common values of each column you declare, and how often each occurs. A sharding scheme needs them, so every workload capture records them. The values come from PostgreSQL's own statistics, and the tool scans no table to get them. By default the values ship as they are, because the migration team must read a value to place it on a shard. `hash_values: true` ships hashes instead, which gives a less exact plan. `init` lists each column before the capture starts.
- `column_stats.json` holds up to ten of the most common values of every column the capture role can read in PostgreSQL's statistics, each as a SHA-256 hash with no salt, so the migration team can match a value to its traffic. A column whose name suggests a secret, such as `api_key` or a name with `token` in it, has no hashes. A hash hides a value that nobody can guess, such as a UUID. It does not hide a value that is easy to guess, such as a status name or a small number. `init` says so before the capture starts.
- `burst.csv`, written only when you turn on `capture_log`, holds statement text with its literal values.
- `histograms.tsv`, on MySQL, holds the histogram of each column you declare, with its values. MySQL builds a histogram only when someone runs `ANALYZE TABLE ... UPDATE HISTOGRAM`, and the tool never runs it. `init` lists each column and gives the command for any column that has no histogram.

Read these files before the archive leaves your organization.

All analysis runs locally — no data is sent to external services.

## Additional Documentation

- [MySQL Setup Guide](docs/mysql.md) - MySQL/Vitess-specific setup, privileges, and PlanetScale configuration
- [Citus Extension Support](docs/citus.md) - Discovery on PostgreSQL databases that use the Citus extension
- [CockroachDB Support](docs/cockroachdb.md) - Discovery on CockroachDB clusters: privileges, TLS, and the planned downtime migration path
- [Output Format](docs/output-format.md) - JSON report structure and markdown summary details
- [Troubleshooting](docs/troubleshooting.md) - Python installation, common errors, managed database environments
- [Advanced Usage](docs/advanced-usage.md) - CLI reference, focused analysis, automation, pipx installation
- [Cleanup Procedures](docs/cleanup.md) - Removing discovery users and verifying cleanup
- [Data Size Analysis](docs/data_size_analysis.md) - Optional large column and LOB analysis
- [Performance Considerations](docs/performance_considerations.md) - Impact and timing guidance
- [Workload Capture](docs/workload_capture.md) - Optional query workload capture for Neki sharding design
- [Workload Bundle Format](docs/workload-bundle.md) - What the bundle contains and how to hand it over

## Support

If you encounter issues or have questions:

1. Check the [Troubleshooting Guide](docs/troubleshooting.md)
2. Review your database logs for connection or permission errors
3. Ensure all required privileges are granted to the discovery user
4. Contact your PlanetScale point of contact
