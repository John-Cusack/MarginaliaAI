"""The re-read service and its adapters, without a network, a GPU or a database."""

from __future__ import annotations

import gzip
import json
import sys
from typing import TYPE_CHECKING

import pytest

from research_engine.adapters.ocr import PageRequest, PageText, ReaderFailed
from research_engine.adapters.ocr.internet_archive import (
    DownloadRefused,
    InternetArchive,
    Leaf,
    OtherScanReader,
    djvu_xml_leaves,
    djvu_xml_pages,
    identifier_from_text,
    leaf_map,
    page_numbers_shown,
    scandata_shown,
    search_text_pages,
    zip_leaves,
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
from research_engine.services.ocr.consensus import (
    Choice,
    ChooserRule,
    MajorityRule,
    candidates_for,
    decide,
)
from research_engine.services.ocr.pages import PageSpan, locate_pages
from research_engine.services.ocr.reread import (
    PageOutcome,
    Rereader,
    agreement,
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


def test_tesseract_asks_for_tsv_without_a_config_file(tmp_path: Path):
    from research_engine.adapters.ocr.tesseract import TesseractReader

    command = TesseractReader(tessdata_dir=tmp_path).command(tmp_path / "p.jpg")
    assert command[:3] == ["tesseract", "--tessdata-dir", str(tmp_path)]
    assert "tsv" not in command and "tessedit_create_tsv=1" in command


def test_leaves_join_text_pages_to_page_images():
    # Leaves 22 and 23 (a foldout) are hidden, so images after them shift by three.
    shown = [(leaf, str(leaf - 10)) for leaf in range(1, 30) if leaf not in (22, 23)]
    leaves = leaf_map(list(range(30)), shown)
    assert leaves[0] == Leaf(leaf=0, image=None, label=None)
    assert leaves[21] == Leaf(leaf=21, image=20, label="11")
    assert leaves[22].image is None and leaves[24] == Leaf(leaf=24, image=21, label="14")
    # With nothing to say which leaves are shown, text page N is image N.
    assert [leaf.image for leaf in leaf_map([None, None], None)] == [0, 1]
    assert page_numbers_shown({"pages": [{"leafNum": 3, "pageNumber": "1"}]}) == [(3, "1")]
    assert page_numbers_shown({"pages": [{"pageNumber": "1"}]}) is None


async def test_hocr_pages_take_their_leaves_from_the_jp2_zip(tmp_path: Path):
    listing = (
        '<a href="//x/view_archive.php?archive=/b/bk_jp2.zip&file=bk_jp2%2Fbk_0001.jp2">bk_jp2/bk_0001.jp2</a>'
        "<td>bk_jp2/bk_0002.jp2</td><td>bk_jp2/bk_0004.jp2</td>"
    )
    assert zip_leaves(listing) == [1, 2, 4]
    archive = InternetArchive(tmp_path)
    files = tmp_path / "bk" / "files"
    files.mkdir(parents=True)
    meta = {
        "files": [
            {"name": "bk_hocr_pageindex.json.gz", "format": "OCR Page Index"},
            {"name": "bk_hocr_searchtext.txt.gz", "format": "OCR Search Text"},
            {"name": "bk_jp2.zip", "format": "Single Page Processed JP2 ZIP"},
            {"name": "bk_page_numbers.json", "format": "Page Numbers JSON"},
        ]
    }
    (tmp_path / "bk" / "metadata.json").write_text(json.dumps(meta))
    (files / "bk_hocr_searchtext.txt.gz").write_bytes(gzip.compress(b"a\nb\nc\n"))
    (files / "bk_hocr_pageindex.json.gz").write_bytes(
        gzip.compress(b"[[0,2,0,0],[2,4,0,0],[4,6,0,0]]")
    )
    (files / "bk_jp2.zip.listing.html").write_text(listing)
    # Leaf 3 was never imaged; leaves 1, 2 and 4 are shown as images 0, 1, 2.
    (files / "bk_page_numbers.json").write_text(
        json.dumps({"pages": [{"leafNum": n, "pageNumber": str(n)} for n in (1, 2, 4)]})
    )
    await archive.page_texts("bk")
    assert [(leaf.leaf, leaf.image) for leaf in await archive.leaves("bk")] == [
        (1, 0),
        (2, 1),
        (4, 2),
    ]
    # Without the listing (and no download allowed), leaves count from 0.
    (files / "bk_jp2.zip.listing.html").unlink()
    fresh = InternetArchive(tmp_path)
    await fresh.page_texts("bk")
    assert [leaf.leaf for leaf in await fresh.leaves("bk")] == [0, 1, 2]


def test_scandata_and_djvu_name_their_leaves():
    scandata = b"""<book><pageData>
      <page leafNum="0"><pageType>Color Card</pageType><addToAccessFormats>false</addToAccessFormats></page>
      <page leafNum="1"><pageType>Cover</pageType><addToAccessFormats>true</addToAccessFormats></page>
      <page leafNum="2"><pageType>Normal</pageType><pageNumber>7</pageNumber></page>
    </pageData></book>"""
    assert scandata_shown(scandata) == [(1, None), (2, "7")]
    djvu = (
        b'<DjVuXML><BODY><OBJECT usemap="bk_0003.djvu"><LINE><WORD>a</WORD></LINE></OBJECT>'
        b'<OBJECT usemap="odd"></OBJECT></BODY></DjVuXML>'
    )
    assert djvu_xml_leaves(djvu) == [3, None]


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
    (item / "book1_hocr_searchtext.txt.gz").write_bytes(gzip.compress(b"\nun\ndeux\n"))
    (item / "book1_hocr_pageindex.json.gz").write_bytes(
        gzip.compress(b"[[0,0,0,0],[1,4,0,0],[4,9,0,0]]")
    )
    # Leaf 0, the cover, is not among the page images: text page 2 is image n1.
    (item / "book1_page_numbers.json").write_text(
        json.dumps({"pages": [{"leafNum": 1, "pageNumber": ""}, {"leafNum": 2, "pageNumber": "2"}]})
    )
    assert await archive.page_texts("book1") == ["", "un\n", "deux\n"]
    assert await archive.page_labels("book1") == [None, None, "2"]
    assert [leaf.image for leaf in await archive.leaves("book1")] == [None, 0, 1]
    assert await archive.ocr_engine("book1") == "ABBYY FineReader 11.0"
    with pytest.raises(ReaderFailed, match="not among its page images"):
        await archive.page_image("book1", 0)
    with pytest.raises(DownloadRefused):
        await archive.page_image("book1", 2)
    assert archive.missing and archive.fetched == []
    cached = tmp_path / "book1" / "pages" / "n0001.jpg"
    cached.parent.mkdir()
    cached.write_bytes(b"jpeg")
    assert await archive.page_image("book1", 2) == cached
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
    with pytest.raises(ReaderFailed, match="no base text"):
        await reader.read(PageRequest("book1", 2, pages[2]))
    document = "\n".join(pages)
    start = document.index(pages[2])
    page = PageRequest("book1", 2, pages[2], document=document, span=(start, start + len(pages[2])))
    text = await reader.read(page)
    assert text.raw.startswith("2 TITRE") and "chofes" in text.raw
    with pytest.raises(ReaderFailed, match="page not found"):
        other = document + "\nrien de commun ici, pas un seul mot en commun du tout, rien"
        tail = other.index("rien de commun")
        await reader.read(PageRequest("book1", 9, "", document=other, span=(tail, len(other))))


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


async def test_an_adjudication_settles_a_dispute_of_any_length(tmp_path: Path):
    from research_engine.cli.reread import _build_rules

    long = (
        "la géographie et explique assez bien l'anglais. .\\ fini sa seconde. "
        "M. de Guerin de Turiicau (Charlcs-Thomas-Picrre-Antoine), né le 7 juillet 1772."
    )
    right = long.replace(".\\ fini", "A fini").replace("Turiicau", "Tarneau")
    right = right.replace("Charlcs", "Charles").replace("Picrre", "Pierre")
    alignment = align(Reading("library", long), [Reading("tess", right), Reading("kraken", "")])
    ids = []

    class Ids:
        name = "ids"

        async def choose(self, ctx):
            ids.append(dispute_id(ctx))

    await decide(alignment, [Ids()], page="book:n399")
    [long_id] = ids
    path = tmp_path / "adjudications.json"
    path.write_text(json.dumps({long_id: {"choice": right, "by": "Claude"}}))
    options = {
        "vocabulary": [],
        "adjudications": path,
        "vlm": None,
        "claude": False,
        "export_disputes": None,
        "judge_only_chosen": False,
    }
    rules, _ = _build_rules(options, long, None)
    [decision] = await decide(alignment, rules, page="book:n399")
    assert max(len(c.key) for c in decision.candidates) > 80
    assert decision.rule == "adjudicator" and decision.kind == "tie_break"
    assert decision.candidates[decision.chosen].text == right


def test_adjudications_come_before_every_other_rule(tmp_path: Path):
    from research_engine.cli.reread import _build_rules

    path = tmp_path / "adjudications.json"
    path.write_text("{}")
    options = {
        "vocabulary": [],
        "adjudications": path,
        "vlm": None,
        "claude": False,
        "export_disputes": None,
        "judge_only_chosen": False,
    }
    rules, _ = _build_rules(options, "text", None)
    assert [r.name for r in rules] == ["adjudicator", "majority", "vocabulary"]


async def test_an_adjudicator_who_finds_no_reading_right_leaves_it_uncertain(tmp_path: Path):
    base = Reading("library", "cinq pieds 1 pouce")
    # Kraken read nothing here: an empty choice must not pick its empty reading.
    alignment = align(
        base, [Reading("tess", "cinq pieds 4 pouce"), Reading("kraken", "cinq pieds pouce")]
    )
    asked = []

    class Later:
        name = "later"

        async def choose(self, ctx):
            asked.append(ctx)
            return Choice(1, "later", "picked")

    ids = []

    class Ids:
        name = "ids"

        async def choose(self, ctx):
            ids.append(dispute_id(ctx))

    await decide(alignment, [Ids()], page="book:n3")
    path = tmp_path / "choices.json"
    path.write_text(json.dumps({ids[0]: {"choice": "", "by": "Claude", "note": "the page has 3"}}))
    rules = [ChooserRule(FileJudge(path), structural_too=True), Later()]
    [decision] = await decide(alignment, rules, page="book:n3")
    assert decision.kind == "uncertain" and decision.rule == "adjudicator" and not asked
    assert "no reading is right (the page has 3)" in decision.reason
    assert decision.candidates[decision.chosen].text == "1"  # the library's reading, kept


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


async def test_a_page_read_from_the_wrong_image_is_found_nearby(tmp_path: Path):
    images = {n: tmp_path / f"n{n}.jpg" for n in range(6)}
    for n, path in images.items():
        path.write_bytes(f"image {n}".encode())

    class Archive:
        async def page_image(self, identifier, index):
            return images[2]  # the leaf data says image 2

        async def image_index(self, identifier, index):
            return 2

        async def image_at(self, identifier, image):
            return images[image]

    class ImageReader:
        needs_image = True

        def __init__(self, name):
            self.name = name

        async def read(self, page):
            # Image 3 holds the page; every other image holds some other text.
            return PageText(raw=LONG if page.image == images[3] else OTHER)

    doc = "Titre\n\n" + LONG + "\n"
    [span] = locate_pages(doc, [LONG])
    rereader = Rereader(Archive(), [ImageReader("t"), ImageReader("k")], [MajorityRule()])
    outcome = await rereader.read_page(doc, "book", span, None)
    assert outcome.image_shift == 1 and outcome.image == str(images[3])
    assert outcome.failures == {} and outcome.consensus.readers == ["library", "t", "k"]


LONG = (
    "L'Empereur passa la revue de la garde dans la cour des Tuileries, puis il monta "
    "à cheval et suivit le quai jusqu'au pont, où l'attendaient les maréchaux et "
    "les aides de camp de service, avec les officiers de la maison."
)
OTHER = (
    "Le lendemain on apprit que l'armée autrichienne avait passé l'Inn et que les "
    "Bavarois se retiraient sur Munich sans livrer bataille, ce qui changeait tout "
    "le plan de la campagne arrêté au conseil de la veille."
)


async def test_a_reader_of_another_page_is_dropped():
    assert agreement(Reading("a", LONG), Reading("b", LONG.replace("garde", "gardc"))) > 0.9
    assert agreement(Reading("a", LONG), Reading("b", OTHER)) < 0.4
    doc = "Titre\n\n" + LONG + "\n"
    [span] = locate_pages(doc, [LONG])
    readers = [TextReader("good", {0: LONG}), TextReader("lost", {0: OTHER})]
    outcome = await Rereader(FakeArchive(), readers, [MajorityRule()]).read_page(
        doc, "book", span, None
    )
    assert "another page" in outcome.failures["lost"]
    assert outcome.consensus is not None and outcome.consensus.readers == ["library", "good"]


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


async def test_page_judges_leave_structural_disputes_alone():
    from research_engine.services.ocr.consensus import Candidate, structural

    def cands(*keys):
        return [Candidate(key=k, text=k, readers=["r"]) for k in keys]

    assert structural(cands("Bonaparte.", ""))
    assert structural(cands("7289", "BOXAPARTE.7289"))
    assert not structural(cands("quelle", "qu'elle"))
    assert not structural(cands('1"', "17"))

    class Judge:
        name = "judge"
        calls = 0

        async def pick(self, ctx):
            Judge.calls += 1
            return 0, "looked"

    base = Reading("library", "Archives de l'Empire. Bonaparte. 7289. Au citoyen")
    alignment = align(base, [Reading("k", "Archives de l'Empire. 7289. Au citoyen")])
    [decision] = await decide(alignment, [ChooserRule(Judge())], image="/p.jpg")
    assert decision.kind == "uncertain" and Judge.calls == 0
    [decision] = await decide(alignment, [ChooserRule(Judge(), structural_too=True)])
    assert decision.kind == "tie_break" and Judge.calls == 1


async def test_a_judge_that_may_not_overrule_only_breaks_ties():
    class Lone:
        name = "vlm"

        async def pick(self, ctx):
            return [c.text for c in ctx.candidates].index("quelle"), "looked"

    base = Reading("library", "Croyez-vous quelle nous mènera")
    others = [Reading(r, "Croyez-vous qu'elle nous mènera") for r in ("a", "b")]
    rule = ChooserRule(Lone(), may_overrule=False)
    [decision] = await decide(align(base, others), [rule], image="/p.jpg")
    assert decision.kind == "uncertain" and rule.overruled == 1
    assert decision.candidates[decision.chosen].text == "qu'elle"
    # Out of focus, it is not asked at all.
    [decision] = await decide(
        align(base, others[:1]),
        [ChooserRule(Lone(), focus_only=True)],
        image="/p.jpg",
        focus=[(0, 5)],
    )
    assert decision.kind == "uncertain"
    # Against one other reader it is a tie, which it may break.
    [decision] = await decide(align(base, others[:1]), [rule], image="/p.jpg")
    assert decision.kind == "tie_break" and decision.candidates[decision.chosen].text == "quelle"


async def test_vision_judge_counts_only_an_answer_given_twice(tmp_path: Path):
    from PIL import Image

    from research_engine.adapters.ocr.judges import OllamaJudge
    from research_engine.services.ocr.consensus import Candidate, DisputeContext

    image = tmp_path / "p.jpg"
    Image.new("RGB", (200, 200), "white").save(image)

    class Biased(OllamaJudge):
        async def _ask(self, ctx, image):
            return 1  # always the second option

    class Reader(OllamaJudge):
        async def _ask(self, ctx, image):
            return [c.text for c in ctx.candidates].index("17")

    ctx = DisputeContext(
        page="p",
        dispute=None,
        candidates=[Candidate('1"', '1"', ["library"]), Candidate("17", "17", ["a", "b"])],
        left="le",
        right="brumaire",
        image=str(image),
        box=(10, 10, 50, 30),
    )
    biased = Biased()
    assert await biased.pick(ctx) is None and biased.inconsistent == 1
    index, reason = await Reader().pick(ctx)
    assert index == 1 and "twice" in reason


# --- reading cache and batch reading ---------------------------------------


FAKE_KRAKEN = """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
if args == ["--version"]:
    print("kraken, version 0.0")
    sys.exit(0)
pairs = []
while "-i" in args:
    at = args.index("-i")
    pairs.append((args[at + 1], args[at + 2]))
    del args[at : at + 3]
open(sys.argv[0] + ".runs", "a").write(str(len(pairs)) + "\\n")
for image, output in pairs:
    if "unreadable" not in image:
        open(output, "w").write("texte de " + image.rsplit("/", 1)[-1] + "\\n")
"""


def _fake_kraken(tmp_path: Path) -> Path:
    exe = tmp_path / "kraken"
    exe.write_text(FAKE_KRAKEN)
    exe.chmod(0o755)
    return exe


@pytest.mark.skipif(sys.platform == "win32", reason="runs a script as kraken")
async def test_kraken_reads_many_pages_in_one_run(tmp_path: Path):
    from research_engine.adapters.ocr.kraken import KrakenReader

    exe = _fake_kraken(tmp_path)
    model = tmp_path / "model.mlmodel"
    model.write_bytes(b"m")
    images = []
    for name in ("a.jpg", "b.jpg", "unreadable.jpg"):
        (tmp_path / name).write_bytes(name.encode())
        images.append(tmp_path / name)
    reader = KrakenReader(model=model, executable=str(exe), device="cuda:0")
    assert reader.command([(images[0], tmp_path / "o.txt")])[:3] == [str(exe), "-d", "cuda:0"]
    results = await reader.read_batch(images)
    assert {p.name: t.raw for p, t in results.items()} == {
        "a.jpg": "texte de a.jpg\n",
        "b.jpg": "texte de b.jpg\n",
    }
    assert (tmp_path / "kraken.runs").read_text() == "3\n"
    with pytest.raises(ReaderFailed):
        await reader.read(PageRequest("x", 0, "", image=images[2]))


@pytest.mark.skipif(sys.platform == "win32", reason="runs a script as kraken")
async def test_cached_reader_reads_each_image_once(tmp_path: Path):
    from research_engine.adapters.ocr.cache import CachedReader
    from research_engine.adapters.ocr.kraken import KrakenReader

    exe = _fake_kraken(tmp_path)
    model = tmp_path / "model.mlmodel"
    model.write_bytes(b"m")
    image = tmp_path / "p.jpg"
    image.write_bytes(b"page")
    kraken = KrakenReader(model=model, executable=str(exe))
    cached = CachedReader(kraken, tmp_path / "readings", f"kraken|{kraken.settings()}")
    request = PageRequest("x", 0, "", image=image)
    assert await cached.prepare([request]) == 1
    assert await cached.prepare([request]) == 0
    text = await cached.read(request)
    assert text.raw == "texte de p.jpg\n" and cached.hits == 1
    assert (tmp_path / "kraken.runs").read_text() == "1\n"
    # Another model, another signature: the page is read again.
    other = CachedReader(kraken, tmp_path / "readings", "kraken|another model")
    assert other.load(image) is None


async def test_cached_reader_keeps_character_boxes(tmp_path: Path):
    from research_engine.adapters.ocr.cache import CachedReader

    class Boxed:
        name = "boxed"
        needs_image = True
        calls = 0

        async def read(self, page):
            Boxed.calls += 1
            return PageText(raw="ab", char_boxes=[(0, 0, 5, 5), None])

    image = tmp_path / "p.jpg"
    image.write_bytes(b"page")
    cached = CachedReader(Boxed(), tmp_path / "readings", "boxed|1")
    request = PageRequest("x", 0, "", image=image)
    first = await cached.read(request)
    again = await cached.read(request)
    assert Boxed.calls == 1 and again.char_boxes == first.char_boxes == [(0, 0, 5, 5), None]
