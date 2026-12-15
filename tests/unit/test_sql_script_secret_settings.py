"""Secret settings in the standalone SQL script's configuration report.

CI runs no PostgreSQL server, so these tests read the script's text and assert
the literal SQL that masks a secret.
"""

import re
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[2] / "sql_discovery" / "planetscale_discovery.sql"
)

KEY_CONFIGURATION = "Key Configuration Settings (Modified from defaults)"


def _section(title: str) -> str:
    """The SQL under one report title, comments left out, on one line."""
    heading = re.compile(r"^\\q?echo '--- (.+) ---'$")
    sql = []
    inside = False
    for line in SCRIPT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        match = heading.match(line)
        if match:
            inside = match.group(1) == title
        elif inside and not line.startswith("\\"):
            sql.append(line.split("--", 1)[0])
    return " ".join(" ".join(sql).split())


def test_key_configuration_settings_mask_a_secret_setting():
    """Catches the non-default settings printing a standby's primary_conninfo,
    or a password, passphrase, secret, key or token setting, in plain text."""
    select = _section(KEY_CONFIGURATION).split(" FROM pg_settings", 1)[0]

    assert select == (
        "SELECT name, CASE WHEN vartype = 'string'"
        " AND name ~* '(password|passphrase|secret|key|token|conninfo)'"
        " AND setting <> '' THEN '[masked]' ELSE setting END AS setting,"
        " unit, category, source, context"
    )
