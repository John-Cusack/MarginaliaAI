"""The number a page prints is found where the file settles it, and left out elsewhere."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from research_engine.services.ingestion.printed_pages import printed_pages, printed_pages_of
from research_engine.services.scans.sequence import parse_label

if TYPE_CHECKING:
    from research_engine.services.scans.sequence import Label


def _offers(*pages: str) -> list[list[Label]]:
    """One string per page: the numbers it shows, such as ``"xii"`` or ``"3 174"``."""
    return [[label for t in page.split() if (label := parse_label(t))] for page in pages]


def _numbers(first: int, last: int) -> list[str]:
    return [str(n) for n in range(first, last + 1)]


def test_roman_front_matter_and_then_the_text() -> None:
    found = printed_pages(_offers("", "", "iii", "iv", "", "vi", *_numbers(1, 20)))

    assert found[3] == "iii"
    assert found[5] == "v"
    assert found[7] == "1"
    assert found[26] == "20"


def test_a_page_without_a_number_takes_it_from_its_neighbours() -> None:
    found = printed_pages(_offers("", *_numbers(1, 5), "", "", *_numbers(8, 12)))

    assert (found[7], found[8]) == ("6", "7")


def test_a_cover_sheet_before_an_article_has_no_number() -> None:
    offers = _offers("", "", *_numbers(194, 207))

    found = printed_pages(offers, openings={193})
    assert 1 not in found
    assert found[2] == "193"

    # Nothing says which of the two is the article's first page.
    assert min(printed_pages(offers)) == 3


def test_a_page_missing_from_the_file_does_not_shift_the_ones_before_it() -> None:
    """*Free to Choose* goes from p. 7 to p. 9."""
    found = printed_pages(_offers("", *_numbers(1, 7), *_numbers(9, 80)))

    assert found[8] == "7"
    assert found[9] == "9"


def test_the_count_an_archive_stamped_on_a_reprint_is_not_the_printed_one() -> None:
    pages = [f"{n} {n + 173}" for n in range(1, 6)]

    assert list(printed_pages(_offers("", *pages)).values()) == _numbers(174, 178)


def test_a_page_that_shows_another_number_close_by_is_left_out() -> None:
    found = printed_pages(_offers(*_numbers(1, 10), "12", *_numbers(12, 30)))

    assert 11 not in found
    assert found[12] == "12"


def test_a_contents_page_keeps_its_own_roman_number() -> None:
    found = printed_pages(_offers("", "", "iii", "iv", "ix", "vi", "vii", *_numbers(1, 20)))

    assert found[5] == "v"


@pytest.mark.parametrize(
    "pages",
    [
        [],
        ["", "", ""],
        ["12", "", "3", "", "1994", "", "7"],
        # A numbered list on a few pages of a file that shows no page numbers.
        [*[""] * 30, "4", "5", "6", *[""] * 30],
        # More pages disagree than agree.
        [*_numbers(1, 4), *["9", "31", "2", "77", "15", "50", "3", "28"]],
    ],
)
def test_weak_evidence_gives_no_numbers(pages) -> None:
    assert printed_pages(_offers(*pages)) == {}


def _pdf(path, pages) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open() as pdf:
        for number, title in pages:
            page = pdf.new_page(width=400, height=600)
            # Two pieces of text on one printed line, as journals set them.
            page.insert_text((40, 30), number)
            page.insert_text((150, 31), title)
            for row in range(12):
                page.insert_text((40, 80 + 20 * row), f"Row {row} of ordinary prose, 1832")
        pdf.save(path)


def test_numbers_are_read_from_a_pdf(tmp_path) -> None:
    path = tmp_path / "book.pdf"
    _pdf(path, [("", "Cover"), *((str(n), "A Running Title") for n in range(66, 78))])

    found = printed_pages_of(path)

    assert found == {at: str(at + 64) for at in range(2, 14)}


def test_an_unreadable_file_gives_none(tmp_path) -> None:
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7 not really")

    assert printed_pages_of(path) == {}
