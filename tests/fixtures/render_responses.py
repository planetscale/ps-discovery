"""
Mock Render API responses for testing.

These fixtures follow the shapes in Render's public API reference
(https://api-docs.render.com/reference). List endpoints return a JSON array
of {"<resource>": {...}, "cursor": "..."} items.

To refresh from a live API:
  curl -H "Authorization: Bearer $RENDER_API_KEY" \\
       "https://api.render.com/v1/owners?limit=20"
  curl -H "Authorization: Bearer $RENDER_API_KEY" \\
       "https://api.render.com/v1/postgres?ownerId=<owner-id>&limit=20"
"""

RENDER_OWNER_TEAM = {
    "id": "tea-test-alpha",
    "name": "Alpha Co",
    "email": "ops@example.com",
    "type": "team",
    "ipAllowList": [],
}

RENDER_OWNER_USER = {
    "id": "usr-test-beta",
    "name": "Beta User",
    "email": "beta@example.com",
    "type": "user",
    "twoFactorAuthEnabled": True,
}

# GET /owners
RENDER_OWNERS_RESPONSE = [
    {"owner": RENDER_OWNER_TEAM, "cursor": "cursor-owner-1"},
    {"owner": RENDER_OWNER_USER, "cursor": "cursor-owner-2"},
]

RENDER_POSTGRES_PRIMARY = {
    "id": "dpg-primary-a",
    "name": "orders-db",
    "owner": RENDER_OWNER_TEAM,
    "environmentId": "evm-test-prod",
    "region": "oregon",
    "version": "16",
    "plan": "4c-16g",
    "status": "available",
    "suspended": "not_suspended",
    "suspenders": [],
    "role": "primary",
    "readReplicas": [{"id": "dpg-replica-a", "name": "orders-db-replica"}],
    "highAvailabilityEnabled": True,
    "diskSizeGB": 100,
    "diskAutoscalingEnabled": True,
    "connectionPool": "pgbouncer",
    "databaseName": "orders",
    "databaseUser": "orders_user",
    "ipAllowList": [
        {"cidrBlock": "10.0.0.0/16", "description": "app network"},
    ],
    "createdAt": "2026-01-10T12:00:00Z",
    "updatedAt": "2026-10-01T08:00:00Z",
    "dashboardUrl": "https://dashboard.render.com/d/dpg-primary-a",
}

RENDER_POSTGRES_REPLICA = {
    "id": "dpg-replica-a",
    "name": "orders-db-replica",
    "owner": RENDER_OWNER_TEAM,
    "environmentId": "evm-test-prod",
    "region": "oregon",
    "version": "16",
    "plan": "4c-16g",
    "status": "available",
    "suspended": "not_suspended",
    "suspenders": [],
    "role": "replica",
    "primaryPostgresID": "dpg-primary-a",
    "readReplicas": [],
    "highAvailabilityEnabled": False,
    "diskSizeGB": 100,
    "diskAutoscalingEnabled": True,
    "connectionPool": "none",
    "databaseName": "orders",
    "databaseUser": "orders_user",
    "ipAllowList": [],
    "createdAt": "2026-02-10T12:00:00Z",
    "updatedAt": "2026-10-01T08:00:00Z",
    "dashboardUrl": "https://dashboard.render.com/d/dpg-replica-a",
}

RENDER_POSTGRES_LEGACY = {
    "id": "dpg-legacy-b",
    "name": "side-project",
    "owner": RENDER_OWNER_USER,
    "region": "frankfurt",
    "version": "13",
    "plan": "pro_8gb",
    "status": "suspended",
    "suspended": "suspended",
    "suspenders": ["billing"],
    "role": "primary",
    "readReplicas": [],
    "highAvailabilityEnabled": False,
    "diskSizeGB": 20,
    "diskAutoscalingEnabled": False,
    "connectionPool": "none",
    "databaseName": "side",
    "databaseUser": "side_user",
    "ipAllowList": [],
    "createdAt": "2024-05-01T12:00:00Z",
    "updatedAt": "2026-06-01T08:00:00Z",
    "dashboardUrl": "https://dashboard.render.com/d/dpg-legacy-b",
}

# GET /postgres?ownerId=tea-test-alpha
RENDER_POSTGRES_TEAM_RESPONSE = [
    {"postgres": RENDER_POSTGRES_PRIMARY, "cursor": "cursor-pg-1"},
    {"postgres": RENDER_POSTGRES_REPLICA, "cursor": "cursor-pg-2"},
]

# GET /postgres?ownerId=usr-test-beta
RENDER_POSTGRES_USER_RESPONSE = [
    {"postgres": RENDER_POSTGRES_LEGACY, "cursor": "cursor-pg-3"},
]
