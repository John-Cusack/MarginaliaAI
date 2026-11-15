"""Transcription assessments: what in a document's text is not certified.

Revision ID: 021_text_assessments
Revises: 020_document_editions
Create Date: 2026-11-14
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "021_text_assessments"
down_revision = "020_document_editions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "text_assessments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "document_id",
            sa.Uuid(),
            sa.ForeignKey("core.documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("text_digest", sa.LargeBinary(), nullable=False),
        sa.Column("assessor", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now()
        ),
        sa.UniqueConstraint("document_id", name="text_assessments_document_uk"),
        schema="core",
    )
    op.create_table(
        "uncertain_spans",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "assessment_id",
            sa.Uuid(),
            sa.ForeignKey("core.text_assessments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("char_end", sa.Integer(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("candidates", JSONB()),
        sa.Column("reason", sa.Text()),
        sa.CheckConstraint(
            "char_start >= 0 AND char_end >= char_start",
            name="uncertain_spans_range_ck",
        ),
        sa.CheckConstraint(
            "kind IN ('uncertain','gap','tie_break','figure','table_cell')",
            name="uncertain_spans_kind_ck",
        ),
        schema="core",
    )
    op.create_index(
        "uncertain_spans_assessment_span_idx",
        "uncertain_spans",
        ["assessment_id", "char_start", "char_end"],
        schema="core",
    )


def downgrade() -> None:
    op.drop_index(
        "uncertain_spans_assessment_span_idx",
        table_name="uncertain_spans",
        schema="core",
    )
    op.drop_table("uncertain_spans", schema="core")
    op.drop_table("text_assessments", schema="core")
