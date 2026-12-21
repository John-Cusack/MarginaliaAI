"""Transcription reports: the geometry, the states, and what citers forward."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from research_engine.domain.assessments import (
    MarkKind,
    TranscriptionAssessmentDraft,
    TranscriptionReport,
    UncertainSpan,
    UncertainSpanDraft,
    mark_touches,
)
from research_engine.services.argument.claims import _transcription_findings
from research_engine.services.verification.transcription import (
    TranscriptionService,
    check_assessment,
    text_digest,
)
from research_engine.services.works.attach import verification_warnings

pytestmark = pytest.mark.unit


class TestMarkTouches:
    def test_overlap_is_half_open(self) -> None:
        assert mark_touches(10, 20, 15, 25)
        assert mark_touches(10, 20, 0, 11)
        assert not mark_touches(10, 20, 20, 30)
        assert not mark_touches(10, 20, 0, 10)

    def test_a_zero_width_gap_touches_from_start_to_end_inclusive(self) -> None:
        assert mark_touches(10, 10, 5, 15)
        assert mark_touches(10, 10, 10, 15)
        assert mark_touches(10, 10, 5, 10)
        assert not mark_touches(10, 10, 11, 15)
        assert not mark_touches(10, 10, 0, 9)


class TestCheckAssessment:
    def test_returns_the_digest_of_the_text(self) -> None:
        draft = TranscriptionAssessmentDraft(assessor="a", version="1")
        assert check_assessment("abc", draft) == text_digest("abc")

    def test_refuses_a_mark_past_the_end(self) -> None:
        draft = TranscriptionAssessmentDraft(
            assessor="a",
            version="1",
            spans=[UncertainSpanDraft(char_start=0, char_end=4, kind=MarkKind.gap)],
        )
        with pytest.raises(ValueError, match="past the end"):
            check_assessment("abc", draft)

    def test_refuses_a_declared_digest_of_other_text(self) -> None:
        draft = TranscriptionAssessmentDraft(
            assessor="a", version="1", text_digest=text_digest("xyz").hex()
        )
        with pytest.raises(ValueError, match="does not match"):
            check_assessment("abc", draft)

    def test_a_backwards_mark_is_refused_by_the_dto(self) -> None:
        with pytest.raises(ValueError, match="precedes"):
            UncertainSpanDraft(char_start=5, char_end=4, kind=MarkKind.uncertain)


class FakeAssessments:
    def __init__(self, states, marks) -> None:
        self._states = states
        self._marks = marks
        self.asked: list = []

    async def states(self, document_ids):
        return {d: self._states[d] for d in document_ids if d in self._states}

    async def marks_touching(self, requests):
        self.asked = list(requests)
        found = {}
        for idx, (doc, start, end) in enumerate(requests):
            hits = [
                m
                for m in self._marks.get(doc, [])
                if mark_touches(m.char_start, m.char_end, start, end)
            ]
            if hits:
                found[idx] = hits
        return found


async def test_reports_distinguish_every_state() -> None:
    assessed, incomplete, stale, unassessed = uuid4(), uuid4(), uuid4(), uuid4()
    table = UncertainSpan(
        char_start=5, char_end=9, kind=MarkKind.table_cell, reason="table, unverified"
    )
    repo = FakeAssessments(
        {assessed: (True, True), incomplete: (False, True), stale: (True, False)},
        {assessed: [table], incomplete: [table], stale: [table]},
    )
    service = TranscriptionService(repo, document_texts=None)

    reports = await service.reports(
        [
            (assessed, 0, 6),
            (assessed, 20, 30),
            (incomplete, 0, 6),
            (stale, 0, 6),
            (unassessed, 0, 6),
        ]
    )

    assert [(r.assessed, r.status) for r in reports] == [
        (True, "assessed"),
        (True, "assessed"),
        (False, "incomplete"),
        (False, "stale"),
        (False, "not_assessed"),
    ]
    assert reports[0].overlaps == [table]
    assert reports[1].overlaps == []
    assert reports[2].overlaps == [table]
    assert reports[3].overlaps == []  # stale offsets address other text
    # A stale or absent assessment is never asked for marks.
    assert {doc for doc, _, _ in repo.asked} == {assessed, incomplete}


def _verified(overlaps=(), warnings=()):
    return SimpleNamespace(
        transcription=TranscriptionReport(
            assessed=True, status="assessed", overlaps=list(overlaps)
        ),
        warnings=list(warnings),
        location=SimpleNamespace(superseded_by=uuid4()),
    )


def test_attach_forwards_marks_and_supersession_as_warnings() -> None:
    mark = UncertainSpan(char_start=0, char_end=3, kind=MarkKind.uncertain)

    assert verification_warnings(_verified()) == []
    assert verification_warnings(_verified([mark], ["SOURCE_SUPERSEDED"])) == [
        "AUTH_QUOTE_TRANSCRIPTION_UNCERTAIN",
        "AUTH_SOURCE_SUPERSEDED",
    ]
    assert verification_warnings(SimpleNamespace(transcription=None, warnings=[])) == []


def test_claims_forward_marks_as_warning_findings() -> None:
    mark = UncertainSpan(
        char_start=0, char_end=3, kind=MarkKind.gap, reason="unread ink"
    )
    verified = [
        SimpleNamespace(verification=_verified()),
        SimpleNamespace(verification=_verified([mark], ["SOURCE_SUPERSEDED"])),
    ]

    findings = _transcription_findings("C-1", verified)

    assert [(f.rule_id, f.severity, f.detail["anchor_index"]) for f in findings] == [
        ("ANCHOR_TRANSCRIPTION_UNCERTAIN", "warning", 1),
        ("ANCHOR_SOURCE_SUPERSEDED", "warning", 1),
    ]
    assert findings[0].detail["overlaps"][0]["reason"] == "unread ink"


def test_work_verify_forwards_marks_without_failing_the_entry() -> None:
    from research_engine.services.works.verify import _transcription_findings as work_findings

    mark = UncertainSpan(char_start=0, char_end=3, kind=MarkKind.table_cell)
    entry = SimpleNamespace(id="c1")

    findings = work_findings(entry, _verified([mark], ["SOURCE_SUPERSEDED"]))

    assert [(f.rule_id, f.severity) for f in findings] == [
        ("AUTH_QUOTE_TRANSCRIPTION_UNCERTAIN", "warning"),
        ("AUTH_SOURCE_SUPERSEDED", "warning"),
    ]
    assert work_findings(entry, _verified()) == []
