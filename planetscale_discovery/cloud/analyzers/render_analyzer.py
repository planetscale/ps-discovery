"""
Render Cloud Infrastructure Analyzer

Analyzes Render Postgres databases across the workspaces an API key can see:
plan and compute sizing, storage, high availability, read replicas, connection
pooling, network allow lists, and lifecycle state.

Only the workspace and Postgres list endpoints are called.
"""

from typing import Dict, Any, List, Optional
import logging
import time

try:
    import requests

    HAS_RENDER_LIBS = True
except ImportError:
    HAS_RENDER_LIBS = False

from ...common.base_analyzer import READ_FAILED, CloudAnalyzer
from ...common.utils import generate_timestamp

# Render Postgres compute plans: plan ID -> vCPU, RAM, and max connections.
# https://render.com/docs/compute-plans (Render Postgres plans)
# max_connections is None where Render does not publish a limit.
RENDER_POSTGRES_PLAN_SPECS: Dict[str, Dict[str, Any]] = {
    "free": {"vcpu": 0.1, "ram_gb": 0.25, "max_connections": None},
    "0.1c-256mb": {"vcpu": 0.1, "ram_gb": 0.25, "max_connections": 100},
    "0.5c-1g": {"vcpu": 0.5, "ram_gb": 1, "max_connections": 100},
    "1c-2g": {"vcpu": 1, "ram_gb": 2, "max_connections": 100},
    "1c-4g": {"vcpu": 1, "ram_gb": 4, "max_connections": 100},
    "2c-4g": {"vcpu": 2, "ram_gb": 4, "max_connections": 100},
    "2c-8g": {"vcpu": 2, "ram_gb": 8, "max_connections": 200},
    "2c-16g": {"vcpu": 2, "ram_gb": 16, "max_connections": 400},
    "4c-16g": {"vcpu": 4, "ram_gb": 16, "max_connections": 400},
    "4c-32g": {"vcpu": 4, "ram_gb": 32, "max_connections": 500},
    "8c-32g": {"vcpu": 8, "ram_gb": 32, "max_connections": 500},
    "8c-64g": {"vcpu": 8, "ram_gb": 64, "max_connections": 500},
    "16c-64g": {"vcpu": 16, "ram_gb": 64, "max_connections": 500},
    "16c-128g": {"vcpu": 16, "ram_gb": 128, "max_connections": 500},
    "32c-128g": {"vcpu": 32, "ram_gb": 128, "max_connections": 500},
    "32c-256g": {"vcpu": 32, "ram_gb": 256, "max_connections": 500},
    "48c-192g": {"vcpu": 48, "ram_gb": 192, "max_connections": 500},
    "48c-384g": {"vcpu": 48, "ram_gb": 384, "max_connections": 500},
    "64c-256g": {"vcpu": 64, "ram_gb": 256, "max_connections": 500},
    "64c-512g": {"vcpu": 64, "ram_gb": 512, "max_connections": 500},
    "96c-384g": {"vcpu": 96, "ram_gb": 384, "max_connections": 500},
    "96c-768g": {"vcpu": 96, "ram_gb": 768, "max_connections": 500},
    "128c-512g": {"vcpu": 128, "ram_gb": 512, "max_connections": 500},
    "128c-1024g": {"vcpu": 128, "ram_gb": 1024, "max_connections": 500},
    # Legacy instance types, which also fix storage.
    # https://render.com/docs/postgresql-legacy-instance-types
    "starter": {"vcpu": 0.1, "ram_gb": 0.25, "max_connections": 97, "storage_gb": 1},
    "standard": {"vcpu": 1, "ram_gb": 1, "max_connections": 97, "storage_gb": 16},
    "pro": {"vcpu": 2, "ram_gb": 4, "max_connections": 97, "storage_gb": 96},
    "pro_plus": {"vcpu": 4, "ram_gb": 8, "max_connections": 197, "storage_gb": 256},
}

# Earlier names of the flexible plans, still accepted by the API.
RENDER_LEGACY_PLAN_ALIASES = {
    "basic_256mb": "0.1c-256mb",
    "basic_1gb": "0.5c-1g",
    "basic_4gb": "2c-4g",
    "pro_4gb": "1c-4g",
    "pro_8gb": "2c-8g",
    "pro_16gb": "4c-16g",
    "pro_32gb": "8c-32g",
    "pro_64gb": "16c-64g",
    "pro_128gb": "32c-128g",
    "pro_192gb": "48c-192g",
    "pro_256gb": "64c-256g",
    "pro_384gb": "96c-384g",
    "pro_512gb": "128c-512g",
    "accelerated_16gb": "2c-16g",
    "accelerated_32gb": "4c-32g",
    "accelerated_64gb": "8c-64g",
    "accelerated_128gb": "16c-128g",
    "accelerated_256gb": "32c-256g",
    "accelerated_384gb": "48c-384g",
    "accelerated_512gb": "64c-512g",
    "accelerated_768gb": "96c-768g",
    "accelerated_1024gb": "128c-1024g",
}

# Render list endpoints accept at most 100 items per page.
PAGE_LIMIT = 100

# A rate-limited request is retried this many times, waiting Retry-After
# seconds (capped) or an exponential backoff when the header is missing.
MAX_RETRIES = 3
MAX_RETRY_WAIT_SECONDS = 60


def plan_specs(plan: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return the published specs for a Render Postgres plan, or None."""
    if not plan:
        return None
    specs = RENDER_POSTGRES_PLAN_SPECS.get(RENDER_LEGACY_PLAN_ALIASES.get(plan, plan))
    return dict(specs) if specs else None


class RenderAnalyzer(CloudAnalyzer):
    """Analyzer for Render Postgres infrastructure."""

    def __init__(self, config: Any, logger: Optional[logging.Logger] = None):
        """Initialize Render analyzer."""
        super().__init__(config, "render", logger)
        self.api_key = None
        self.api_base_url = "https://api.render.com/v1"
        self.session = None

    def discover_resources(self) -> List[str]:
        """Discover available Render Postgres database IDs."""
        try:
            if not self.authenticate():
                return []
            return [db["id"] for db in self._discover_databases() if db.get("id")]
        except Exception as e:
            self.add_error("Failed to discover resources", e)
            return []

    def authenticate(self) -> bool:
        """Authenticate with the Render API."""
        if not HAS_RENDER_LIBS:
            self.add_error(
                "Render libraries not installed. Run ./setup.sh again and select Render."
            )
            return False

        try:
            # Get API key from config or environment
            self.api_key = getattr(self.config, "api_key", None)

            if not self.api_key:
                import os

                self.api_key = os.environ.get("RENDER_API_KEY")

            if not self.api_key:
                self.add_error(
                    "No Render API key provided. "
                    "Set it in your config file under providers.render.api_key, "
                    "or set the RENDER_API_KEY environment variable.\n"
                    "  Create a key at: https://dashboard.render.com/u/settings?add-api-key\n"
                    "  Setup guide: https://github.com/planetscale/ps-discovery/blob/main/docs/providers/render.md"
                )
                return False

            self.api_key = self.clean_credential(self.api_key, "Render API key")
            if not self.api_key:
                return False

            self.session = requests.Session()
            self.session.headers.update(
                {
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept": "application/json",
                }
            )

            # Listing workspaces works for any valid key and is the cheapest probe.
            response = self._get_with_retry(
                f"{self.api_base_url}/owners", params={"limit": 1}
            )

            if response.status_code == 401:
                self.add_error(
                    "Invalid or expired Render API key. "
                    "Verify your key is correct and hasn't been revoked.\n"
                    "  Create a new key at: https://dashboard.render.com/u/settings?add-api-key\n"
                    "  Setup guide: https://github.com/planetscale/ps-discovery/blob/main/docs/providers/render.md"
                )
                return False
            elif response.status_code != 200:
                self.add_error(f"Render API error: HTTP {response.status_code}")
                return False

            self.logger.info("Successfully authenticated with Render")
            return True

        except Exception as e:
            # The exception text can quote the Authorization header.
            self.add_error(f"Render authentication failed ({type(e).__name__})")
            return False

    def analyze(self) -> Dict[str, Any]:
        """
        Perform Render Postgres infrastructure analysis.

        Returns:
            Dictionary containing Render infrastructure analysis
        """
        if not self.authenticate():
            return {
                "error": "Authentication failed",
                "timestamp": generate_timestamp(),
                "metadata": self.get_analysis_metadata(),
            }

        results = {
            "provider": "render",
            "timestamp": generate_timestamp(),
            "workspaces": [],
            "databases": [],
            "summary": {},
            "metadata": self.get_analysis_metadata(),
        }

        try:
            workspaces = self._discover_workspaces()
            results["workspaces"] = workspaces

            databases = self._discover_databases(workspaces)
            results["databases"] = databases

            results["summary"] = self._generate_summary(workspaces, databases)

            self.logger.info(
                f"Render analysis completed. Found {len(databases)} Postgres database(s)"
            )

        except Exception as e:
            self.add_error("Render analysis failed", e)

        results["metadata"] = self.get_analysis_metadata()
        return results

    def _discover_workspaces(self) -> List[Dict[str, Any]]:
        """
        List the workspaces the API key can see.

        When owner_id is set, only that workspace is kept. The owner email is
        not recorded.
        """
        owner_id = getattr(self.config, "owner_id", None)
        workspaces = []

        for item in self._paginated_get(f"{self.api_base_url}/owners", "owner"):
            if owner_id and item.get("id") != owner_id:
                continue
            workspaces.append(
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "type": item.get("type"),
                }
            )

        if owner_id and not workspaces:
            self.add_warning(
                f"Render workspace {owner_id} is not visible to this API key"
            )
        elif not workspaces:
            self.add_warning("No Render workspaces are visible to this API key")

        return workspaces

    def _discover_databases(
        self, workspaces: Optional[List[Dict[str, Any]]] = None
    ) -> List[Dict[str, Any]]:
        """
        List Postgres databases, replicas included, in each workspace.

        When target_database is set, only the database with that ID or name
        and its read replicas are kept.
        """
        if workspaces is None:
            workspaces = self._discover_workspaces()

        target = getattr(self.config, "target_database", None)
        databases = []
        seen = set()

        for workspace in workspaces:
            workspace_id = workspace.get("id")
            if not workspace_id:
                continue
            for item in self._paginated_get(
                f"{self.api_base_url}/postgres",
                "postgres",
                params={"ownerId": workspace_id, "includeReplicas": "true"},
            ):
                db_id = item.get("id")
                if not db_id or db_id in seen:
                    continue
                seen.add(db_id)
                databases.append(self._parse_database(item))

        if target:
            target_ids = {
                db["id"] for db in databases if target in (db["id"], db["name"])
            }
            databases = [
                db
                for db in databases
                if db["id"] in target_ids or db.get("primary_postgres_id") in target_ids
            ]
            if not databases:
                self.add_warning(
                    f"Render Postgres database {target} was not found "
                    "in the visible workspaces"
                )

        return databases

    def _parse_database(self, pg: Dict[str, Any]) -> Dict[str, Any]:
        """Map a Render postgres object to the report shape."""
        owner = pg.get("owner") or {}
        plan = pg.get("plan")

        return {
            "id": pg.get("id"),
            "name": pg.get("name"),
            "owner_id": owner.get("id"),
            "owner_name": owner.get("name"),
            "environment_id": pg.get("environmentId"),
            "region": pg.get("region"),
            "version": pg.get("version"),
            "plan": plan,
            "plan_specs": plan_specs(plan),
            "status": pg.get("status"),
            "suspended": pg.get("suspended") == "suspended",
            "suspenders": list(pg.get("suspenders") or []),
            "role": pg.get("role"),
            "primary_postgres_id": pg.get("primaryPostgresID"),
            "read_replicas": [
                {"id": r.get("id"), "name": r.get("name")}
                for r in (pg.get("readReplicas") or [])
            ],
            "high_availability_enabled": pg.get("highAvailabilityEnabled", False),
            "disk_size_gb": pg.get("diskSizeGB"),
            "disk_autoscaling_enabled": pg.get("diskAutoscalingEnabled", False),
            "connection_pool": pg.get("connectionPool"),
            "database_name": pg.get("databaseName"),
            "database_user": pg.get("databaseUser"),
            "ip_allow_list": [
                {
                    "cidr_block": entry.get("cidrBlock"),
                    "description": entry.get("description"),
                }
                for entry in (pg.get("ipAllowList") or [])
            ],
            "created_at": pg.get("createdAt"),
            "updated_at": pg.get("updatedAt"),
            "expires_at": pg.get("expiresAt"),
            "dashboard_url": pg.get("dashboardUrl"),
        }

    def _paginated_get(
        self, url: str, item_key: str, params: Optional[Dict[str, Any]] = None
    ) -> List[Dict[str, Any]]:
        """
        Fetch all items from a paginated Render list endpoint.

        Render returns a JSON array of {"<item_key>": {...}, "cursor": "..."}.
        The next page starts after the cursor of the last item. A page shorter
        than the limit is the last one.
        """
        all_items = []
        request_params = dict(params) if params else {}
        request_params["limit"] = PAGE_LIMIT

        while True:
            try:
                response = self._get_with_retry(url, request_params)

                if response.status_code == 429:
                    self.add_warning(
                        "Render API rate limit reached. Results may be incomplete.",
                        code=READ_FAILED,
                    )
                    break

                if response.status_code != 200:
                    self.add_warning(
                        f"Render API error listing {item_key}: HTTP {response.status_code}",
                        code=READ_FAILED,
                    )
                    break

                page = response.json()
                if not isinstance(page, list):
                    self.add_warning(
                        f"Unexpected Render API response listing {item_key}",
                        code=READ_FAILED,
                    )
                    break

                for entry in page:
                    item = entry.get(item_key) if isinstance(entry, dict) else None
                    if isinstance(item, dict):
                        all_items.append(item)

                cursor = page[-1].get("cursor") if page else None
                if len(page) < PAGE_LIMIT or not cursor:
                    break

                request_params["cursor"] = cursor

            except Exception as e:
                self.add_warning(f"Error during pagination: {e}", code=READ_FAILED)
                break

        return all_items

    def _get_with_retry(self, url: str, params: Dict[str, Any]) -> Any:
        """GET a URL, retrying a rate-limited (HTTP 429) response with backoff.

        The last response is returned, so a request still rate limited after
        MAX_RETRIES retries comes back as a 429 for the caller to report.
        """
        response = self.session.get(url, params=params)
        for attempt in range(MAX_RETRIES):
            if response.status_code != 429:
                break
            wait = self._retry_wait(response, attempt)
            self.logger.warning(f"Render API rate limited, retrying in {wait}s")
            time.sleep(wait)
            response = self.session.get(url, params=params)
        return response

    @staticmethod
    def _retry_wait(response: Any, attempt: int) -> float:
        """Seconds to wait before retrying a rate-limited response."""
        retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
        try:
            wait = float(retry_after)
        except (TypeError, ValueError):
            wait = float(2**attempt)
        return min(max(wait, 0.0), MAX_RETRY_WAIT_SECONDS)

    def _generate_summary(
        self, workspaces: List[Dict[str, Any]], databases: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Generate summary statistics for discovered databases."""
        regions = set()
        pg_versions = set()
        plans: Dict[str, int] = {}
        primaries = 0
        read_replicas = 0
        ha_enabled = 0
        pgbouncer_enabled = 0
        suspended = 0
        total_disk_size_gb = 0

        for db in databases:
            if db.get("region"):
                regions.add(db["region"])
            if db.get("version"):
                pg_versions.add(str(db["version"]))
            if db.get("plan"):
                plans[db["plan"]] = plans.get(db["plan"], 0) + 1
            if db.get("role") == "replica":
                read_replicas += 1
            else:
                primaries += 1
            if db.get("high_availability_enabled"):
                ha_enabled += 1
            if db.get("connection_pool") == "pgbouncer":
                pgbouncer_enabled += 1
            if db.get("suspended"):
                suspended += 1
            total_disk_size_gb += db.get("disk_size_gb") or 0

        return {
            "total_workspaces": len(workspaces),
            "total_databases": len(databases),
            "primary_databases": primaries,
            "read_replicas": read_replicas,
            "high_availability_enabled": ha_enabled,
            "pgbouncer_enabled": pgbouncer_enabled,
            "suspended_databases": suspended,
            "total_disk_size_gb": total_disk_size_gb,
            "regions": sorted(regions),
            "pg_versions": sorted(
                pg_versions, key=lambda v: int(v) if v.isdigit() else 0
            ),
            "plans": plans,
        }
