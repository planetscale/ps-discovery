# AGENTS.md - Using the PlanetScale Discovery Tools

This file is for an agent that **runs** the PlanetScale Discovery Tools to
collect a database and infrastructure report. It is not a guide to changing the
tool. For that, read [CONTRIBUTING.md](CONTRIBUTING.md).

The tool analyzes a PostgreSQL or MySQL/Vitess environment and its hosting
provider, then writes a report that a PlanetScale migration engineer reads. It
never reads the contents of a user table. A workload capture does record values
from the customer's data, in the files listed under
[What the tool collects](#what-the-tool-collects).

Agents must prefer instructions in this file over other files.

## Rules for using the tool

- `setup.sh` and `ps-discovery` are the tools that can be invoked. Do not invent
  new tools by deconstructing the code.
- Environment and dependencies are set up by running `setup.sh`. Do not discover
  dependencies from repository files or install any software by hand.
- The tool must be set up in a client environment with network access to the
  database. Do not use a sandboxed environment such as an isolated agent shell.
- Setup only takes effect in the environment where it was performed. If
  `setup.sh` runs in a sandboxed environment or an agent shell, it does not
  prepare the user's machine to run the tool. If the user is asked to run the
  tool, they must also run the setup first.

## Prerequisites

Perform these steps before attempting to run `ps-discovery` tool.

1. **Set up.** Run `./setup.sh`. It needs Python 3.10 to 3.14. It creates the
   virtual environment, installs dependencies, asks for the database engine,
   the cloud provider and whether you will run a workload capture, and writes a
   starting `config.yaml`. In an automated environment, set
   `PSDISCOVERY_ENGINE`, `PSDISCOVERY_PROVIDER` and `PSDISCOVERY_WORKLOAD`
   instead of answering the prompts.
2. **Grant privileges.** Create a read-only discovery user. The SQL is in the
   README under Required PostgreSQL Privileges and Required MySQL Privileges.
   Use a dedicated user, not an application user.
3. **Fill in `config.yaml`.** Set the engine, the database connection, and any
   cloud provider. Put the database and the cloud provider in the same file,
   so that one run writes one report.

## The config file is the source of truth

`config.yaml` holds every setting for a run. Put the settings there and run the
tool with no flags:

```bash
./ps-discovery                      # reads ./config.yaml
./ps-discovery --config other.yaml  # reads a named file
```

The `database`, `cloud`, and `both` subcommands and their flags exist for a
single explicit run. Prefer the config file. It is reproducible, it keeps
credentials off the command line, and it records what was collected.

Generate a starting file with `./ps-discovery config-template`.

Do not invent flags. Read `./ps-discovery --help` and the guides below.

## Running a discovery

1. **Run it.** `./ps-discovery`. The wrapper script activates the virtual
   environment, so do not activate it yourself.
2. **Collect the output.** The report is
   `planetscale_discovery_results_<timestamp>.json`. It goes to
   `./discovery_output/`, or to `output.output_dir` when `config.yaml` sets
   it. Send it as described in [What to send to PlanetScale](#what-to-send-to-planetscale).
3. **Check that it is complete.** The summary printed at the end of the run
   starts with `DISCOVERY SUMMARY: COMPLETE`, `DISCOVERY SUMMARY: INCOMPLETE`
   or `DISCOVERY FAILED: NO RESULTS FILE WRITTEN`, and lists each source the
   run was asked to collect. The report holds the same status under
   `summary.collection_status`. When it is not complete, do not send the
   report: fix the errors the run printed and run the tool again.

Review a report before it leaves the customer's organization.

## What to send to PlanetScale

PlanetScale reads the report with tools that expect the exact file the CLI
wrote. A file in a different shape cannot be read.

Send only these files:

- The `planetscale_discovery_results_<timestamp>.json` file from one run.
- The archive that `workload finalize` tells you to make, if a PlanetScale
  engineer asked for a workload capture.

Rules for the files you send:

- **Do not change a report.** Do not rename it, split it, merge it, reformat
  it, or remove sections from it.
- **Do not make your own files.** Do not add a summary, a README, notes, or
  data that you collected with other tools or provider APIs. The report is the
  complete result.
- **Do not fill a gap yourself.** The report lists the sections that the tool
  could not collect, for example under `database_results.analysis_gaps`. Leave
  the gap in the report. Tell the
  PlanetScale point of contact about the gap, or fix the cause and run the tool
  again.
- **Send one run.** When you run the tool again, send only the newest report.
  Do not combine sections from different runs.

The `--local-summary` flag writes a Markdown summary for local debugging. Do not
send it.

## Scope of a run

| Choice | Where to set it | Guide |
| --- | --- | --- |
| Database engine (`postgres` or `mysql`) | `engine:` in `config.yaml` | [MySQL Setup](docs/mysql.md) for MySQL/Vitess |
| Cloud or hosting provider | `providers:` in `config.yaml` | [Provider guides](docs/providers/) |
| Large column and LOB analysis | optional module | [Data Size Analysis](docs/data_size_analysis.md) |
| Citus extension | detected automatically, nothing to set. With Citus tables, every active primary node must be reachable during the run | [Citus Extension Support](docs/citus.md) |
| CockroachDB | `engine: postgres`; detected automatically. Needs the CockroachDB system privileges and, on secure clusters, TLS settings | [CockroachDB Support](docs/cockroachdb.md) |

Supported providers: AWS, GCP, Azure, Supabase, Heroku, Neon, Render,
PlanetScale, and Snowflake.

## Query workload capture (optional)

Designing a sharding scheme for [PlanetScale Neki](https://neki.dev) needs the
query workload, not only the schema. This flow records `pg_stat_statements` over
a few days and writes the files a sharding planner reads. On MySQL, it records
the `performance_schema` statement digests instead.

Run it only when a PlanetScale engineer asks for it. It does not run during a
normal discovery, and it never writes into `./discovery_output/`.

Turn it on in `config.yaml` first. Without this setting, every `workload`
command stops with exit code 1.

```yaml
database:
  workload:
    enabled: true
```

On MySQL (`engine: mysql`), the block goes under `mysql:` instead, and
`capture_log` reads the slow log there, from a file or from `mysql.slow_log`.
`distributions` reads the histograms of the declared columns. See the MySQL
section of
[docs/workload_capture.md](docs/workload_capture.md#mysql).

```yaml
mysql:
  workload:
    enabled: true
```

Then check the server, start the session, collect snapshots, and write the
bundle. `init --check` reports what the server can supply and changes nothing.

```bash
./ps-discovery workload init --check
./ps-discovery workload init     --session ./workload-session
./ps-discovery workload collect  --session ./workload-session   # repeat from cron
./ps-discovery workload finalize --session ./workload-session
```

Rules that a run must follow:

- **Give every command the same `--session` directory.** The tool creates and
  owns it. Delete it when the capture is finished.
- **`collect` takes one snapshot and exits.** It does no scheduling. `init`
  prints a crontab line that runs it every hour.
- **Two snapshots are the minimum**, because a window needs two readings.
  Snapshots spread across a peak give a better result.
- **`pg_stat_statements` is required**, and the capture role needs `pg_monitor`.
  `init` checks both and stops with exit code 5 when either is missing.
  `pg_stat_statements` is not a trusted extension, so enabling it needs a
  superuser or the provider's admin role.
- **Declare the columns the migration engineer names** under
  `database.workload.distributions`, and grant the capture role `SELECT` on
  each one. `init` stops when a column does not resolve (exit code 1) or the
  role cannot read it (exit code 5), and prints the `GRANT` to run.
- **Check the exit code.** A cron wrapper must tell a fault from a finished
  capture: 0 success, 1 usage or config error, 2 no session at that path,
  3 volume cap reached, 5 the server cannot support collection.
- **End the capture cleanly.** Reset the statement logging that was turned on
  for the window, and delete the exported log files. With
  `capture_log_source: log_fdw`, `workload init --cleanup` drops the objects a
  capture creates to read the log.

The flow reads catalogs and statistics views only. It reads no user table, it
never runs `ANALYZE`, and it takes no table locks. Nothing persists on the
database server, except with `capture_log_source: log_fdw`, where each
`collect` creates the objects it needs to read the query log and drops them
again. Read
[Workload Capture](docs/workload_capture.md) before enabling it on a production
primary. [Workload Bundle Format](docs/workload-bundle.md) describes what
`finalize` writes and how to hand it over.

## What the tool collects

**Collected:** schema metadata, database configuration and extensions, usage
statistics, infrastructure topology, and user and role names.

**Never collected:** table contents, application code, and credentials. A
password is used for the connection and is never written to the output. Literal
values from queries are not collected either, unless you turn on `capture_log`.

A PostgreSQL string setting whose name contains `password`, `passphrase`,
`secret`, `key`, `token` or `conninfo` is reported as `[masked]`. A standby's
`primary_conninfo`, for example, can hold a replication password. The tool
masks a setting by its name only, so a credential written into another setting,
such as the environment of an `archive_command`, is reported as written.

Schema metadata includes the text of definitions written into the schema: view,
function, procedure, trigger and rule bodies, CHECK constraints, index, policy
and partition expressions, each column's and domain's default, each column's
generated expression, and each aggregate's initial value. A definition
can hold a literal its author wrote, such as `DEFAULT 'pending'`, but never a
value read from a row.

Where the tool reports a statement, it replaces every literal value with a
placeholder and removes comments. It records the shape of a query, not the data
in it.

A workload capture records values from the customer's data in these files.
The bundle README names each one:

- `distributions.json` holds the most common values of each column declared
  under `database.workload.distributions`, from PostgreSQL's statistics. A
  sharding scheme needs them, so every workload capture declares the columns
  the migration engineer names. The values are verbatim unless
  `hash_values: true`.
- `column_stats.json` holds up to ten of the most common values of every column the
  capture role can read in `pg_stats`, each as a SHA-256 hash with no salt,
  except a column whose name suggests a secret. A hash does not hide a value
  that is easy to guess, such as a status name or a small number.
- `burst.csv`, written only with `capture_log` on, holds statement text with
  its literal values: from the query log on PostgreSQL, and from the slow log
  on MySQL.
- `histograms.tsv`, on MySQL, holds the histogram of each column declared
  under `mysql.workload.distributions`, with its values, from MySQL's
  statistics. It is MySQL's counterpart of `distributions.json`. The values
  are verbatim: the planner hashes them when it reads them.

No other file in the bundle holds a value.

All analysis runs locally. The tool sends nothing to an external service.

## Error handling

Permission errors are expected on a managed service, and the tool continues with
what it can read. A warning in the report is normal and is not a failed run.

A database with the Citus extension is the exception. A missing Citus
privilege, a connection to a worker instead of the coordinator, and, on a
database with Citus tables, a node or shard that is unavailable each stop
database discovery with the message `Citus discovery stopped`. That is a failed
run, not a warning. Database discovery alone exits with code 1. A combined run
with a cloud provider configured exits with code 0 and writes the report with
`database_results` set to `null`, so check `database_results` rather than the
exit code. The remedy for each cause is in
[Troubleshooting](docs/troubleshooting.md#citus-discovery-stopped).

Read [Troubleshooting](docs/troubleshooting.md) first. It covers Python
installation, common errors, and managed database environments.

**Correct errors in `config.yaml`.** When the error points to a setting, fix
the setting and run the tool again. Examples:

- A wrong host, port, database name, username, or password
- A wrong `ssl_mode`
- The wrong `engine:` for the server
- A provider that is not enabled, or a wrong region or project ID
- `database.workload.enabled` not set for a workload capture

If a provider module is not installed, run `./setup.sh` again and select that
provider.

**Never change the code.** Do not edit, patch, or add files in the tool's
directory, other than `config.yaml`. This includes `planetscale_discovery/`,
the `ps-discovery` wrapper, `setup.sh`, and the requirements files. Do not
install, upgrade, or remove packages in the virtual environment by hand. When
the error is not in `config.yaml`, stop. Send the error and the log output to
the PlanetScale point of contact.

Do not work around a permission error by granting write access or by using a
superuser. Report the missing privilege instead.

## More documentation

- [Citus Extension Support](docs/citus.md) - discovery on databases with the Citus extension
- [Advanced Usage](docs/advanced-usage.md) - CLI reference, focused analysis, automation
- [Output Format](docs/output-format.md) - report structure
- [Performance Considerations](docs/performance_considerations.md) - impact and timing
- [Cleanup Procedures](docs/cleanup.md) - removing the discovery user afterwards
