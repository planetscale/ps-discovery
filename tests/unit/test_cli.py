"""
Tests for CLI argument parsing and command handling.
"""

import pytest
import argparse
from unittest.mock import Mock, call, patch, mock_open

import tempfile
from pathlib import Path

from planetscale_discovery.cli import (
    create_main_parser,
    generate_combined_summary,
    generate_summary_markdown,
    _db_summary_lines_cockroach,
    _format_bytes,
    main,
    run_cloud_discovery,
)
from planetscale_discovery.config.config_manager import DiscoveryConfig


class TestArgumentParsing:
    """Test CLI argument parsing."""

    def test_parser_creation(self):
        """Test that main parser can be created."""
        parser = create_main_parser()
        assert isinstance(parser, argparse.ArgumentParser)
        assert "PlanetScale Discovery Tools" in parser.description

    def test_database_subcommand_exists(self):
        """Test database subcommand is available."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "--host", "localhost", "-d", "testdb"])
        assert args.command == "database"
        assert args.host == "localhost"
        assert args.database == "testdb"

    def test_cloud_subcommand_exists(self):
        """Test cloud subcommand is available."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--providers", "aws"])
        assert args.command == "cloud"
        assert args.providers == "aws"

    def test_both_subcommand_exists(self):
        """Test both subcommand is available."""
        parser = create_main_parser()
        args = parser.parse_args(
            ["both", "--host", "localhost", "-d", "testdb", "--providers", "aws,gcp"]
        )
        assert args.command == "both"
        assert args.host == "localhost"
        assert args.providers == "aws,gcp"

    def test_config_template_subcommand(self):
        """Test config-template subcommand."""
        parser = create_main_parser()
        args = parser.parse_args(["config-template", "--output", "test.yaml"])
        assert args.command == "config-template"
        assert args.output == "test.yaml"

    def test_bare_invocation_has_no_command(self):
        """No subcommand parses with command=None (config-driven run)."""
        parser = create_main_parser()
        args = parser.parse_args([])
        assert args.command is None
        assert args.config is None

    def test_top_level_config_flag(self):
        """--config works with no subcommand."""
        parser = create_main_parser()
        args = parser.parse_args(["--config", "config.yaml"])
        assert args.command is None
        assert args.config == "config.yaml"

    def test_top_level_providers_flag(self):
        """--providers works with no subcommand."""
        parser = create_main_parser()
        args = parser.parse_args(["--providers", "aws"])
        assert args.command is None
        assert args.providers == "aws"

    def test_top_level_engine_not_clobbered_by_subcommand(self):
        """--engine before the subcommand survives (subparser SUPPRESS default)."""
        parser = create_main_parser()
        args = parser.parse_args(["--engine", "mysql", "database"])
        assert args.command == "database"
        assert args.engine == "mysql"


class TestCommonArguments:
    """Test common CLI arguments across subcommands."""

    def test_config_argument(self):
        """Test --config argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--config", "myconfig.yaml"])
        assert args.config == "myconfig.yaml"

    def test_output_dir_argument(self):
        """Test --output-dir argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--output-dir", "/tmp/results"])
        assert args.output_dir == "/tmp/results"

    def test_output_dir_default(self):
        """Test default output directory is unset at the CLI layer so config wins."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud"])
        assert args.output_dir is None

    def test_log_level_argument(self):
        """Test --log-level argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--log-level", "DEBUG"])
        assert args.log_level == "DEBUG"

    def test_log_level_default(self):
        """Test default log level."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud"])
        assert args.log_level == "INFO"

    def test_log_file_argument(self):
        """Test --log-file argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--log-file", "discovery.log"])
        assert args.log_file == "discovery.log"


class TestDatabaseArguments:
    """Test database-specific CLI arguments."""

    def test_host_argument(self):
        """Test --host argument."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "--host", "db.example.com"])
        assert args.host == "db.example.com"

    def test_port_argument(self):
        """Test --port argument."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "-p", "5433"])
        assert args.port == 5433

    def test_database_argument(self):
        """Test --database argument."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "-d", "mydb"])
        assert args.database == "mydb"

    def test_username_argument(self):
        """Test --username argument."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "-u", "postgres"])
        assert args.username == "postgres"

    def test_password_prompt_flag(self):
        """Test --password flag."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "-W"])
        assert args.password is True

    def test_analyzers_argument(self):
        """Test --analyzers argument."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "--analyzers", "config,schema"])
        assert args.analyzers == "config,schema"

    def test_analyzers_default(self):
        """Test default analyzers."""
        parser = create_main_parser()
        args = parser.parse_args(["database"])
        assert args.analyzers is None

    def test_engine_default_is_none(self):
        """--engine unset should be None so a YAML `engine:` value wins."""
        parser = create_main_parser()
        args = parser.parse_args(["database"])
        assert args.engine is None
        args = parser.parse_args(["both"])
        assert args.engine is None

    def test_engine_flag_parses(self):
        """--engine mysql should be picked up explicitly."""
        parser = create_main_parser()
        args = parser.parse_args(["database", "--engine", "mysql"])
        assert args.engine == "mysql"


class TestCloudArguments:
    """Test cloud-specific CLI arguments."""

    def test_providers_argument(self):
        """Test --providers argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--providers", "aws,gcp"])
        assert args.providers == "aws,gcp"

    def test_snowflake_providers_flag(self):
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--providers", "snowflake"])
        assert args.providers == "snowflake"
        args = parser.parse_args(
            ["cloud", "--providers", "snowflake", "--snowflake-account", "xy12345"]
        )
        assert args.snowflake_account == "xy12345"

    def test_render_arguments(self):
        parser = create_main_parser()
        args = parser.parse_args(
            [
                "cloud",
                "--providers",
                "render",
                "--render-api-key",
                "rnd_key",
                "--render-owner-id",
                "tea-1",
                "--render-target-database",
                "dpg-1",
            ]
        )
        assert args.providers == "render"
        assert args.render_api_key == "rnd_key"
        assert args.render_owner_id == "tea-1"
        assert args.render_target_database == "dpg-1"

    def test_regions_argument(self):
        """Test --regions argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--regions", "us-east-1,us-west-2"])
        assert args.regions == "us-east-1,us-west-2"

    def test_aws_profile_argument(self):
        """Test --aws-profile argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--aws-profile", "production"])
        assert args.aws_profile == "production"

    def test_gcp_project_argument(self):
        """Test --gcp-project argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--gcp-project", "my-project-123"])
        assert args.gcp_project == "my-project-123"

    def test_gcp_key_argument(self):
        """Test --gcp-key argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--gcp-key", "/path/to/key.json"])
        assert args.gcp_key == "/path/to/key.json"

    def test_azure_subscription_argument(self):
        """Test --azure-subscription argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--azure-subscription", "sub-1"])
        assert args.azure_subscription == "sub-1"

    def test_azure_resource_groups_argument(self):
        """Test --azure-resource-groups argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--azure-resource-groups", "rg-a,rg-b"])
        assert args.azure_resource_groups == "rg-a,rg-b"

    def test_providers_argument_accepts_azure(self):
        """Test --providers azure parses."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--providers", "azure"])
        assert args.providers == "azure"

    def test_target_database_argument(self):
        """Test --target-database argument."""
        parser = create_main_parser()
        args = parser.parse_args(["cloud", "--target-database", "my-db-instance"])
        assert args.target_database == "my-db-instance"


class TestConfigFileHandling:
    """Test configuration file loading and processing."""

    @patch("planetscale_discovery.cli.ConfigManager")
    def test_config_template_generation(self, mock_config_manager):
        """Test config template generation."""
        mock_manager = Mock()
        mock_config_manager.return_value = mock_manager

        with patch("sys.argv", ["cli", "config-template", "--output", "test.yaml"]):
            with patch("builtins.print"):
                try:
                    main()
                except SystemExit:
                    pass

        mock_manager.save_config_template.assert_called_once_with(
            "test.yaml", providers=[], engines=["postgres"]
        )

    @patch("planetscale_discovery.cli.ConfigManager")
    @patch("planetscale_discovery.cli.CloudDiscoveryTool")
    @patch("planetscale_discovery.cli.setup_logging")
    def test_config_file_loaded(self, mock_logging, mock_tool, mock_config_manager):
        """Test that config file is loaded when provided."""
        mock_config = Mock()
        mock_config.output.output_dir = "./output"

        mock_config.log_level = "INFO"
        mock_config.log_file = None
        mock_config.modules = ["cloud"]
        mock_config.aws.enabled = True
        mock_config.gcp.enabled = False

        mock_manager = Mock()
        mock_manager.load_config.return_value = mock_config
        mock_config_manager.return_value = mock_manager

        mock_tool_instance = Mock()
        mock_tool_instance.discover.return_value = {
            "summary": {"providers_discovered": [], "total_databases": 0}
        }
        mock_tool.return_value = mock_tool_instance

        with patch("sys.argv", ["cli", "cloud", "--config", "myconfig.yaml"]):
            with patch("builtins.open", mock_open()):
                with patch("builtins.print"):
                    try:
                        main()
                    except SystemExit:
                        pass

        mock_config_manager.assert_called_once_with("myconfig.yaml")

    @patch("planetscale_discovery.cli.ConfigManager")
    @patch("planetscale_discovery.cli.CloudDiscoveryTool")
    @patch("planetscale_discovery.cli.setup_logging")
    def test_cli_args_override_config(
        self, mock_logging, mock_tool, mock_config_manager
    ):
        """Test that CLI arguments override config file values."""
        mock_config = Mock()
        mock_config.output.output_dir = "./default_output"

        mock_config.log_level = "INFO"
        mock_config.log_file = None
        mock_config.modules = ["cloud"]
        mock_config.aws = Mock()
        mock_config.aws.enabled = False
        mock_config.gcp = Mock()
        mock_config.gcp.enabled = False

        mock_manager = Mock()
        mock_manager.load_config.return_value = mock_config
        mock_config_manager.return_value = mock_manager

        mock_tool_instance = Mock()
        mock_tool_instance.discover.return_value = {
            "summary": {"providers_discovered": [], "total_databases": 0}
        }
        mock_tool.return_value = mock_tool_instance

        with patch(
            "sys.argv",
            [
                "cli",
                "cloud",
                "--config",
                "myconfig.yaml",
                "--output-dir",
                "/custom/output",
                "--log-level",
                "DEBUG",
            ],
        ):
            with patch("builtins.open", mock_open()):
                with patch("builtins.print"):
                    try:
                        main()
                    except SystemExit:
                        pass

        # Verify overrides were applied
        assert mock_config.output.output_dir == "/custom/output"
        assert mock_config.log_level == "DEBUG"


class TestDiscoveryExecution:
    """Test discovery execution with different commands."""

    @patch("planetscale_discovery.cli.ConfigManager")
    @patch("planetscale_discovery.cli.CloudDiscoveryTool")
    @patch("planetscale_discovery.cli.setup_logging")
    def test_cloud_discovery_execution(
        self, mock_logging, mock_tool, mock_config_manager
    ):
        """Test cloud discovery command execution."""
        mock_config = Mock()
        mock_config.output.output_dir = "./output"

        mock_config.log_level = "INFO"
        mock_config.log_file = None
        mock_config.modules = ["cloud"]
        mock_config.aws = Mock()
        mock_config.aws.enabled = True
        mock_config.aws.regions = ["us-east-1"]
        mock_config.gcp = Mock()
        mock_config.gcp.enabled = False

        mock_manager = Mock()
        mock_manager.load_config.return_value = mock_config
        mock_config_manager.return_value = mock_manager

        mock_tool_instance = Mock()
        mock_tool_instance.discover.return_value = {
            "summary": {
                "providers_discovered": ["aws"],
                "total_databases": 2,
                "total_clusters": 1,
                "total_regions": 1,
            }
        }
        mock_tool.return_value = mock_tool_instance

        with patch("sys.argv", ["cli", "cloud", "--providers", "aws"]):
            with patch("builtins.open", mock_open()):
                with patch("builtins.print"):
                    try:
                        main()
                    except SystemExit:
                        pass

        # Verify cloud discovery was called
        mock_tool_instance.discover.assert_called_once()

    @patch("planetscale_discovery.cli.CloudDiscoveryTool")
    def test_azure_arguments_reach_config(self, mock_tool):
        """Test that the Azure flags are applied to the config."""
        config = DiscoveryConfig()
        args = create_main_parser().parse_args(
            [
                "cloud",
                "--providers",
                "azure",
                "--regions",
                "eastus,westeurope",
                "--azure-subscription",
                "sub-1",
                "--azure-resource-groups",
                "rg-a, rg-b,",
            ]
        )

        run_cloud_discovery(config, args)

        assert config.azure.enabled is True
        assert config.aws.enabled is False
        assert config.azure.subscription_id == "sub-1"
        assert config.azure.resource_groups == ["rg-a", "rg-b"]
        assert config.azure.regions == ["eastus", "westeurope"]
        mock_tool.assert_called_once_with(config)


class TestCombinedSummary:
    """Test combined summary generation."""

    def test_generate_combined_summary_database_only(self):
        """Test summary generation with database results only."""
        results = {
            "database_results": {
                "analysis_results": {
                    "schema": {"table_analysis": [{"name": "users"}]},
                    "features": {
                        "extensions_analysis": {"installed_extensions": ["pg_stat"]}
                    },
                    "security": {"user_role_analysis": {"users": ["postgres"]}},
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }

        summary = generate_combined_summary(results)

        assert summary["database_summary"]["tables_analyzed"] == 1
        assert summary["database_summary"]["extensions_found"] == 1
        assert summary["database_summary"]["users_analyzed"] == 1

    def test_generate_combined_summary_cloud_only(self):
        """Test summary generation with cloud results only."""
        results = {
            "database_results": None,
            "cloud_results": {
                "summary": {
                    "providers_discovered": ["aws"],
                    "total_databases": 3,
                    "total_clusters": 2,
                    "total_regions": 2,
                }
            },
        }

        summary = generate_combined_summary(results)

        assert summary["cloud_summary"]["providers_analyzed"] == 1
        assert summary["cloud_summary"]["total_databases"] == 3
        assert summary["cloud_summary"]["total_clusters"] == 2
        assert summary["cloud_summary"]["regions_analyzed"] == 2

    def test_generate_combined_summary_both(self):
        """Test summary generation with both database and cloud results."""
        results = {
            "database_results": {
                "analysis_results": {
                    "schema": {"table_analysis": [{"name": "users"}]},
                    "features": {"extensions_analysis": {"installed_extensions": []}},
                    "security": {"user_role_analysis": {"users": []}},
                },
                "analysis_gaps": [],
            },
            "cloud_results": {
                "summary": {
                    "providers_discovered": ["aws", "gcp"],
                    "total_databases": 5,
                    "total_clusters": 3,
                    "total_regions": 3,
                }
            },
        }

        summary = generate_combined_summary(results)

        assert summary["database_summary"]["tables_analyzed"] == 1
        assert summary["cloud_summary"]["providers_analyzed"] == 2
        assert summary["cloud_summary"]["total_databases"] == 5


class TestErrorHandling:
    """Test CLI error handling."""

    def test_no_command_no_config_errors(self, capsys, tmp_path, monkeypatch):
        """Bare invocation with nothing configured errors politely.

        With no subcommand, no config file, and no provider env vars,
        resolve_modules() yields an empty set and the CLI exits 1 with an
        actionable message instead of running anything.
        """
        # Run from an empty dir so no ./config.yaml is auto-discovered, and
        # clear provider/db env vars so inference yields nothing.
        monkeypatch.chdir(tmp_path)
        for var in (
            "AWS_ENABLED",
            "GCP_ENABLED",
            "AZURE_ENABLED",
            "SUPABASE_ENABLED",
            "HEROKU_ENABLED",
            "NEON_ENABLED",
            "RENDER_ENABLED",
            "PLANETSCALE_ENABLED",
            "PGDATABASE",
        ):
            monkeypatch.delenv(var, raising=False)

        with patch("sys.argv", ["cli"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "Nothing to discover" in captured.err

    @patch("planetscale_discovery.cli.ConfigManager")
    def test_keyboard_interrupt_handling(self, mock_config_manager, capsys):
        """Test graceful handling of keyboard interrupt."""
        mock_manager = Mock()
        mock_manager.load_config.side_effect = KeyboardInterrupt()
        mock_config_manager.return_value = mock_manager

        with patch("sys.argv", ["cli", "cloud"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

            assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "interrupted" in captured.out.lower()

    @patch("planetscale_discovery.cli.ConfigManager")
    def test_general_exception_handling(self, mock_config_manager, capsys):
        """Test handling of general exceptions."""
        mock_manager = Mock()
        mock_manager.load_config.side_effect = Exception("Test error")
        mock_config_manager.return_value = mock_manager

        with patch("sys.argv", ["cli", "cloud"]):
            with pytest.raises(SystemExit) as exc_info:
                main()

            assert exc_info.value.code == 1

        captured = capsys.readouterr()
        assert "Error:" in captured.err


class TestFormatBytes:
    """Test _format_bytes helper."""

    def test_zero_bytes(self):
        assert _format_bytes(0) == "0 B"

    def test_bytes(self):
        result = _format_bytes(500)
        assert "B" in result

    def test_kilobytes(self):
        result = _format_bytes(1024)
        assert "KB" in result

    def test_megabytes(self):
        result = _format_bytes(1024 * 1024)
        assert "MB" in result

    def test_gigabytes(self):
        result = _format_bytes(1024 * 1024 * 1024)
        assert "GB" in result

    def test_terabytes(self):
        result = _format_bytes(1024 * 1024 * 1024 * 1024)
        assert "TB" in result


class TestGenerateSummaryMarkdown:
    """Test generate_summary_markdown function."""

    def _write_and_read(self, combined_results):
        """Helper to generate markdown and return its content."""
        with tempfile.TemporaryDirectory() as tmpdir:
            output_path = Path(tmpdir) / "summary.md"
            generate_summary_markdown(combined_results, output_path)
            assert output_path.exists()
            return output_path.read_text()

    def test_header_present(self):
        """Test that header with timestamp and version is generated."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "# Discovery Summary" in content
        assert "2.0.0" in content
        assert "2025-01-15" in content

    def test_database_section_with_full_data(self):
        """Test database section with realistic analysis data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {
                    "current_database": "production_db",
                },
                "analysis_results": {
                    "config": {
                        "version_info": {"major_version": "14.5"},
                    },
                    "schema": {
                        "database_catalog": [{"name": "db1"}, {"name": "db2"}],
                        "table_analysis": [
                            {"name": "users", "total_size_bytes": 104857600},
                            {"name": "orders", "total_size_bytes": 524288000},
                        ],
                    },
                    "features": {
                        "extensions_analysis": {
                            "installed_extensions": [
                                {"extname": "pg_stat_statements"},
                                {"extname": "postgis"},
                            ]
                        }
                    },
                    "security": {
                        "user_role_analysis": {
                            "users": [{"username": "admin"}, {"username": "app"}],
                            "summary": {"user_count": 2, "role_count": 3},
                        }
                    },
                    "performance": {
                        "connection_analysis": {
                            "connection_summary": {
                                "total_connections": 50,
                                "active_connections": 10,
                            }
                        },
                    },
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "## Database" in content
        assert "production_db" in content
        assert "14.5" in content
        assert "Tables:" in content
        assert "Extensions (2):" in content
        assert "pg_stat_statements" in content
        assert "Users:" in content
        assert "Connections:" in content

    def test_cloud_section_with_aws(self):
        """Test cloud section with AWS provider data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "aws": {
                        "summary": {
                            "database_instances": 2,
                            "database_clusters": 1,
                        },
                        "resources": {
                            "us-east-1": {
                                "rds_instances": [
                                    {
                                        "db_instance_identifier": "prod-db",
                                        "engine": "postgres",
                                        "engine_version": "14.5",
                                        "db_instance_class": "db.r5.large",
                                        "allocated_storage": 100,
                                        "storage_type": "gp3",
                                        "multi_az": True,
                                        "status": "available",
                                    },
                                    {
                                        "db_instance_identifier": "dev-db",
                                        "engine": "mysql",
                                        "engine_version": "8.0",
                                        "db_instance_class": "db.t3.micro",
                                        "allocated_storage": 20,
                                        "storage_type": "gp2",
                                        "multi_az": False,
                                        "status": "available",
                                    },
                                ],
                                "aurora_clusters": [
                                    {
                                        "identifier": "my-cluster",
                                        "engine": "aurora-mysql",
                                        "engine_version": "8.0",
                                        "multi_az": True,
                                        "allocated_storage": "",
                                        "cluster_members": [
                                            {"is_cluster_writer": True},
                                            {"is_cluster_writer": False},
                                        ],
                                        "status": "available",
                                    }
                                ],
                            }
                        },
                    }
                },
                "summary": {
                    "providers_discovered": ["aws"],
                    "total_databases": 2,
                    "total_clusters": 1,
                    "total_regions": 1,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "## Cloud Infrastructure" in content
        assert "AWS" in content
        assert "#### RDS Instances" in content
        assert "prod-db" in content
        assert "dev-db" in content
        assert "#### Aurora Clusters" in content
        assert "my-cluster" in content

    def test_cloud_section_with_snowflake(self):
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "snowflake": {
                        "summary": {
                            "instance_count": 2,
                            "primary_count": 1,
                            "read_replica_count": 1,
                        },
                        "resources": {
                            "us-east-1": {
                                "instances": [
                                    {
                                        "name": "primary_instance",
                                        "type": "PRIMARY",
                                        "state": "READY",
                                        "compute_family": "STANDARD_M",
                                        "region": "us-east-1",
                                        "csp": "aws",
                                        "origin": None,
                                    },
                                    {
                                        "name": "replica_1",
                                        "type": "READ_REPLICA",
                                        "state": "READY",
                                        "compute_family": "STANDARD_M",
                                        "region": "us-east-1",
                                        "csp": "aws",
                                        "origin": "primary_instance",
                                    },
                                ]
                            }
                        },
                    }
                },
                "summary": {
                    "providers_discovered": ["snowflake"],
                    "total_databases": 2,
                    "total_clusters": 0,
                    "total_regions": 1,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "SNOWFLAKE" in content
        assert "Postgres instances:" in content
        assert "READ_REPLICA" in content
        assert "primary_instance" in content

    def test_cloud_section_with_gcp(self):
        """Test cloud section with GCP provider data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "gcp": {
                        "summary": {
                            "cloud_sql_instances": 1,
                            "alloydb_clusters": 1,
                        },
                        "resources": {
                            "us-central1": {
                                "cloud_sql_instances": [
                                    {
                                        "name": "prod-sql",
                                        "database_version": "POSTGRES_14",
                                        "settings": {
                                            "tier": "db-custom-4-16384",
                                            "availability_type": "REGIONAL",
                                        },
                                        "region": "us-central1",
                                        "state": "RUNNABLE",
                                    }
                                ],
                                "alloydb_clusters": [
                                    {
                                        "name": "my-alloydb",
                                        "state": "READY",
                                        "region": "us-central1",
                                    }
                                ],
                            }
                        },
                    }
                },
                "summary": {
                    "providers_discovered": ["gcp"],
                    "total_databases": 1,
                    "total_clusters": 1,
                    "total_regions": 1,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "GCP" in content
        assert "#### Cloud SQL Instances" in content
        assert "prod-sql" in content
        assert "#### AlloyDB Clusters" in content
        assert "my-alloydb" in content

    def test_cloud_section_with_heroku(self):
        """Test cloud section with Heroku provider data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "heroku": {
                        "summary": {
                            "total_apps": 5,
                            "total_databases": 7,
                            "plans": {"standard-0": 4, "premium-0": 3},
                        },
                    }
                },
                "summary": {
                    "providers_discovered": ["heroku"],
                    "total_databases": 7,
                    "total_clusters": 0,
                    "total_regions": 0,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "HEROKU" in content
        assert "Apps:" in content
        assert "Databases:" in content
        assert "Plans:" in content

    def test_cloud_section_with_supabase(self):
        """Test cloud section with Supabase provider data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "supabase": {
                        "summary": {"total_projects": 3},
                    }
                },
                "summary": {
                    "providers_discovered": ["supabase"],
                    "total_databases": 3,
                    "total_clusters": 0,
                    "total_regions": 0,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "SUPABASE" in content
        assert "Projects:" in content

    def test_cloud_section_with_azure(self):
        """Test cloud section with Azure provider data."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {
                    "azure": {
                        "summary": {
                            "postgresql_flexible_servers": 1,
                            "mysql_flexible_servers": 1,
                        },
                        "resources": {
                            "eastus": {
                                "postgresql_flexible_servers": [
                                    {
                                        "name": "pg-prod",
                                        "version": "16",
                                        "version_full": "16.3",
                                        "sku": {
                                            "name": "Standard_D4ds_v5",
                                            "tier": "GeneralPurpose",
                                        },
                                        "storage": {"storage_size_gb": 512},
                                        "high_availability": {"mode": "ZoneRedundant"},
                                        "location": "eastus",
                                        "state": "Ready",
                                    }
                                ],
                                "mysql_flexible_servers": [
                                    {
                                        "name": "mysql-prod",
                                        "version": "8.0.21",
                                        "sku": {
                                            "name": "Standard_D2ds_v4",
                                            "tier": "GeneralPurpose",
                                        },
                                        "storage": {"storage_size_gb": 128},
                                        "high_availability": {"mode": "Disabled"},
                                        "location": "eastus",
                                        "state": "Ready",
                                    }
                                ],
                            }
                        },
                    }
                },
                "summary": {
                    "providers_discovered": ["azure"],
                    "total_databases": 2,
                    "total_clusters": 0,
                    "total_regions": 1,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "AZURE" in content
        assert "#### PostgreSQL Flexible Servers" in content
        assert "#### MySQL Flexible Servers" in content
        assert "pg-prod" in content
        assert "mysql-prod" in content
        assert "Standard_D4ds_v5" in content
        assert "| 16.3 |" in content
        assert "512GB" in content
        # HA mode renders as the mode name when enabled, "No" when disabled.
        assert "ZoneRedundant" in content

    def test_gaps_section(self):
        """Test that analysis gaps are included in the output."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {},
                "analysis_results": {},
                "analysis_gaps": [
                    {
                        "module": "security",
                        "description": "Failed to analyze user_mappings in security",
                        "error_message": "Database user lacks permissions to view foreign server user mappings",
                        "severity": "medium",
                    },
                    {
                        "module": "performance",
                        "description": "Failed to analyze query_stats in performance",
                        "error_message": "pg_stat_statements extension is not installed",
                        "severity": "low",
                    },
                ],
            },
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "## Information Not Collected" in content
        assert "user_mappings" in content
        assert "permissions" in content
        assert "pg_stat_statements" in content

    def test_errors_section(self):
        """Test that cloud errors are included in the output."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": {
                "providers": {},
                "summary": {"providers_discovered": []},
                "errors": [
                    {"message": "AWS authentication failed: Invalid credentials"},
                    {"message": "GCP discovery failed: API not enabled"},
                ],
            },
        }
        content = self._write_and_read(results)
        assert "## Errors" in content
        assert "AWS authentication failed" in content
        assert "GCP discovery failed" in content

    def test_combined_database_and_cloud(self):
        """Test report with both database and cloud results."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {"current_database": "mydb"},
                "analysis_results": {
                    "schema": {
                        "table_analysis": [{"name": "t1", "total_size_bytes": 1024}]
                    },
                },
                "analysis_gaps": [],
            },
            "cloud_results": {
                "providers": {
                    "aws": {
                        "summary": {"database_instances": 2, "database_clusters": 0}
                    }
                },
                "summary": {
                    "providers_discovered": ["aws"],
                    "total_databases": 2,
                    "total_clusters": 0,
                    "total_regions": 1,
                },
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "## Database" in content
        assert "## Cloud Infrastructure" in content
        assert "mydb" in content
        assert "AWS" in content

    def test_no_results(self):
        """Test report generation with no database or cloud results."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": None,
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "# Discovery Summary" in content
        # Should not have database or cloud sections
        assert "## Database" not in content
        assert "## Cloud Infrastructure" not in content

    def test_no_migration_language(self):
        """Verify no migration-specific language in output."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {"current_database": "mydb"},
                "analysis_results": {
                    "config": {"version_info": {"major_version": "16"}},
                    "schema": {
                        "table_analysis": [{"name": "t1", "total_size_bytes": 0}]
                    },
                    "features": {"extensions_analysis": {"installed_extensions": []}},
                    "security": {"user_role_analysis": {"users": [], "summary": {}}},
                },
                "analysis_gaps": [
                    {
                        "module": "security",
                        "description": "Gap",
                        "error_message": "Permission denied",
                        "severity": "medium",
                    }
                ],
            },
            "cloud_results": {
                "providers": {},
                "summary": {"providers_discovered": []},
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        content_lower = content.lower()
        assert "migration" not in content_lower
        assert "complexity" not in content_lower
        assert "recommendation" not in content_lower
        assert "confidential" not in content_lower
        assert "[high]" not in content_lower
        assert "[medium]" not in content_lower
        assert "planetscale" not in content_lower

    def test_replication_primary_with_replicas(self):
        """Test replication status for primary with replicas."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {},
                "analysis_results": {
                    "performance": {
                        "replication_lag": {
                            "is_standby": False,
                            "replication_summary": {"total_replicas": 2},
                        }
                    },
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "Primary with 2 replica(s)" in content

    def test_replication_standby(self):
        """Test replication status for standby."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {},
                "analysis_results": {
                    "performance": {
                        "replication_lag": {
                            "is_standby": True,
                        }
                    },
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }
        content = self._write_and_read(results)
        assert "Standby (replica)" in content

    def test_overview_table(self):
        """Test the overview module status table."""
        results = {
            "timestamp": "2025-01-15T10:00:00Z",
            "discovery_version": "2.0.0",
            "database_results": {
                "connection_info": {},
                "analysis_results": {},
                "analysis_gaps": [],
            },
            "cloud_results": {
                "providers": {},
                "summary": {"providers_discovered": []},
                "errors": [],
            },
        }
        content = self._write_and_read(results)
        assert "| Database | Completed |" in content
        assert "| Cloud | Completed |" in content


class TestCombinedSummaryGaps:
    """Test that combined summary properly handles analysis gaps."""

    def test_gap_count_reported(self):
        """Test that analysis gaps are counted in combined summary."""
        results = {
            "database_results": {
                "analysis_results": {
                    "schema": {"table_analysis": []},
                    "features": {"extensions_analysis": {"installed_extensions": []}},
                    "security": {"user_role_analysis": {"users": []}},
                },
                "analysis_gaps": [
                    {"module": "security", "type": "permission_denied"},
                    {"module": "performance", "type": "missing_extension"},
                    {"module": "security", "type": "permission_denied"},
                ],
            },
            "cloud_results": None,
        }
        summary = generate_combined_summary(results)
        assert summary["database_summary"]["analysis_gaps"] == 3

    def test_cockroach_logical_size_scopes_to_current_database(self):
        results = {
            "database_results": {
                "engine": "cockroachdb",
                "connection_info": {"current_database": "tpcc"},
                "flavor": {"version": "25.2.4"},
                "analysis_results": {
                    "schema": {
                        "table_analysis": [{"table_name": "warehouse"}],
                        "database_catalog": [
                            {"database_name": "mr_app", "size_bytes": 1_468_006},
                            {"database_name": "tpcc", "size_bytes": 856_686_592},
                        ],
                    }
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }
        summary = generate_combined_summary(results)
        assert summary["database_summary"]["logical_size_bytes"] == 856_686_592
        assert (
            summary["database_summary"]["logical_size_bytes"] != 856_686_592 + 1_468_006
        )

    def test_zero_gaps(self):
        """Test summary with no analysis gaps."""
        results = {
            "database_results": {
                "analysis_results": {
                    "schema": {"table_analysis": []},
                    "features": {"extensions_analysis": {"installed_extensions": []}},
                    "security": {"user_role_analysis": {"users": []}},
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }
        summary = generate_combined_summary(results)
        assert summary["database_summary"]["analysis_gaps"] == 0


class TestCitusErrors:
    """A Citus node, shard or privilege that is unavailable stops the run."""

    def citus_error(self):
        from planetscale_discovery.database.citus import CitusClusterError

        return CitusClusterError(
            "A Citus node could not be read.",
            [
                {
                    "subject": "citus-worker-2:5432",
                    "cause": "unreachable",
                    "detail": "connection to the remote node failed: Connection refused",
                }
            ],
        )

    def test_the_message_names_the_node_and_not_the_coordinator(self):
        """Catches a worker failure blamed on the coordinator's host and port."""
        from planetscale_discovery.cli import _handle_database_error

        logger = Mock()
        _handle_database_error(self.citus_error(), logger)
        message = logger.error.call_args.args[0]
        assert "citus-worker-2:5432" in message
        assert "Citus discovery stopped" in message
        assert "Check that the host and port" not in message

    @pytest.mark.parametrize(
        "command, expect_exit", [("database", True), ("both", False)]
    )
    def test_no_database_result_is_written(self, tmp_path, command, expect_exit):
        """Catches a partial database result written after a Citus failure."""
        from planetscale_discovery.config.config_manager import (
            DatabaseConfig,
            DiscoveryConfig,
        )

        config = DiscoveryConfig()
        config.database = DatabaseConfig(database="postgres", username="discovery")
        manager = Mock()
        manager.load_config.return_value = config
        argv = ["cli", command, "--output-dir", str(tmp_path)]
        with (
            patch("planetscale_discovery.cli.ConfigManager", return_value=manager),
            patch("planetscale_discovery.cli.setup_logging", return_value=Mock()),
            patch(
                "planetscale_discovery.cli.run_database_discovery",
                side_effect=self.citus_error(),
            ),
            patch(
                "planetscale_discovery.cli.run_cloud_discovery",
                return_value={"summary": {}},
            ),
            patch("sys.argv", argv),
            patch("builtins.print"),
        ):
            if expect_exit:
                with pytest.raises(SystemExit) as exit_info:
                    main()
                assert exit_info.value.code == 1
            else:
                main()

        reports = list(tmp_path.glob("*.json"))
        if expect_exit:
            assert reports == []
        else:
            import json

            assert json.loads(reports[0].read_text())["database_results"] is None


class TestCitusSummary:
    def citus_results(self):
        return {
            "database_results": {
                "engine": "postgres",
                "connection_info": {"current_database": "postgres"},
                "analysis_results": {
                    "schema": {"table_analysis": [{"total_size_bytes": 1024}]},
                    "citus": {
                        "version": {"extension_version": "14.1-1"},
                        "summary": {
                            "node_count": 3,
                            "table_counts": {
                                "distributed": 4,
                                "reference": 1,
                                "regular": 2,
                            },
                            "citus_table_logical_size_bytes": 1024,
                            "cluster_storage_bytes": 4096,
                        },
                    },
                },
                "analysis_gaps": [],
            },
            "cloud_results": None,
        }

    def test_the_combined_summary_carries_the_citus_counts(self):
        """Catches the Citus counts left out of the combined summary."""
        summary = generate_combined_summary(self.citus_results())
        assert summary["database_summary"]["citus"]["table_counts"]["regular"] == 2

    def test_the_citus_summary_is_copied_unchanged(self):
        """Catches the combined summary reporting Citus counts or storage that differ
        from analysis_results.citus.summary, as the output format promises."""
        results = self.citus_results()
        summary = generate_combined_summary(results)
        expected = results["database_results"]["analysis_results"]["citus"]["summary"]
        assert summary["database_summary"]["citus"] == expected

    def test_a_server_without_citus_has_no_citus_summary(self):
        """Catches a citus key added to the summary of a server without Citus."""
        results = self.citus_results()
        del results["database_results"]["analysis_results"]["citus"]
        summary = generate_combined_summary(results)
        assert "citus" not in summary["database_summary"]

    def test_unread_cluster_storage_is_left_out_of_the_markdown(self, tmp_path):
        """Catches a cluster storage that was not read printed as 0 bytes."""
        path = tmp_path / "summary.md"
        results = dict(self.citus_results(), timestamp="t", discovery_version="v")
        citus_summary = results["database_results"]["analysis_results"]["citus"]
        citus_summary["summary"]["cluster_storage_bytes"] = None
        results["summary"] = generate_combined_summary(results)
        generate_summary_markdown(results, path)
        assert "Cluster Storage" not in path.read_text()

    def test_the_markdown_lists_citus_tables_and_storage(self, tmp_path):
        """Catches the Citus lines missing from the local summary."""
        path = tmp_path / "summary.md"
        results = dict(self.citus_results(), timestamp="t", discovery_version="v")
        results["summary"] = generate_combined_summary(results)
        generate_summary_markdown(results, path)
        text = path.read_text()
        assert "**Citus:** 14.1-1, 3 node(s)" in text
        assert "4 distributed, 1 reference, 2 regular" in text
        assert "**Cluster Storage:**" in text


class TestCockroachSummary:
    def unread_results(self):
        return {
            "timestamp": "t",
            "discovery_version": "v",
            "database_results": {
                "engine": "cockroachdb",
                "flavor": {"version": "25.2.4"},
                "connection_info": {"current_database": "app_db"},
                "analysis_results": {
                    "schema": {
                        "database_catalog": [
                            {
                                "database_name": "app_db",
                                "size_bytes": 0,
                                "read_status": "couldn't read",
                            }
                        ],
                        "table_analysis": [],
                    },
                    "config": {
                        "version_info": {"product_version": "25.2.4"},
                        "cockroach_cluster": {"node_count": 3},
                    },
                },
                "analysis_gaps": [
                    {
                        "module": "schema",
                        "type": "cockroach_unassessed",
                        "description": "sizes and tables could not be read",
                        "severity": "high",
                    }
                ],
            },
            "cloud_results": None,
        }

    def test_unread_size_is_not_quoted_as_zero_in_markdown(self, tmp_path):
        """Catches Tables: 0 / 0 B when the CockroachDB size catalog failed."""
        results = self.unread_results()
        analysis = results["database_results"]["analysis_results"]
        conn = results["database_results"]["connection_info"]
        db = results["database_results"]
        lines = _db_summary_lines_cockroach(analysis, conn, db)
        text = "\n".join(lines)
        assert "**Tables:** unavailable (see analysis gaps)" in text
        assert (
            "**Logical size (1 copy, live_bytes):** unavailable (see analysis gaps)"
            in text
        )
        assert "**Tables:** 0" not in text
        assert "0 B" not in text

        path = tmp_path / "summary.md"
        results["summary"] = generate_combined_summary(results)
        generate_summary_markdown(results, path)
        rendered = path.read_text()
        assert "**Tables:** unavailable (see analysis gaps)" in rendered
        assert "0 B" not in rendered
        summary = results["summary"]["database_summary"]
        assert summary["tables_analyzed"] is None
        assert summary["logical_size_bytes"] is None


class TestCollectionStatus:
    """The summary says whether the results hold every source the run asked for."""

    def config(self, modules, providers=(), engine="postgres"):
        from planetscale_discovery.config.config_manager import (
            DatabaseConfig,
            DiscoveryConfig,
        )

        config = DiscoveryConfig()
        config.engine = engine
        config.database = DatabaseConfig(database="postgres", username="discovery")
        config.modules = list(modules)
        for name in providers:
            getattr(config, name).enabled = True
        return config

    def database_results(self, failed=()):
        # Shapes as run_analysis() writes them: a module that raised holds
        # only its error and status.
        analysis = {
            "config": {"server_configuration": {"max_connections": "100"}},
            "schema": {"table_analysis": [{"table": "public.orders"}]},
            "performance": {"query_performance": {"top_queries": []}},
        }
        for name in failed:
            analysis[name] = {"error": "permission denied", "status": "failed"}
        return {"engine": "postgres", "analysis_results": analysis}

    def provider(self, name, errors=()):
        # Shape of a provider entry as analyze() returns it.
        return {
            "provider": name,
            "summary": {"database_instances": 2},
            "metadata": {"error_count": len(errors), "errors": list(errors)},
        }

    def error(self, message):
        return {"message": message, "analyzer": "AWSAnalyzer"}

    def statuses(self, status):
        return {s["source"]: s["status"] for s in status["sources"]}

    def test_a_database_that_returned_nothing_is_not_collected(self):
        """Catches a failed database connection reported as a complete run."""
        from planetscale_discovery.cli import collection_status

        status = collection_status(
            {"database_results": None}, self.config(["database"])
        )
        assert self.statuses(status) == {"database": "not_collected"}
        assert status["complete"] is False

    def test_a_database_whose_every_module_failed_is_not_collected(self):
        """Catches a run whose every analysis failed reported as collected."""
        from planetscale_discovery.cli import collection_status

        results = {
            "database_results": {
                "engine": "postgres",
                "analysis_results": {
                    "schema": {"error": "permission denied", "status": "failed"},
                    "config": {"error": "permission denied", "status": "failed"},
                },
            }
        }
        status = collection_status(results, self.config(["database"]))
        assert self.statuses(status) == {"database": "not_collected"}

    def test_a_database_with_some_failed_modules_is_incomplete(self):
        """Catches a failed module hidden behind the modules that worked."""
        from planetscale_discovery.cli import collection_status

        results = {"database_results": self.database_results(failed=["security"])}
        status = collection_status(results, self.config(["database"]))
        assert status["sources"] == [
            {
                "source": "database",
                "engine": "postgres",
                "status": "incomplete",
                "detail": "1 of 4 modules failed: security",
            }
        ]
        assert status["complete"] is False

    def test_a_full_database_result_is_complete(self):
        """Catches a healthy run warned about."""
        from planetscale_discovery.cli import collection_status

        results = {"database_results": self.database_results()}
        status = collection_status(results, self.config(["database"]))
        assert status == {
            "complete": True,
            "sources": [
                {"source": "database", "engine": "postgres", "status": "collected"}
            ],
        }

    def test_each_enabled_provider_gets_its_own_status(self):
        """Catches a missing provider, or one that recorded errors, reported as
        collected, and a status given to the wrong provider."""
        from planetscale_discovery.cli import collection_status

        results = {
            "cloud_results": {
                "providers": {
                    "aws": self.provider("aws"),
                    "gcp": self.provider(
                        "gcp", [self.error("Failed to analyze region us-central1")]
                    ),
                }
            }
        }
        status = collection_status(
            results, self.config(["cloud"], providers=["aws", "gcp", "neon"])
        )
        assert self.statuses(status) == {
            "aws": "collected",
            "gcp": "incomplete",
            "neon": "not_collected",
        }
        assert status["sources"][1]["detail"] == "1 error"

    def test_a_provider_entry_that_is_only_an_error_is_not_collected(self):
        """Catches an analyze() that returned its authentication failure
        counted as a provider whose data is merely incomplete."""
        from planetscale_discovery.cli import collection_status

        entry = {
            "error": "Authentication failed",
            "metadata": {"error_count": 1, "errors": [self.error("HTTP 401")]},
        }
        results = {"cloud_results": {"providers": {"heroku": entry}}}
        status = collection_status(results, self.config(["cloud"], ["heroku"]))
        assert self.statuses(status) == {"heroku": "not_collected"}

    def test_only_requested_sources_are_listed(self):
        """Catches a provider the user never enabled, or a database never asked
        for, listed in the warning."""
        from planetscale_discovery.cli import collection_status

        results = {
            "database_results": self.database_results(),
            "cloud_results": {"providers": {"neon": self.provider("neon")}},
        }
        status = collection_status(results, self.config(["cloud"], ["neon"]))
        assert [s["source"] for s in status["sources"]] == ["neon"]

    def test_a_cloud_run_that_raised_lists_every_enabled_provider(self):
        """Catches providers dropped from the warning when cloud discovery
        returned no result at all."""
        from planetscale_discovery.cli import collection_status

        status = collection_status(
            {"cloud_results": None}, self.config(["cloud"], ["aws", "render"])
        )
        assert self.statuses(status) == {
            "aws": "not_collected",
            "render": "not_collected",
        }

    def test_every_enabled_provider_is_listed_under_its_name(self, capsys):
        """Catches a provider left out of the status, so a failed run of it
        reads as complete, and a provider printed under the wrong name."""
        import dataclasses

        from planetscale_discovery.cli import (
            collection_status,
            print_collection_status,
        )
        from planetscale_discovery.config.config_manager import DiscoveryConfig

        config = DiscoveryConfig()
        config.modules = ["cloud"]
        providers = [
            f.name
            for f in dataclasses.fields(config)
            if hasattr(getattr(config, f.name), "enabled")
        ]
        for name in providers:
            getattr(config, name).enabled = True

        status = collection_status({"cloud_results": {"providers": {}}}, config)
        print_collection_status(status, results_written=True)

        assert len(status["sources"]) == len(providers)
        lines = [
            line.strip()
            for line in capsys.readouterr().out.splitlines()
            if "[NOT COLLECTED]" in line
        ]
        assert lines == [
            "[NOT COLLECTED]  AWS",
            "[NOT COLLECTED]  GCP",
            "[NOT COLLECTED]  Azure",
            "[NOT COLLECTED]  Supabase",
            "[NOT COLLECTED]  Heroku",
            "[NOT COLLECTED]  Neon",
            "[NOT COLLECTED]  Render",
            "[NOT COLLECTED]  PlanetScale",
            "[NOT COLLECTED]  Snowflake",
        ]

    def test_only_a_read_failed_warning_makes_a_provider_incomplete(self):
        """Catches a denied inventory read, recorded as a warning, reported as
        collected, and an ordinary warning raised as a failure."""
        from planetscale_discovery.cli import collection_status

        def provider(warning):
            return {
                "provider": "x",
                "summary": {"total_databases": 1},
                "metadata": {"error_count": 0, "errors": [], "warnings": [warning]},
            }

        results = {
            "cloud_results": {
                "providers": {
                    "azure": provider(
                        {
                            "message": "Insufficient permissions while listing "
                            "PostgreSQL Flexible Servers",
                            "code": "read_failed",
                        }
                    ),
                    "supabase": provider(
                        {
                            "message": "Database config endpoint not available, "
                            "using plan-based defaults"
                        }
                    ),
                }
            }
        }
        status = collection_status(
            results, self.config(["cloud"], ["azure", "supabase"])
        )
        assert status["sources"] == [
            {"source": "azure", "status": "incomplete", "detail": "1 error"},
            {"source": "supabase", "status": "collected"},
        ]


class TestCollectionStatusOutput:
    """The header says complete, incomplete, or failed, then names the sources."""

    def printed(self, capsys, status, results_written):
        from planetscale_discovery.cli import print_collection_status

        print_collection_status(status, results_written=results_written)
        return capsys.readouterr().out

    def test_a_complete_run_says_complete(self, capsys):
        """Catches a healthy run printed with a warning."""
        out = self.printed(
            capsys,
            {
                "complete": True,
                "sources": [
                    {"source": "database", "engine": "mysql", "status": "collected"}
                ],
            },
            True,
        )
        assert "DISCOVERY SUMMARY: COMPLETE" in out
        assert "[OK]             MySQL database" in out
        assert "Do not send" not in out

    def test_an_incomplete_run_says_incomplete_and_names_each_source(self, capsys):
        """Catches a missing source printed without a warning, or the wrong label."""
        out = self.printed(
            capsys,
            {
                "complete": False,
                "sources": [
                    {
                        "source": "database",
                        "engine": "postgres",
                        "status": "not_collected",
                    },
                    {"source": "aws", "status": "incomplete", "detail": "5 errors"},
                ],
            },
            True,
        )
        assert "DISCOVERY SUMMARY: INCOMPLETE" in out
        assert "[NOT COLLECTED]  PostgreSQL database" in out
        assert "[INCOMPLETE]     AWS: 5 errors" in out
        assert "Do not send these results." in out

    def test_a_run_that_wrote_no_results_says_so(self, capsys):
        """Catches the failed-run header replaced by the incomplete one."""
        out = self.printed(
            capsys,
            {
                "complete": False,
                "sources": [{"source": "neon", "status": "not_collected"}],
            },
            False,
        )
        assert "DISCOVERY FAILED: NO RESULTS FILE WRITTEN" in out
        assert "[NOT COLLECTED]  Neon" in out
        assert "Do not send" not in out

    @pytest.mark.parametrize(
        "command, expect_exit", [("database", True), ("both", False)]
    )
    def test_a_failed_database_is_reported_on_every_path(
        self, tmp_path, capsys, command, expect_exit
    ):
        """Catches a run that lost its database printing no warning, and the
        status missing from the results file."""
        import json

        from planetscale_discovery.config.config_manager import (
            DatabaseConfig,
            DiscoveryConfig,
        )

        config = DiscoveryConfig()
        config.database = DatabaseConfig(database="postgres", username="discovery")
        config.heroku.enabled = True
        manager = Mock()
        manager.load_config.return_value = config
        heroku = {
            "provider": "heroku",
            "summary": {"total_apps": 1},
            "metadata": {"error_count": 0, "errors": []},
        }
        with (
            patch("planetscale_discovery.cli.ConfigManager", return_value=manager),
            patch("planetscale_discovery.cli.setup_logging", return_value=Mock()),
            patch(
                "planetscale_discovery.cli.run_database_discovery",
                side_effect=ConnectionError("Failed to connect to PostgreSQL"),
            ),
            patch(
                "planetscale_discovery.cli.run_cloud_discovery",
                return_value={"providers": {"heroku": heroku}, "summary": {}},
            ),
            patch("sys.argv", ["cli", command, "--output-dir", str(tmp_path)]),
        ):
            if expect_exit:
                with pytest.raises(SystemExit) as exit_info:
                    main()
                assert exit_info.value.code == 1
            else:
                main()

        out = capsys.readouterr().out
        assert "[NOT COLLECTED]  PostgreSQL database" in out
        if expect_exit:
            assert "DISCOVERY FAILED: NO RESULTS FILE WRITTEN" in out
            assert list(tmp_path.glob("*.json")) == []
        else:
            assert "DISCOVERY SUMMARY: INCOMPLETE" in out
            assert "[OK]             Heroku" in out
            report = json.loads(next(tmp_path.glob("*.json")).read_text())
            assert report["summary"]["collection_status"] == {
                "complete": False,
                "sources": [
                    {
                        "source": "database",
                        "engine": "postgres",
                        "status": "not_collected",
                    },
                    {"source": "heroku", "status": "collected"},
                ],
            }

    def test_a_cloud_only_run_that_raised_reports_its_providers(self, tmp_path, capsys):
        """Catches a cloud-only run that stopped printing no warning."""
        from planetscale_discovery.config.config_manager import DiscoveryConfig

        config = DiscoveryConfig()
        config.neon.enabled = True
        manager = Mock()
        manager.load_config.return_value = config
        with (
            patch("planetscale_discovery.cli.ConfigManager", return_value=manager),
            patch("planetscale_discovery.cli.setup_logging", return_value=Mock()),
            patch(
                "planetscale_discovery.cli.run_cloud_discovery",
                side_effect=RuntimeError("cloud discovery crashed"),
            ),
            patch("sys.argv", ["cli", "cloud", "--output-dir", str(tmp_path)]),
        ):
            with pytest.raises(SystemExit) as exit_info:
                main()
        assert exit_info.value.code == 1
        out = capsys.readouterr().out
        assert "DISCOVERY FAILED: NO RESULTS FILE WRITTEN" in out
        assert "[NOT COLLECTED]  Neon" in out

    @pytest.mark.parametrize(
        "gcp_errors, level, message",
        [
            (
                [],
                "info",
                "Discovery complete: every requested source was collected",
            ),
            (
                [
                    {"message": "Failed to analyze VPC networks in us-central1"},
                    {"message": "Failed to analyze Cloud SQL instances in us-central1"},
                ],
                "warning",
                "Discovery incomplete: GCP incomplete (2 errors); Neon not collected",
            ),
        ],
    )
    def test_the_log_records_the_verdict(self, tmp_path, gcp_errors, level, message):
        """Catches a log that says a run with a missing source succeeded, or that
        lists a collected source as a problem."""
        from planetscale_discovery.config.config_manager import DiscoveryConfig

        config = DiscoveryConfig()
        config.aws.enabled = True
        config.gcp.enabled = True
        if gcp_errors:
            config.neon.enabled = True
        manager = Mock()
        manager.load_config.return_value = config
        logger = Mock()
        providers = {
            "aws": {
                "provider": "aws",
                "summary": {"database_instances": 2},
                "metadata": {"error_count": 0, "errors": []},
            },
            "gcp": {
                "provider": "gcp",
                "summary": {"cloud_sql_instances": 1},
                "metadata": {"error_count": len(gcp_errors), "errors": gcp_errors},
            },
        }
        with (
            patch("planetscale_discovery.cli.ConfigManager", return_value=manager),
            patch("planetscale_discovery.cli.setup_logging", return_value=logger),
            patch(
                "planetscale_discovery.cli.run_cloud_discovery",
                return_value={"providers": providers, "summary": {}},
            ),
            patch("sys.argv", ["cli", "cloud", "--output-dir", str(tmp_path)]),
            patch("builtins.print"),
        ):
            main()

        assert call(message) in getattr(logger, level).call_args_list
        logged = [str(c) for c in logger.info.call_args_list]
        assert not [line for line in logged if "completed successfully" in line]
