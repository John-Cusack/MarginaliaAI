"""Numbering the pictures of a scanned book from what its pages print."""

from __future__ import annotations

import pytest

from research_engine.services.scans.sequence import (
    Label,
    fill,
    fit,
    missing,
    parse_label,
    ranges,
)


def offers(*tokens: str) -> list[list[Label]]:
    """One picture per argument: the numbers on it, or "" for none readable."""
    return [[label for t in page.split() if (label := parse_label(t))] for page in tokens]


def shown(result) -> list[str | None]:
    return [str(p.label) if p else None for p in result.placed]


@pytest.mark.parametrize(
    ("token", "label"),
    [
        ("66", Label("arabic", 66)),
        ("xii", Label("roman", 12)),
        ("xiv", Label("roman", 14)),
        ("xlix", Label("roman", 49)),
        # A note's number, the end of a reference, a word, a padded number.
        ("12.", None),
        ("176,", None),
        ("mix", None),
        ("iix", None),
        ("007", None),
        ("", None),
    ],
)
def test_parse_label(token, label) -> None:
    assert parse_label(token) == label


def test_roman_numbers_survive_the_round_trip() -> None:
    for value in range(1, 130):
        assert parse_label(str(Label("roman", value))) == Label("roman", value)


def test_unread_pages_are_numbered_from_their_neighbours() -> None:
    result = fit(offers("", "2", "", "4", "5", "", "7"))
    assert shown(result) == ["1", "2", "3", "4", "5", "6", "7"]
    assert [p.how for p in result.placed][:2] == ["inferred", "read"]
    assert missing(result) == ([], [])


def test_a_misread_number_does_not_move_the_page() -> None:
    result = fit(offers("10", "11", "72", "13", "14", "15"))
    assert shown(result)[2] == "12"


def test_front_matter_runs_up_to_page_one() -> None:
    result = fit(offers("", "", "iii", "iv", "", "", "", "2", "3", "4"))
    assert shown(result) == ["i", "ii", "iii", "iv", "v", "vi", "1", "2", "3", "4"]


def test_a_skipped_spread_is_named_exactly() -> None:
    """xi is followed by one unread page, then xv: it is xiv that was scanned.

    Pages are seen two at a time, xii beside xiii, so those are the pair lost.
    """
    result = fit(offers("viii", "ix", "x", "xi", "", "xv", "xvi", "xvii"))
    assert shown(result)[4] == "xiv"
    assert ranges(missing(result)[0]) == ["xii–xiii"]


def test_lost_pages_that_cannot_be_told_apart_are_only_counted() -> None:
    result = fit(offers("8", "9", "10", "11", "", "", "", "17", "18", "19"))
    lost, unclear = missing(result)
    assert lost == []
    assert [(str(gap.after), str(gap.before), n) for gap, n in unclear] == [("11", "17", 2)]


def test_extra_shots_do_not_hide_the_page_between_them() -> None:
    """81, a photo of two hands, a page whose number was not read, 83."""
    result = fit(offers("79", "80", "81", "", "", "83", "84", "85"), doubtful={3})
    assert shown(result) == ["79", "80", "81", None, "82", "83", "84", "85"]


def test_rescans_at_the_end_take_the_pages_that_are_missing() -> None:
    """One number of each rescanned spread was read; the other page follows from it."""
    pages = offers(*["1", "2", "3", "4", "5", "8", "9", "12", "13", "14", "15"], "6", "44", "", "11")
    result = fit(pages)
    lost, _ = missing(result)
    assert ranges(lost) == ["6–7", "10–11"]
    fill(result, pages, lost)
    assert shown(result)[-4:] == ["6", "7", "10", "11"]
    assert missing(result) == ([], [])


def test_end_pages_are_counted_on_only_when_no_rescan_follows() -> None:
    pages = offers("1", "2", "3", "4", "5", "6", "", "")
    result = fit(pages)
    fill(result, pages, [])
    assert shown(result)[-2:] == ["7", "8"]


def test_a_stray_pair_far_outside_the_book_is_not_believed() -> None:
    pages = offers(*(str(n) for n in range(1, 21)), "500", "501")
    assert ranges(missing(fit(pages))[0]) == []


def test_pages_before_the_first_are_missing_once_front_matter_was_seen() -> None:
    result = fit(offers("iii", "iv", "v", "vi", "5", "6", "7", "8"))
    assert ranges(missing(result)[0]) == ["1–4"]


def test_no_numbers_at_all() -> None:
    result = fit(offers("", "", ""))
    assert shown(result) == [None, None, None]
    assert missing(result) == ([], [])


def test_ranges_keep_the_two_counts_apart() -> None:
    labels = [Label("arabic", 1), Label("roman", 2), Label("roman", 1), Label("arabic", 3)]
    assert ranges(labels) == ["i–ii", "1", "3"]
