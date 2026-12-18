# Troubleshooting

## Python Installation

**Python 3.10 to 3.14 is required.** `setup.sh` installs dependency versions tested on those, and refuses a newer Python. If you don't have one, install it for your platform:

<details>
<summary><b>macOS</b></summary>

```bash
# Using Homebrew (recommended)
brew install python@3.12

# Verify installation
python3 --version
```

If you don't have Homebrew:
```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

</details>

<details>
<summary><b>Ubuntu/Debian</b></summary>

```bash
# Ubuntu 22.04+ and Debian 12+ have Python 3.10+ by default
sudo apt update
sudo apt install python3 python3-pip python3-venv

# Verify installation
python3 --version
```

Ubuntu 20.04 and Debian 11 ship Python 3.9 or older, which is no longer
supported. Install a newer interpreter:
```bash
sudo apt install software-properties-common
sudo add-apt-repository ppa:deadsnakes/ppa
sudo apt update
sudo apt install python3.12 python3.12-venv python3-pip
```

</details>

<details>
<summary><b>Amazon Linux 2023</b></summary>

Amazon Linux 2023 ships Python 3.9 as the default python3, which is no longer
supported. Install Python 3.11 (or newer) explicitly:

```bash
sudo dnf install python3.11 python3.11-pip

# Verify installation
python3.11 --version
```

Prepare a virtual environment with the newer interpreter, for example:

```bash
python3.11 -m venv venv
```

Run setup.sh with temporary path pointing at the virtual environment:

```bash
PATH="$PWD/venv/bin:$PATH" ./setup.sh
```

This custom path is only needed for the setup. Subsequent invocations of 
`ps-discovery` use the Python version from the virtual environment.

</details>

<details>
<summary><b>RHEL/Rocky Linux/CentOS</b></summary>

RHEL 9 / Rocky Linux 9 ship Python 3.9 as the default python3, which is no longer
supported. Install Python 3.11 (or newer) explicitly:

```bash
sudo dnf install python3.11 python3.11-pip

# Verify installation
python3.11 --version
```

Now prepare a virtual environment and run `setup.sh` using a temporary path as
described in the Amazon Linux 2023 instructions above.

</details>

## Common Issues

### Connection Problems

```bash
# Error: could not connect to server
# Solution: Check host, port, and network connectivity
ping your-postgres-host
telnet your-postgres-host 5432
```

### Permission Errors

```bash
# Error: permission denied for relation pg_stat_statements
# Solution: Install pg_stat_statements extension or run with higher privileges
# As superuser in PostgreSQL:
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
```

### Citus Discovery Stopped

On a database with the Citus extension, database discovery reads every shard
placement or stops. The message begins with `Citus discovery stopped` and names
each node or privilege at fault. No database result is written. See
[Citus Extension Support](citus.md#requirements).

The exit code depends on what the run covers:

- **Database discovery alone** exits with code 1, and writes no report.
- **A combined run**, with a cloud provider configured, continues with cloud
  discovery, writes the report with `database_results` set to `null`, and exits
  with code 0, as for any other database failure. A wrapper that checks the exit
  code alone does not detect it. Check `database_results` in the report, or the
  log for `Citus discovery stopped`.

| Message | Remedy |
| --- | --- |
| `Discovery is connected to a Citus worker` | Connect to the coordinator. |
| `<node>: unreachable` or `<node>: returned no result` | Start the node, or restore the network path from the coordinator to it. |
| `<node>: the node rejected the discovery role` | Allow the discovery role on that node: a `pg_hba.conf` entry, or a `.pgpass` file or `pg_dist_authinfo` entry on the coordinator. |
| `<node>: Citus metadata is not synced to the node` | The worker cannot recognize its shards. After an upgrade from Citus 10, run `SELECT citus_finalize_upgrade_to_citus11();` on the coordinator. Otherwise run `SELECT start_metadata_sync_to_node('<host>', <port>);` on the coordinator for that node. |
| `node <id>: not in pg_dist_node when discovery started` | A node was added to the cluster during the run. Run discovery again once the change is finished. |
| `no active placement on a node that discovery can read` | The shard's placements are on an inactive node or a secondary. Activate the node, or move the placement. |
| `missing EXECUTE privilege` or `missing SELECT privilege` | Run the `GRANT` printed in the message, on the coordinator. |
| `citus.use_secondary_nodes` | Set it to `never` for the discovery role. |
| `index <name>: dropped during discovery` | The index was dropped during the run. Run discovery again. |
| `index <name>: not found on N of M shards` | On a partition's index, created from its parent's index: the shard indexes can lack their shard id after PostgreSQL named them automatically. Run `SELECT fix_all_partition_shard_index_names();` on the coordinator, which renames them. On any other index, or when that function does not clear the error: the index was not created on those shards, typically because it was created with `citus.enable_ddl_propagation` off. Recreate it with DDL propagation on, or drop it. An invalid index, such as one left by a failed `CREATE INDEX CONCURRENTLY`, never stops the run. |
| `function not found` or `table not found; this Citus version is not supported` | Run discovery against a supported Citus version. |

Do not work around these errors by connecting as a superuser. Report the node or
the privilege named in the message instead.

### Missing Dependencies

```bash
# Error: No module named 'psycopg2'
# Solution: run setup again and select PostgreSQL; it installs the locked version
./setup.sh
```

### Workload Capture

`ps-discovery workload init` reports the state of the server and prints the
remediation for what it finds. Run it first; it is read-only. See
[Workload Capture](workload_capture.md#before-you-start) for the full setup.

The cases that are easy to get wrong:

- **`pg_stat_statements` exists but stays empty.** The library is not in
  `shared_preload_libraries`. `CREATE EXTENSION` alone is not enough, and the
  setting needs a server restart. This one wastes a whole capture window, so
  `init` reports it as its own case.
- **Statement text reads `<insufficient privilege>`.** The role is missing
  `pg_monitor`, so PostgreSQL hides other roles' statements. The result would
  describe only the capture role's own statements, so capture refuses.
- **`CREATE EXTENSION pg_stat_statements` is denied.** The extension is not
  *trusted*, so it needs a superuser. On a managed service, use the provider's
  control plane, or capture the relation tier without it.
- **`collect` exits 2.** There is no session at that path. `init` creates the
  session; `collect` never does, because a session with no baseline silently
  captures nothing.
- **Snapshot count stops rising.** The cron entry is the usual cause. cron
  starts in the home directory, so a relative `--session` path or a relative
  config path will not resolve. The line `init` prints includes the required
  `cd`. Run the command by hand to see the error.
- **Exit 5.** The server cannot support collection at all. Read the printed
  remediation, which names the exact state found.

## Managed Database Environments

When running against managed PostgreSQL services (AWS RDS/Aurora, GCP Cloud SQL/AlloyDB, Supabase, Heroku Postgres, Neon, Render Postgres, etc.):

- **Expected Warnings**: You may see warnings about missing schema privileges or transaction errors for certain advanced features
- **Graceful Degradation**: The tool is designed to continue analysis even when some features are restricted
- **Core Analysis**: Essential information (configuration, schema structure, performance metrics) will still be captured
- **Error Handling**: Errors are logged but don't prevent the tool from completing its analysis

## Performance Considerations

- **Resource Usage**: The tool only reads metadata from system catalogs and statistics views — it does not access table data and should have minimal impact on database performance
- **Network Latency**: High network latency between the tool and database server may increase analysis time

## Limitations

- **Read-Only Analysis**: The tool only reads database metadata and statistics; it does not access actual table data
- **Point-in-Time**: Analysis reflects the database state at the time of execution
- **Extension Dependencies**: Some analysis features require specific PostgreSQL extensions to be installed
- **Version Compatibility**: Designed for PostgreSQL 9.6 through 16+
