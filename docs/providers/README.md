# Cloud Provider Documentation

This directory contains setup guides and configuration documentation for each supported cloud provider.

## Supported Providers

### [AWS (RDS/Aurora)](aws.md)
Amazon Web Services RDS and Aurora database discovery.

**Key Features:**
- RDS instance discovery
- Aurora cluster analysis
- VPC and networking configuration
- Security group analysis
- IAM authentication support

**Quick Start:**
```yaml
providers:
  aws:
    enabled: true
    regions:
      - us-east-1
    credentials:
      profile: default
```

### [GCP (Cloud SQL/AlloyDB)](gcp.md)
Google Cloud Platform Cloud SQL and AlloyDB database discovery.

**Key Features:**
- Cloud SQL instance discovery
- AlloyDB cluster analysis
- VPC network configuration
- Firewall rule analysis
- Service account authentication

**Quick Start:**
```yaml
providers:
  gcp:
    enabled: true
    project_id: my-project-123
    regions:
      - us-central1
    credentials:
      service_account_key: path/to/key.json
```

### [Azure (Database for PostgreSQL/MySQL)](azure.md)
Azure Database for PostgreSQL and MySQL Flexible Server discovery.

**Key Features:**
- PostgreSQL Flexible Server discovery
- MySQL Flexible Server discovery
- Virtual network and subnet configuration
- Network security group rule analysis
- Service principal or Azure CLI authentication

**Quick Start:**
```yaml
providers:
  azure:
    enabled: true
    subscription_id: 22222222-2222-2222-2222-222222222222
    # Optional: omit to scan every region
    regions:
      - eastus
    credentials:
      tenant_id: your-tenant-id
      client_id: your-client-id
      client_secret: your-client-secret
```

### [Supabase](supabase.md)
Supabase-hosted PostgreSQL project discovery.

**Key Features:**
- Project metadata discovery
- Database configuration analysis
- PgBouncer pooling details
- Network and SSL configuration
- API-based authentication

**Quick Start:**
```yaml
providers:
  supabase:
    enabled: true
    access_token: "sbp_xxxxxxxxxxxx"
    discover_all: true
```

### [Heroku](heroku.md)
Heroku Postgres add-on discovery.

**Key Features:**
- Postgres add-on discovery across all apps
- Live database details via Heroku Data API (data size, PG version, connections, maintenance)
- PgBouncer connection pooling detection
- Follower/replica database detection
- Cross-app attachment identification
- Plan-based specification mapping (vCPU, RAM, storage, connections, provisioned IOPS, HA)

**Quick Start:**
```yaml
providers:
  heroku:
    enabled: true
    api_key: "your-heroku-api-key"
    discover_all: true
```

### [Neon](neon.md)
Neon serverless PostgreSQL project discovery.

**Key Features:**
- Project, branch, and compute endpoint inventory across all accessible orgs
- Branch topology (default + child branches with `parent_id` lineage, logical_size, physical_size)
- Compute endpoint details (type, autoscaling min/max CU, suspend timeout, current state)
- Connection pooling configuration (`pooler_enabled` + `pooler_mode`)
- Compute spec enrichment from CU size (vCPU, RAM, estimated max_connections)
- Per-org plan tier classification (free, launch, scale, business)
- Auto-discovers orgs when `--neon-org-id` is not supplied

**Quick Start:**
```yaml
providers:
  neon:
    enabled: true
    api_key: "your-neon-api-key"
    discover_all: true
```

### [Render](render.md)
Render Postgres database discovery across workspaces.

**Key Features:**
- Database inventory across every workspace the API key can see, read replicas included
- Plan with vCPU, RAM, and connection limit
- PostgreSQL version, disk size, disk autoscaling, and status
- High availability
- IP allow list entries

**Quick Start:**
```yaml
providers:
  render:
    enabled: true
    api_key: "your-render-api-key"
    discover_all: true
```

### [PlanetScale](planetscale.md)
PlanetScale Postgres estate discovery across organizations, databases and branches.

**Key Features:**
- Organization, database and branch inventory across all readable orgs
- Postgres only. Databases of other engines are skipped
- Branch topology (production flag, parent branch, state, replica flags)
- Cluster sizing per branch, with SKU specs (vCPU, RAM, storage) read live from the API
- Organization plan tier and single tenancy flag
- Service token authentication, read-only

**Quick Start:**
```yaml
providers:
  planetscale:
    enabled: true
    service_token_id: "your-service-token-id"
    service_token: "your-service-token"
    discover_all: true
```

### [Snowflake](snowflake.md)
Snowflake Postgres account inventory via `SHOW` / `DESCRIBE POSTGRES INSTANCE`.

**Key Features:**
- Account inventory of Snowflake Postgres instances (one SHOW/DESCRIBE row = one instance)
- `name` is the SHOW instance name (`your_primary_instance`), not the hostname id
- Hostname CSP/region parsing (`{id}.{account}.{region}.{aws|azure}.postgres.snowflake.app`)
- Compute family, storage, `is_ha`, state, and replica `origin` only when Snowflake returns them
- Key pair on a service user, or `authentication: sso`. Snowflake is retiring password-only sign-in. If the account still allows a password, set `SNOWFLAKE_PASSWORD`. Do not put the password in the config file.
- Does **not** enable AWS or GCP APIs for Snowflake-hosted hostnames

**Quick Start:**
```yaml
providers:
  snowflake:
    enabled: true
    # Or set SNOWFLAKE_ACCOUNT
    account: ""
    # Or set SNOWFLAKE_USER
    user: ""
    role: PS_DISCOVERY  # needs OPERATE on every instance, replicas included
    authentication: key_pair
    # Or set SNOWFLAKE_PRIVATE_KEY_PATH
    private_key_path: ""
    discover_all: true
```

## Common Setup Patterns

### Authentication

Each provider has different authentication methods:

- **AWS**: IAM profiles, access keys, session tokens, instance roles
- **GCP**: Service account keys, application default credentials
- **Azure**: Service principal (tenant/client/secret), Azure CLI sign-in, or managed identity
- **Supabase**: Personal access tokens, service role keys
- **Heroku**: Platform API keys (from Dashboard or CLI)
- **Neon**: Personal, organization, or project-scoped API keys (from the Neon console)
- **Render**: API keys (from Account Settings). A key reaches every workspace you belong to
- **PlanetScale**: Service tokens, sent as a token ID and token pair
- **Snowflake**: Key pair on a service user, or `authentication: sso`. Snowflake is retiring password-only sign-in. If the account still allows a password, set `SNOWFLAKE_PASSWORD`. Do not put the password in the config file.

See individual provider documentation for detailed authentication setup.

### Multi-Provider Discovery

You can discover multiple cloud providers simultaneously:

```yaml
providers:
  aws:
    enabled: true
    regions:
      - us-east-1

  gcp:
    enabled: true
    project_id: my-project

  azure:
    enabled: true
    subscription_id: 22222222-2222-2222-2222-222222222222

  supabase:
    enabled: true
    access_token: "sbp_xxxxx"

  heroku:
    enabled: true
    api_key: "your-heroku-api-key"

  neon:
    enabled: true
    api_key: "your-neon-api-key"

  render:
    enabled: true
    api_key: "your-render-api-key"

  planetscale:
    enabled: true
    service_token_id: "your-service-token-id"
    service_token: "your-service-token"

  snowflake:
    enabled: true
    account: ""  # Or set SNOWFLAKE_ACCOUNT
    user: ""  # Or set SNOWFLAKE_USER
    authentication: key_pair
    private_key_path: ""  # Or set SNOWFLAKE_PRIVATE_KEY_PATH

output:
  output_dir: ./multi_cloud_discovery
```

### Environment Variables

All providers support environment variable configuration:

**AWS:**
```bash
export AWS_PROFILE=migration-discovery
export AWS_REGION=us-east-1
```

**GCP:**
```bash
export GCP_PROJECT_ID=my-project-123
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/key.json
```

**Azure:**
```bash
export AZURE_SUBSCRIPTION_ID=22222222-2222-2222-2222-222222222222
export AZURE_TENANT_ID=11111111-1111-1111-1111-111111111111
export AZURE_CLIENT_ID=00000000-0000-0000-0000-000000000000
export AZURE_CLIENT_SECRET=your-client-secret
# Optional
export AZURE_REGIONS=eastus,westeurope
export AZURE_RESOURCE_GROUPS=rg-prod
```

**Supabase:**
```bash
export SUPABASE_ACCESS_TOKEN=sbp_xxxxxxxxxxxx
export SUPABASE_PROJECT_REF=abcdefghijklmnop
```

**Heroku:**
```bash
export HEROKU_API_KEY=your-heroku-api-key
export HEROKU_TARGET_APP=my-production-app  # Optional: target specific app
```

**Neon:**
```bash
export NEON_API_KEY=your-neon-api-key
export NEON_TARGET_PROJECT=ep-broad-frost-12345    # Optional: target specific project
export NEON_ORG_ID=org-xxxxxxxxxxxxxxxxx           # Optional: scope to a specific org
```

**Render:**
```bash
export RENDER_API_KEY=your-render-api-key
export RENDER_OWNER_ID=tea-xxxxxxxxxxxxxxxxxxxx         # Optional: scope to one workspace
export RENDER_TARGET_DATABASE=dpg-xxxxxxxxxxxxxxxxxxxx-a # Optional: target one database
```

**PlanetScale:**
```bash
export PLANETSCALE_SERVICE_TOKEN_ID=your-service-token-id
export PLANETSCALE_SERVICE_TOKEN=your-service-token
export PLANETSCALE_ORGANIZATION=your-org-slug       # Optional: scope to one org
export PLANETSCALE_TARGET_DATABASE=my-database      # Optional: target one database
```

**Snowflake:**
```bash
export SNOWFLAKE_ACCOUNT=your-account-locator
export SNOWFLAKE_USER=planetscale_discovery
export SNOWFLAKE_PRIVATE_KEY_PATH=$HOME/.ssh/snowflake_discovery.p8
# If the account still allows a password, set SNOWFLAKE_PASSWORD.
# Do not put the password in the config file.
```

### Discovery Scope

Control what resources are discovered:

**Specific Resources:**
```yaml
providers:
  aws:
    enabled: true
    discover_all: false
    resources:
      rds_instances:
        - db-prod-1
        - db-staging-1
```

**All Resources (Default):**
```yaml
providers:
  aws:
    enabled: true
    discover_all: true  # Discover everything accessible
```

**Targeted Discovery:**
```yaml
providers:
  aws:
    enabled: true
    discover_all: true
    target_database: db-prod-1  # Focus on specific database
```

## Installation

Install provider-specific dependencies:

```bash
# AWS only
pipx install -e ".[aws]"

# GCP only
pipx install -e ".[gcp]"

# Azure only
pipx install -e ".[azure]"

# Supabase only
pipx install -e ".[supabase]"

# Heroku only
pipx install -e ".[heroku]"

# All providers
pipx install -e ".[all]"

# Neon only
pipx install -e ".[neon]"

# Render only
pipx install -e ".[render]"

# PlanetScale only
pipx install -e ".[planetscale]"

# Snowflake only
pipx install -e ".[snowflake]"
```

## Output Format

All providers generate consistent output:

### JSON Report Structure
```json
{
  "providers": {
    "aws": { /* AWS discoveries */ },
    "gcp": { /* GCP discoveries */ },
    "azure": { /* Azure discoveries */ },
    "supabase": { /* Supabase discoveries */ },
    "heroku": { /* Heroku discoveries */ },
    "neon": { /* Neon discoveries */ },
    "render": { /* Render Postgres discoveries */ },
    "planetscale": { /* PlanetScale discoveries */ },
    "snowflake": { /* Snowflake Postgres discoveries */ }
  },
  "summary": {
    "providers_discovered": ["aws", "gcp", "azure", "supabase", "heroku", "neon", "render", "planetscale", "snowflake"],
    "total_databases": 10,
    "total_clusters": 3,
    "total_regions": 5
  }
}
```

### Markdown Report Sections
- Executive Summary
- Provider-specific infrastructure details
- Networking analysis
- Security configuration
- Recommendations

## Security Best Practices

### Credential Management
- Use environment variables for sensitive data
- Never commit credentials to version control
- Rotate access tokens/keys regularly
- Use least-privilege access

### Report Handling
- Store reports securely
- Review reports before sharing
- Sanitize before sending to third parties

### Access Control
- Use read-only credentials when possible
- Limit API token scopes to discovery needs
- Monitor API usage and access logs
- Audit credential access regularly

## Troubleshooting

### Authentication Issues

**Problem:** "Authentication failed" errors

**Solutions:**
1. Verify credentials are correct
2. Check token/key hasn't expired
3. Ensure proper permissions/scopes
4. Test credentials with provider's CLI tools

### Rate Limiting

**Problem:** API rate limit errors

**Solutions:**
1. Reduce discovery scope
2. Increase delay between API calls
3. Use provider-specific rate limit handling
4. Spread discovery across time windows

### Missing Data

**Problem:** Some data not appearing in reports

**Solutions:**
1. Verify credentials have sufficient permissions
2. Check if resources exist in specified regions
3. Review logs for warnings about skipped resources
4. Ensure API endpoints are accessible

## Getting Help

- [Main README](../../README.md)
- [GitHub Issues](https://github.com/planetscale/ps-discovery/issues)
- Provider-specific documentation (see links above)

## Contributing

When adding a new cloud provider:

1. Create analyzer in `planetscale_discovery/cloud/analyzers/`
2. Extend `CloudAnalyzer` base class
3. Add provider configuration to `config_manager.py`
4. Update report generators
5. Add comprehensive documentation here
6. Include unit tests
7. Update main README.md

See existing providers for implementation patterns.
