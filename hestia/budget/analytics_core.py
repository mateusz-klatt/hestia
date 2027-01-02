"""Pure analytics validation, material fingerprints and exact decimal arithmetic."""
from __future__ import annotations

from datetime import date
import hashlib
import hmac
import json
import re
import unicodedata

MAX_ROWS = 100_000
MAX_ROW_KEYS = 500
MAX_ROW_KEY_LENGTH = 1153
# Bump whenever rule matching or effective classification semantics change so stale
# previews, cursors and cached projections invalidate across deploys.
CLASSIFICATION_VERSION = 4
KINDS = frozenset({"auto", "expense", "income", "refund", "excluded"})
_FIELDS = frozenset({"description", "counterparty_name", "counterparty_account", "mcc"})
_MONEY = re.compile(r"-?[0-9]+(?:\.[0-9]+)?\Z", re.ASCII)
_CURRENCY = re.compile(r"[A-Z]{3}\Z", re.ASCII)
_PERIOD = re.compile(r"([0-9]{4})(?:-([0-9]{2}))?\Z", re.ASCII)
_DIGEST_ENCODER = json.JSONEncoder(sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
_CODES = frozenset({"budget_analytics_invalid_request", "budget_analytics_not_found", "budget_analytics_conflict",
                    "budget_analytics_source_changed", "budget_analytics_stale_preview", "budget_analytics_stale_cursor", "budget_analytics_preview_expired",
                    "budget_analytics_leg_reserved", "budget_analytics_limit", "budget_analytics_data_error",
                    "budget_analytics_rule_key_unavailable", "budget_analytics_unavailable"})


class AnalyticsError(ValueError):
    """Fixed safe diagnostics without bank data, request text or provider identifiers."""

    def __init__(self, code="budget_analytics_invalid_request", status=400):
        self.code = code if isinstance(code, str) and code in _CODES else "budget_analytics_invalid_request"
        self.status = status if type(status) is int and status in (400, 404, 409, 413, 500, 503) else 400
        super().__init__(self.code)


def projection_digest(value):
    try:
        raw = _DIGEST_ENCODER.encode(value)
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise AnalyticsError() from None
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def _parts(value):
    if not isinstance(value, str) or len(value) > 256 or not _MONEY.fullmatch(value):
        raise AnalyticsError()
    integer, _, fraction = value.partition(".")
    negative = integer.startswith("-")
    digits = integer.removeprefix("-") + fraction
    coefficient = int(digits)
    return -coefficient if negative else coefficient, len(fraction)


def _format(coefficient, scale):
    negative = coefficient < 0
    digits = str(abs(coefficient)).zfill(scale + 1)
    if scale:
        integer, fraction = digits[:-scale], digits[-scale:].rstrip("0")
        result = integer + ("." + fraction if fraction else "")
    else:
        result = digits
    return "-" + result if negative and coefficient else result


def parse_row_keys(row_keys):
    """``account_id/entry_reference`` keys as sorted, unique pairs."""
    if row_keys is None:
        return None
    if not isinstance(row_keys, (list, tuple)) or not row_keys or len(row_keys) > MAX_ROW_KEYS:
        raise AnalyticsError()
    parsed = []
    for item in row_keys:
        if not isinstance(item, str) or len(item) < 3 or len(item) > MAX_ROW_KEY_LENGTH:
            raise AnalyticsError()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise AnalyticsError()
        acct_id, sep, entry_ref = item.partition("/")
        if not sep or not acct_id or not entry_ref or len(acct_id) > 128 or len(entry_ref) > 1024:
            raise AnalyticsError()
        parsed.append((acct_id, entry_ref))
    return tuple(sorted(set(parsed)))


def canonical_money(value):
    return _format(*_parts(value))


def sum_money(values):
    total, scale = 0, 0
    for count, value in enumerate(values, 1):
        if count > MAX_ROWS:
            raise AnalyticsError("budget_analytics_limit", 413)
        coefficient, current = _parts(value)
        if current > scale:
            total *= 10 ** (current - scale)
            scale = current
        total += coefficient * 10 ** (scale - current)
    return _format(total, scale)


def negate_money(value):
    coefficient, scale = _parts(value)
    return _format(-coefficient, scale)


def compare_money(first, second):
    left, ls = _parts(first)
    right, rs = _parts(second)
    scale = max(ls, rs)
    difference = left * 10 ** (scale - ls) - right * 10 ** (scale - rs)
    return (difference > 0) - (difference < 0)


# None: every non-empty label is its own summary entry. A canonical decimal string
# is a minimum absolute amount; smaller labelled rows stay in their category.
ONE_OFF_LABEL_LIMIT = 80
ONE_OFF_MIN_ABS = None
_ONE_OFF_HIDDEN = frozenset({"Cc", "Cf", "Cs"})


def _one_off_hidden(value):
    return any(unicodedata.category(char) in _ONE_OFF_HIDDEN for char in value)


def clean_one_off_label(value):
    """Normalize a one-off label. ``None`` and blank text clear it.

    The stored value is NFC, trimmed, at most 80 characters, and free of control
    characters. This never echoes the text: failures use the fixed analytics code.
    """
    if value is None:
        return None
    if not isinstance(value, str) or _one_off_hidden(value):
        raise AnalyticsError()
    normalized = unicodedata.normalize("NFC", value.strip())
    if _one_off_hidden(normalized):
        raise AnalyticsError()
    if not normalized:
        return None
    if len(normalized) > ONE_OFF_LABEL_LIMIT:
        raise AnalyticsError()
    return normalized


def stored_one_off_label(value):
    """Accept only a label that was already stored in canonical form."""
    if value is None:
        return None
    if not isinstance(value, str) or value != clean_one_off_label(value):
        raise AnalyticsError()
    return value


def _magnitude_below(amount, minimum):
    try:
        canonical = canonical_money(amount)
        floor = canonical_money(minimum)
    except AnalyticsError:
        return True
    if canonical.startswith("-"):
        canonical = canonical[1:]
    return compare_money(canonical, floor) < 0


def active_one_off_label(annotation, amount, *, minimum=ONE_OFF_MIN_ABS):
    """Label to split out of a category, or ``None`` when the row stays put.

    A stale annotation does not apply. ``minimum`` is an absolute decimal amount;
    ``None`` (the default) splits every labelled row.
    """
    if type(annotation) is not dict or annotation.get("stale") is True:
        return None
    label = annotation.get("label")
    if not isinstance(label, str) or not label:
        return None
    if minimum is not None and _magnitude_below(amount, minimum):
        return None
    return label


def active_budget_period(annotation):
    """The month that the owner chose for an income, or ``None``. A stale annotation does not apply."""
    if type(annotation) is not dict or annotation.get("stale") is True:
        return None
    return annotation.get("budget_period")


# Same construction as consent reconcile aliases: domain-separated SHA-256 of the
# session secret, then HMAC-SHA256. A distinct domain keeps the digests from
# matching a consent id. The digest is not stable across secret rotations.
_ONE_OFF_KEY_DOMAIN = b"hestia/budget/one-off-key/key/v1\0"
_ONE_OFF_PAYLOAD_PREFIX = b"hestia/budget/one-off-key/v1\n"


class _OneOffKey(str):
    def __new__(cls, value, members=()):
        instance = super().__new__(cls, value)
        instance.members = tuple(members)
        return instance


def one_off_key(members, secret):
    """Row identity for a labelled group. The label text is never part of the key.

    ``members`` are ``(account_id, entry_reference)`` pairs. Order does not matter.
    ``secret`` is the server session secret (the cursor secret). A missing or empty
    secret fails closed: the key is HMAC-SHA256, so a short entry reference cannot
    be reversed offline.
    """
    if not isinstance(secret, bytes) or not secret:
        raise AnalyticsError("budget_analytics_data_error", 500)
    pairs = []
    for account_id, entry_reference in members:
        if not isinstance(account_id, str) or not isinstance(entry_reference, str):
            raise AnalyticsError()
        pairs.append((account_id, entry_reference))
    pairs.sort()
    raw = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    key = hashlib.sha256(_ONE_OFF_KEY_DOMAIN + secret).digest()
    digest = hmac.new(key, _ONE_OFF_PAYLOAD_PREFIX + raw, hashlib.sha256).hexdigest()
    return _OneOffKey(digest, pairs)


_ACCOUNT_KEY_DOMAIN = b"hestia/budget/counterparty-account/key/v2\0"
_ACCOUNT_KEY_ID_DOMAIN = b"hestia/budget/counterparty-account/key-id/v1\0"
_ACCOUNT_PAYLOAD_PREFIX = b"hestia/budget/counterparty-account/v2\n"
_ACCOUNT_IDENTIFICATION = re.compile(r"[A-Z0-9]{6,128}\Z", re.ASCII)
_ACCOUNT_IBAN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}\Z", re.ASCII)
_ACCOUNT_POLISH_BBAN = re.compile(r"[0-9]{26}\Z", re.ASCII)
_ACCOUNT_SCHEME = re.compile(r"[A-Za-z0-9]{1,32}\Z", re.ASCII)
_ACCOUNT_MASK_TEXT = r"(?:[A-Z0-9]{2}\*\* … [A-Z0-9]{4}|\*\* … [A-Z0-9]{2})"
_ACCOUNT_MASK = re.compile(_ACCOUNT_MASK_TEXT + r"\Z", re.ASCII)
COUNTERPARTY_RULE_PREFIX = "cpacct:v2:"
_STORED_ACCOUNT = re.compile(r"cpacct:v2:([0-9a-f]{16}):([0-9a-f]{64}):(" + _ACCOUNT_MASK_TEXT + r")\Z", re.ASCII)


def normalize_counterparty_account(value):
    if not isinstance(value, str):
        raise AnalyticsError()
    normalized = "".join(value.replace("-", "").split()).upper()
    if _ACCOUNT_IDENTIFICATION.fullmatch(normalized) is None:
        raise AnalyticsError()
    return normalized


def canonical_counterparty_account(value, scheme=None):
    normalized = normalize_counterparty_account(value)
    if _ACCOUNT_IBAN.fullmatch(normalized):
        return "IBAN", normalized
    if (_ACCOUNT_POLISH_BBAN.fullmatch(normalized)
            and (scheme is None or (isinstance(scheme, str) and scheme.upper() == "BBAN"))):
        # A Polish NRB already includes the IBAN check digits, so the IBAN is PL plus those 26 digits.
        from .bank_metadata import _iban
        verified = _iban("PL" + normalized)
        if verified is not None:
            return "IBAN", verified
    if scheme is None:
        return "OTHER", normalized
    if not isinstance(scheme, str) or _ACCOUNT_SCHEME.fullmatch(scheme) is None:
        raise AnalyticsError()
    return scheme.upper(), normalized


def mask_counterparty_account(value):
    return _mask_normalized_account(normalize_counterparty_account(value))


def _mask_normalized_account(normalized):
    if len(normalized) < 12:
        return f"** … {normalized[-2:]}"
    return f"{normalized[:2]}** … {normalized[-4:]}"


def counterparty_key_id(secret):
    if not isinstance(secret, bytes) or not secret:
        raise AnalyticsError("budget_analytics_data_error", 500)
    return hashlib.sha256(_ACCOUNT_KEY_ID_DOMAIN + secret).hexdigest()[:16]


def _hmac_part(value):
    encoded = value.encode("utf-8")
    return len(encoded).to_bytes(4, "big") + encoded


def counterparty_account_key(value, secret, scheme=None, *, owner):
    canonical_scheme, normalized = canonical_counterparty_account(value, scheme)
    return _counterparty_account_digest(canonical_scheme, normalized, secret, owner)


def _counterparty_account_digest(canonical_scheme, normalized, secret, owner):
    if not isinstance(owner, str) or not owner:
        raise AnalyticsError()
    if not isinstance(secret, bytes) or not secret:
        raise AnalyticsError("budget_analytics_data_error", 500)
    key = hashlib.sha256(_ACCOUNT_KEY_DOMAIN + secret).digest()
    payload = _hmac_part(owner) + _hmac_part(canonical_scheme) + _hmac_part(normalized)
    return hmac.new(key, _ACCOUNT_PAYLOAD_PREFIX + payload, hashlib.sha256).hexdigest()


def counterparty_rule_value(key_id, key, masked):
    if (not isinstance(key_id, str) or not re.fullmatch(r"[0-9a-f]{16}", key_id, re.ASCII)
            or not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key, re.ASCII)
            or not isinstance(masked, str) or _ACCOUNT_MASK.fullmatch(masked) is None):
        raise AnalyticsError()
    return COUNTERPARTY_RULE_PREFIX + key_id + ":" + key + ":" + masked


def counterparty_rule_parts(value):
    match = _STORED_ACCOUNT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise AnalyticsError()
    return match.group(1), match.group(2), match.group(3)


def counterparty_rule_from_identification(value, secret, *, owner):
    canonical_scheme, normalized = canonical_counterparty_account(value)
    return counterparty_rule_value(counterparty_key_id(secret),
                                   counterparty_account_key(normalized, secret, canonical_scheme, owner=owner),
                                   mask_counterparty_account(normalized))


def counterparty_account_evidence(payload, metadata, secret, *, owner, account_cache=None):
    """Key and mask counterparty identities. A caller's cache is local to one owner and rule key."""
    field = "creditor_accounts" if payload.get("credit_debit_indicator") == "DBIT" else "debtor_accounts"
    evidence = {}
    for account in (metadata or {}).get(field, []):
        identification, scheme = account["identification"], account["scheme"]
        identity = (identification, scheme)
        pair = None if account_cache is None else account_cache.get(identity)
        if pair is None:
            try:
                canonical_scheme, normalized = canonical_counterparty_account(identification, scheme)
            except AnalyticsError:
                continue
            key = _counterparty_account_digest(canonical_scheme, normalized, secret, owner)
            pair = key, _mask_normalized_account(normalized)
            if account_cache is not None:
                account_cache[identity] = pair
        key, masked = pair
        evidence[key] = masked
    return tuple(sorted(evidence.items()))


def effective_date(payload):
    value = payload.get("booking_date") or payload.get("value_date")
    if value is None:
        return None
    try:
        if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except ValueError:
        raise AnalyticsError() from None
    return value


def parse_period(value):
    match = _PERIOD.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise AnalyticsError()
    year, month = int(match[1]), int(match[2]) if match[2] is not None else None
    if not 1900 <= year <= 9999 or (month is not None and not 1 <= month <= 12):
        raise AnalyticsError()
    if month is None:
        return f"{year:04d}-01-01", f"{year:04d}-12-31"
    start = date(year, month, 1)
    end = date(year, month + 1, 1).toordinal() - 1 if month < 12 else date(year, 12, 31).toordinal()
    return start.isoformat(), date.fromordinal(end).isoformat()


def financial_fingerprint(payload):
    if not isinstance(payload, dict):
        raise AnalyticsError()
    amount, currency = payload.get("amount"), payload.get("currency")
    direction, status = payload.get("credit_debit_indicator"), payload.get("status")
    if not isinstance(amount, str) or len(amount) > 80:
        raise AnalyticsError()
    coefficient, scale = _parts(amount)
    if (coefficient < 0 or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)
            or direction not in ("DBIT", "CRDT")
            or status not in ("BOOK", "PDNG", "HOLD", "CNCL", "RJCT", "SCHD", "OTHR")):
        raise AnalyticsError()
    return projection_digest(["financial-v1", _format(coefficient, scale), currency, direction, status, effective_date(payload)])


def _identities(values):
    if not isinstance(values, (list, tuple)):
        raise AnalyticsError()
    result = set()
    for value in values:
        if (not isinstance(value, dict) or set(value) != {"scheme", "identification"}
                or any(not isinstance(value[key], str) or not value[key] or len(value[key]) > 1024
                       for key in ("scheme", "identification"))):
            raise AnalyticsError()
        result.add((value["scheme"], value["identification"]))
    return sorted(result)


def owned_identities(own_ids):
    """Validated, sorted own identities per account; computed once per projection, not per entry."""
    if not isinstance(own_ids, dict):
        raise AnalyticsError()
    return {account: _identities(values) for account, values in own_ids.items()}


def pair_fingerprint(account_id, ref, payload, metadata=None, own_ids=None, *, financial=None, owned_ids=None):
    """``financial`` may carry ``financial_fingerprint(payload)`` and ``owned_ids`` the result of
    ``owned_identities(own_ids)``, both already computed by the caller for the same inputs."""
    if not isinstance(account_id, str) or not account_id or not isinstance(ref, str) or not ref:
        raise AnalyticsError()
    metadata = {} if metadata is None else metadata
    own_ids = {} if own_ids is None else own_ids
    if not isinstance(metadata, dict) or not isinstance(own_ids, dict):
        raise AnalyticsError()
    evidence = {key: _identities(metadata.get(key, [])) for key in ("creditor_accounts", "debtor_accounts")}
    observed = set(evidence["creditor_accounts"] + evidence["debtor_accounts"])
    owned = {}
    for account, identities in (owned_identities(own_ids) if owned_ids is None else owned_ids).items():
        if account == account_id or not observed.isdisjoint(identities):
            owned[account] = identities
    financial = financial_fingerprint(payload) if financial is None else financial
    return projection_digest(["pair-v1", account_id, ref, financial, evidence, owned])


def _value(row, key):
    return row.get(key) if isinstance(row, dict) else getattr(row, key)


_POLISH_CARD_REPAYMENT_MAP = str.maketrans({"ł": "l", "Ł": "L"})
_ASCII_CARD_REPAYMENT_BREAKS = re.compile(r"[^0-9A-Za-z]+")
_BANK_REPAYMENT_NEGATIVE = re.compile(
    r"\b(?:"
    r"oplat\w*|prowizj\w*|odsetk\w*|ubezpieczeni\w*|skladk\w*|zakup\w*|"
    r"platnosc\w*\s+kart\w*|transakcj\w*\s+kart\w*|"
    r"wyplat\w*|zwrot\w*|anulowan\w*|korekt\w*|storn\w*|pozyczk\w*|"
    r"refund\w*|purchase\w*|withdrawal\w*|revers(?:al|e)\w*|cashback|"
    r"fees?|interest|insurance|commission\w*|"
    r"kart\w*\s+(?:miejsk\w*|podarunkow\w*)|debetow\w*|prepaid|gift|debit"
    r")\b",
    re.ASCII,
)
_BANK_REPAYMENT_POSITIVE = re.compile(
    r"(?:"
    r"\b(?:auto\s+)?(?:automatyczn\w+\s+)?splat(?:a|y|e)\s+"
    r"(?:(?:automatyczn\w+|minimaln\w+|min|calkowit\w+|czesciow\w+|zadluzenia|rach(?:unku)?|limitu|na)\s+){0,4}"
    r"(?:kart(?:y|e|a)|karcie)\s+(?:kred(?:yt\w*)?|visa|mastercard)\b"
    r"|"
    r"\b(?:(?:(?:auto|automatyczn\w+)\s+splat(?:a|y|e)|autosplat(?:a|y|e))\s+"
    r"(?:zadluzenia\s+)?(?:na\s+)?(?:kart(?:y|e|a)|karcie)"
    r"|splat(?:a|y|e)\s+zadluzenia\s+(?:na\s+)?(?:kart(?:y|e|a)|karcie))\b"
    r"|"
    r"\b(?:credit\s+card\s+repayment|repayment\s+(?:of\s+)?(?:the\s+)?credit\s+card)\b"
    r")",
    re.ASCII,
)


def _normalize_card_repayment_text(value):
    if not isinstance(value, str) or not value:
        return ""
    if value.isascii():
        return _ASCII_CARD_REPAYMENT_BREAKS.sub(" ", value).strip().casefold()
    ascii_folded = unicodedata.normalize("NFKC", value).translate(_POLISH_CARD_REPAYMENT_MAP)
    stripped = "".join(
        ch if ch.isalnum() else " "
        for ch in unicodedata.normalize("NFD", ascii_folded)
        if unicodedata.category(ch) not in ("Mn", "Mc", "Me")
    )
    return " ".join(stripped.split()).casefold()


def is_bank_card_repayment(payload, metadata=None):
    """Return true when a booked debit carries narrow bank evidence of an internal card repayment."""
    if not isinstance(payload, dict) or payload.get("credit_debit_indicator") != "DBIT":
        return False
    if payload.get("status") not in (None, "BOOK"):
        return False
    amount = payload.get("amount")
    if amount is not None:
        try:
            if compare_money(amount, "0") <= 0:
                return False
        except AnalyticsError:
            return False
    metadata = {} if metadata is None else metadata
    if metadata.get("mcc"):
        return False
    remit = payload.get("remittance_information") or ()
    remit_text = " ".join(remit) if isinstance(remit, (list, tuple)) else str(remit)
    candidates = [
        text for text in (
            _normalize_card_repayment_text(remit_text),
            _normalize_card_repayment_text(metadata.get("creditor_name")),
        )
        if text
    ]
    if not candidates or any(_BANK_REPAYMENT_NEGATIVE.search(text) for text in candidates):
        return False
    return any(_BANK_REPAYMENT_POSITIVE.search(text) for text in candidates)


def identity_pair_set(values):
    """Return a frozenset of ``(scheme, identification)`` pairs from identity entries."""
    return frozenset((item["scheme"], item["identification"]) for item in values)


def bank_card_transfer_allowed(
    account_id,
    metadata,
    *,
    selected_accounts,
    account_identities,
    selected_card_accounts,
    deselected_card_accounts=frozenset(),
):
    """Return true when a bank-evidenced card repayment debit targets an unambiguous selected card.

    Requires at least one other selected credit-card account in scope. When structured
    ``creditor_accounts`` metadata is present, it must match an owned identity of one of those
    other selected credit cards (and not any deselected owned account), avoiding unknown external
    creditors outside the owner's portfolio. When ``creditor_accounts`` is absent, requires an
    unambiguous single other selected credit card and no deselected credit card accounts.
    """
    other_selected = frozenset(selected_accounts) - {account_id}
    other_selected_cards = frozenset(selected_card_accounts) & other_selected
    if not other_selected_cards:
        return False
    other_deselected_cards = frozenset(deselected_card_accounts) - frozenset(selected_accounts) - {account_id}
    creditor_accounts = None if metadata is None else metadata.get("creditor_accounts")
    if not creditor_accounts:
        return len(other_selected_cards) == 1 and not other_deselected_cards
    creditor_pairs = identity_pair_set(creditor_accounts)
    selected_card_pairs = frozenset().union(
        *(account_identities.get(card_id, frozenset()) for card_id in other_selected_cards)
    )
    if not (creditor_pairs & selected_card_pairs):
        return False
    deselected_owned = frozenset().union(
        *(pairs for other_id, pairs in account_identities.items()
          if other_id != account_id and other_id not in selected_accounts)
    )
    return not bool(creditor_pairs & deselected_owned)


def default_effective_kind(payload, metadata=None, *, allow_bank_transfer=False):
    """Default effective kind when no manual annotation or matching rule sets one."""
    if payload.get("credit_debit_indicator") != "DBIT":
        return "unclassified_credit"
    if allow_bank_transfer and is_bank_card_repayment(payload, metadata):
        return "transfer"
    return "expense"


def _resolved_kind(kind, indicator, *, for_rule=False):
    if kind == "auto":
        return "expense" if indicator == "DBIT" else "unclassified_credit"
    if kind == "excluded":
        return "excluded"
    if kind == "expense":
        if indicator == "DBIT":
            return "expense"
        return "refund" if for_rule and indicator == "CRDT" else None
    if kind in ("income", "refund"):
        return kind if indicator == "CRDT" else None
    return None


def compatible_kind(kind, payload, *, for_rule=False):
    return _resolved_kind(kind, payload.get("credit_debit_indicator"), for_rule=for_rule) is not None


def fold_text(text):
    """NFC-casefold once. Rule needles and transaction texts share this so matching stays exact."""
    return unicodedata.normalize("NFC", text).casefold()


def counterparty_name(payload, metadata):
    field = "creditor_name" if payload.get("credit_debit_indicator") == "DBIT" else "debtor_name"
    return metadata.get(field) or ""


def match_texts(payload, metadata=None, *, account_secret=None, account_key_id=None, account_evidence=None, owner=None):
    """Fold text once and key only the direction's IBAN-like account identifications."""
    if account_secret is not None and owner is None:
        raise AnalyticsError()
    metadata = {} if metadata is None else metadata
    counterparty = counterparty_name(payload, metadata)
    if account_evidence is None and account_secret is not None:
        account_evidence = counterparty_account_evidence(payload, metadata, account_secret, owner=owner)
    if account_secret is not None and account_key_id is None:
        account_key_id = counterparty_key_id(account_secret)
    accounts = None if account_secret is None else (account_key_id, frozenset(key for key, _ in account_evidence or ()))
    return {"description": fold_text("\n".join(payload.get("remittance_information", []))),
            "counterparty_name": fold_text(counterparty), "mcc": fold_text(metadata.get("mcc") or ""),
            "counterparty_account": accounts}


def _compile_match(field, operator, rule):
    if field not in _FIELDS or operator not in ("equals", "contains"):
        return None, None
    if field != "counterparty_account":
        return operator, fold_text(_value(rule, "value"))
    if operator == "equals":
        try:
            return "account", counterparty_rule_parts(_value(rule, "value"))[:2]
        except AnalyticsError:
            pass
    return "account", None


def rules_are_safe(rules):
    """Whether every enabled rule has a valid matcher, without building regex guards."""
    safe = True
    for rule in rules:
        if not _value(rule, "enabled"):
            continue
        _, needle = _compile_match(_value(rule, "field"), _value(rule, "operator"), rule)
        safe = safe and needle is not None
    return safe


def compile_rules(rules):
    """Prepare the ordered rule pass for each transaction direction. ``safe`` is false for
    malformed enabled matchers, which still raise only if the scan reaches them."""
    compiled = {"DBIT": [], "CRDT": [], None: []}
    credit_fallback = []
    safe = True
    for rule in rules:
        enabled = _value(rule, "enabled")
        kind, field, operator = _value(rule, "kind"), _value(rule, "field"), _value(rule, "operator")
        if not enabled:
            continue
        operator, needle = _compile_match(field, operator, rule)
        safe = safe and needle is not None
        for direction, candidates in compiled.items():
            effective_kind = _resolved_kind(kind, direction)
            if effective_kind is not None:
                candidates.append((field, operator, needle, rule, effective_kind))
        if kind == "expense":
            credit_fallback.append((field, operator, needle, rule, _resolved_kind(kind, "CRDT", for_rule=True)))
    compiled["CRDT"].extend(credit_fallback)
    return {direction: _index_exact(candidates) for direction, candidates in compiled.items()}, safe


_GUARD_PREFIX = 16


def _trie_tail(ch, sub):
    prefix = [ch]
    while len(sub) == 1:
        nxt, sub = next(iter(sub.items()))
        prefix.append(nxt)
    escaped = "".join(re.escape(c) for c in prefix)
    if sub:
        return escaped + _trie_pattern(sub), False
    return escaped, len(prefix) == 1


def _trie_pattern(node):
    parts, chars = [], []
    for ch, sub in node.items():
        piece, single = _trie_tail(ch, sub)
        if single:
            chars.append(piece)
        else:
            parts.append(piece)
    if len(chars) == 1:
        parts.append(chars[0])
    elif chars:
        parts.append("[" + "".join(chars) + "]")
    return parts[0] if len(parts) == 1 else "(?:" + "|".join(parts) + ")"


def _insert_prefix(root, prefix):
    node = root
    last = len(prefix) - 1
    for index, ch in enumerate(prefix):
        if ch in node and not node[ch]:
            return
        if index == last:
            node[ch] = {}
        else:
            node = node.setdefault(ch, {})


def _contains_guard(needles):
    prefixes = sorted(dict.fromkeys(needle[:_GUARD_PREFIX] for needle in needles), key=len)
    if prefixes[0] == "":
        return re.compile("")
    root = {}
    for prefix in prefixes:
        _insert_prefix(root, prefix)
    return re.compile(_trie_pattern(root))


def _index_exact(candidates):
    exact, by_field = {}, {}
    first_invalid = len(candidates)
    for position, (field, operator, needle, _, _) in enumerate(candidates):
        if operator == "equals" or (operator == "account" and needle is not None):
            exact.setdefault(field, {}).setdefault(needle, position)
        elif operator == "contains":
            by_field.setdefault(field, {}).setdefault(needle, position)
        else:
            first_invalid = position
            break
    contains = tuple(
        (field, items[0][0], _contains_guard([needle for _, needle in items]), items)
        for field, seen in by_field.items()
        for items in (tuple((pos, needle) for needle, pos in seen.items()),)
    )
    return candidates, exact, contains, first_invalid


def _first_exact(exact, texts, stop):
    for field, index in exact.items():
        text = texts[field]
        if field != "counterparty_account":
            stop = min(stop, index.get(text, stop))
        elif text is not None:
            # Compare the digest only under the key ID that produced it.
            key_id, digests = text
            for key in digests:
                stop = min(stop, index.get((key_id, key), stop))
    return stop


def _first_contains(contains, texts, stop):
    for field, first_pos, guard, items in contains:
        text = texts[field]
        if first_pos < stop and guard.search(text) is not None:
            stop = next(
                (position for position, needle in items if position < stop and needle in text),
                stop,
            )
    return stop


def _match_pass(compiled, texts):
    candidates, exact, contains, first_invalid = compiled
    match = _first_exact(exact, texts, first_invalid)
    match = _first_contains(contains, texts, match)
    if match < first_invalid:
        return candidates[match][3:]
    if first_invalid < len(candidates):
        raise AnalyticsError()
    return None, None


def match_rule(compiled, payload, texts, *, default_kind=None):
    """First matching enabled rule and its effective kind.

    For ``CRDT`` rows, primary rules (``income``, ``refund``, ``auto``, ``excluded``) run in list order
    first; if none match, enabled ``expense`` rules run in the same order as a fallback yielding ``refund``.
    """
    if compiled:
        indicator = payload.get("credit_debit_indicator")
        direction = indicator if indicator in ("DBIT", "CRDT") else None
        rule, effective_kind = _match_pass(compiled[direction], texts)
        if rule is not None:
            return rule, effective_kind
    return None, default_effective_kind(payload) if default_kind is None else default_kind


def first_matching_rule(compiled, payload, texts):
    """First enabled, kind-compatible rule whose folded needle matches, in list order."""
    return match_rule(compiled, payload, texts)[0]


def rule_matches(rule, payload, metadata=None, *, account_secret=None, owner=None):
    if not _value(rule, "enabled") or not compatible_kind(_value(rule, "kind"), payload, for_rule=True):
        return False
    compiled, _ = compile_rules([rule])
    texts = match_texts(payload, metadata, account_secret=account_secret, owner=owner)
    return match_rule(compiled, payload, texts)[0] is not None
