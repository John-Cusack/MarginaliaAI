"""A passage is cited to the page it is on, not the page its section starts on.

The defect: *The Early Church on Killing* has a chapter that starts on page 150
and runs to 207. Docling found one heading in it, the chunker cut it into ninety
passages, and every one of them was labelled page 150. The quote was right, the
span was right, and the page was wrong by up to 57.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from research_engine.services.ingestion.page_tables import realign, with_labels
from research_engine.services.ingestion.pipeline import run_chunking
from research_engine.services.text.pages import PageTable, cite_own_pages
from research_engine.services.verification import QuoteVerifier

from .test_quote_verification import FakePassages, FakeTexts

DOC = uuid.uuid4()


def _book(pages: int = 20, first_page: int = 150) -> tuple[str, dict]:
    """One long chapter under one heading, with a sentence naming each page."""
    text, table = "## Afterword\n\n", []
    for number in range(first_page, first_page + pages):
        table.append({"char_start": len(text) if table else 0, "page": number})
        text += f"This sentence is printed on page {number}. " + (
            f"Some further words of ordinary prose follow on {number}. " * 25
        ) + "\n\n"
    text = text.rstrip()
    sections = [
        {
            "char_start": 0,
            "char_end": len(text),
            "heading": "Afterword",
            "level": 1,
            "page": first_page,
        }
    ]
    return text, {"sections": sections, "pages": table}


def _true_page(metadata: dict, offset: int) -> int:
    return [b["page"] for b in metadata["pages"] if b["char_start"] <= offset][-1]


class TestChunking:
    @pytest.mark.parametrize("backend", ["python", "default"])
    async def test_every_piece_of_a_long_section_names_its_own_page(
        self, backend, monkeypatch
    ):
        if backend == "python":
            from research_engine import _rust

            monkeypatch.setattr(_rust, "rust_chunk", lambda: None)
        text, metadata = _book()

        drafts = await run_chunking(text, "structural", metadata)

        assert len(drafts) > 10
        assert len({draft.locator["page"] for draft in drafts}) > 8
        for draft in drafts:
            assert draft.locator["page"] == _true_page(metadata, draft.char_start)
            last = _true_page(metadata, draft.char_end - 1)
            assert draft.locator.get("page_end", draft.locator["page"]) == last

    async def test_the_heading_and_part_numbers_survive(self):
        text, metadata = _book()

        drafts = await run_chunking(text, "structural", metadata)

        assert all(draft.locator["heading"] == "Afterword" for draft in drafts)
        assert [d.locator["section_part"] for d in drafts] == list(
            range(1, len(drafts) + 1)
        )

    async def test_a_book_with_no_headings_is_paged_too(self):
        """Demoted to prose windows, it used to get no page at all."""
        text, metadata = _book()

        drafts = await run_chunking(text, "structural", {"pages": metadata["pages"]})

        assert {draft.chunker for draft in drafts} == {"prose_window"}
        for draft in drafts:
            assert draft.locator["page"] == _true_page(metadata, draft.char_start)

    async def test_a_source_without_pages_gets_none(self):
        text, metadata = _book()
        sections = [{**metadata["sections"][0], "page": None}]

        drafts = await run_chunking(text, "structural", {"sections": sections})

        assert all("page" not in draft.locator for draft in drafts)


class TestPageTable:
    TABLE = PageTable([(0, 1), (100, 2), (200, 4)])

    @pytest.mark.parametrize(
        ("offset", "page"), [(0, 1), (99, 1), (100, 2), (199, 2), (200, 4), (9999, 4)]
    )
    def test_a_page_starts_exactly_at_its_boundary(self, offset, page):
        assert self.TABLE.page_at(offset) == page

    def test_a_span_ending_at_a_boundary_does_not_reach_the_next_page(self):
        assert self.TABLE.page_range(50, 100) == (1, 1)
        assert self.TABLE.page_range(50, 101) == (1, 2)

    def test_text_before_the_first_recorded_page_has_no_page(self):
        table = PageTable([(10, 3)])

        assert table.page_at(9) is None
        assert table.locate({"heading": "Cover"}, 0, 5) == {"heading": "Cover"}

    def test_a_range_never_runs_backwards(self):
        """Reading order can put a figure's page after the page that follows it."""
        table = PageTable([(0, 5), (100, 6), (150, 5)])

        assert table.page_range(100, 160) == (6, 6)

    def test_a_stale_end_page_is_dropped(self):
        assert self.TABLE.locate({"page": 1, "page_end": 9}, 0, 50) == {"page": 1}

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            {},
            {"pages": 216},
            {"pages": []},
            {"pages": ["1", "2"]},
            {"pages": [{"char_start": 0, "page": 1}, {"char_start": 9, "page": None}]},
            {"pages": [{"char_start": True, "page": 1}]},
        ],
    )
    def test_what_is_not_a_table_is_not_read_as_one(self, metadata):
        assert PageTable.from_metadata(metadata) is None
        assert cite_own_pages([], metadata) == []


class TestQuotes:
    @staticmethod
    def _verifier(
        metadata: dict | None, text: str | None = None
    ) -> tuple[str, QuoteVerifier]:
        own_text, book = _book()
        text = text or own_text

        class Documents:
            async def get(self, document_id):
                return SimpleNamespace(
                    title="Sourcebook", metadata=book if metadata is None else metadata
                )

        raw = {DOC: text}
        return text, QuoteVerifier(
            FakeTexts(raw), FakePassages(raw, width=5000), Documents()
        )

    async def test_a_quote_names_its_own_page_inside_a_passage_that_starts_earlier(self):
        _, verifier = self._verifier(None)

        result = await verifier.verify("This sentence is printed on page 157.")

        assert (result.location.page, result.location.page_end) == (157, None)
        # The fake's passage label, which is what used to be cited.
        assert result.location.locators[0]["page"] != 157

    async def test_a_quote_over_a_page_break_names_both_pages(self):
        text, verifier = self._verifier(None)
        at = text.index("This sentence is printed on page 153.")

        result = await verifier.verify(text[at - 40 : at + 30])

        assert (result.location.page, result.location.page_end) == (152, 153)

    async def test_a_source_without_pages_says_so(self):
        _, verifier = self._verifier({})

        result = await verifier.verify("This sentence is printed on page 157.")

        assert (result.location.page, result.location.page_end) == (None, None)


class TestRealign:
    """Page breaks inside a joined paragraph, found by asking the PDF."""

    @staticmethod
    def _printed(number: int, words: int = 60) -> str:
        return " ".join(f"p{number}w{i}" for i in range(words))

    def _joined(self) -> tuple[str, list[str], dict[int, int]]:
        """Pages 1-4, of which 2-3 are one paragraph with page 1's last line."""
        pages = [self._printed(n) for n in range(1, 5)]
        text = f"{pages[0]} {pages[1]} {pages[2]}\n\n{pages[3]}"
        return text, pages, {n: text.index(f"p{n}w0 ") for n in range(1, 5)}

    def test_missing_pages_are_put_back_at_their_first_word(self):
        text, printed, at = self._joined()
        stored = [{"char_start": 0, "page": 1}, {"char_start": at[4], "page": 4}]

        assert realign(text, stored, printed) == [
            {"char_start": at[n], "page": n} for n in range(1, 5)
        ]

    def test_a_break_recorded_late_is_moved_to_where_the_page_turns(self):
        text, printed, at = self._joined()
        late = text.index("p2w40 ")
        stored = [
            {"char_start": 0, "page": 1},
            {"char_start": late, "page": 2},
            {"char_start": at[3], "page": 3},
            {"char_start": at[4], "page": 4},
        ]

        assert realign(text, stored, printed)[1] == {"char_start": at[2], "page": 2}

    def test_a_correct_table_is_returned_unchanged(self):
        text, printed, at = self._joined()
        stored = [{"char_start": at[n], "page": n} for n in range(1, 5)]

        assert realign(text, stored, printed) == stored

    def test_a_running_header_is_not_evidence(self):
        """The same words on every page say nothing about which page this is."""
        header = "The Collected Works of Hugh Nibley Volume Three Part One "
        text, printed, at = self._joined()
        stored = [{"char_start": at[n], "page": n} for n in range(1, 5)]

        assert realign(header + text, [
            {"char_start": b["char_start"] and b["char_start"] + len(header), "page": b["page"]}
            for b in stored
        ], [header + page for page in printed])[0] == {"char_start": 0, "page": 1}

    def test_a_stray_line_from_a_later_page_does_not_turn_the_page(self):
        text, printed, at = self._joined()
        stray = " ".join(f"p4w{i}" for i in range(20, 30))
        first, rest = text[: at[2]], text[at[2] :].replace(stray, "")
        moved = f"{first}{stray}\n\n{rest}"
        stored = [
            {"char_start": 0, "page": 1},
            *({"char_start": moved.index(f"p{n}w0 "), "page": n} for n in (2, 3, 4)),
        ]

        assert realign(moved, stored, printed) == stored

    def test_a_pdf_with_other_words_changes_nothing(self):
        text, _, _ = self._joined()
        stored = [{"char_start": 0, "page": 1}]

        assert realign(text, stored, ["something else entirely " * 20] * 4) == stored


class TestPrintedNumbers:
    """`page` counts the pages of the file; `page_label` is what the book prints."""

    @staticmethod
    def _labelled() -> tuple[str, dict]:
        text, metadata = _book(first_page=92)
        return text, {
            **metadata,
            "pages": with_labels(metadata["pages"], {n: str(n - 26) for n in range(92, 111)}),
        }

    async def test_passages_carry_both_numbers(self):
        text, metadata = self._labelled()

        drafts = await run_chunking(text, "structural", metadata)

        for draft in drafts:
            page = draft.locator["page"]
            assert draft.locator.get("page_label") == (str(page - 26) if page < 111 else None)
            if "page_label_end" in draft.locator:
                assert int(draft.locator["page_label_end"]) == draft.locator["page_end"] - 26

    async def test_a_quotation_is_given_the_number_in_the_book(self):
        text, metadata = self._labelled()
        quote = "This sentence is printed on page 101."
        _, verifier = TestQuotes._verifier(metadata, text)

        result = await verifier.verify(quote, DOC)

        assert result.location.page == 101
        assert result.location.page_label == "75"

    def test_a_label_goes_when_the_page_it_was_for_does(self):
        table = PageTable([(0, 1), (100, 2)], {1: "xii"})
        before = {"page": 1, "page_label": "xii", "page_label_end": "xiii", "heading": "H"}

        assert table.locate(before, 120, 130) == {"page": 2, "heading": "H"}

    def test_numbers_survive_a_repair_of_the_page_breaks(self):
        text = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu"
        pages = [{"char_start": 0, "page": 1, "label": "ix"}]

        assert realign(text, pages, [text])[0]["label"] == "ix"
