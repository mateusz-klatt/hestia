"""Add owner-only payslips and their coded deduction components.

Revision ID: 0040
Revises: 0039
"""
from alembic import op
import sqlalchemy as sa

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

_PAYSLIPS = "budget_payslips"
_COMPONENTS = "budget_payslip_components"
_PERIOD_INDEX = "ix_budget_payslips_owner_period"
_LINK_INDEX = "uq_budget_payslips_tx_link"
_MONEY_COLUMNS = ("gross_amount", "net_amount", "pit_advance", "social_employee", "health")
_MIN_YEAR = 2000
_MAX_YEAR = 2100
_COMPONENT_CODES = ("ppk_employee", "benefit_package", "union_fee", "employee_loan",
                    "non_cash_benefit", "other_deduction")


# Tab, line breaks and every other ASCII control character, as a GLOB character class.
_CONTROL_CLASS = "'*[' || char(" + ", ".join(str(code) for code in (*range(1, 32), 127)) + ") || ']*'"


def _required_text(*columns):
    """NOT NULL TEXT columns. SQLite is typeless and GLOB stops at NUL, so both are refused."""
    return " AND ".join(f"typeof({column}) = 'text' AND instr({column}, char(0)) = 0" for column in columns)


def _text(column, body=""):
    """A nullable TEXT column with the same type and NUL checks."""
    return f"{column} IS NULL OR ({_required_text(column)}{' AND ' + body if body else ''})"


def _year_range(column):
    return f"substr({column}, 1, 4) BETWEEN '{_MIN_YEAR}' AND '{_MAX_YEAR}'"


def _money_check(column, *, nullable=True):
    body = (f"length({column}) BETWEEN 4 AND 10 AND {column} NOT GLOB '*[^0-9.]*' "
            f"AND {column} GLOB '*.[0-9][0-9]' AND instr({column}, '.') = length({column}) - 2 "
            f"AND {column} NOT GLOB '0[0-9]*'")
    return _text(column, body) if nullable else f"{_required_text(column)} AND {body}"


def upgrade() -> None:
    op.create_table(
        _PAYSLIPS,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("source_kind", sa.String(), nullable=False),
        sa.Column("employer_name", sa.String()),
        sa.Column("employer_nip", sa.String()),
        sa.Column("pay_period", sa.String()),
        sa.Column("payment_date", sa.String()),
        sa.Column("currency", sa.String(), nullable=False, server_default=sa.text("'PLN'")),
        *(sa.Column(column, sa.String()) for column in _MONEY_COLUMNS),
        sa.Column("linked_account_id", sa.String()),
        sa.Column("linked_entry_ref", sa.String()),
        sa.Column("linked_fingerprint", sa.String()),
        sa.Column("draft_expires_at", sa.Float()),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["owner"], ["users.username"], name="fk_budget_payslips_owner"),
        sa.ForeignKeyConstraint(["linked_account_id", "linked_entry_ref"],
                                ["budget_transactions.account_id", "budget_transactions.entry_reference"],
                                name="fk_budget_payslips_transaction"),
        sa.ForeignKeyConstraint(["linked_account_id", "owner"], ["budget_accounts.id", "budget_accounts.owner"],
                                name="fk_budget_payslips_account_owner"),
        sa.UniqueConstraint("id", "owner", name="uq_budget_payslips_id_owner"),
        sa.CheckConstraint(_required_text("id", "owner", "status", "source_kind", "currency"),
                           name="ck_budget_payslips_key_types"),
        sa.CheckConstraint("status IN ('draft', 'confirmed')", name="ck_budget_payslips_status"),
        sa.CheckConstraint("source_kind IN ('paste', 'pdf')", name="ck_budget_payslips_source"),
        sa.CheckConstraint(_text("employer_name", (
            "length(employer_name) BETWEEN 1 AND 128 "
            f"AND employer_name NOT GLOB {_CONTROL_CLASS} "
            "AND employer_name NOT GLOB '*[0-9][0-9][0-9][0-9][0-9]*'")),
            name="ck_budget_payslips_employer_name"),
        sa.CheckConstraint(_text("employer_nip", "length(employer_nip) = 10 AND employer_nip NOT GLOB '*[^0-9]*'"),
                           name="ck_budget_payslips_employer_nip"),
        sa.CheckConstraint(_text("pay_period", "length(pay_period) = 7 "
                                 "AND date(pay_period || '-01') IS pay_period || '-01' AND "
                                 + _year_range("pay_period")),
                           name="ck_budget_payslips_period"),
        sa.CheckConstraint(_text("payment_date",
                                 "date(payment_date) IS payment_date AND " + _year_range("payment_date")),
                           name="ck_budget_payslips_payment_date"),
        sa.CheckConstraint("currency = 'PLN'", name="ck_budget_payslips_currency"),
        *(sa.CheckConstraint(_money_check(column), name=f"ck_budget_payslips_{column}") for column in _MONEY_COLUMNS),
        sa.CheckConstraint("status = 'draft' OR (pay_period IS NOT NULL AND net_amount IS NOT NULL "
                           "AND gross_amount IS NOT NULL)", name="ck_budget_payslips_confirmed_fields"),
        sa.CheckConstraint(
            "(linked_account_id IS NULL AND linked_entry_ref IS NULL AND linked_fingerprint IS NULL) "
            "OR (status = 'confirmed' AND linked_account_id IS NOT NULL AND linked_entry_ref IS NOT NULL "
            "AND linked_fingerprint IS NOT NULL)",
            name="ck_budget_payslips_link_fields",
        ),
        sa.CheckConstraint(_text("linked_account_id"), name="ck_budget_payslips_linked_account_type"),
        sa.CheckConstraint(_text("linked_entry_ref"), name="ck_budget_payslips_linked_entry_type"),
        sa.CheckConstraint(_text("linked_fingerprint", "length(linked_fingerprint) = 64 "
                                                       "AND linked_fingerprint NOT GLOB '*[^0-9a-f]*'"),
                           name="ck_budget_payslips_linked_fingerprint"),
        sa.CheckConstraint("draft_expires_at IS NULL OR (typeof(draft_expires_at) = 'real' AND draft_expires_at >= 0)",
                           name="ck_budget_payslips_draft_expiry"),
        sa.CheckConstraint("typeof(version) = 'integer' AND version >= 1", name="ck_budget_payslips_version"),
        sa.CheckConstraint("typeof(created_at) = 'real' AND typeof(updated_at) = 'real'",
                           name="ck_budget_payslips_timestamps"),
    )
    op.create_index(_PERIOD_INDEX, _PAYSLIPS, ["owner", "pay_period", "id"])
    op.create_index(_LINK_INDEX, _PAYSLIPS, ["linked_account_id", "linked_entry_ref"], unique=True,
                    sqlite_where=sa.text("linked_account_id IS NOT NULL"))
    op.create_table(
        _COMPONENTS,
        sa.Column("payslip_id", sa.String(), primary_key=True),
        sa.Column("code", sa.String(), primary_key=True),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("amount", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["payslip_id", "owner"], [f"{_PAYSLIPS}.id", f"{_PAYSLIPS}.owner"],
                                name="fk_budget_payslip_components_payslip_owner", ondelete="CASCADE"),
        sa.CheckConstraint(_required_text("payslip_id", "owner", "code"),
                           name="ck_budget_payslip_components_key_types"),
        sa.CheckConstraint(f"code IN ({', '.join(repr(code) for code in _COMPONENT_CODES)})",
                           name="ck_budget_payslip_components_code"),
        sa.CheckConstraint(_money_check("amount", nullable=False), name="ck_budget_payslip_components_amount"),
    )


def downgrade() -> None:
    op.drop_table(_COMPONENTS)
    op.drop_index(_LINK_INDEX, table_name=_PAYSLIPS)
    op.drop_index(_PERIOD_INDEX, table_name=_PAYSLIPS)
    op.drop_table(_PAYSLIPS)
