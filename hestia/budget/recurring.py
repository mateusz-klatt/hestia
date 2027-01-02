"""Pure recurring-charge hint detection: evidence-backed hints only, never decisions.

The caller passes canonical observations of the owner's selected accounts and
marks entries that cannot support hints (pending, uncertain, undated) as
ineligible. Only booked DBIT expenses with a non-zero exact decimal amount and
deterministic merchant evidence (structured counterparty name, falling back to
remittance description) are grouped, separately per account, currency and label
source.

A hint requires at least three observed monthly occurrences across at least
three distinct calendar months with consecutive gaps in [23, 38] days. A monthly
history may change its amount. A stable reference can connect established
histories at a label change when the cadence and amounts agree. Overlapping
charges on the same account first separate unambiguous monthly cadence lanes
before allowing amount transitions, and otherwise retain independent fixed-amount
histories. Other short-gap clusters (weekly/bi-weekly charges, frequent
purchases, duplicate charges) are rejected. Hints show every observed
occurrence as evidence and never assert that a subscription is unwanted or
unused.

Errors carry fixed messages and never echo amounts, references, descriptions or
identifiers.
"""
from __future__ import annotations

import calendar
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from itertools import groupby
import re
import unicodedata

from .loan_references import _reference_tokens as _loan_reference_spans, is_fee_debit, normalized_loan_label

RULE_VERSION = 7
MIN_OCCURRENCES = 3
MIN_GAP_DAYS = 23
MAX_GAP_DAYS = 38
MAX_ENTRIES = 100_000
MAX_TEXT = 1024
MAX_DESCRIPTION = 512 * 1024
MAX_AMOUNT = 80
MAX_REFERENCE_TOKENS = 8
LABEL_SOURCES = ("counterparty_name", "description")
EFFECTIVE_KINDS = frozenset({"expense", "income", "refund", "excluded", "unclassified_credit", "transfer"})

_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)
_CURRENCY = re.compile(r"[A-Z]{3}", re.ASCII)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_FINGERPRINT = re.compile(r"[0-9a-f]{64}", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_REFERENCE_ID = re.compile(
    r"(?=[a-z0-9/-]{5,40}\Z)(?=.*[a-z])(?=.*[0-9]{4})[a-z0-9]+(?:[-/][a-z0-9]+)*"
)
_REFERENCE_MARKER_SUFFIX = r"\b\s*(?:(?:nr|numer|no|number)\b\.?\s*)?[:#]?\s*\Z"
_CONTRACT_PREFIX = re.compile(r"\b(?:polisa|polisy|policy|contract|umowa|umowy)" + _REFERENCE_MARKER_SUFFIX)
_NON_CONTRACT_PREFIX = re.compile(r"\b(?:klient[au]?|customer|client|account|rachunku)" + _REFERENCE_MARKER_SUFFIX)
_PREMIUM_TERM = r"(?:sk[łl]adk[aięą]|odnowieni[ea]|premium)"
_INSURANCE_CODE = r"(?:oc|ac|nnw)"
_INSURANCE_CONTEXT = re.compile(
    rf"\b(?:ubezpieczeni\w*|polis(?:[ayęą]|ie)|insurance|"
    rf"{_PREMIUM_TERM}\s+{_INSURANCE_CODE}|{_INSURANCE_CODE}\s+{_PREMIUM_TERM})\b"
)
_PREMIUM_WORD = re.compile(rf"\b{_PREMIUM_TERM}\b")
_YEAR_CODE = re.compile(r"[12][0-9]{3}")
_COMPACT_DATE = re.compile(r"[0-9]{4}(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])")
_PHONE_PREFIX = re.compile(r"(?:\btel\.?\s*+(?:[:=]\s*+)?\+?|\+48[\s-]*+|\+)\Z")
_INLINE_PHONE = re.compile(r"tel[-/]?[0-9]")


class RecurringInputError(ValueError):
    """Malformed or out-of-scope input; the message never contains input values."""

    def __init__(self):
        super().__init__("Invalid recurring charge input")


class RecurringLimitError(ValueError):
    """Too many entries to examine; no partial result is returned."""

    def __init__(self):
        super().__init__("Recurring charge detection limit exceeded")


@dataclass(frozen=True, repr=False)
class RecurringEntry:
    owner: str
    account_id: str
    entry_reference: str
    amount: str
    currency: str
    direction: str
    effective_kind: str
    date: str
    fingerprint: str
    counterparty_name: str | None = None
    description: str = ""
    eligible: bool = True
    receipt_merchant: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.account_id, self.entry_reference)


@dataclass(frozen=True, repr=False)
class RecurringOccurrence:
    account_id: str
    entry_reference: str
    date: str
    fingerprint: str


@dataclass(frozen=True, repr=False)
class RecurringHint:
    label: str
    normalized_label: str
    label_source: str
    amount: str
    currency: str
    cadence: str
    occurrence_count: int
    distinct_months: int
    first_date: str
    last_date: str
    min_gap_days: int
    max_gap_days: int
    account_ids: tuple[str, ...]
    evidence: tuple[RecurringOccurrence, ...]
    rule_version: int = RULE_VERSION
    observed_amounts: tuple[str, ...] = ()
    matching_only: bool = False
    receipt_label: bool = False
    match_evidence: tuple[RecurringOccurrence, ...] = ()
    remittance_fee: bool = False


@dataclass(frozen=True, repr=False)
class _Charge:
    day: int
    day_of_month: int
    year_month: tuple[int, int]
    occurrence: RecurringOccurrence
    display_label: str
    label_source: str
    amount: str
    references: dict[str, bool]  # Whether each token is structured or explicitly contract-marked.
    receipt_merchant: bool
    contract_ids: frozenset[str]  # Remittance loan/contract/account ids, including 26-digit NRBs.
    remittance_fee: bool = False


def _text(value, maximum=MAX_TEXT):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or _CONTROL.search(value):
        raise RecurringInputError()
    return value


def _reference(value):
    """Entry references are opaque bank values: kept verbatim, as the normaliser stores them."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TEXT:
        raise RecurringInputError()
    return value


def _key(value):
    if not isinstance(value, tuple) or len(value) != 2:
        raise RecurringInputError()
    return (_text(value[0]), _reference(value[1]))


def _amount(value):
    """Canonical exact decimal string: equal values compare equal as strings, no float or Decimal context."""
    if not isinstance(value, str) or len(value) > MAX_AMOUNT or not _AMOUNT.fullmatch(value):
        raise RecurringInputError()
    integer, _, fraction = value.partition(".")
    integer, fraction = integer.lstrip("0") or "0", fraction.rstrip("0")
    return integer + ("." + fraction if fraction else "")


def _parse_date(value):
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise RecurringInputError()
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise RecurringInputError() from None
    return parsed.toordinal(), parsed.day, (parsed.year, parsed.month)


def _clean_label(value):
    return " ".join(_CONTROL.sub(" ", unicodedata.normalize("NFC", value)).split())


def _label(counterparty_name, description):
    if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
        raise RecurringInputError()
    if counterparty_name is not None:
        if not isinstance(counterparty_name, str) or len(counterparty_name) > MAX_TEXT:
            raise RecurringInputError()
        cleaned = _clean_label(counterparty_name)
        if cleaned:
            return "counterparty_name", cleaned, cleaned.casefold()
    cleaned = _clean_label(description)
    return ("description", cleaned, cleaned.casefold()) if cleaned else None


def _is_reference_number(digits, whole_amount, phone_context):
    return (
        4 <= len(digits) <= 32
        and len(digits) != 26  # Polish NRB, including the numeric part of a PL IBAN.
        and _YEAR_CODE.fullmatch(digits) is None
        and _COMPACT_DATE.fullmatch(digits) is None
        and digits.lstrip("0") != whole_amount
        and not (phone_context and len(digits) in (9, 11))
    )


def _remittance_word_spans(value: str) -> Iterator[tuple[int, int]]:
    start = None
    for index, character in enumerate(value):
        if character.isalnum() or character == "_":
            if start is None:
                start = index
        elif start is not None:
            yield start, index
            start = None
    if start is not None:
        yield start, len(value)


def _remittance_tokens(value: str) -> Iterator[tuple[int, str]]:
    """Scan word spans and join adjacent runs across a single allowed separator."""
    words = _remittance_word_spans(value)
    first = next(words, None)
    if first is None:
        return
    start, end = first
    for left, right in words:
        if left == end + 1 and (
            value[end] in "-/"
            or (value[end] in ".," and value[end - 1].isdecimal() and value[left].isdecimal())
        ):
            end = right
        else:
            yield start, value[start:end]
            start, end = left, right
    yield start, value[start:end]


def _ascii_digit_runs(value: str) -> Iterator[str]:
    for is_digit, characters in groupby(value, key=lambda character: "0" <= character <= "9"):
        if is_digit:
            yield "".join(characters)


def _reference_tokens(amount, *values):
    whole_amount = amount.partition(".")[0]
    references = {}
    for value in values:
        folded = value.casefold()
        for start, token in _remittance_tokens(folded):
            prefix = folded[max(0, start - 64):start]
            if _NON_CONTRACT_PREFIX.search(prefix):
                continue
            explicit = True
            # Short numeric references require a contract marker. Longer
            # unmarked numbers are candidates for insurance bridges only.
            if token.isascii() and token.isdecimal():
                explicit = _CONTRACT_PREFIX.search(prefix) is not None
                if len(token) < (6 if explicit else 8):
                    continue
            elif not _REFERENCE_ID.fullmatch(token):
                continue
            phone_context = bool(_PHONE_PREFIX.search(prefix) or _INLINE_PHONE.match(token))
            if any(_is_reference_number(digits, whole_amount, phone_context)
                   for digits in _ascii_digit_runs(token)):
                references[token] = explicit or references.get(token, False)
                if len(references) == MAX_REFERENCE_TOKENS:
                    return references
    return references


def _remittance_contract_ids(description):
    """Loan, contract and account identifiers from remittance text, including 26-digit NRBs."""
    if not description:
        return frozenset()
    return frozenset(token for _, token in _loan_reference_spans(description))


def _qualifies_debit(debit_ids, latest_ids):
    """Exact identifier-set equality: no suffix forms, no missing or extra identifiers."""
    return bool(latest_ids) and debit_ids == latest_ids


def _scope(owner, selected_accounts, max_entries):
    owner = _text(owner)
    if not isinstance(selected_accounts, (set, frozenset)):
        raise RecurringInputError()
    accounts = frozenset(_text(account) for account in selected_accounts)
    if type(max_entries) is not int or max_entries < 0:
        raise RecurringInputError()
    return owner, accounts


def _validated_charge(owner, entry, accounts, seen):
    if not isinstance(entry, RecurringEntry) or entry.owner != owner:
        raise RecurringInputError()
    key = _key(entry.key)
    if key in seen or type(entry.eligible) is not bool:
        raise RecurringInputError()
    seen.add(key)
    if not entry.eligible:
        return None
    if (entry.account_id not in accounts or entry.direction not in ("DBIT", "CRDT")
            or entry.effective_kind not in EFFECTIVE_KINDS
            or not isinstance(entry.currency, str) or not _CURRENCY.fullmatch(entry.currency)
            or not isinstance(entry.fingerprint, str) or not _FINGERPRINT.fullmatch(entry.fingerprint)):
        raise RecurringInputError()
    amount = _amount(entry.amount)
    day, day_of_month, year_month = _parse_date(entry.date)
    merchant = _label(entry.counterparty_name, entry.description)
    if entry.direction != "DBIT" or entry.effective_kind != "expense" or amount == "0" or merchant is None:
        return None
    source, display, normalized = merchant
    occurrence = RecurringOccurrence(entry.account_id, entry.entry_reference, entry.date, entry.fingerprint)
    reference_texts = ((entry.description, display) if source == "counterparty_name" and not entry.receipt_merchant
                       else (entry.description,))
    references = _reference_tokens(amount, *reference_texts)
    remittance_fee = not entry.receipt_merchant and is_fee_debit(normalized_loan_label(entry.description))
    return (
        (entry.account_id, entry.currency, source, normalized),
        _Charge(day, day_of_month, year_month, occurrence, display, source, amount, references,
                entry.receipt_merchant, _remittance_contract_ids(entry.description), remittance_fee),
    )


def _groups(owner, entries, accounts, max_entries):
    if not isinstance(entries, Iterable) or isinstance(entries, (str, bytes, Mapping)):
        raise RecurringInputError()
    seen, groups = set(), {}
    for count, entry in enumerate(entries, 1):
        if count > max_entries:
            raise RecurringLimitError()
        item = _validated_charge(owner, entry, accounts, seen)
        if item is not None:
            group_key, charge = item
            groups.setdefault(group_key, []).append(charge)
    return groups


def _clusters(items):
    ordered = sorted(items, key=lambda item: (item.day, item.occurrence.account_id, item.occurrence.entry_reference))
    clusters = [[ordered[0]]]
    for item in ordered[1:]:
        if item.day - clusters[-1][-1].day > MAX_GAP_DAYS:
            clusters.append([item])
        else:
            clusters[-1].append(item)
    return clusters


def _build_hint(currency, cluster, match_evidence=()):
    latest = cluster[-1]
    gaps = [right.day - left.day for left, right in zip(cluster, cluster[1:])]
    return RecurringHint(
        label=latest.display_label,
        normalized_label=latest.display_label.casefold(),
        label_source=latest.label_source,
        amount=latest.amount,
        currency=currency,
        cadence="monthly",
        occurrence_count=len(cluster),
        distinct_months=len({item.year_month for item in cluster}),
        first_date=cluster[0].occurrence.date,
        last_date=cluster[-1].occurrence.date,
        min_gap_days=min(gaps),
        max_gap_days=max(gaps),
        account_ids=tuple(sorted({item.occurrence.account_id for item in cluster})),
        evidence=tuple(item.occurrence for item in cluster),
        observed_amounts=tuple(item.amount for item in cluster),
        receipt_label=latest.receipt_merchant,
        match_evidence=match_evidence,
        remittance_fee=all(item.remittance_fee for item in cluster),
    )


def _dom_distance(left: _Charge, right: _Charge) -> int:
    left_clamped = min(left.day_of_month, calendar.monthrange(*right.year_month)[1])
    right_clamped = min(right.day_of_month, calendar.monthrange(*left.year_month)[1])
    return min(abs(right.day_of_month - left_clamped), abs(left.day_of_month - right_clamped))


def _is_strict_monthly_lane(lane):
    if len(lane) < MIN_OCCURRENCES:
        return False
    for left, right in zip(lane, lane[1:]):
        if left.year_month >= right.year_month or not (MIN_GAP_DAYS <= right.day - left.day <= MAX_GAP_DAYS):
            return False
    return True


def _is_submonthly_rhythm(raw_gaps, lanes):
    if max(raw_gaps) > 15 or max(raw_gaps) - min(raw_gaps) > 2:
        return False
    return all(
        right.day - left.day <= 29
        for lane in lanes
        for left, right in zip(lane, lane[1:])
        if calendar.monthrange(*left.year_month)[1] >= 30
    )


def _cadence_lanes(cluster, raw_gaps):
    n = len(cluster)
    if n < 2 * MIN_OCCURRENCES:
        return None
    all_edges = []
    tight_edges = []
    for i, left in enumerate(cluster):
        for j in range(i + 1, n):
            right = cluster[j]
            gap = right.day - left.day
            if gap > MAX_GAP_DAYS:
                break
            if gap >= MIN_GAP_DAYS and left.year_month < right.year_month:
                dist = _dom_distance(left, right)
                all_edges.append((i, j, dist))
                if dist <= 4:
                    tight_edges.append((i, j))
    for edges, check_unused in (
        ([(i, j) for i, j, _ in all_edges], False),
        (tight_edges, True),
    ):
        succ, pred, unique = {}, {}, True
        for i, j in edges:
            if i in succ or j in pred:
                unique = False
                break
            succ[i] = j
            pred[j] = i
        if not unique:
            continue
        if check_unused:
            used = set(edges)
            if any((i, j) not in used and dist <= 5 for i, j, dist in all_edges):
                continue
        lanes = []
        for i in range(n):
            if i not in pred:
                lane = []
                cur = i
                while cur is not None:
                    lane.append(cluster[cur])
                    cur = succ.get(cur)
                if len(lane) < MIN_OCCURRENCES:
                    lanes = None
                    break
                lanes.append(lane)
        if lanes is not None and not _is_submonthly_rhythm(raw_gaps, lanes):
            return lanes
    return None


def _same_monthly_cadence(left, right):
    return (
        left.year_month < right.year_month
        and MIN_GAP_DAYS <= right.day - left.day <= MAX_GAP_DAYS
        and _dom_distance(left, right) <= 5
    )


def _merge_sequential_lanes(lanes):
    ordered = sorted(lanes, key=lambda lane: (lane[0].day, lane[0].occurrence.entry_reference))
    while True:
        merged_pair = None
        for i, left in enumerate(ordered):
            next_candidates = [j for j, right in enumerate(ordered)
                               if j != i and _same_monthly_cadence(left[-1], right[0])]
            if len(next_candidates) == 1:
                target = next_candidates[0]
                right = ordered[target]
                prev_candidates = [k for k, other in enumerate(ordered)
                                   if k != target and _same_monthly_cadence(other[-1], right[0])]
                if len(prev_candidates) == 1:
                    merged_pair = (i, target)
                    break
        if merged_pair is None:
            return ordered
        i, target = merged_pair
        combined = ordered[i] + ordered[target]
        ordered = [lane for idx, lane in enumerate(ordered) if idx not in (i, target)]
        ordered.append(combined)
        ordered.sort(key=lambda lane: (lane[0].day, lane[0].occurrence.entry_reference))


def _fixed_fallback_lanes(cluster, raw_gaps):
    by_amount = {}
    for item in cluster:
        by_amount.setdefault(item.amount, []).append(item)
    if len(by_amount) == 1:
        return ()
    fixed_lanes = []
    leftover = []
    for charges in by_amount.values():
        for fixed_cluster in _clusters(charges):
            if _is_strict_monthly_lane(fixed_cluster):
                fixed_lanes.append(fixed_cluster)
            else:
                leftover.extend(fixed_cluster)
    if not fixed_lanes:
        return ()
    if leftover:
        recovered = []
        for rem_cluster in _clusters(leftover):
            if _is_strict_monthly_lane(rem_cluster):
                recovered.append(rem_cluster)
                continue
            rem_gaps = [right.day - left.day for left, right in zip(rem_cluster, rem_cluster[1:])]
            sub_lanes = _cadence_lanes(rem_cluster, rem_gaps) if rem_gaps else None
            if sub_lanes is not None:
                recovered.extend(sub_lanes)
            else:
                recovered = None
                break
        if recovered:
            fixed_lanes.extend(recovered)
    merged = _merge_sequential_lanes(fixed_lanes)
    if _is_submonthly_rhythm(raw_gaps, merged):
        return ()
    return merged


def _cluster_monthly_lanes(cluster):
    if len(cluster) < MIN_OCCURRENCES:
        return (), ()
    raw_gaps = [right.day - left.day for left, right in zip(cluster, cluster[1:])]
    if min(raw_gaps) >= MIN_GAP_DAYS:
        return ((cluster,) if len({item.year_month for item in cluster}) >= MIN_OCCURRENCES else ()), ()
    if len(cluster) == MIN_OCCURRENCES or max(raw_gaps) <= 8:
        return (), ()
    found = _cadence_lanes(cluster, raw_gaps)
    if found is None:
        found = _fixed_fallback_lanes(cluster, raw_gaps)
    return (found, ()) if found else ((), _cadence_regime_segments(cluster))


def _split_monthly_lanes(items):
    lanes, recovered = [], []
    if len(items) < MIN_OCCURRENCES:
        return lanes, recovered
    for cluster in _clusters(items):
        found, regime = _cluster_monthly_lanes(cluster)
        lanes.extend(found)
        recovered.extend(regime)
    return lanes, recovered


def _monthly_lanes(items):
    lanes, _ = _split_monthly_lanes(items)
    yield from lanes


def _cadence_regime_segments(items):
    """Split a label group at consecutive pairs that are not the same monthly cadence."""
    ordered = sorted(items, key=lambda item: (item.day, item.occurrence.account_id, item.occurrence.entry_reference))
    segments, current = [], []
    for item in ordered:
        if current and _same_monthly_cadence(current[-1], item):
            current.append(item)
        else:
            if len(current) >= MIN_OCCURRENCES:
                segments.append(current)
            current = [item]
    if len(current) >= MIN_OCCURRENCES:
        segments.append(current)
    return segments


def _lane_contract_ids(lane):
    ids = set(lane[0].contract_ids)
    for item in lane[1:]:
        ids.intersection_update(item.contract_ids)
    return frozenset(ids)


def _label_lanes(items):
    lanes, recovered_clusters = _split_monthly_lanes(items)
    if lanes:
        return [
            *((lane, (), True) for lane in lanes),
            *((lane, (), False) for lane in recovered_clusters),
        ]

    # References can distinguish parallel contracts with identical label,
    # dates and amounts when the label alone offers no cadence lane.
    by_reference = defaultdict(list)
    for item in items:
        for reference, explicit in item.references.items():
            if explicit:
                by_reference[reference].append(item)
    candidates = [lane for _, charges in sorted(by_reference.items()) for lane in _monthly_lanes(charges)]
    matches = Counter(item.occurrence for lane in candidates for item in lane)
    referenced = [lane for lane in candidates if all(matches[item.occurrence] == 1 for item in lane)]
    if referenced or len(items) < 2 * MIN_OCCURRENCES:
        return [(lane, (), True) for lane in referenced]

    # A day-of-month shift can make cadence uniqueness fail for the whole group.
    # Recover each contiguous monthly run of at least three occurrences, then keep
    # only the latest regime as the projecting hint. Earlier recovered debits stay
    # matching evidence only when their own remittance carries exactly this regime's
    # loan, contract and account identifiers (no suffixes, no extra or missing ids).
    recovered = [lane for segment in _cadence_regime_segments(items) for lane in _monthly_lanes(segment)]
    if not recovered:
        return recovered
    latest_day = max(item.day for lane in recovered for item in lane)
    latest = [lane for lane in recovered if any(item.day == latest_day for item in lane)]
    used = {item.occurrence for lane in latest for item in lane}
    older = [lane for lane in recovered if all(item.occurrence not in used for item in lane)]
    result = []
    for lane in latest:
        latest_ids = _lane_contract_ids(lane)
        extra = []
        for older_lane in older:
            extra.extend(
                item.occurrence
                for item in sorted(older_lane, key=lambda item: (item.day, item.occurrence.account_id,
                                                                item.occurrence.entry_reference))
                if _qualifies_debit(item.contract_ids, latest_ids)
            )
        result.append((lane, tuple(extra), False))
    return result


def _conflicting_references(lanes, candidates):
    labels_by_month = {}
    conflicts = set()
    for (account, currency, _, label), lane in lanes:
        for item in lane:
            for reference in item.references:
                key = (account, currency, reference)
                if key in candidates:
                    slot = (*key, item.year_month)
                    if labels_by_month.setdefault(slot, label) != label:
                        conflicts.add(key)
    return conflicts


def _within_bridge_drift(amount, baseline):
    # Ten percent allows modest renewal adjustments. Fractions preserve the
    # inclusive boundary for every supported amount.
    return abs(amount - baseline) * 10 <= baseline


def _has_bridge_context(reference, left_label, right_label, left, right):
    if all(item.references[reference] for run in (left, right) for item in run):
        return True

    # A long number can be shared by a customer's unrelated services. Require
    # insurance context on both labels, with at least one explicit insurance
    # term or a coverage code next to a premium or renewal term.
    left_insurance = _INSURANCE_CONTEXT.search(left_label) is not None
    right_insurance = _INSURANCE_CONTEXT.search(right_label) is not None
    return (
        left_insurance and (right_insurance or _PREMIUM_WORD.search(right_label) is not None)
        or right_insurance and _PREMIUM_WORD.search(left_label) is not None
    )


def _bridge_prefix_end(reference, runs, start):
    """Return the first run index after the bridge starting at start."""
    anchor = Fraction(runs[start][1][-1].amount)
    for index in range(start + 1, len(runs)):
        left_key, left = runs[index - 1]
        right_key, right = runs[index]
        if left_key[3] == right_key[3] or not _same_monthly_cadence(left[-1], right[0]):
            return index
        if not _has_bridge_context(reference, left_key[3], right_key[3], left, right):
            return index
        previous, current = Fraction(left[-1].amount), Fraction(right[0].amount)
        if not _within_bridge_drift(current, anchor):
            return index
        # An exact return uses the same band as the outbound adjustment so
        # a 10% decrease followed by restoration is reversible.
        if not _within_bridge_drift(current, previous):
            if current != anchor or not _within_bridge_drift(previous, anchor):
                return index
    return len(runs)


def _bridgeable_reference_indices(lanes, indices):
    """Keep lanes that can form a consecutive monthly-cadence bridge for this reference."""
    ordered = sorted(indices, key=lambda index: (lanes[index][1][0].day, index))
    kept = set()
    for left, right in zip(ordered, ordered[1:]):
        if _same_monthly_cadence(lanes[left][1][-1], lanes[right][1][0]):
            kept.add(left)
            kept.add(right)
    return [index for index in indices if index in kept]


def _reference_bridges(lanes):
    by_reference = defaultdict(list)
    for index, ((account, currency, _, _), lane) in enumerate(lanes):
        references = set(lane[0].references).intersection(*(item.references for item in lane[1:]))
        for reference in references:
            by_reference[account, currency, reference].append(index)

    candidates = {key: indices for key, indices in by_reference.items()
                  if len({lanes[index][0][3] for index in indices}) > 1}
    if not candidates:
        return
    conflicts = _conflicting_references(lanes, candidates)
    # Cadence-incompatible neighbours score as non-competing, but the walk still
    # sees every original run so an intervening parallel lane can split chains.
    scored = {key: _bridgeable_reference_indices(lanes, indices)
              for key, indices in candidates.items()}
    scored = {key: indices for key, indices in scored.items()
              if len({lanes[index][0][3] for index in indices}) > 1}
    matches = Counter(index for key, indices in scored.items() if key not in conflicts for index in indices)
    for key, indices in sorted(candidates.items()):
        if key in conflicts or key not in scored or any(matches[index] != 1 for index in scored[key]):
            continue
        ordered = sorted(indices, key=lambda index: lanes[index][1][0].day)
        runs = [lanes[index] for index in ordered]
        start = 0
        while start < len(runs):
            end = _bridge_prefix_end(key[2], runs, start)
            if end - start >= 2:
                combined = [item for _, run in runs[start:end] for item in run]
                yield ordered[start:end], key[1], combined
            start = end


def _hint_sort_key(hint):
    return (hint.currency, hint.normalized_label, hint.label_source,
            hint.amount, hint.first_date, hint.last_date, hint.account_ids)


def detect_recurring_charges(owner: str, entries: Iterable[RecurringEntry],
                             selected_accounts: set[str] | frozenset[str], *,
                             max_entries: int = MAX_ENTRIES) -> tuple[RecurringHint, ...]:
    """Return evidence-backed monthly recurring-charge hints, deterministically ordered.

    Only eligible DBIT expense entries on ``selected_accounts`` with non-zero exact
    amounts and non-empty merchant evidence (``counterparty_name`` preferred over
    ``description``) are considered. Entries are separated by account and currency,
    and ordinarily by label source and normalized label. Each hint requires at
    least three monthly occurrences across at least three distinct calendar
    months with consecutive date gaps in [23, 38] days. Amounts can vary freely
    within a label, and the latest amount is used for the estimate. Overlapping
    charges on the same account separate unambiguous cadence lanes first, and
    otherwise retain independently monthly fixed-amount histories. When a label
    group still has no lane, a day-of-month regime change splits it into
    contiguous monthly segments of at least three occurrences and emits only
    the latest regime as a projecting hint; such a recovered regime never joins a
    reference bridge. A recovered historical debit remains
    matching evidence only when its remittance carries exactly the same set of
    loan, contract and account identifiers as that regime; bridged hints carry
    no historical matching evidence.
    A reference can connect established
    runs with different labels, the same account, currency and cadence, and
    amount drift within ten percent at the bridge. Cadence-incompatible
    histories do not count as competing bridges, but they still bound a walk.
    A bare number without a contract marker requires insurance context on both
    labels. A rejected boundary leaves the established prefix joined and starts
    a fresh walk with its own initial amount.
    """
    owner, accounts = _scope(owner, selected_accounts, max_entries)
    groups = _groups(owner, entries, accounts, max_entries)
    prepared = [(key, lane, extra, bridgeable) for key, items in sorted(groups.items())
                for lane, extra, bridgeable in _label_lanes(items)]
    lanes = [(key, lane) for key, lane, _extra, _bridgeable in prepared]
    extras = [extra for _key, _lane, extra, _bridgeable in prepared]
    # Runs recovered from a due-day regime change are invisible to bridging, so
    # bridges between all other runs form exactly as they did before recovery.
    bridgeable = [index for index, item in enumerate(prepared) if item[3]]
    hints, used = [], set()
    for positions, currency, lane in _reference_bridges([lanes[index] for index in bridgeable]):
        indices = [bridgeable[position] for position in positions]
        # Only recovered runs carry older-regime evidence, and they never bridge.
        hints.append(_build_hint(currency, lane))
        used.update(indices)
    hints.extend(_build_hint(key[1], lane, extras[index])
                 for index, (key, lane) in enumerate(lanes) if index not in used)
    hints.sort(key=_hint_sort_key)
    return tuple(hints)
