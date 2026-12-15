"""A denied or failed read of a cloud provider's inventory is a warning coded
read_failed, so the run's collection status reports the provider incomplete.
"""

from unittest.mock import MagicMock, patch

import pytest

from planetscale_discovery.cloud.analyzers.heroku_analyzer import HerokuAnalyzer
from planetscale_discovery.cloud.analyzers.neon_analyzer import NeonAnalyzer
from planetscale_discovery.cloud.analyzers.planetscale_analyzer import (
    PlanetScaleAnalyzer,
)
from planetscale_discovery.cloud.analyzers.render_analyzer import RenderAnalyzer
from planetscale_discovery.cloud.analyzers.supabase_analyzer import (
    SupabaseAnalyzer,
)


def response(status, body=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body if body is not None else {"message": "Forbidden"}
    r.headers = {}
    return r


def analyzer_with(cls, get):
    config = MagicMock()
    config.target_app = None
    config.project_ref = None
    config.target_project = None
    config.org_id = None
    analyzer = cls(config)
    analyzer.session = MagicMock()
    analyzer.session.get.side_effect = get
    return analyzer


def always(result):
    def get(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    return get


CASES = [
    (
        "render denied",
        RenderAnalyzer,
        "_paginated_get",
        ("u", "postgres"),
        response(403),
    ),
    (
        "render rate limited",
        RenderAnalyzer,
        "_paginated_get",
        ("u", "postgres"),
        response(429),
    ),
    (
        "render unexpected body",
        RenderAnalyzer,
        "_paginated_get",
        ("u", "postgres"),
        response(200, {"not": "a list"}),
    ),
    (
        "render raised",
        RenderAnalyzer,
        "_paginated_get",
        ("u", "postgres"),
        ConnectionError("reset"),
    ),
    (
        "planetscale denied",
        PlanetScaleAnalyzer,
        "_paginated_get",
        ("u",),
        response(403),
    ),
    (
        "planetscale rate limited",
        PlanetScaleAnalyzer,
        "_paginated_get",
        ("u",),
        response(429),
    ),
    (
        "planetscale raised",
        PlanetScaleAnalyzer,
        "_paginated_get",
        ("u",),
        ConnectionError("reset"),
    ),
    ("heroku denied", HerokuAnalyzer, "_paginated_get", ("u",), response(403)),
    ("heroku rate limited", HerokuAnalyzer, "_paginated_get", ("u",), response(429)),
    (
        "heroku add-ons denied",
        HerokuAnalyzer,
        "_get_postgres_addons",
        ("app",),
        response(403),
    ),
    (
        "heroku add-ons raised",
        HerokuAnalyzer,
        "_get_postgres_addons",
        ("app",),
        ConnectionError("reset"),
    ),
    (
        "supabase projects denied",
        SupabaseAnalyzer,
        "_discover_projects",
        (),
        response(403),
    ),
    (
        "neon projects denied",
        NeonAnalyzer,
        "_list_projects_unscoped",
        (),
        response(403),
    ),
    (
        "neon projects bad request",
        NeonAnalyzer,
        "_list_projects_unscoped",
        (),
        response(400, {"message": "bad"}),
    ),
    (
        "neon projects raised",
        NeonAnalyzer,
        "_list_projects_unscoped",
        (),
        ConnectionError("reset"),
    ),
    ("neon pages denied", NeonAnalyzer, "_paginated_get", ("u",), response(403)),
    ("neon pages rate limited", NeonAnalyzer, "_paginated_get", ("u",), response(429)),
    (
        "neon pages raised",
        NeonAnalyzer,
        "_paginated_get",
        ("u",),
        ConnectionError("reset"),
    ),
]


@pytest.mark.parametrize(
    "cls, method, args, result",
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_a_failed_inventory_read_is_coded_read_failed(cls, method, args, result):
    """Catches a denied, rate-limited or failed inventory read recorded without
    the code, which the run would report as a complete provider."""
    analyzer = analyzer_with(cls, always(result))
    with patch("time.sleep"):
        getattr(analyzer, method)(*args)
    assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]


def test_neon_without_orgs_when_orgs_are_required_is_coded_read_failed():
    """Catches the org-required fallback that lists nothing recorded as a
    complete Neon run."""
    analyzer = analyzer_with(NeonAnalyzer, always(response(200)))
    analyzer._list_user_organizations = MagicMock(return_value=[])
    analyzer._list_projects_unscoped = MagicMock(return_value=([], True))
    analyzer._discover_projects()
    assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]


def test_a_neon_key_that_cannot_list_orgs_is_not_coded():
    """Catches a false alarm: the organization list is read only for plan
    names, so a key that cannot read it still lists every project."""
    analyzer = analyzer_with(NeonAnalyzer, always(response(403)))
    analyzer._list_user_organizations()
    assert analyzer.warnings != []
    assert [w.get("code") for w in analyzer.warnings] == [None]


class AzureHelpers:
    def analyzer(self, resource_groups=None):
        from planetscale_discovery.cloud.analyzers.azure_analyzer import (
            AzureAnalyzer,
        )
        from planetscale_discovery.config.config_manager import AzureConfig

        return AzureAnalyzer(
            AzureConfig(
                enabled=True,
                subscription_id="sub-1",
                resource_groups=resource_groups or [],
            )
        )

    def http_error(self, status=None, code=None):
        from azure.core.exceptions import HttpResponseError

        error = HttpResponseError("failed")
        error.status_code = status
        if code:
            error.error = MagicMock()
            error.error.code = code
        return error


class TestAzure(AzureHelpers):
    @pytest.mark.parametrize("status", [401, 403])
    def test_a_denied_read_is_coded_read_failed(self, status):
        """Catches a valid credential without the Reader role reported as a
        complete Azure run."""
        analyzer = self.analyzer()
        assert analyzer._warn_if_tolerable(self.http_error(status), "listing") is True
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]

    def test_an_unregistered_resource_provider_is_not_coded(self):
        """Catches a false alarm: a subscription with only MySQL servers has no
        PostgreSQL registration, which is a complete result."""
        analyzer = self.analyzer()
        error = self.http_error(code="MissingSubscriptionRegistration")
        assert analyzer._warn_if_tolerable(error, "listing") is True
        assert [w.get("code") for w in analyzer.warnings] == [None]

    @pytest.mark.parametrize(
        "resource_groups, failure",
        [
            (None, "http"),
            (None, "other"),
            (["rg-1"], "http"),
            (["rg-1"], "other"),
        ],
    )
    def test_a_failed_server_listing_is_coded_read_failed(
        self, resource_groups, failure
    ):
        """Catches a server inventory that failed to list reported as empty."""
        analyzer = self.analyzer(resource_groups)
        error = self.http_error(500) if failure == "http" else RuntimeError("boom")
        client = MagicMock()
        client.servers.list.side_effect = error
        client.servers.list_by_resource_group.side_effect = error
        assert analyzer._list_servers(client, "PostgreSQL Flexible Servers") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]


def raising(error):
    def fail(*args, **kwargs):
        raise error

    return fail


WHOLE_RESOURCE_CASES = [
    # (id, analyzer class, session result, method, args, methods to replace)
    (
        "supabase project denied",
        SupabaseAnalyzer,
        response(403),
        "_get_project_details",
        ("ref",),
        {},
    ),
    (
        "supabase project raised",
        SupabaseAnalyzer,
        ConnectionError("reset"),
        "_get_project_details",
        ("ref",),
        {},
    ),
    (
        "supabase project analysis raised",
        SupabaseAnalyzer,
        response(200),
        "_analyze_project",
        ("ref",),
        {"_get_project_details": raising(RuntimeError("boom"))},
    ),
    (
        "neon target project denied",
        NeonAnalyzer,
        response(403),
        "_analyze_project",
        ("p",),
        {},
    ),
    (
        "neon project analysis raised",
        NeonAnalyzer,
        ConnectionError("reset"),
        "_analyze_project",
        ("p",),
        {},
    ),
    (
        "heroku app analysis raised",
        HerokuAnalyzer,
        response(200),
        "_analyze_app",
        ("app",),
        {"_get_postgres_addons": raising(RuntimeError("boom"))},
    ),
    (
        "planetscale organization raised",
        PlanetScaleAnalyzer,
        response(200),
        "_discover_organizations",
        (),
        {
            "_resolve_organizations": lambda: ["org"],
            "_analyze_organization": raising(RuntimeError("boom")),
        },
    ),
    (
        "planetscale databases raised",
        PlanetScaleAnalyzer,
        response(200),
        "_list_postgres_databases",
        ("org",),
        {"_paginated_get": raising(RuntimeError("boom"))},
    ),
]


@pytest.mark.parametrize(
    "cls, result, method, args, replaced",
    [case[1:] for case in WHOLE_RESOURCE_CASES],
    ids=[case[0] for case in WHOLE_RESOURCE_CASES],
)
def test_a_read_that_drops_a_resource_is_coded_read_failed(
    cls, result, method, args, replaced
):
    """Catches a project, app or organization that could not be read reported
    as a complete run, as with project_ref or target_project set."""
    analyzer = analyzer_with(cls, always(result))
    for name, replacement in replaced.items():
        setattr(analyzer, name, replacement)
    getattr(analyzer, method)(*args)
    assert "read_failed" in [w.get("code") for w in analyzer.warnings]


def test_a_denied_neon_branch_read_is_not_coded():
    """Catches the line drawn on purpose: a project that was read keeps its
    place in the report when only its branches cannot be read."""
    analyzer = analyzer_with(NeonAnalyzer, always(response(403)))
    analyzer._get_branches("p")
    assert analyzer.warnings != []
    assert [w.get("code") for w in analyzer.warnings] == [None]


class TestNamedResources:
    """A resource named under resources: that cannot be described is coded."""

    def aws(self, resources):
        from botocore.exceptions import ClientError

        from planetscale_discovery.cloud.analyzers.aws_analyzer import AWSAnalyzer
        from planetscale_discovery.config.config_manager import AWSConfig

        analyzer = AWSAnalyzer(AWSConfig(enabled=True, resources=resources))
        client = MagicMock()
        denied = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "Describe"
        )
        client.describe_db_instances.side_effect = denied
        client.describe_db_clusters.side_effect = denied
        return analyzer, client

    def test_a_named_rds_instance_that_cannot_be_described(self):
        analyzer, client = self.aws({"rds_instances": ["prod"]})
        assert analyzer._fetch_rds_db_instances(client, "us-east-1") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]

    def test_a_named_aurora_cluster_that_cannot_be_described(self):
        analyzer, client = self.aws({"aurora_clusters": ["prod"]})
        assert analyzer._fetch_aurora_db_clusters(client, "us-east-1") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]

    def gcp(self, resources):
        from planetscale_discovery.cloud.analyzers.gcp_analyzer import GCPAnalyzer
        from planetscale_discovery.config.config_manager import GCPConfig

        return GCPAnalyzer(GCPConfig(enabled=True, project_id="p", resources=resources))

    def test_a_named_cloud_sql_instance_that_cannot_be_described(self):
        from googleapiclient.errors import HttpError

        analyzer = self.gcp({"cloud_sql_instances": ["prod"]})
        analyzer.sqladmin_service = MagicMock()
        get = analyzer.sqladmin_service.instances.return_value.get.return_value
        get.execute.side_effect = HttpError(MagicMock(status=403), b"denied")
        assert analyzer._fetch_cloud_sql_instances_raw("us-central1") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]

    def test_a_named_alloydb_cluster_that_cannot_be_described(self):
        analyzer = self.gcp({"alloydb_clusters": ["prod"]})
        analyzer.credentials = MagicMock()
        with patch(
            "planetscale_discovery.cloud.analyzers.gcp_analyzer.alloydb_v1"
        ) as alloydb:
            alloydb.AlloyDBAdminClient.return_value.get_cluster.side_effect = (
                PermissionError("denied")
            )
            assert analyzer._fetch_alloydb_clusters_raw("us-central1") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]


class TestAzureNetworks(AzureHelpers):
    """A failed VNet or NSG listing is coded, as AWS and GCP record theirs as
    errors."""

    @pytest.mark.parametrize(
        "resource_groups, failure",
        [
            (None, "http"),
            (None, "other"),
            (["rg-1"], "http"),
            (["rg-1"], "other"),
        ],
    )
    def test_a_failed_network_listing_is_coded_read_failed(
        self, resource_groups, failure
    ):
        """Catches a network listing that failed reported as no networks."""
        analyzer = self.analyzer(resource_groups)
        error = self.http_error(500) if failure == "http" else RuntimeError("boom")
        operations = MagicMock()
        operations.list.side_effect = error
        operations.list_all.side_effect = error
        assert analyzer._list_network_resources(operations, "virtual networks") == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]

    @pytest.mark.parametrize(
        "method", ["_analyze_virtual_networks", "_analyze_network_security_groups"]
    )
    @pytest.mark.parametrize("failure", ["http", "other"])
    def test_a_failure_while_reading_networks_is_coded_read_failed(
        self, method, failure
    ):
        """Catches a network read that failed after listing reported as no
        networks."""
        analyzer = self.analyzer()
        analyzer.network_client = MagicMock()
        error = self.http_error(500) if failure == "http" else RuntimeError("boom")
        analyzer._list_network_resources = MagicMock(side_effect=error)
        assert getattr(analyzer, method)() == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]


class TestAzureServers(AzureHelpers):
    @pytest.mark.parametrize(
        "method",
        ["_analyze_postgresql_flexible_servers", "_analyze_mysql_flexible_servers"],
    )
    def test_a_server_that_could_not_be_analyzed_is_coded_read_failed(self, method):
        """Catches a listed server dropped from the report while the run
        reports Azure complete."""
        analyzer = self.analyzer()
        analyzer._fetch_servers_raw = MagicMock(
            return_value=[MagicMock(location="eastus")]
        )
        analyzer._skip_out_of_scope = MagicMock(return_value=False)
        analyzer._analyze_server = MagicMock(side_effect=RuntimeError("boom"))
        assert getattr(analyzer, method)() == []
        assert [w.get("code") for w in analyzer.warnings] == ["read_failed"]
