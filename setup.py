#!/usr/bin/env python3
"""
PostgreSQL Environment Discovery Tool Setup

A comprehensive PostgreSQL environment discovery tool.
"""

from setuptools import setup, find_packages
import pathlib

# Read the README file
README = (pathlib.Path(__file__).parent / "README.md").read_text()

setup(
    name="planetscale-discovery-tools",
    version="2.4.0",
    description="Comprehensive database and cloud infrastructure discovery tools",
    long_description=README,
    long_description_content_type="text/markdown",
    author="PlanetScale",
    author_email="engineering@planetscale.com",
    url="https://planetscale.com",
    license="Apache-2.0",
    # Package discovery
    packages=find_packages(),
    package_dir={"planetscale_discovery": "planetscale_discovery"},
    # Dependencies
    install_requires=[
        "psycopg2-binary>=2.9.11",
        "pyyaml>=6.0.3",
        "sqlparse>=0.5.0",
    ],
    # Optional dependencies
    extras_require={
        "postgres": [
            "psycopg2-binary>=2.9",
        ],
        "mysql": [
            "PyMySQL>=1.2.0",
        ],
        "aws": [
            "boto3>=1.42.52",
            "botocore>=1.42.52",
        ],
        "gcp": [
            "google-cloud-resource-manager>=1.16.0",
            "google-cloud-compute>=1.43.0",
            "google-cloud-monitoring>=2.29.1",
            "google-cloud-alloydb>=0.7.0",
            "google-auth>=2.48.0",
            "google-api-python-client>=2.190.0",
        ],
        "azure": [
            "azure-identity>=1.25.3",
            "azure-mgmt-postgresqlflexibleservers>=1.1.0,<2",
            "azure-mgmt-mysqlflexibleservers>=1.0.0,<2",
            "azure-mgmt-network>=32.0.0",
        ],
        "supabase": [
            "requests>=2.32.5",
        ],
        "heroku": [
            "requests>=2.32.5",
        ],
        "neon": [
            "requests>=2.32.5",
        ],
        "render": [
            "requests>=2.32.5",
        ],
        "planetscale": [
            "requests>=2.32.5",
        ],
        "snowflake": [
            "snowflake-connector-python>=3.12.0",
            "cryptography>=42.0.0",
        ],
        "workload": [
            "pglast>=7,<9",
        ],
        "all": [
            "PyMySQL>=1.2.0",
            "pglast>=7,<9",
            "boto3>=1.42.52",
            "botocore>=1.42.52",
            "google-cloud-resource-manager>=1.16.0",
            "google-cloud-compute>=1.43.0",
            "google-cloud-monitoring>=2.29.1",
            "google-cloud-alloydb>=0.7.0",
            "google-auth>=2.48.0",
            "google-api-python-client>=2.190.0",
            "azure-identity>=1.25.3",
            "azure-mgmt-postgresqlflexibleservers>=1.1.0,<2",
            "azure-mgmt-mysqlflexibleservers>=1.0.0,<2",
            "azure-mgmt-network>=32.0.0",
            "requests>=2.32.5",
            "snowflake-connector-python>=3.12.0",
            "cryptography>=42.0.0",
        ],
    },
    # Entry points for command-line scripts
    entry_points={
        "console_scripts": [
            "ps-discovery=planetscale_discovery.cli:main",
        ],
    },
    # Python version requirement
    python_requires=">=3.10",
    # Classification
    classifiers=[
        "Development Status :: 5 - Production/Stable",
        "Intended Audience :: System Administrators",
        "Topic :: Database",
        "Topic :: System :: Systems Administration",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Programming Language :: Python :: 3.14",
    ],
    # Additional metadata
    keywords="postgresql mysql database discovery cloud aws gcp azure supabase heroku neon render planetscale snowflake",
    project_urls={
        "Documentation": "https://docs.planetscale.com",
        "Source": "https://github.com/planetscale/pg-discovery-tool",
    },
)
