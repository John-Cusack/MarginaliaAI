"""The re-read service and its adapters, without a network, a GPU or a database."""

from __future__ import annotations

import gzip
import json
from typing import TYPE_CHECKING

import pytest

from research_engine.adapters.ocr import PageRequest, PageText, ReaderFailed
from research_engine.adapters.ocr.internet_archive import (
    DownloadRefused,
    InternetArchive,
    OtherScanReader,
    djvu_xml_pages,
    identifier_from_text,
    search_text_pages,
)
from research_engine.adapters.ocr.judges import (
    FileJudge,
    answer_index,
    crop,
    dispute_id,
    export_dispute,
    question,
)
from research_engine.adapters.ocr.tesseract import parse_tsv
from research_engine.services.ocr.align import Reading, align
from research_engine.services.ocr.consensus import ChooserRule, MajorityRule, candidates_for, decide
from research_engine.services.ocr.pages import PageSpan, locate_pages
from research_engine.services.ocr.reread import (
    PageOutcome,
    Rereader,
    edit_distance,
    pages_for_offsets,
    reader_errors,
    reread_metadata,
    splice,
)

if TYPE_CHECKING:
    from pathlib import Path

# --- adapters --------------------------------------------------------------

TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "1\t1\t0\t0\t0\t0\t0\t0\t100\t100\t-1\t\n"
    "5\t1\t1\t1\t1\t1\t10\t10\t40\t12\t96\tcinq\n"
    "5\t1\t1\t1\t1\t2\t55\t10\t40\t12\t96\tpieds\n"
    "5\t1\t1\t1\t2\t1\t10\t30\t12\t12\t90\t2\n"
    "5\t1\t2\t1\t1\t1\t10\t60\t50\t12\t91\tpouces.\n"
)


def test_tesseract_tsv_gives_text_and_boxes():
    page = parse_tsv(TSV)
    assert page.raw == "cinq pieds\n2\n\npouces."
    assert page.char_boxes is not None and len(page.char_boxes) == len(page.raw)
    assert page.char_boxes[0] == (10, 10, 50, 22)
    assert page.char_boxes[4] is None
    reading = Reading("tess", page.raw, char_boxes=page.char_boxes)
    assert reading.boxes[2] == (10, 30, 22, 42)


def test_search_text_is_cut_by_the_page_index():
    text = "page one\npage two\n"
    assert search_text_pages(text, [[0, 9, 0, 0], [9, 18, 0, 0]]) == ["page one\n", "page two\n"]


def test_djvu_xml_pages_and_entity_refusal():
    xml = (
        b'<?xml version="1.0"?><!DOCTYPE DjVuXML PUBLIC "x" "y"><DjVuXML><BODY>'
        b"<OBJECT><LINE><WORD>Il</WORD><WORD>avait</WORD></LINE><LINE><WORD>cinq</WORD></LINE></OBJECT>"
        b"<OBJECT></OBJECT></BODY></DjVuXML>"
    )
    assert djvu_xml_pages(xml) == ["Il avait\ncinq", ""]
    with pytest.raises(ValueError, match="entities"):
        djvu_xml_pages(b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')


def test_identifier_from_the_library_source_line():
    text = "Titre\nSource: Internet Archive, https://archive.org/details/mmoiresdemadam01abra (uncorrected OCR)\n"
    assert identifier_from_text(text) == "mmoiresdemadam01abra"
    assert identifier_from_text("no source here") is None


async def test_archive_works_from_its_cache_and_refuses_to_download(tmp_path: Path):
    archive = InternetArchive(tmp_path)
    item = tmp_path / "book1" / "files"
    item.mkdir(parents=True)
    meta = {
        "metadata": {"ocr": "ABBYY FineReader 11.0"},
        "files": [
            {"name": "book1_hocr_pageindex.json.gz", "format": "OCR Page Index"},
            {"name": "book1_hocr_searchtext.txt.gz", "format": "OCR Search Text"},
            {"name": "book1_page_numbers.json", "format": "Page Numbers JSON"},
        ],
    }
    (tmp_path / "book1" / "metadata.json").write_text(json.dumps(meta))
    (item / "book1_hocr_searchtext.txt.gz").write_bytes(gzip.compress(b"un\ndeux\n"))
    (item / "book1_hocr_pageindex.json.gz").write_bytes(gzip.compress(b"[[0,3,0,0],[3,8,0,0]]"))
    (item / "book1_page_numbers.json").write_text(
        json.dumps({"pages": [{"pageNumber": ""}, {"pageNumber": "2"}]})
    )
    assert await archive.page_texts("book1") == ["un\n", "deux\n"]
    assert await archive.page_labels("book1", 2) == [None, "2"]
    assert await archive.ocr_engine("book1") == "ABBYY FineReader 11.0"
    with pytest.raises(DownloadRefused):
        await archive.page_image("book1", 0)
    assert archive.missing and archive.fetched == []
    with pytest.raises(ValueError):
        archive.item_dir("../etc")


async def test_other_scan_reader_finds_the_page(tmp_path: Path):
    archive = InternetArchive(tmp_path)
    files = tmp_path / "book2" / "files"
    files.mkdir(parents=True)
    (tmp_path / "book2" / "metadata.json").write_text(
        json.dumps({"files": [{"name": "book2_djvu.txt", "format": "DjVuTXT"}]})
    )
    pages = [
        f"{n} TITRE\nLa page {w} parle de choses et d'autres, numéro {n}, assez longuement."
        for n, w in enumerate("abcde")
    ]
    (files / "book2_djvu.txt").write_text("\n".join(p.replace("choses", "chofes") for p in pages))
    reader = OtherScanReader(archive, "book2")
    text = await reader.read(PageRequest("book1", 2, pages[2], position=0.5))
    assert text.raw.startswith("2 TITRE") and "chofes" in text.raw
    with pytest.raises(ReaderFailed):
        await reader.read(
            PageRequest(
                "book1", 9, "rien de commun ici, pas un seul mot en commun du tout", position=0.5
            )
        )


def test_judge_answers_are_held_to_the_options():
    assert answer_index("B", 2) == 1
    assert answer_index(" b.", 3) == 1
    assert answer_index("C", 2) is None
    assert answer_index("NONE", 2) is None
    assert answer_index("I think it says pouces", 2) is None


async def _ctx():
    base = Reading("library", "cinq pieds 1 pouce")
    alignment = align(base, [Reading("tess", "cinq pieds 4 pouce")])
    captured = []

    class Capture:
        name = "capture"

        async def choose(self, ctx):
            captured.append(ctx)

    await decide(alignment, [Capture()], page="book:n3")
    return captured[0]


async def test_file_judge_applies_only_matching_disputes(tmp_path: Path):
    ctx = await _ctx()
    path = tmp_path / "choices.json"
    path.write_text(json.dumps({dispute_id(ctx): {"choice": "B", "by": "Claude"}, "stale": "A"}))
    picked = await FileJudge(path).pick(ctx)
    assert picked is not None and picked[0] == 1 and "Claude" in picked[1]
    path.write_text(json.dumps({dispute_id(ctx): "pieds 7"}))
    assert await FileJudge(path).pick(ctx) is None  # not a candidate: no choice
    assert "A: «1»" in question(ctx)


async def test_export_writes_crop_and_question(tmp_path: Path):
    from PIL import Image

    image = tmp_path / "page.jpg"
    Image.new("RGB", (400, 200), "white").save(image)
    ctx = await _ctx()
    ctx.image, ctx.box = str(image), (100, 50, 120, 70)
    record = export_dispute(ctx, tmp_path / "out")
    assert record["id"] == dispute_id(ctx)
    assert [c["text"] for c in record["candidates"]] == ["1", "4"]
    assert (tmp_path / "out" / f"{record['id']}.jpg").stat().st_size > 0
    assert crop(image, (0, 0, 10, 10))[:2] == b"\xff\xd8"


# --- service ---------------------------------------------------------------


class FakeArchive:
    def __init__(self, image=None):
        self.image = image

    async def page_image(self, identifier, index):
        if self.image is None:
            raise RuntimeError("no image")
        return self.image


class TextReader:
    needs_image = False

    def __init__(self, name, pages):
        self.name = name
        self.pages = pages

    async def read(self, page: PageRequest) -> PageText:
        if page.index not in self.pages:
            raise ReaderFailed("not this page")
        return PageText(raw=self.pages[page.index])


PAGE0 = "TITRE  1\nLe roi avait cinq pieds\ndeux pouces."
PAGE1 = "2  TITRE\nSa sœur était plus grande que lui."
DOC = "Titre\nSource: x\n\n" + PAGE0 + "\n\n" + PAGE1 + "\n"


async def test_rereader_reads_splices_and_marks():
    spans = locate_pages(DOC, [PAGE0, PAGE1])
    damaged = DOC.replace("deux pouces", "dcux pouces")
    spans = locate_pages(damaged, [PAGE0, PAGE1])
    assert spans[0].start is not None
    good = {0: PAGE0, 1: PAGE1}
    readers = [TextReader("a", good), TextReader("b", good), TextReader("c", {1: PAGE1})]
    rereader = Rereader(FakeArchive(), readers, [MajorityRule()])
    outcomes = [await rereader.read_page(damaged, "book", s, str(s.page + 1)) for s in spans]
    assert outcomes[0].failures == {"c": "not this page"}
    spliced = splice(damaged, outcomes)
    assert "deux pouces" in spliced.text and "dcux" not in spliced.text
    # Page 0 had three readers: the library, a and b. Two against one is not
    # the majority rule (at least three must agree): the plurality is stored,
    # marked uncertain.
    word_marks = [m for m in spliced.marks if m["char_end"] - m["char_start"] < 20]
    [mark] = word_marks
    assert spliced.text[mark["char_start"] : mark["char_end"]] == "deux"
    assert mark["kind"] == "uncertain"
    assert {c["text"] for c in mark["candidates"]} == {"dcux", "deux"}
    # Page 1: every reader agreed, so nothing is marked there.
    page1 = [p for p in spliced.pages if p["page_index"] == 1][0]
    assert page1["disputes"] == 0
    assert not [m for m in spliced.marks if m["char_start"] >= page1["char_start"]]


async def test_too_few_readers_marks_the_whole_page():
    spans = locate_pages(DOC, [PAGE0, PAGE1])
    rereader = Rereader(
        FakeArchive(), [TextReader("a", {0: PAGE0})], [MajorityRule()], min_readers=3
    )
    outcome = await rereader.read_page(DOC, "book", spans[0], "1")
    assert outcome.consensus is not None
    first = outcome.consensus.marks[0]
    assert (first.start, first.end) == (0, len(outcome.consensus.text))
    assert "only 2 readers" in first.reason


async def test_a_page_with_no_other_reader_is_skipped():
    spans = locate_pages(DOC, [PAGE0, PAGE1])
    rereader = Rereader(FakeArchive(), [TextReader("a", {})], [MajorityRule()])
    outcome = await rereader.read_page(DOC, "book", spans[0], None)
    assert outcome.consensus is None and outcome.skipped
    assert splice(DOC, [outcome]).text == DOC


async def test_readers_needing_images_fail_without_one():
    class ImageReader(TextReader):
        needs_image = True

    spans = locate_pages(DOC, [PAGE0, PAGE1])
    rereader = Rereader(FakeArchive(), [ImageReader("img", {0: PAGE0})], [MajorityRule()])
    outcome = await rereader.read_page(DOC, "book", spans[0], None)
    assert "page-image" in outcome.failures and outcome.failures["img"] == "no page image"


def test_splice_carries_earlier_marks_and_drops_those_on_reread_pages():
    text = "AAAA|BBBB|CCCC"
    from research_engine.services.ocr.consensus import Mark, PageConsensus

    outcome = PageOutcome(index=1, label=None, start=5, end=9)
    outcome.consensus = PageConsensus(
        page="p", text="BBBBBB", marks=[Mark(0, 2, "uncertain", [], "r")], readers=["x"]
    )
    previous = [
        {
            "char_start": 0,
            "char_end": 2,
            "kind": "uncertain",
            "candidates": None,
            "reason": "before",
        },
        {
            "char_start": 6,
            "char_end": 7,
            "kind": "tie_break",
            "candidates": None,
            "reason": "on the page",
        },
        {
            "char_start": 10,
            "char_end": 12,
            "kind": "uncertain",
            "candidates": None,
            "reason": "after",
        },
        {
            "char_start": 3,
            "char_end": 5,
            "kind": "gap",
            "candidates": None,
            "reason": "ends where the page starts",
        },
    ]
    spliced = splice(text, [outcome], previous_marks=previous)
    assert spliced.text == "AAAA|BBBBBB|CCCC"
    by_reason = {m["reason"]: (m["char_start"], m["char_end"]) for m in spliced.marks}
    assert by_reason["before"] == (0, 2)
    assert by_reason["after"] == (12, 14)
    assert by_reason["ends where the page starts"] == (3, 5)
    assert "on the page" not in by_reason
    assert by_reason["p: r"] == (5, 7)


def test_reread_metadata_accumulates_runs():
    first = reread_metadata(
        None,
        identifier="book",
        readers={"a": "1"},
        pages=[{"page_index": 3, "run_new": True, "char_start": 0, "char_end": 1}],
    )
    second = reread_metadata(
        first,
        identifier="book",
        readers={"a": "1"},
        pages=[*first["pages"], {"page_index": 5, "run_new": True, "char_start": 2, "char_end": 3}],
    )
    assert [r["pages"] for r in second["runs"]] == [[3], [5]]
    assert [p["page_index"] for p in second["pages"]] == [3, 5]
    assert all("run_new" not in p for p in second["pages"])


def test_pages_for_offsets():
    spans = [PageSpan(0, 0, 10), PageSpan(1, 10, 20), PageSpan(2, None, None), PageSpan(3, 30, 40)]
    assert pages_for_offsets(spans, [(5, 15)]) == [0, 1]
    assert pages_for_offsets(spans, [(10, 10)]) == [1]
    assert pages_for_offsets(spans, [(25, 26)]) == []


async def test_reader_errors_count_edits_against_the_consensus():
    base = Reading("library", "le général eu chef Turiicau")
    others = [Reading(n, "le général en chef Turreau") for n in ("a", "b", "c")]
    alignment = align(base, others)
    from research_engine.services.ocr.consensus import assemble

    consensus = assemble(alignment, await decide(alignment, [MajorityRule()]))
    errors = reader_errors(consensus)
    assert errors == {
        "library": edit_distance("eu", "en") + edit_distance("Turiicau", "Turreau"),
        "a": 0,
        "b": 0,
        "c": 0,
    }
    assert edit_distance("kitten", "sitting") == 3


async def test_chooser_rule_sees_page_and_place():
    seen = []

    class Judge:
        name = "judge"

        async def pick(self, ctx):
            seen.append(ctx)
            return 1, "saw it"

    base = Reading("library", "cinq pieds 1 pouce")
    alignment = align(base, [Reading("a", "cinq pieds 4 pouce")])
    [decision] = await decide(alignment, [ChooserRule(Judge())], page="book:n1", image="/p.jpg")
    assert decision.rule == "judge" and seen[0].page == "book:n1"
    assert [c.text for c in candidates_for(alignment, alignment.disputes[0])] == ["1", "4"]
