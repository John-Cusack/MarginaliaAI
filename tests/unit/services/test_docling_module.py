"""Tests for DoclingModule detection, chunker, and document type."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from research_engine.modules.docling_converter import DoclingModule


@pytest.fixture
def module() -> DoclingModule:
    return DoclingModule()


class TestDetect:
    """Detection confidence for various file extensions."""

    @pytest.mark.parametrize("ext", [".pdf", ".docx", ".pptx", ".xlsx"])
    async def test_high_confidence_formats(self, module: DoclingModule, ext: str) -> None:
        path = PurePosixPath(f"/tmp/test{ext}")
        confidence, reason = await module.detect(path)
        assert confidence == 0.95
        assert ext in reason

    @pytest.mark.parametrize("ext", [".html", ".htm", ".md", ".csv", ".png", ".jpg", ".tiff", ".tex"])
    async def test_medium_confidence_formats(self, module: DoclingModule, ext: str) -> None:
        path = PurePosixPath(f"/tmp/test{ext}")
        confidence, reason = await module.detect(path)
        assert confidence == 0.85
        assert ext in reason

    @pytest.mark.parametrize("ext", [".txt", ".epub", ".xml", ".json", ".odt", ".rtf"])
    async def test_unsupported_formats(self, module: DoclingModule, ext: str) -> None:
        path = PurePosixPath(f"/tmp/test{ext}")
        confidence, _reason = await module.detect(path)
        assert confidence == 0.0


class TestDefaults:
    """Default chunker and document type."""

    def test_default_chunker(self, module: DoclingModule) -> None:
        assert module.default_chunker() == "structural"

    def test_default_document_type(self, module: DoclingModule) -> None:
        assert module.default_document_type() == "generic"

    @pytest.mark.parametrize(
        ("ext", "expected"),
        [
            (".xlsx", "spreadsheet"),
            (".csv", "spreadsheet"),
            (".pptx", "presentation"),
            (".pdf", "generic"),
            (".docx", "generic"),
            (".html", "generic"),
        ],
    )
    def test_document_type_for_extension(self, module: DoclingModule, ext: str, expected: str) -> None:
        path = PurePosixPath(f"/tmp/file{ext}")
        assert module.default_document_type_for(path) == expected


class TestModuleAttributes:
    def test_id(self, module: DoclingModule) -> None:
        assert module.id == "docling"

    def test_version(self, module: DoclingModule) -> None:
        assert module.version == "2.1"

    def test_conversion_adds_identity_from_the_first_page(
        self, module: DoclingModule, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from research_engine.modules import docling_converter

        first_page = "Article title\nDOI: 10.1177/026537880001700202"
        second_page = "References\nDOI: 10.1000/cited-work"
        full_text = f"{first_page}\n\n{second_page}"
        monkeypatch.setattr(docling_converter, "_pdf_has_text", lambda _path: True)
        monkeypatch.setattr(docling_converter, "_pdf_page_count", lambda _path: 2)
        monkeypatch.setattr(
            docling_converter,
            "_get_converter",
            lambda **_kwargs: SimpleNamespace(
                convert=lambda _path: SimpleNamespace(document=object())
            ),
        )
        monkeypatch.setattr(
            docling_converter,
            "_text_and_structure",
            lambda _document: (
                full_text,
                [],
                [
                    {"char_start": 0, "page": 1},
                    {"char_start": len(first_page) + 2, "page": 2},
                ],
            ),
        )
        monkeypatch.setattr(
            docling_converter, "_pdf_metadata_author", lambda _path: None
        )

        _text, _title, metadata = module._convert(tmp_path / "article.pdf")

        assert metadata["edition_key"] == "doi:10.1177/026537880001700202"


# --- structure from the item stream -----------------------------------------


class FakeProv:
    def __init__(self, page_no: int) -> None:
        self.page_no = page_no


class FakeItem:
    """Enough of a Docling item for the builder: label, level, prov, markdown."""

    def __init__(self, text, label="text", level=None, page=None, markdown=None):
        self.text = text
        self.label = label
        self.level = level
        self.prov = [FakeProv(page)] if page else []
        self._markdown = markdown if markdown is not None else text

    def export_to_markdown(self, _doc):
        return self._markdown


class FakeDoc:
    def __init__(self, items):
        self._items = items

    def iterate_items(self):
        return ((item, 0) for item in self._items)


class TestTextAndStructure:
    """Offsets exact by construction, not recovered by a regex.

    The previous approach exported markdown and ran a heading regex back over
    it. Docling writes every heading as `##`, so that saw one level however deep
    the document went, and never saw a page number at all — PDF locators sat at
    0% across the corpus.
    """

    ITEMS = [
        FakeItem("Chapter One", label="section_header", level=1, page=3,
                 markdown="## Chapter One"),
        FakeItem("Opening prose about the campaign.", page=3),
        FakeItem("More prose, now overleaf.", page=4),
        FakeItem("A Digression", label="section_header", level=2, page=5,
                 markdown="### A Digression"),
        FakeItem("Digressive prose.", page=5),
    ]

    def _built(self):
        from research_engine.modules.docling_converter import _text_and_structure

        return _text_and_structure(FakeDoc(self.ITEMS))

    def test_every_section_slices_back_out_of_the_text(self):
        text, sections, _ = self._built()

        for section in sections:
            assert text[section["char_start"] : section["char_end"]]

    def test_sections_come_from_headings_not_from_every_item(self):
        """A section per item would make a 600-page book forty thousand nodes."""
        _, sections, _ = self._built()

        assert [s["heading"] for s in sections] == ["Chapter One", "A Digression"]

    def test_levels_come_from_the_item_not_from_counting_hashes(self):
        _, sections, _ = self._built()

        assert [s["level"] for s in sections] == [1, 2]

    def test_a_section_runs_to_the_next_heading_not_just_its_own_title(self):
        text, sections, _ = self._built()

        assert sections[0]["char_end"] == sections[1]["char_start"]
        assert sections[-1]["char_end"] == len(text)

    def test_page_boundaries_are_recorded_where_the_page_changes(self):
        text, _, pages = self._built()

        assert [p["page"] for p in pages] == [3, 4, 5]
        for boundary in pages:
            assert 0 <= boundary["char_start"] <= len(text)

    def test_a_paragraph_over_a_page_break_records_where_the_page_turns(self):
        """Docling joins it into one item with one provenance record per page.

        Reading the first record alone filed the rest under the page before,
        and a page wholly inside the paragraph was missing from the table.
        """
        from research_engine.modules.docling_converter import _text_and_structure

        parts = ["It began on six &_ ran", "across all of seven", "and ended on eight."]
        item = FakeItem(" ".join(parts), page=6,
                        markdown="- It began on six &amp;\\_ ran across all of seven "
                                 "and ended on eight.")
        for number, before in ((7, parts[0]), (8, " ".join(parts[:2]))):
            record = FakeProv(number)
            record.charspan = (len(before) + 1, 0)
            item.prov.append(record)

        text, _, pages = _text_and_structure(
            FakeDoc([item, FakeItem("More of page eight.", page=8), FakeItem("Nine.", page=9)])
        )

        assert [p["page"] for p in pages] == [6, 7, 8, 9]
        assert [text[p["char_start"] :].split()[0] for p in pages[1:]] == [
            "across", "and", "Nine.",
        ]

    def test_an_item_whose_markdown_differs_from_its_text_stays_inside_it(self):
        from research_engine.modules.docling_converter import _markdown_offset

        assert 0 <= _markdown_offset("abc def ghi", "entirely different", 8) <= 18
        assert _markdown_offset("", "x", 0) == 0

    def test_a_section_carries_the_page_it_starts_on(self):
        _, sections, _ = self._built()

        assert [s["page"] for s in sections] == [3, 5]

    def test_an_item_with_no_provenance_does_not_invent_a_page(self):
        from research_engine.modules.docling_converter import _text_and_structure

        _, _, pages = _text_and_structure(FakeDoc([FakeItem("no page here")]))

        assert pages == []


class TestJoinChunks:
    """Worker results carry offsets relative to their own page range."""

    def test_offsets_are_shifted_onto_the_whole_document(self):
        from research_engine.modules.docling_converter import _join_chunks

        first = ("AAAA", [{"char_start": 0, "char_end": 4, "heading": "A"}],
                 [{"char_start": 0, "page": 1}])
        second = ("BBBB", [{"char_start": 0, "char_end": 4, "heading": "B"}],
                  [{"char_start": 0, "page": 9}])

        text, sections, pages = _join_chunks([first, second])

        assert text == "AAAA\n\nBBBB"
        assert sections[1]["char_start"] == 6
        assert text[sections[1]["char_start"] : sections[1]["char_end"]] == "BBBB"

    def test_page_numbers_are_absolute_and_are_not_shifted(self):
        """Docling numbers pages absolutely, so only offsets move."""
        from research_engine.modules.docling_converter import _join_chunks

        _, _, pages = _join_chunks([
            ("AAAA", [], [{"char_start": 0, "page": 1}]),
            ("BBBB", [], [{"char_start": 0, "page": 9}]),
        ])

        assert [p["page"] for p in pages] == [1, 9]
        assert [p["char_start"] for p in pages] == [0, 6]

    def test_a_section_ending_at_a_chunk_edge_runs_on_into_the_next(self):
        """Otherwise the prose between two workers belongs to no section."""
        from research_engine.modules.docling_converter import _join_chunks

        _, sections, _ = _join_chunks([
            ("AAAA", [{"char_start": 0, "char_end": 4, "heading": "A"}], []),
            ("BBBB", [{"char_start": 2, "char_end": 4, "heading": "B"}], []),
        ])

        assert sections[0]["char_end"] == sections[1]["char_start"]


class TestHeadingRepair:
    """Docling's heading classifier is noisy, and two faults are repairable.

    A dedication, a copyright line and a calligrapher's credit are all set like
    headings and all detected as headings — so a passage on page 3 cited itself
    as belonging to 'Donated In Memory Of ROBERT EDWARD PATOW'. And layout
    splits one heading across lines, which arrives as two sibling items, one of
    them a fragment.
    """

    def _built(self, items):
        from research_engine.modules.docling_converter import _text_and_structure

        return _text_and_structure(FakeDoc(items))

    def test_a_heading_split_across_lines_becomes_one(self):
        """'COMMAND IN THE WESTERN' / 'THEATER' is one heading, not two."""
        items = [
            FakeItem("COMMAND IN THE WESTERN", label="section_header",
                     markdown="## COMMAND IN THE WESTERN"),
            FakeItem("THEATER", label="section_header", markdown="## THEATER"),
            FakeItem("Body text follows here at length."),
        ]

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == ["COMMAND IN THE WESTERN THEATER"]

    def test_headings_separated_by_real_text_are_not_merged(self):
        items = [
            FakeItem("First", label="section_header", markdown="## First"),
            FakeItem("Prose between them."),
            FakeItem("Second", label="section_header", markdown="## Second"),
        ]

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == ["First", "Second"]

    def test_front_matter_before_the_contents_page_is_dropped(self):
        items = [
            FakeItem("Donated In Memory Of R E PATOW", label="section_header",
                     markdown="## Donated In Memory Of R E PATOW"),
            FakeItem("Some dedication prose."),
            FakeItem("Copyright 1989", label="section_header",
                     markdown="## Copyright 1989"),
            FakeItem("All rights reserved."),
            FakeItem("1. Chapter One .... 7", label="document_index",
                     markdown="1. Chapter One .... 7"),
            FakeItem("INTRODUCTION", label="section_header",
                     markdown="## INTRODUCTION"),
            FakeItem("The real book starts here."),
        ]

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == ["INTRODUCTION"]

    def test_the_dropped_text_is_still_in_the_canonical_text(self):
        """Only the heading goes. Nothing is removed from the document."""
        items = [
            FakeItem("Copyright 1989", label="section_header",
                     markdown="## Copyright 1989"),
            FakeItem("index", label="document_index", markdown="index"),
            FakeItem("INTRODUCTION", label="section_header",
                     markdown="## INTRODUCTION"),
        ]

        text, sections, _ = self._built(items)

        assert "Copyright 1989" in text
        assert [s["heading"] for s in sections] == ["INTRODUCTION"]

    def test_a_document_with_no_contents_page_keeps_every_heading(self):
        """No signal to cut against, so nothing is cut."""
        items = [
            FakeItem("Chapter One", label="section_header", markdown="## Chapter One"),
            FakeItem("Prose."),
            FakeItem("Chapter Two", label="section_header", markdown="## Chapter Two"),
        ]

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == ["Chapter One", "Chapter Two"]

    def test_the_cut_is_the_first_contents_item_not_the_last(self):
        """A contents list runs over pages with headings interleaved; cutting at
        the last one takes real sections such as APPENDICES with it."""
        items = [
            FakeItem("Copyright", label="section_header", markdown="## Copyright"),
            FakeItem("toc page 1", label="document_index", markdown="toc page 1"),
            FakeItem("APPENDICES", label="section_header", markdown="## APPENDICES"),
            FakeItem("toc page 2", label="document_index", markdown="toc page 2"),
            FakeItem("Chapter One", label="section_header", markdown="## Chapter One"),
        ]

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == ["APPENDICES", "Chapter One"]

    BACK_OF_A_BOOK = (
        ("CHAPTER 12", "section_header", 358),
        ("Prose of the last chapter.", "text", 359),
        ("LIBERALISM AND CONSERVATISM", "section_header", 359),
        ("More prose.", "text", 360),
        ("SCRIPTURE INDEX", "section_header", 395),
        ("Genesis 1:1 .... 59", "document_index", 395),
    )

    def _back_of_a_book(self, before=()):
        return [
            FakeItem(
                text,
                label=label,
                page=page,
                markdown=f"## {text}" if label == "section_header" else text,
            )
            for text, label, page in (*before, *self.BACK_OF_A_BOOK)
        ]

    def test_an_index_in_a_later_page_range_is_not_a_contents_page(self):
        """A long book is converted in ranges, and only the first has front
        matter. The last one lost its whole final chapter's headings to the
        Scripture index behind it."""
        from research_engine.modules.docling_converter import _text_and_structure

        _, sections, _ = _text_and_structure(
            FakeDoc(self._back_of_a_book()), opens_the_book=False
        )

        assert [s["heading"] for s in sections] == [
            "CHAPTER 12",
            "LIBERALISM AND CONSERVATISM",
            "SCRIPTURE INDEX",
        ]

    def test_an_index_at_the_back_of_a_whole_book_is_not_a_contents_page(self):
        """Converted in one pass, with no contents page Docling recognised."""
        items = self._back_of_a_book(
            before=(("CHAPTER 1", "section_header", 1), ("Prose.", "text", 1))
        )

        _, sections, _ = self._built(items)

        assert [s["heading"] for s in sections] == [
            "CHAPTER 1",
            "CHAPTER 12",
            "LIBERALISM AND CONSERVATISM",
            "SCRIPTURE INDEX",
        ]

    def test_only_the_first_page_range_is_taken_to_open_the_book(self, monkeypatch):
        from research_engine.modules import docling_converter as dc

        seen = []
        result = type("Result", (), {"document": object()})
        converter = type("Converter", (), {"convert": lambda self, *a, **k: result})
        monkeypatch.setattr(dc, "_get_converter", lambda **k: converter())
        monkeypatch.setattr(
            dc,
            "_text_and_structure",
            lambda doc, *, opens_the_book: seen.append(opens_the_book) or ("", [], []),
        )

        dc._convert_page_range("book.pdf", 1, 50, ocr=False)
        dc._convert_page_range("book.pdf", 351, 400, ocr=False)

        assert seen == [True, False]


class FakeBBox:
    def __init__(self, left: float, right: float) -> None:
        self.l = left  # noqa: E741 - matches Docling's own attribute name
        self.r = right


class FakeSize:
    def __init__(self, width: float) -> None:
        self.width = width


class FakePage:
    def __init__(self, width: float) -> None:
        self.size = FakeSize(width)


class PlacedItem(FakeItem):
    """A heading with geometry, so alignment can be judged."""

    def __init__(self, text, left, right, page=1, **kw):
        super().__init__(text, label="section_header", page=page,
                         markdown=f"## {text}", **kw)
        self.prov[0].bbox = FakeBBox(left, right)


class PagedDoc(FakeDoc):
    def __init__(self, items, page_width=1886.0):
        super().__init__(items)
        self.pages = {1: FakePage(page_width)}


class TestAlignmentRepair:
    """Docling reads visual salience, so a signature looks like a heading.

    `"Yours affectionately Geo B McClellan"` arrived as a `section_header` and
    became a node, and passages beneath it cited themselves as belonging to a
    signature. Alignment is what separates the two: measured on the McClellan
    papers, every genuine heading starts between 5% and 14% across the page and
    the closing starts at 57%.
    """

    def _headings(self, items, width=1886.0):
        from research_engine.modules.docling_converter import _text_and_structure

        _, sections, _ = _text_and_structure(PagedDoc(items, width))
        return [s["heading"] for s in sections]

    def test_a_right_set_closing_is_not_a_heading(self):
        items = [
            PlacedItem("To Thomas C. English", 181, 682),
            FakeItem("The body of the letter runs on for a while."),
            PlacedItem("Yours affectionately Geo B McClellan", 1072, 1468),
        ]

        assert self._headings(items) == ["To Thomas C. English"]

    def test_a_left_aligned_heading_survives(self):
        assert self._headings([PlacedItem("To Winfield Scott", 90, 499)]) == [
            "To Winfield Scott"
        ]

    def test_a_centred_heading_survives(self):
        """A centred heading of width w starts at (W-w)/2, always left of W/2.

        So the midpoint test cannot reject centring however wide the heading.
        """
        assert self._headings([PlacedItem("COMMAND IN THE WESTERN THEATER", 257, 1483)]) == [
            "COMMAND IN THE WESTERN THEATER"
        ]

    def test_a_very_wide_centred_heading_still_survives(self):
        assert self._headings([PlacedItem("A HEADING SPANNING NEARLY THE PAGE", 40, 1840)]) == [
            "A HEADING SPANNING NEARLY THE PAGE"
        ]

    def test_a_heading_with_no_geometry_is_kept(self):
        """Falls open, not closed: a document without provenance keeps its
        headings rather than losing all of them."""
        from research_engine.modules.docling_converter import _text_and_structure

        _, sections, _ = _text_and_structure(
            FakeDoc([FakeItem("Chapter One", label="section_header",
                              markdown="## Chapter One")])
        )

        assert [s["heading"] for s in sections] == ["Chapter One"]

    def test_a_page_of_unknown_width_keeps_its_headings(self):
        assert self._headings(
            [PlacedItem("Something Right", 1500, 1800)], width=0
        ) == ["Something Right"]
