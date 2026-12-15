"""
Unit tests for the shared analyzer base classes (error detail, query probing)
"""

from unittest.mock import MagicMock

from planetscale_discovery.common.base_analyzer import DatabaseAnalyzer


class _StubAnalyzer(DatabaseAnalyzer):
    def analyze(self):
        return {}


def _analyzer(cursor=None):
    connection = MagicMock()
    if cursor is not None:
        connection.cursor.return_value = cursor
    return _StubAnalyzer(connection)


class TestAddError:
    """The exception detail is what makes an error diagnosable."""

    def test_exception_detail_is_recorded(self):
        analyzer = _analyzer()

        analyzer.add_error(
            "Query execution failed: SELECT generation_expression ...",
            Exception("Unknown column 'generation_expression' in 'field list'"),
        )

        entry = analyzer.errors[0]
        assert entry["exception"] == (
            "Unknown column 'generation_expression' in 'field list'"
        )
        assert entry["exception_type"] == "Exception"

    def test_message_without_exception_still_works(self):
        analyzer = _analyzer()

        analyzer.add_error("Something went wrong")

        assert analyzer.errors[0]["message"] == "Something went wrong"
        assert "exception" not in analyzer.errors[0]


class TestExecuteQuery:
    """execute_query swallows errors by default, and can be asked not to."""

    def test_failure_records_the_reason_and_the_statement(self):
        cursor = MagicMock()
        cursor.execute.side_effect = Exception("Unknown column 'x' in 'field list'")
        analyzer = _analyzer(cursor)

        result = analyzer.execute_query("SELECT\n    x\nFROM t")

        assert result == []
        entry = analyzer.errors[0]
        assert entry["exception"] == "Unknown column 'x' in 'field list'"
        # Whitespace collapsed so the truncated snippet stays readable
        assert "SELECT x FROM t" in entry["message"]

    def test_raise_on_error_propagates_and_records_nothing(self):
        cursor = MagicMock()
        cursor.execute.side_effect = Exception("Unknown column 'x' in 'field list'")
        analyzer = _analyzer(cursor)

        try:
            analyzer.execute_query("SELECT x FROM t", raise_on_error=True)
        except Exception as e:
            assert "Unknown column" in str(e)
        else:
            raise AssertionError("expected the query error to propagate")

        # A probe that is expected to fail must not pollute the error list
        assert analyzer.errors == []


class TestQueryFailureCode:
    """A reader tells which section failed by code and section, not by the
    message text."""

    def test_a_failed_query_records_its_code_and_section(self):
        cursor = MagicMock()
        cursor.execute.side_effect = Exception("SELECT command denied to user")
        analyzer = _analyzer(cursor)

        analyzer.execute_query(
            "SELECT trigger_name FROM information_schema.triggers",
            section="trigger_analysis",
        )

        entry = analyzer.errors[0]
        assert entry.get("code") == "query_failed"
        assert entry.get("section") == "trigger_analysis"
        assert entry["message"] == (
            "Query execution failed: "
            "SELECT trigger_name FROM information_schema.triggers"
        )

    def test_a_single_row_query_records_its_section(self):
        cursor = MagicMock()
        cursor.execute.side_effect = Exception("SELECT command denied to user")
        analyzer = _analyzer(cursor)

        assert (
            analyzer.execute_query_single(
                "SELECT COUNT(*) AS cnt FROM information_schema.partitions",
                section="technologies_detected.partitioning",
            )
            == {}
        )

        entry = analyzer.errors[0]
        assert entry.get("section") == "technologies_detected.partitioning"
        assert entry.get("code") == "query_failed"

    def test_an_error_given_no_code_or_section_has_neither_key(self):
        """Catches every error marked as a failed query."""
        analyzer = _analyzer()

        analyzer.add_error("Failed to get version info: bad version string")

        assert "code" not in analyzer.errors[0]
        assert "section" not in analyzer.errors[0]

    def test_a_warning_records_its_code_and_section(self):
        """Catches a failed query reported as a warning without its section."""
        analyzer = _analyzer()

        analyzer.add_warning(
            "SSL status unavailable: denied", section="ssl_status", code="query_failed"
        )
        analyzer.add_warning("Processlist shows 3 of 40 connected threads")

        assert [(w.get("section"), w.get("code")) for w in analyzer.warnings] == [
            ("ssl_status", "query_failed"),
            (None, None),
        ]
        assert "code" not in analyzer.warnings[1]
        assert "section" not in analyzer.warnings[1]
