"""`search --filters` refuses what search would otherwise drop or choke on."""

from __future__ import annotations

import pytest
import typer

from research_engine.cli.search import parse_filters

pytestmark = pytest.mark.unit


def test_no_filters_is_none() -> None:
    assert parse_filters(None) is None
    assert parse_filters("") is None


def test_known_filters_parse() -> None:
    filters = parse_filters('{"date_range_start": "1806-10", "date_range_end": "1806-10-20"}')
    assert filters is not None
    assert (filters.date_range_start, filters.date_range_end) == ("1806-10", "1806-10-20")


def test_an_unknown_key_is_refused_by_name() -> None:
    """`date_range` is the MCP tool's spelling; here it used to search everything."""
    with pytest.raises(typer.BadParameter, match="unknown filter date_range;.*date_range_start"):
        parse_filters('{"date_range": {"start": "1806"}}')


def test_a_bad_date_is_a_usage_error_not_a_database_error() -> None:
    with pytest.raises(typer.BadParameter, match="date_range_start: .*'Oct 1806' is not a date"):
        parse_filters('{"date_range_start": "Oct 1806"}')


@pytest.mark.parametrize("text", ["{not json", "[1, 2]"])
def test_malformed_json_is_a_usage_error(text: str) -> None:
    with pytest.raises(typer.BadParameter):
        parse_filters(text)
