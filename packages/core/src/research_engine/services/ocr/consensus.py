"""Confirm, tie-break and mark: the consensus text of one page.

Design §7.4, unchanged in its rules:

* Text is **confirmed** only where every reader agrees. There is no 2-of-3.
* Everywhere else an ordered **tie-break** may pick one of the readers'
  candidates. No rule can propose text no reader produced; a rule that cannot
  decide passes to the next.
* Whatever a rule picks is stored **marked** (`tie_break`), with every
  candidate, which readers gave it, and the rule's reason. When no rule
  decides, the most-supported candidate is stored (the base reading on a
  tie) and marked `uncertain`.

The rules, in the order `default_rules` gives them:

1. `MajorityRule` — every reader but one gives the same candidate, and at
   least three do. The design's tie-break has no such step; it is here
   because a library page has four readers, not three, and a lone dissent
   among four is the commonest dispute by far. It still only picks, and the
   result is still marked.
2. `VocabularyRule` — exactly one candidate's words are all attested in the
   book (or in a vocabulary the caller supplies): design §7.4's "a candidate
   that equals a confirmed occurrence elsewhere".
3. `ChooserRule` — an image judge (a local vision model, Claude, or an
   adjudication file) looks at the page and chooses among the candidates.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from research_engine.services.ocr.align import union
from research_engine.services.ocr.normalize import TOKEN, display_form

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from research_engine.services.ocr.align import Alignment, Box, Dispute

MarkKind = Literal["tie_break", "uncertain"]


@dataclass
class Candidate:
    """One distinct reading of a dispute."""

    #: Comparison form: what decides whether two readers agree.
    key: str
    #: What would be written into the document if this candidate is chosen.
    text: str
    readers: list[str]


@dataclass
class DisputeContext:
    """Everything a rule may look at for one dispute."""

    page: str
    dispute: Dispute
    candidates: list[Candidate]
    #: Comparison-form text just before and after the dispute, for a judge
    #: that needs to find the words on the page.
    left: str
    right: str
    image: str | None = None
    box: Box | None = None
    #: Whether the dispute touches a place the re-read was asked about.
    focus: bool = True


#: What a chooser picks to say it looked at the page and no reading is right:
#: the dispute stays uncertain, and no later rule is asked.
LEAVE_UNCERTAIN = -1


@dataclass(frozen=True)
class Choice:
    index: int
    rule: str
    reason: str
    #: False when the rule found no reading right: the dispute is left
    #: uncertain, with this rule and reason, storing the plurality as before.
    settles: bool = True


class Rule(Protocol):
    name: str

    async def choose(self, ctx: DisputeContext) -> Choice | None: ...


@dataclass
class Decision:
    dispute: Dispute
    candidates: list[Candidate]
    chosen: int
    kind: MarkKind
    rule: str
    reason: str
    #: Raw span of the base reading this decision replaces (page-local).
    base_raw: tuple[int, int]
    #: Where the dispute is on the page image, when a reader gave boxes.
    box: Box | None = None
    #: The agreed words either side, to find the dispute by.
    context: tuple[str, str] = ("", "")
    #: Whether it touches a place the re-read was asked about.
    focus: bool = True
    #: `dispute_id`: the key a file of adjudications names it by.
    id: str = ""


class MajorityRule:
    """All readers but one agree, and at least ``min_agree`` of them."""

    name = "majority"

    def __init__(self, min_agree: int = 3) -> None:
        self.min_agree = min_agree

    async def choose(self, ctx: DisputeContext) -> Choice | None:
        total = sum(len(c.readers) for c in ctx.candidates)
        best = max(range(len(ctx.candidates)), key=lambda i: len(ctx.candidates[i].readers))
        agree = len(ctx.candidates[best].readers)
        if agree >= self.min_agree and agree >= total - 1:
            dissent = [r for i, c in enumerate(ctx.candidates) if i != best for r in c.readers]
            return Choice(
                best, self.name, f"{agree} of {total} readers agree; {', '.join(dissent)} differs"
            )
        return None


WORD = TOKEN


class VocabularyRule:
    """Exactly one candidate whose every word is attested elsewhere.

    ``vocabulary`` holds the words that count as attested: those the caller
    built from the book's own text (words occurring several times) and any
    trusted text it adds. Numbers are not words for this rule: every digit is
    attested somewhere, so a dispute over a figure is never settled here.
    """

    name = "vocabulary"

    def __init__(self, vocabulary: set[str]) -> None:
        self.vocabulary = vocabulary

    def _attested(self, key: str) -> bool | None:
        words = [w for w in WORD.findall(key) if w[0].isalpha()]
        if not words or any(ch.isdigit() for ch in key):
            return None
        return all(w in self.vocabulary or w.lower() in self.vocabulary for w in words)

    async def choose(self, ctx: DisputeContext) -> Choice | None:
        verdicts = [self._attested(c.key) for c in ctx.candidates]
        if any(v is None for v in verdicts):
            return None
        attested = [i for i, v in enumerate(verdicts) if v]
        if len(attested) == 1:
            others = [c.key for i, c in enumerate(ctx.candidates) if i != attested[0]]
            return Choice(
                attested[0],
                self.name,
                "the only candidate whose words all occur elsewhere in the book "
                f"(not: {', '.join(repr(o) for o in others)})",
            )
        return None


class Chooser(Protocol):
    """Picks among candidates by looking at the page; None when unsure."""

    name: str

    async def pick(self, ctx: DisputeContext) -> tuple[int, str] | None: ...


def structural(candidates: Sequence[Candidate]) -> bool:
    """Whether the readers disagree about what text is here, not how it reads.

    One reader has nothing, or one reading is far longer than another: a
    line read in another order, a running head or signature one engine put
    elsewhere. Looking at the marked stretch of the page cannot settle that.
    """
    lengths = [len(c.key) for c in candidates]
    if min(lengths) == 0:
        return True
    return max(lengths) - min(lengths) > max(3, max(lengths) // 2)


class ChooserRule:
    """Hands the dispute to a chooser and keeps it to the candidates.

    Judges that look at the page get only disputes about how a stretch of
    text reads (`structural` ones are left uncertain); a file of
    adjudications, written by someone who looked, may settle any dispute,
    however long (`max_chars=None`).
    A judge that may not overrule (a small local model) can break a tie or
    side with the reading most readers gave, never pick one with less
    support: on the Correspondance it chose a lone reader against two and
    was wrong both times it was checked.
    """

    def __init__(
        self,
        chooser: Chooser,
        *,
        max_chars: int | None = 80,
        structural_too: bool = False,
        may_overrule: bool = True,
        focus_only: bool = False,
    ) -> None:
        self.chooser = chooser
        self.name = chooser.name
        self.max_chars = max_chars
        self.structural_too = structural_too
        self.may_overrule = may_overrule
        self.focus_only = focus_only
        #: Picks refused because they went against the readers' plurality.
        self.overruled = 0

    async def choose(self, ctx: DisputeContext) -> Choice | None:
        if self.max_chars is not None and max(len(c.key) for c in ctx.candidates) > self.max_chars:
            return None
        if not self.structural_too and structural(ctx.candidates):
            return None
        if self.focus_only and not ctx.focus:
            return None
        picked = await self.chooser.pick(ctx)
        if picked is None:
            return None
        index, reason = picked
        if index == LEAVE_UNCERTAIN:
            return Choice(LEAVE_UNCERTAIN, self.name, reason, settles=False)
        if not 0 <= index < len(ctx.candidates):
            return None  # a chooser can only pick, never propose
        most = max(len(c.readers) for c in ctx.candidates)
        if not self.may_overrule and len(ctx.candidates[index].readers) < most:
            self.overruled += 1
            return None
        return Choice(index, self.name, reason)


def dispute_id(ctx: DisputeContext) -> str:
    """A stable name for one dispute: its page, place and candidates."""
    body = json.dumps(
        [ctx.page, ctx.dispute.start, ctx.dispute.end, [c.key for c in ctx.candidates]],
        ensure_ascii=False,
    )
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def vocabulary_from(texts: Iterable[str], *, min_count: int = 3) -> set[str]:
    """Words occurring at least ``min_count`` times across *texts*.

    A word an OCR engine invented rarely recurs; a name or a word of the
    period recurs across a volume. Case is kept, and lowercase added, so a
    sentence-initial capital does not hide a word.
    """
    counts: Counter[str] = Counter()
    for text in texts:
        counts.update(w for w in WORD.findall(text) if w[0].isalpha())
    words = {w for w, n in counts.items() if n >= min_count}
    return words | {w.lower() for w in words}


def candidates_for(alignment: Alignment, dispute: Dispute) -> list[Candidate]:
    """The distinct readings of *dispute*, base first, then by support."""
    by_key: dict[str, Candidate] = {}
    for reading in alignment.readings:
        start, end = dispute.segments[reading.reader]
        key = reading.segment_text(start, end)
        raw = reading.segment_raw(start, end)
        text = display_form(reading.raw[raw[0] : raw[1]]) if raw else ""
        if key in by_key:
            by_key[key].readers.append(reading.reader)
        else:
            by_key[key] = Candidate(key=key, text=text, readers=[reading.reader])
    candidates = list(by_key.values())
    base = candidates[0]
    rest = sorted(candidates[1:], key=lambda c: -len(c.readers))
    return [base, *rest]


def _context(alignment: Alignment, dispute: Dispute, width: int = 40) -> tuple[str, str]:
    base = alignment.base
    text = base.form.text
    left_end = base.tokens[dispute.start - 1].end if dispute.start > 0 else 0
    right_start = base.tokens[dispute.end].start if dispute.end < len(base.tokens) else len(text)
    return text[max(0, left_end - width) : left_end], text[right_start : right_start + width]


def _box(alignment: Alignment, dispute: Dispute) -> Box | None:
    """Where the dispute is on the page, from any reading that knows its boxes.

    The dispute's own tokens when that reading has any, else the agreed tokens
    either side of it, so a word one reader missed is still located.
    """
    for reading in alignment.readings:
        if reading.boxes is None:
            continue
        start, end = dispute.segments[reading.reader]
        span = list(range(start, end)) or [
            i for i in (start - 1, end) if 0 <= i < len(reading.tokens)
        ]
        boxes = [b for i in span if (b := reading.boxes[i]) is not None]
        if boxes:
            return union(boxes)
    return None


def _base_raw(alignment: Alignment, dispute: Dispute) -> tuple[int, int]:
    base = alignment.base
    raw = base.segment_raw(dispute.start, dispute.end)
    if raw is not None:
        return raw
    # Only an empty base page has an empty dispute.
    return 0, len(base.raw)


async def decide(
    alignment: Alignment,
    rules: Sequence[Rule],
    *,
    page: str = "",
    image: str | None = None,
    focus: Sequence[tuple[int, int]] | None = None,
) -> list[Decision]:
    """One decision per dispute, in page order.

    *focus*: raw ranges of the base reading the re-read was asked about; a
    dispute touching none of them is out of focus (see `ChooserRule`).
    """
    decisions = []
    for dispute in alignment.disputes:
        candidates = candidates_for(alignment, dispute)
        left, right = _context(alignment, dispute)
        lo, hi = _base_raw(alignment, dispute)
        ctx = DisputeContext(
            page=page,
            dispute=dispute,
            candidates=candidates,
            left=left,
            right=right,
            image=image,
            box=_box(alignment, dispute),
            focus=focus is None or any(a <= hi and lo <= b for a, b in focus),
        )
        choice = None
        for rule in rules:
            choice = await rule.choose(ctx)
            if choice is not None:
                break
        base_raw = _base_raw(alignment, dispute)
        if choice is not None and choice.settles:
            decisions.append(
                Decision(
                    dispute,
                    candidates,
                    choice.index,
                    "tie_break",
                    choice.rule,
                    choice.reason,
                    base_raw,
                    ctx.box,
                    (left, right),
                    ctx.focus,
                    dispute_id(ctx),
                )
            )
            continue
        best = max(range(len(candidates)), key=lambda i: (len(candidates[i].readers), i == 0))
        tied = [
            i for i, c in enumerate(candidates) if len(c.readers) == len(candidates[best].readers)
        ]
        chosen = 0 if len(tied) > 1 and 0 in tied else best
        if choice is not None:  # a rule looked and found no reading right
            rule, reason = choice.rule, choice.reason
        elif chosen != 0 or len(tied) == 1:
            rule, reason = "plurality", "no rule decided; stored the reading most readers gave"
        else:
            rule = "base"
            reason = "no rule decided and no reading had more support; kept the library's reading"
        decisions.append(
            Decision(
                dispute,
                candidates,
                chosen,
                "uncertain",
                rule,
                reason,
                base_raw,
                ctx.box,
                (left, right),
                ctx.focus,
                dispute_id(ctx),
            )
        )
    return decisions


@dataclass
class Mark:
    """A page-local mark in the consensus text's own offsets."""

    start: int
    end: int
    kind: MarkKind
    candidates: list[dict[str, Any]]
    reason: str


@dataclass
class PageConsensus:
    page: str
    text: str
    marks: list[Mark] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    readers: list[str] = field(default_factory=list)


def assemble(
    alignment: Alignment, decisions: Sequence[Decision], *, page: str = ""
) -> PageConsensus:
    """The base page with every decision written in, and a mark per decision.

    Agreed text is the base's raw text, untouched: its line breaks, its
    spacing. A decision replaces exactly the base's raw span for its dispute.
    """
    raw = alignment.base.raw
    pieces: list[str] = []
    marks: list[Mark] = []
    cursor = 0
    length = 0
    for decision in sorted(decisions, key=lambda d: d.base_raw[0]):
        start, end = decision.base_raw
        before = raw[cursor:start]
        pieces.append(before)
        length += len(before)
        chosen = decision.candidates[decision.chosen]
        text = raw[start:end] if decision.chosen == 0 else chosen.text
        pieces.append(text)
        marks.append(
            Mark(
                start=length,
                end=length + len(text),
                kind=decision.kind,
                candidates=[
                    {"text": c.text, "readers": c.readers, "chosen": i == decision.chosen}
                    for i, c in enumerate(decision.candidates)
                ],
                reason=f"{decision.rule}: {decision.reason}",
            )
        )
        length += len(text)
        cursor = end
    pieces.append(raw[cursor:])
    return PageConsensus(
        page=page,
        text="".join(pieces),
        marks=marks,
        decisions=list(decisions),
        readers=[r.reader for r in alignment.readings],
    )


def default_rules(
    vocabulary: set[str] | None = None, choosers: Sequence[Chooser] = ()
) -> list[Rule]:
    rules: list[Rule] = [MajorityRule()]
    if vocabulary:
        rules.append(VocabularyRule(vocabulary))
    rules.extend(ChooserRule(c) for c in choosers)
    return rules
