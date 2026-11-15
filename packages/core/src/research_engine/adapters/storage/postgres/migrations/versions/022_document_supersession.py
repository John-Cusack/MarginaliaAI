"""Document supersession and the replace_document idempotency ledger.

Revision ID: 022_document_supersession
Revises: 021_text_assessments
Create Date: 2026-11-14
"""

import sqlalchemy as sa
from alembic import op

revision = "022_document_supersession"
down_revision = "021_text_assessments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("superseded_by", sa.Uuid(), nullable=True),
        schema="core",
    )
    op.create_foreign_key(
        "documents_superseded_by_fk",
        "documents",
        "documents",
        ["superseded_by"],
        ["id"],
        source_schema="core",
        referent_schema="core",
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "documents_superseded_not_self_ck",
        "documents",
        "superseded_by IS NULL OR superseded_by <> id",
        schema="core",
    )
    op.create_index(
        "documents_superseded_by_idx",
        "documents",
        ["superseded_by"],
        schema="core",
    )

    op.create_table(
        "document_replacements",
        sa.Column("id", sa.Uuid(), primary_key=True),
        # No foreign key: the replaced document is usually deleted by the very
        # call this row records.
        sa.Column("old_id", sa.Uuid(), nullable=False),
        sa.Column(
            "new_id",
            sa.Uuid(),
            sa.ForeignKey("core.documents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bundle_digest", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "old_id", "bundle_digest", name="document_replacements_old_bundle_uk"
        ),
        sa.CheckConstraint(
            "state IN ('old_deleted','old_superseded')",
            name="document_replacements_state_ck",
        ),
        schema="core",
    )
    op.create_index(
        "document_replacements_new_idx",
        "document_replacements",
        ["new_id"],
        schema="core",
    )


def downgrade() -> None:
    op.drop_index(
        "document_replacements_new_idx",
        table_name="document_replacements",
        schema="core",
    )
    op.drop_table("document_replacements", schema="core")
    op.drop_index("documents_superseded_by_idx", table_name="documents", schema="core")
    op.drop_constraint(
        "documents_superseded_not_self_ck", "documents", schema="core", type_="check"
    )
    op.drop_constraint(
        "documents_superseded_by_fk", "documents", schema="core", type_="foreignkey"
    )
    op.drop_column("documents", "superseded_by", schema="core")
