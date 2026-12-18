# Render Postgres Cloud Discovery Setup

## Overview

The PlanetScale Discovery CLI can analyze Render Postgres databases, providing insights into plan sizing, storage, high availability, read replicas, connection pooling, and network allow lists.

Render organizes resources into workspaces. The discovery tool uses the [Render API](https://api-docs.render.com/reference/introduction) to list the Postgres databases in each workspace your API key can see. It collects infrastructure metadata without accessing database contents or establishing direct database connections.

## Prerequisites

- Render account that belongs to the workspaces you want to analyze
- Render API key
- Python package: `pip install ".[render]"`

## Authentication Setup

### Option 1: API Key in the Config File

A Render API key provides access to every workspace you belong to.

**How to obtain:**

1. Log in to the [Render Dashboard](https://dashboard.render.com)
2. Open your [Account Settings](https://dashboard.render.com/u/settings?add-api-key)
3. In the **API Keys** section, create a new key and give it a name
4. Copy the key (it is only shown once)

**Configure in YAML:**

```yaml
providers:
  render:
    enabled: true
    api_key: "your-render-api-key"
```

### Option 2: Environment Variables

For security, store credentials in environment variables rather than config files:

```bash
export RENDER_API_KEY="your-render-api-key"

# Optional: limit discovery to one workspace
export RENDER_OWNER_ID="tea-xxxxxxxxxxxxxxxxxxxx"

# Optional: target one database (ID or name) and its read replicas
export RENDER_TARGET_DATABASE="dpg-xxxxxxxxxxxxxxxxxxxx-a"
```

Then use a minimal config:

```yaml
providers:
  render:
    enabled: true
    # API key will be read from RENDER_API_KEY
```

## Required Permissions

The key needs read access to the workspaces and their Postgres databases. Use a read-only key where your account offers one. A key reaches the workspaces its user belongs to, so use a key belonging to a user who can see the databases you want analyzed. The discovery tool uses the following API endpoints:

| Endpoint | Purpose |
|----------|---------|
| `GET /v1/owners` | List the workspaces the key can see |
| `GET /v1/postgres?ownerId=...&includeReplicas=true` | List Postgres databases and read replicas in a workspace |

**Key notes on permissions:**

- The tool only performs read operations. No changes are made to workspaces or databases.
- The tool never calls `GET /v1/postgres/{id}/connection-info`, which returns the database password and connection strings.
- Revoke the key in the Render Dashboard once discovery is complete if it was created only for this purpose.

## Configuration Examples

### Complete Configuration Template

```yaml
# PlanetScale Discovery - Render Provider Configuration Template

# Database engine (Render Postgres is PostgreSQL)
engine: postgres

# Provider configuration
providers:
  render:
    enabled: true

    # Required: Render API key
    # Create a key at: https://dashboard.render.com/u/settings?add-api-key
    # Or set RENDER_API_KEY environment variable
    api_key: "your-render-api-key"

    # Optional: limit discovery to one workspace (owner ID)
    # owner_id: "tea-xxxxxxxxxxxxxxxxxxxx"

    # Optional: analyze one database (ID or name) and its read replicas
    # target_database: "dpg-xxxxxxxxxxxxxxxxxxxx-a"

    # Discover all databases in the visible workspaces
    discover_all: true

# Output configuration
output:
  output_dir: ./render_discovery_output

# Logging settings
log_level: INFO
# log_file: ./discovery.log
```

### Database and Render Together

Run database discovery against a Render Postgres database and inventory it in the same report:

```yaml
engine: postgres

database:
  host: dpg-xxxxxxxxxxxxxxxxxxxx-a.oregon-postgres.render.com
  port: 5432
  database: mydb
  username: planetscale_discovery
  password: "<password>"
  ssl_mode: require

providers:
  render:
    enabled: true
    api_key: "your-render-api-key"
    target_database: "dpg-xxxxxxxxxxxxxxxxxxxx-a"

output:
  output_dir: ./discovery_output
```

Use the database's **External Database URL** host from the Render Dashboard when you run the tool from outside Render. Check that the database's IP allow list admits the machine that runs the tool.

### Multi-Provider Configuration

Combine Render with other cloud providers:

```yaml
engine: postgres

providers:
  render:
    enabled: true
    api_key: "your-render-api-key"
    discover_all: true

  aws:
    enabled: true
    regions:
      - us-east-1

output:
  output_dir: ./multi_cloud_discovery
```

### CLI-Only Usage (No Config File)

You can run Render discovery entirely from the command line:

```bash
# Discover all databases
ps-discovery cloud --providers render --render-api-key "your-key"

# Limit to one workspace
ps-discovery cloud --providers render \
  --render-api-key "your-key" \
  --render-owner-id "tea-xxxxxxxxxxxxxxxxxxxx"

# Target one database and its read replicas
ps-discovery cloud --providers render \
  --render-api-key "your-key" \
  --render-target-database "dpg-xxxxxxxxxxxxxxxxxxxx-a"

# Using environment variable for the key
export RENDER_API_KEY="your-key"
ps-discovery cloud --providers render
```

## Data Collected

The Render analyzer collects the following information. Results are under `cloud_results.providers.render`.

### Workspaces
- Workspace ID, name, and type (`user` or `team`)
- The workspace email address is not recorded

### Databases
- Database ID and name, and the workspace and environment it belongs to
- Region
- PostgreSQL major version
- Plan, with published vCPU, RAM, and maximum connections
- Disk size (GB) and whether disk autoscaling is on
- Status, and whether and why the database is suspended
- Role (`primary` or `replica`), the primary of each replica, and the replicas of each primary
- Whether high availability is enabled
- Connection pooling (`pgbouncer` or `none`)
- Database name and database user name
- IP allow list entries (CIDR block and description)
- Creation, update, and expiry timestamps, and the dashboard URL

### Plan Specifications

The tool maps each plan to its published specifications from [Render's compute plans](https://render.com/docs/compute-plans). Earlier flexible plan names such as `pro_8gb` or `accelerated_16gb` map to the same specifications as their current names. Plans the table does not cover, such as `custom`, are reported with no specifications.

| Plan | vCPU | RAM | Max Connections |
|------|------|-----|-----------------|
| `free` | 0.1 | 256 MB | not published |
| `0.1c-256mb` (`basic_256mb`) | 0.1 | 256 MB | 100 |
| `0.5c-1g` (`basic_1gb`) | 0.5 | 1 GB | 100 |
| `1c-2g` | 1 | 2 GB | 100 |
| `1c-4g` (`pro_4gb`) | 1 | 4 GB | 100 |
| `2c-4g` (`basic_4gb`) | 2 | 4 GB | 100 |
| `2c-8g` (`pro_8gb`) | 2 | 8 GB | 200 |
| `2c-16g` (`accelerated_16gb`) | 2 | 16 GB | 400 |
| `4c-16g` (`pro_16gb`) | 4 | 16 GB | 400 |
| `4c-32g` (`accelerated_32gb`) | 4 | 32 GB | 500 |
| `8c-32g` and larger | 8-128 | 32-1024 GB | 500 |

Legacy instance types also fix storage:

| Plan | vCPU | RAM | Storage | Max Connections |
|------|------|-----|---------|-----------------|
| `starter` | 0.1 | 256 MB | 1 GB | 97 |
| `standard` | 1 | 1 GB | 16 GB | 97 |
| `pro` | 2 | 4 GB | 96 GB | 97 |
| `pro_plus` | 4 | 8 GB | 256 GB | 197 |

## Security Considerations

### What Is Collected

- **Database metadata only**: names, regions, versions, plans, sizes, states, and timestamps.
- **Topology**: read replica links and high availability.
- **Network settings**: IP allow list CIDR blocks and descriptions.
- **Database name and database user name** for each database.
- **No database contents** are accessed. The tool uses the Render API, not direct database connections.

### What Is NOT Collected

- Connection strings, passwords, or `psql` commands. The connection-info endpoint is never called.
- Workspace email addresses
- Database table contents or row data
- Application source code or environment variables
- Billing or payment information

### API Key Security

- **Never commit API keys to version control.** Use environment variables or a `.gitignore`'d config file.
- **Revoke the API key** after running discovery, especially if the key was shared or stored temporarily.
- Use a read-only key where you can. A key that is not read-only can change resources as well as read them. Treat any key like a password.

### Report Handling

- Reports contain database names, user names, IP allow list entries, and dashboard URLs. An allow-list description is free text that Render users write, and it can hold a name or an email address. Review before sharing externally.
- Store reports securely and delete when no longer needed.

## Running Discovery

### Command Line

```bash
# Run discovery using your configuration file
ps-discovery --config render-config.yaml

# Save reports to a specific directory
ps-discovery --config render-config.yaml --output-dir ./output
```

### Expected Output

The tool always writes a JSON report. It writes a markdown report as well when
you add the `--local-summary` flag.

1. **JSON Report** (`planetscale_discovery_results_<timestamp>.json`)
   - Complete structured data with all workspace and database details
   - Programmatically accessible for further analysis

2. **Markdown Report** (`ps_discovery_<timestamp>.md`, with `--local-summary`)
   - Workspace and database counts, PostgreSQL versions, and plans
   - One table row per database with role, plan, disk, HA, pooling, region, and status

## Limitations

### API Rate Limits

- The Render API allows 400 GET requests per minute per user
- Discovery makes an authentication check, one request per page of 100 workspaces, and one per page of 100 databases in each workspace
- A rate-limited (429) request is retried up to three times, waiting the `Retry-After` time (at most 60 seconds) or 1, 2 and 4 seconds when Render sends none. If it is still rate limited, the tool reports a warning and continues with what it has

### Read-Only Access

- The tool only reads workspace and database metadata
- No changes are made to workspaces or databases
- No direct database connections are established by the Render provider

### Storage and Usage

- `disk_size_gb` is the provisioned disk, not the space in use. Database discovery reports the space in use.
- Metrics such as CPU, memory, and active connections are not collected

## Troubleshooting

### "No Render API key provided" Error

**Problem:** No API key found in config or environment

**Solution:**
1. Set `api_key` in your config file under `providers.render`
2. Or set the `RENDER_API_KEY` environment variable
3. Verify the key is not empty or whitespace

### "Invalid or expired Render API key" Error

**Problem:** API returned 401 Unauthorized

**Solution:**
1. Verify the API key is correct (check for copy/paste errors)
2. Create a new key in your [Account Settings](https://dashboard.render.com/u/settings?add-api-key)
3. Ensure the key has not been revoked

### "Render API rate limit reached" Warning

**Problem:** Too many API requests in a short period

**Solution:**
1. The tool has already retried three times. Wait a minute and run discovery again
2. Use `owner_id` or `target_database` to narrow the scope

### No Databases Found

**Problem:** Discovery completes but reports zero databases

**Solution:**
1. Verify the key's user belongs to the workspace that holds the databases
2. If `owner_id` is set, check that it matches the workspace ID (a warning names an ID the key cannot see)
3. If `target_database` is set, check the database ID or name (a warning names a database that was not found)

## Example Workflow

```bash
# 1. Install with Render support
pip install ".[render]"

# 2. Set your API key
export RENDER_API_KEY="your-render-api-key"

# 3. Generate a config template
ps-discovery config-template --output render-config.yaml --providers render

# 4. Run discovery
ps-discovery --config render-config.yaml --local-summary

# 5. Review reports
ls ./discovery_output/
```

## Additional Resources

- [Render API Reference](https://api-docs.render.com/reference/introduction)
- [Render Postgres](https://render.com/docs/postgresql)
- [Render Compute Plans](https://render.com/docs/compute-plans)
- [Read Replicas](https://render.com/docs/postgresql-read-replicas)
- [High Availability](https://render.com/docs/postgresql-high-availability)

## Support

For Render-specific questions:
- Render Support: https://render.com/support
