"""Category evidence for uncategorised transactions in the owner's analytics snapshot."""
from __future__ import annotations

from collections import Counter, defaultdict
import re

from sqlalchemy import and_, select

from .. import db
from . import analytics_core as core
from .receipt_group_solver import MAX_GROUP_SIZE
from .receipt_parser import chain_for, fold_text as fold_without_diacritics

_WORD = re.compile(r"[^\W_]+")
_SKIP_KINDS = frozenset({"excluded", "transfer"})
_GENERIC_BANK_WORDS = frozenset({
    "wplata", "wplaty", "wyplata", "wyplaty", "przelew", "przelewu", "przelewy", "oplata", "oplaty",
    "prowizja", "prowizje", "platnosc", "platnosci", "zaplata", "zaplaty", "transakcja", "transakcje", "transakcji",
    "bankowa", "bankowy", "bankowe", "krajowa", "krajowy", "krajowe", "internetowa", "internetowy", "internetowe",
    "karta", "karte", "karty", "kartowa", "kartowy", "kartowe", "blik", "przychodzacy", "wychodzacy", "polecenie",
    "gotowka", "gotowki", "gotowkowa", "gotowkowy", "bankomat", "bankomatu", "z", "za", "na", "do",
    "deposit", "withdrawal", "transfer", "payment", "fee", "charge", "bank", "card", "debit", "credit", "online",
    "domestic", "incoming", "outgoing", "transaction", "cash", "direct",
})
MAX_RECEIPT_LINKS = core.MAX_ROWS * (MAX_GROUP_SIZE + 1)


def _words(text):
    return _WORD.findall(core.fold_text(text))


def _row_key(row):
    return row["account_id"], row["entry_reference"]


def _group_key(row):
    # The projection computes these via analytics_core.match_texts, just as it does for rules.
    texts = row["_match_texts"]
    if texts["counterparty_name"]:
        return texts["counterparty_name"]
    description = texts["description"]
    words = _WORD.findall(fold_without_diacritics(description))
    # A description made only of banking labels and numbers supplies no usable rule needle.
    return "" if all(word in _GENERIC_BANK_WORDS or word.isdecimal() for word in words) else description


def _display_name(rows):
    for row in rows:
        if row["_match_texts"]["counterparty_name"]:
            return core.counterparty_name(row["payload"], row["metadata"])
    return ""


def _majority(counts):
    return min(counts, key=lambda category: (-counts[category], category), default=None)


def _receipt_merchants(session, owner):
    receipt, shop = db.BudgetReceipt, db.BudgetShop
    group, member = db.BudgetReceiptLinkGroup, db.BudgetReceiptLinkMember
    accounts = select(db.BudgetAccount.id).where(db.BudgetAccount.owner == owner, db.BudgetAccount.enabled)
    direct = select(receipt.linked_account_id.label("account_id"), receipt.linked_entry_ref.label("entry_reference"),
                    receipt.id.label("receipt_id")).where(
                        receipt.owner == owner, receipt.status == "confirmed", receipt.linked_account_id.in_(accounts),
                    )
    grouped = select(group.account_id, group.entry_reference, member.receipt_id).join_from(group, member, and_(
        member.group_id == group.id, member.owner == owner,
    )).where(group.owner == owner, group.status == "confirmed", group.account_id.in_(accounts))
    links = direct.union_all(grouped).subquery()
    query = (select(links.c.account_id, links.c.entry_reference, shop.chain_key, shop.name,
                    receipt.raw_shop_name, receipt.raw_nip)
             .select_from(links).join(receipt, and_(receipt.id == links.c.receipt_id, receipt.owner == owner))
             .outerjoin(shop, and_(shop.id == receipt.shop_id, shop.owner == owner))
             .where(receipt.status == "confirmed", receipt.document_kind != "payment_confirmation")
             .limit(MAX_RECEIPT_LINKS + 1).execution_options(yield_per=1000))
    for index, (account, reference, chain, shop_name, raw_name, nip) in enumerate(session.execute(query)):
        if index == MAX_RECEIPT_LINKS:
            raise core.AnalyticsError("budget_analytics_limit", 413)
        merchant = chain or chain_for(raw_name, nip) or shop_name or raw_name or ""
        key = " ".join(_words(merchant))
        if key:
            yield (account, reference), key


def _receipt_categories(session, owner, pending, categorised):
    # Receipts have no category assignment. Use the categories of transactions linked to the same chain or shop.
    target_merchants = set()
    merchant_history = defaultdict(set)
    for row, merchant in _receipt_merchants(session, owner):
        if row in pending:
            target_merchants.add((row, merchant))
        elif row in categorised:
            merchant_history[merchant].add(row)
    merchant_categories = {
        merchant: _majority(Counter(categorised[row] for row in merchant_history[merchant]))
        for merchant in {merchant for _, merchant in target_merchants}
    }
    votes = defaultdict(Counter)
    for row, merchant in target_merchants:
        category = merchant_categories[merchant]
        if category is not None:
            votes[pending[row]][category] += 1
    return votes


def _rule_patterns(rules, categories):
    patterns = defaultdict(list)
    for index, rule in enumerate(rules):
        if (rule["enabled"] and rule["category_id"] in categories
                and rule["field"] in ("counterparty_name", "description")):
            terms = set(_words(rule["value"]))
            pattern = (index, len(terms), rule["category_id"])
            for term in terms:
                patterns[term].append(pattern)
    return patterns


def _suggestion(key, history_votes, receipt_votes, patterns):
    for source, votes in (("history", history_votes), ("receipt", receipt_votes)):
        category = _majority(votes[key])
        if category is not None:
            return {"category_id": category, "source": source}
    # More shared terms win, then fewer extraneous terms, then normal rule priority order.
    scores = Counter(pattern for term in set(_words(key)) for pattern in patterns.get(term, ()))
    nearest = max(scores, key=lambda pattern: (scores[pattern], -pattern[1], -pattern[0]), default=None)
    return {"category_id": nearest[2], "source": "rule"} if nearest is not None else None


def groups(session, snapshot, period_rows, *, include_receipts):
    eligible = [row for row in period_rows if row["payload"]["credit_debit_indicator"] == "DBIT"
                and row["effective"]["kind"] not in _SKIP_KINDS]
    grouped = defaultdict(list)
    for row in eligible:
        if row["effective"]["category_id"] is None:
            grouped[_group_key(row), row["payload"]["currency"]].append(row)
    if not grouped:
        return []
    # Keep merchant/category evidence across currencies while reporting amounts separately.
    match_keys = {key for key, _currency in grouped if key}
    categories = {row["id"] for row in snapshot["categories"] if not row["archived"]}
    history_votes = defaultdict(Counter)
    categorised = {}
    for row in eligible:
        category = row["effective"]["category_id"]
        if category in categories:
            categorised[_row_key(row)] = category
            key = _group_key(row)
            if key in match_keys:
                history_votes[key][category] += 1
    pending = {_row_key(row): key for (key, _currency), rows in grouped.items() if key for row in rows}
    receipt_votes = (_receipt_categories(session, snapshot["owner"], pending, categorised)
                     if include_receipts and pending else defaultdict(Counter))
    patterns = _rule_patterns(snapshot["rules"], categories)
    return [{"counterparty_key": key,
             "counterparty_name": _display_name(rows),
             "amounts": [{"amount": row["payload"]["amount"], "currency": currency} for row in rows],
             "suggestion": _suggestion(key, history_votes, receipt_votes, patterns) if key else None}
            for (key, currency), rows in grouped.items()]
