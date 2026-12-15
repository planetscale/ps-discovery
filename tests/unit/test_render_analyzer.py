"""
Tests for Render Analyzer
"""

from unittest.mock import MagicMock, patch

from planetscale_discovery.cloud.analyzers.render_analyzer import (
    PAGE_LIMIT,
    RenderAnalyzer,
    plan_specs,
)
from tests.fixtures.render_responses import (
    RENDER_OWNERS_RESPONSE,
    RENDER_POSTGRES_LEGACY,
    RENDER_POSTGRES_PRIMARY,
    RENDER_POSTGRES_TEAM_RESPONSE,
    RENDER_POSTGRES_USER_RESPONSE,
)


def _response(status_code, body=None, headers=None):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = body
    response.headers = headers or {}
    return response


def _config(**overrides):
    config = MagicMock()
    config.api_key = "rnd_test_key"
    config.owner_id = None
    config.target_database = None
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _routed_session(routes):
    """Session whose GET returns routes[(path, ownerId)] for the request."""
    session = MagicMock()

    def get(url, params=None):
        path = url.replace("https://api.render.com/v1", "")
        key = (path, (params or {}).get("ownerId"))
        return routes.get(key, _response(404, {"message": "not found"}))

    session.get.side_effect = get
    return session


def _full_routes():
    return {
        ("/owners", None): _response(200, RENDER_OWNERS_RESPONSE),
        ("/postgres", "tea-test-alpha"): _response(200, RENDER_POSTGRES_TEAM_RESPONSE),
        ("/postgres", "usr-test-beta"): _response(200, RENDER_POSTGRES_USER_RESPONSE),
    }


class TestRenderAnalyzer:
    """Render Analyzer tests"""

    def test_instantiation(self):
        analyzer = RenderAnalyzer(_config())
        assert analyzer.provider == "render"

    def test_analyze_returns_error_when_authentication_fails(self):
        analyzer = RenderAnalyzer(_config())

        with patch.object(analyzer, "authenticate", return_value=False):
            result = analyzer.analyze()

        assert result["error"] == "Authentication failed"
        assert "metadata" in result

    @patch("requests.Session")
    def test_authenticate_with_api_key(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.get.return_value = _response(200, [])
        mock_session_class.return_value = mock_session

        analyzer = RenderAnalyzer(_config())

        assert analyzer.authenticate() is True
        mock_session.headers.update.assert_called_once()
        headers = mock_session.headers.update.call_args[0][0]
        assert headers["Authorization"] == "Bearer rnd_test_key"
        assert mock_session.get.call_args[0][0].endswith("/owners")

    @patch("requests.Session")
    def test_authenticate_with_env_var(self, mock_session_class, monkeypatch):
        mock_session = MagicMock()
        mock_session.get.return_value = _response(200, [])
        mock_session_class.return_value = mock_session
        monkeypatch.setenv("RENDER_API_KEY", "rnd_env_key")

        analyzer = RenderAnalyzer(_config(api_key=None))

        assert analyzer.authenticate() is True
        assert analyzer.api_key == "rnd_env_key"

    @patch("requests.Session")
    def test_authenticate_no_key(self, mock_session_class, monkeypatch):
        monkeypatch.delenv("RENDER_API_KEY", raising=False)
        analyzer = RenderAnalyzer(_config(api_key=None))

        assert analyzer.authenticate() is False
        assert "No Render API key provided" in analyzer.errors[0]["message"]
        mock_session_class.assert_not_called()

    @patch("requests.Session")
    def test_authenticate_invalid_key(self, mock_session_class):
        mock_session = MagicMock()
        mock_session.get.return_value = _response(401, {"message": "unauthorized"})
        mock_session_class.return_value = mock_session

        analyzer = RenderAnalyzer(_config())

        assert analyzer.authenticate() is False
        assert "Invalid or expired Render API key" in analyzer.errors[0]["message"]

    @patch("planetscale_discovery.cloud.analyzers.render_analyzer.time.sleep")
    @patch("requests.Session")
    def test_authenticate_retries_rate_limited_probe(self, mock_session_class, sleep):
        """Catches the auth probe failing the provider on a single 429."""
        mock_session = MagicMock()
        mock_session.get.side_effect = [
            _response(429, {"message": "rate limit exceeded"}, {"Retry-After": "3"}),
            _response(200, []),
        ]
        mock_session_class.return_value = mock_session

        analyzer = RenderAnalyzer(_config())

        assert analyzer.authenticate() is True
        assert analyzer.errors == []
        assert mock_session.get.call_count == 2
        sleep.assert_called_once_with(3.0)

    def test_analyze_inventories_all_workspaces(self):
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert result["provider"] == "render"
        assert [w["id"] for w in result["workspaces"]] == [
            "tea-test-alpha",
            "usr-test-beta",
        ]
        assert [db["id"] for db in result["databases"]] == [
            "dpg-primary-a",
            "dpg-replica-a",
            "dpg-legacy-b",
        ]
        assert result["metadata"]["error_count"] == 0

    def test_owner_email_is_not_recorded(self):
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert "email" not in str(result["workspaces"])
        assert "example.com" not in str(result["databases"])

    def test_connection_info_is_never_requested(self):
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            analyzer.analyze()

        urls = [c.args[0] for c in analyzer.session.get.call_args_list]
        assert not any("connection-info" in url for url in urls)

    def test_database_fields_are_mapped(self):
        analyzer = RenderAnalyzer(_config())
        db = analyzer._parse_database(RENDER_POSTGRES_PRIMARY)

        assert db["name"] == "orders-db"
        assert db["owner_id"] == "tea-test-alpha"
        assert db["owner_name"] == "Alpha Co"
        assert db["region"] == "oregon"
        assert db["version"] == "16"
        assert db["plan"] == "4c-16g"
        assert db["plan_specs"] == {"vcpu": 4, "ram_gb": 16, "max_connections": 400}
        assert db["suspended"] is False
        assert db["role"] == "primary"
        assert db["read_replicas"] == [
            {"id": "dpg-replica-a", "name": "orders-db-replica"}
        ]
        assert db["high_availability_enabled"] is True
        assert db["disk_size_gb"] == 100
        assert db["connection_pool"] == "pgbouncer"
        assert db["database_user"] == "orders_user"
        assert db["ip_allow_list"] == [
            {"cidr_block": "10.0.0.0/16", "description": "app network"}
        ]

    def test_postgres_request_includes_replicas(self):
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(_full_routes())

        analyzer._discover_databases([{"id": "tea-test-alpha"}])

        params = analyzer.session.get.call_args.kwargs["params"]
        assert params["ownerId"] == "tea-test-alpha"
        assert params["includeReplicas"] == "true"
        assert params["limit"] == PAGE_LIMIT

    def test_owner_id_limits_workspaces(self):
        analyzer = RenderAnalyzer(_config(owner_id="usr-test-beta"))
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert [w["id"] for w in result["workspaces"]] == ["usr-test-beta"]
        assert [db["id"] for db in result["databases"]] == ["dpg-legacy-b"]

    def test_unknown_owner_id_warns(self):
        analyzer = RenderAnalyzer(_config(owner_id="tea-missing"))
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert result["databases"] == []
        assert any("tea-missing" in w["message"] for w in analyzer.warnings)

    def test_target_database_by_id_keeps_its_replicas(self):
        analyzer = RenderAnalyzer(_config(target_database="dpg-primary-a"))
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert [db["id"] for db in result["databases"]] == [
            "dpg-primary-a",
            "dpg-replica-a",
        ]

    def test_target_database_by_name(self):
        analyzer = RenderAnalyzer(_config(target_database="side-project"))
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert [db["id"] for db in result["databases"]] == ["dpg-legacy-b"]

    def test_target_database_not_found_warns(self):
        analyzer = RenderAnalyzer(_config(target_database="dpg-missing"))
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert result["databases"] == []
        assert any("dpg-missing" in w["message"] for w in analyzer.warnings)

    def test_paginated_get_follows_cursor(self):
        first_page = [
            {"postgres": {"id": f"dpg-{i}"}, "cursor": f"c{i}"}
            for i in range(PAGE_LIMIT)
        ]
        second_page = [{"postgres": {"id": "dpg-last"}, "cursor": "c-last"}]
        session = MagicMock()
        session.get.side_effect = [
            _response(200, first_page),
            _response(200, second_page),
        ]
        analyzer = RenderAnalyzer(_config())
        analyzer.session = session

        items = analyzer._paginated_get(
            "https://api.render.com/v1/postgres", "postgres"
        )

        assert len(items) == PAGE_LIMIT + 1
        assert session.get.call_count == 2
        second_params = session.get.call_args_list[1].kwargs["params"]
        assert second_params["cursor"] == f"c{PAGE_LIMIT - 1}"

    @patch("planetscale_discovery.cloud.analyzers.render_analyzer.time.sleep")
    def test_paginated_get_rate_limited(self, sleep):
        """Catches a request still rate limited after the retries being
        reported as success, or retried without backing off."""
        session = MagicMock()
        session.get.return_value = _response(429, {"message": "rate limit exceeded"})
        analyzer = RenderAnalyzer(_config())
        analyzer.session = session

        items = analyzer._paginated_get("https://api.render.com/v1/owners", "owner")

        assert items == []
        assert "rate limit" in analyzer.warnings[0]["message"]
        assert session.get.call_count == 4
        assert [c.args[0] for c in sleep.call_args_list] == [1.0, 2.0, 4.0]

    @patch("planetscale_discovery.cloud.analyzers.render_analyzer.time.sleep")
    def test_rate_limited_request_is_retried_after_retry_after(self, sleep):
        """Catches a 429 being given up on at once, or Retry-After ignored."""
        session = MagicMock()
        session.get.side_effect = [
            _response(429, {"message": "rate limit exceeded"}, {"Retry-After": "7"}),
            _response(200, RENDER_OWNERS_RESPONSE),
        ]
        analyzer = RenderAnalyzer(_config())
        analyzer.session = session

        items = analyzer._paginated_get("https://api.render.com/v1/owners", "owner")

        assert [item["id"] for item in items] == ["tea-test-alpha", "usr-test-beta"]
        sleep.assert_called_once_with(7.0)
        assert analyzer.warnings == []

    @patch("planetscale_discovery.cloud.analyzers.render_analyzer.time.sleep")
    def test_retry_after_wait_is_capped(self, sleep):
        """Catches a large Retry-After stalling discovery."""
        session = MagicMock()
        session.get.side_effect = [
            _response(429, {}, {"Retry-After": "3600"}),
            _response(200, []),
        ]
        analyzer = RenderAnalyzer(_config())
        analyzer.session = session

        analyzer._paginated_get("https://api.render.com/v1/owners", "owner")

        sleep.assert_called_once_with(60)

    def test_database_listed_in_two_workspaces_is_kept_once(self):
        """Catches a database counted twice when two workspaces return it."""
        routes = _full_routes()
        routes[("/postgres", "usr-test-beta")] = _response(
            200, RENDER_POSTGRES_TEAM_RESPONSE[:1] + RENDER_POSTGRES_USER_RESPONSE
        )
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(routes)

        with patch.object(analyzer, "authenticate", return_value=True):
            result = analyzer.analyze()

        assert [db["id"] for db in result["databases"]] == [
            "dpg-primary-a",
            "dpg-replica-a",
            "dpg-legacy-b",
        ]

    def test_paginated_get_http_error(self):
        session = MagicMock()
        session.get.return_value = _response(500, {"message": "boom"})
        analyzer = RenderAnalyzer(_config())
        analyzer.session = session

        items = analyzer._paginated_get("https://api.render.com/v1/owners", "owner")

        assert items == []
        assert "HTTP 500" in analyzer.warnings[0]["message"]

    def test_generate_summary(self):
        analyzer = RenderAnalyzer(_config())
        analyzer.session = _routed_session(_full_routes())

        with patch.object(analyzer, "authenticate", return_value=True):
            summary = analyzer.analyze()["summary"]

        assert summary == {
            "total_workspaces": 2,
            "total_databases": 3,
            "primary_databases": 2,
            "read_replicas": 1,
            "high_availability_enabled": 1,
            "pgbouncer_enabled": 1,
            "suspended_databases": 1,
            "total_disk_size_gb": 220,
            "regions": ["frankfurt", "oregon"],
            "pg_versions": ["13", "16"],
            "plans": {"4c-16g": 2, "pro_8gb": 1},
        }

    def test_legacy_plan_aliases_resolve_to_specs(self):
        """Catches an earlier plan name reported with no specs."""
        assert plan_specs("pro_8gb") == {"vcpu": 2, "ram_gb": 8, "max_connections": 200}
        assert plan_specs("accelerated_16gb") == {
            "vcpu": 2,
            "ram_gb": 16,
            "max_connections": 400,
        }
        assert plan_specs("basic_256mb") == {
            "vcpu": 0.1,
            "ram_gb": 0.25,
            "max_connections": 100,
        }

    def test_suspended_database_is_mapped(self):
        """Catches the suspended enum string read as a truthy value."""
        analyzer = RenderAnalyzer(_config())

        suspended = analyzer._parse_database(RENDER_POSTGRES_LEGACY)
        running = analyzer._parse_database(RENDER_POSTGRES_PRIMARY)

        assert suspended["suspended"] is True
        assert suspended["suspenders"] == ["billing"]
        assert running["suspended"] is False

    def test_legacy_instance_types_include_storage(self):
        assert plan_specs("pro_plus")["storage_gb"] == 256

    def test_unknown_plan_has_no_specs(self):
        assert plan_specs("custom") is None
        assert plan_specs(None) is None
