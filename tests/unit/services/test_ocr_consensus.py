"""Normalization, alignment, consensus and page location for OCR re-reads."""

from __future__ import annotations

from research_engine.services.ocr.align import Reading, align
from research_engine.services.ocr.consensus import (
    ChooserRule,
    DisputeContext,
    MajorityRule,
    VocabularyRule,
    assemble,
    decide,
    default_rules,
    vocabulary_from,
)
from research_engine.services.ocr.normalize import comparison_form, display_form, tokenize
from research_engine.services.ocr.pages import PageSpan, locate_pages

# --- normalization ---------------------------------------------------------


def test_comparison_form_folds_encodings_not_ink():
    assert comparison_form("l’homme").text == comparison_form("l'homme").text
    assert comparison_form("ﬁn").text == "fin"
    assert comparison_form("été").text == "été"
    # Guillemets are ink of their own: never a straight quote.
    assert comparison_form("«a»").text != comparison_form('"a"').text
    # Case, accents and digits are significant.
    assert comparison_form("Ete").text != comparison_form("été").text
    assert comparison_form("5 pieds 2").text != comparison_form("5 pieds 3").text


def test_comparison_form_joins_line_end_hyphenation_and_spacing():
    assert comparison_form("Bona-\nparte").text == "Bonaparte"
    # A hyphen before a capital is a compound; a hyphen in running text stays.
    assert comparison_form("Anglo-\nSaxon").text == "Anglo- Saxon".replace("- ", "-")
    assert comparison_form("servantes -maîtresses").text == "servantes-maîtresses"
    # French spacing before punctuation is not ink.
    assert comparison_form("trône ; elle").text == comparison_form("trône; elle").text
    assert comparison_form("«  Oui  »").text == "«Oui»"


def test_comparison_form_maps_back_to_raw():
    raw = "Bona-\nparte  avait ﬁni"
    form = comparison_form(raw)
    tokens = tokenize(form)
    assert [t.text for t in tokens] == ["Bonaparte", "avait", "fini"]
    start, end = form.raw_span(tokens[0].start, tokens[0].end)
    assert raw[start:end] == "Bona-\nparte"
    start, end = form.raw_span(tokens[2].start, tokens[2].end)
    assert raw[start:end] == "ﬁni"


def test_display_form_keeps_reader_spacing():
    assert display_form("trône ;\nelle") == "trône ; elle"
    assert display_form("Bona-\nparte") == "Bonaparte"


# --- alignment -------------------------------------------------------------


def test_agreeing_readers_leave_no_dispute():
    base = Reading("ia", "Il  avait cinq pieds\ndeux pouces.")
    other = Reading("tess", "Il avait cinq pieds deux pouces .")
    assert align(base, [other]).disputes == []


def test_disputes_are_located_in_base_tokens():
    base = Reading("ia", "le général eu chef arriva")
    a = Reading("tess", "le général en chef arriva")
    b = Reading("kraken", "le général en chef arriva")
    alignment = align(base, [a, b])
    assert len(alignment.disputes) == 1
    d = alignment.disputes[0]
    assert [base.tokens[i].text for i in range(d.start, d.end)] == ["eu"]
    assert a.segment_text(*d.segments["tess"]) == "en"


def test_a_word_one_reader_lacks_is_a_dispute():
    base = Reading("ia", "cinq pieds deux pouces")
    other = Reading("tess", "cinq pieds pouces")
    disputes = align(base, [other]).disputes
    assert len(disputes) == 1
    d = disputes[0]
    assert base.segment_text(d.start, d.end) == "deux"
    assert other.segment_text(*d.segments["tess"]) == ""


def test_an_insertion_is_anchored_to_a_base_token():
    base = Reading("ia", "cinq pieds pouces")
    other = Reading("tess", "cinq pieds deux pouces")
    d = align(base, [other]).disputes[0]
    assert base.segment_text(d.start, d.end) == "pouces"
    assert other.segment_text(*d.segments["tess"]) == "deux pouces"


def test_adjacent_disagreements_merge_into_one_dispute():
    # Readers disagreeing on neighbouring words leave no agreed word between
    # them to anchor either dispute on, so they are one dispute.
    base = Reading("ia", "a b c d e f")
    x = Reading("x", "a B c d e f")
    y = Reading("y", "a b C d e f")
    [d] = align(base, [x, y]).disputes
    assert (d.start, d.end) == (1, 3)
    assert x.segment_text(*d.segments["x"]) == "B c"
    # Separated by an agreed word, they stay apart.
    z = Reading("z", "a b c D e f")
    disputes = align(base, [x, z]).disputes
    assert [(d.start, d.end) for d in disputes] == [(1, 2), (3, 4)]


# --- consensus -------------------------------------------------------------


async def test_majority_corrects_a_lone_dissent_and_marks_it():
    base = Reading("ia", "le général eu chef arriva")
    others = [Reading(n, "le général en chef arriva") for n in ("tess", "kraken", "ia2")]
    alignment = align(base, others)
    decisions = await decide(alignment, [MajorityRule()])
    page = assemble(alignment, decisions)
    assert page.text == "le général en chef arriva"
    [mark] = page.marks
    assert page.text[mark.start : mark.end] == "en"
    assert mark.kind == "tie_break"
    assert {c["text"]: c["chosen"] for c in mark.candidates} == {"eu": False, "en": True}
    assert mark.reason.startswith("majority:")


async def test_no_two_of_three_majority():
    base = Reading("ia", "cinq pieds 1 pouce")
    others = [Reading("tess", "cinq pieds 4 pouce"), Reading("kraken", "cinq pieds 4 pouce")]
    alignment = align(base, others)
    decisions = await decide(alignment, [MajorityRule()])
    [decision] = decisions
    # Two of three is not a majority rule; the plurality is stored, marked.
    assert decision.kind == "uncertain"
    page = assemble(alignment, decisions)
    assert page.text == "cinq pieds 4 pouce"
    assert page.marks[0].kind == "uncertain"


async def test_a_tie_keeps_the_library_reading():
    base = Reading("ia", "cinq pieds 1 pouce")
    alignment = align(base, [Reading("tess", "cinq pieds 4 pouce")])
    decisions = await decide(alignment, [MajorityRule()])
    page = assemble(alignment, decisions)
    assert page.text == "cinq pieds 1 pouce"
    assert page.marks[0].kind == "uncertain"
    assert "kept the library's reading" in page.marks[0].reason


async def test_vocabulary_picks_the_only_attested_word():
    base = Reading("ia", "le général Turiicau commandait")
    alignment = align(base, [Reading("tess", "le général Turreau commandait")])
    vocab = vocabulary_from(["Turreau " * 3, "le général commandait " * 3])
    decisions = await decide(alignment, [VocabularyRule(vocab)])
    page = assemble(alignment, decisions)
    assert page.text == "le général Turreau commandait"
    assert page.marks[0].kind == "tie_break"


async def test_vocabulary_never_settles_a_number():
    base = Reading("ia", "cinq pieds 1 pouce")
    alignment = align(base, [Reading("tess", "cinq pieds 4 pouce")])
    rule = VocabularyRule(vocabulary_from(["pieds pouce 1 4 " * 5]))
    decisions = await decide(alignment, [rule])
    assert decisions[0].kind == "uncertain"


class FixedChooser:
    name = "judge"

    def __init__(self, index):
        self.index = index
        self.seen: list[DisputeContext] = []

    async def pick(self, ctx):
        self.seen.append(ctx)
        return (self.index, "looked at the page") if self.index is not None else None


async def test_a_chooser_can_only_pick_among_candidates():
    base = Reading("ia", "cinq pieds 1 pouce")
    alignment = align(base, [Reading("tess", "cinq pieds 4 pouce")])
    for bad in (7, -1):
        decisions = await decide(alignment, [ChooserRule(FixedChooser(bad))])
        assert decisions[0].kind == "uncertain"
    chooser = FixedChooser(1)
    decisions = await decide(alignment, [ChooserRule(chooser)], image="p.jpg")
    assert decisions[0].kind == "tie_break" and decisions[0].rule == "judge"
    ctx = chooser.seen[0]
    assert ctx.image == "p.jpg"
    assert ctx.left.endswith("pieds") and ctx.right.startswith("pouce")


async def test_boxes_locate_a_dispute_for_the_judge():
    base = Reading("ia", "cinq pieds 1 pouce")
    words = [(0, 0, 10, 10), (12, 0, 30, 10), (32, 0, 36, 10), (40, 0, 60, 10)]
    raw = "cinq pieds 4 pouce"
    char_boxes, w = [], 0
    for ch in raw:
        if ch == " ":
            char_boxes.append(None)
            w += 1
        else:
            char_boxes.append(words[w])
    tess = Reading("tess", raw, char_boxes=char_boxes)
    chooser = FixedChooser(None)
    await decide(align(base, [tess]), [ChooserRule(chooser)])
    assert chooser.seen[0].box == (32, 0, 36, 10)


async def test_assemble_keeps_agreed_layout_untouched():
    raw = "MÉMOIRES\n\nIl avait cinq  pieds\ndeux pouees,\net non plus."
    base = Reading("ia", raw)
    others = [Reading(n, "MÉMOIRES Il avait cinq pieds deux pouces, et non plus.") for n in "abc"]
    alignment = align(base, others)
    page = assemble(alignment, await decide(alignment, default_rules()))
    assert page.text == raw.replace("pouees", "pouces")


async def test_default_rules_order():
    rules = default_rules({"x"}, [FixedChooser(0)])
    assert [r.name for r in rules] == ["majority", "vocabulary", "judge"]


# --- page location ---------------------------------------------------------


def test_locate_pages_in_run_together_text():
    pages = [
        "MÉMOIRES  1\nIl était une fois un roi qui avait trois fils et une fille.",
        "",
        "2  MÉMOIRES\nLe premier fils partit pour la guerre avec son cheval blanc.",
        "Le second resta au château et apprit à lire chez le curé du village.",
    ]
    doc = "Titre\nSource: x\n\n" + "\n\n".join(p for p in pages if p) + "\n"
    spans = locate_pages(doc, pages)
    assert spans[1].empty and spans[1].start is None
    for span, text in zip(spans, pages, strict=True):
        if not text:
            continue
        assert span.start is not None and span.end is not None
        assert doc[span.start : span.end].strip() == text.strip()


def test_locate_pages_reports_a_page_it_cannot_find():
    pages = [
        "Il était une fois un roi qui avait trois fils et une fille.",
        "Rien de tout ceci ne se trouve dans le document lui-même, vraiment rien.",
        "Le second resta au château et apprit à lire chez le curé du village.",
    ]
    doc = pages[0] + "\n" + pages[2]
    spans = locate_pages(doc, pages)
    assert spans[1].start is None and not spans[1].empty
    assert spans[0].end is None  # runs into an unlocated page
    assert doc[spans[2].start : spans[2].end] == pages[2]


def test_locate_pages_survives_a_damaged_running_head():
    before = "Il était une fois un roi qui avait trois fils et une fille unique."
    damaged = "l38 MEMOlRES\nail fiit iner le géant qui devait un jour sortir du celle enveloppe"
    body = "38 MEMOIRES\nail fiit iner le géant qui devait un jour sortir du celle enveloppe"
    # Between two pages, the damaged head is counted back from the page's words.
    doc = before + " " + body
    spans = locate_pages(doc, [before, damaged])
    assert doc[spans[1].start :].startswith("38 MEMOIRES")
    assert doc[spans[0].start : spans[0].end].strip() == before
    # On a first page, nothing before the first matching words is taken in.
    doc = "avant. " + body
    [span] = locate_pages(doc, [damaged])
    assert doc[span.start :].startswith("ail fiit")


def test_a_repeated_running_head_does_not_pull_a_page_onto_its_neighbour():
    # Page 1's own head is damaged in the library text: the first matching
    # head after page 0 is page 2's. Only words unique to each page anchor.
    head = "CORRESPONDANCE DE NAPOLÉON Ier. — AN XII (1803).\n"
    bodies = [
        "Le Premier Consul ordonne que la division Saint-Hilaire parte demain.",
        "Je vous renvoie, Citoyen Ministre, vos pièces sur la Suisse et le Valais.",
        "Faites partir pour Boulogne les chaloupes canonnières qui sont au Havre.",
    ]
    pages = [head + body for body in bodies]
    library = "\n".join(
        [pages[0], "CORRESPONDANCE DE NAP0LEON Ier. — AN XII (1803).\n" + bodies[1], pages[2]]
    )
    spans = locate_pages(library, pages)
    assert [s.start is not None for s in spans] == [True, True, True]
    assert library[spans[1].start : spans[1].end].strip().endswith("le Valais.")
    assert library[spans[2].start : spans[2].end].startswith("CORRESPONDANCE DE NAPOLÉON")


def test_an_excerpt_is_located_and_its_header_kept_off_the_page():
    from research_engine.adapters.ocr.internet_archive import header_end
    from research_engine.services.ocr import pages as pages_module
    from research_engine.services.ocr.pages import clip_to

    # A volume of many articles; the library holds one, under its own header.
    filler = [
        f"Page {n} d'un autre article sur le chanvre, mot{n} et encore mot{n}b, rouissage {n}."
        for n in range(60)
    ]
    article = [
        "DE LA TAILLE. 551\nMÉMOIRE SUR LA TAILLE DE L'HOMME EN FRANCE.\n"
        "L'accroissement en hauteur du corps de l'homme est ordinairement achevé.",
        "DE LA TAILLE. 552\nLes conscrits de la Seine mesuraient en moyenne cinq pieds deux pouces.",
    ]
    library = (
        "Villermé, Mémoire sur la taille\n"
        "Source: Internet Archive, https://archive.org/details/BIUSante_x (this article only)\n\n"
        "MÉMOIRE SUR LA TAILLE DE L'HOMME EN FRANCE.\n"
        "L'accroissement en hauteur du corps de l'homme est ordinairement achevé.\n" + article[1]
    )
    old_gap = pages_module.MAX_GAP
    pages_module.MAX_GAP = 200  # the filler stands for a long volume
    try:
        spans = locate_pages(library, filler + article)
    finally:
        pages_module.MAX_GAP = old_gap
    first, second = spans[60], spans[61]
    assert first.start is not None and second.start is not None
    assert library[first.start :].startswith("MÉMOIRE SUR LA TAILLE")
    assert library[second.start : second.end].startswith("DE LA TAILLE. 552")
    floor = header_end(library)
    assert library[floor:].startswith("\nMÉMOIRE") or library[floor:].startswith("MÉMOIRE")
    clipped = clip_to([PageSpan(0, 0, floor + 5), PageSpan(1, 0, floor)], floor)
    assert clipped[0].start == floor and clipped[1].start is None


def test_page_finder_in_another_scan():
    from research_engine.services.ocr.pages import PageFinder

    pages = [
        f"{n} MÉMOIRES\nLigne un de la page {w} avec des mots variés numéro {n}.\nEt une autre ligne {w} qui suit ici."
        for n, w in enumerate(["alpha", "beta", "gamma", "delta", "epsilon"], start=10)
    ]
    document = "\n".join(pages)
    other = "Titre de l'autre scan\n" + document.replace("variés", "varies")
    finder = PageFinder(document, other)
    start = document.index(pages[2])
    span = finder.find(start, start + len(pages[2]))
    assert span is not None
    found = other[span[0] : span[1]]
    assert found.startswith("12 MÉMOIRES") and found.endswith("ici.")
    elsewhere = PageFinder(document, "rien de commun avec ce texte ici, rien du tout, non " * 3)
    assert elsewhere.find(start, start + len(pages[2])) is None
