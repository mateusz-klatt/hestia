"""Persist a review reason on Gmail forward receipts.

Revision ID: 0039
Revises: 0038
"""
from alembic import op
import sqlalchemy as sa

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("budget_receipts", sa.Column("gmail_review_reason", sa.String(), sa.CheckConstraint(
        "gmail_review_reason IN ('encrypted_pdf', 'pdf_too_large', 'invalid_pdf_mime', 'pdf_parse_timeout')",
        name="ck_budget_receipts_gmail_review_reason",
    ), nullable=True))


def downgrade() -> None:
    op.drop_column("budget_receipts", "gmail_review_reason")
