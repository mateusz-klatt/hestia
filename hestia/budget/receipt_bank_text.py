"""What the bank calls the other party and the payment, masked for the receipt screens."""
from __future__ import annotations

from datetime import date
import re
import unicodedata

from .receipt_parser import (
    ReceiptError, _IBAN_COUNTRY_SPECS, _NIP_LABEL, _REMOVED, _SECRET_DIGITS,
    _iban_char_matches, _iban_checksum, _nd_digits, _nip_body_span, _receipt_text,
    _secret_lines, valid_nip,
)

_MASK = "••••"
_MAX_LEN = 240
_DASHES = "‐‑‒–—―"
_GROUP_SEPARATORS = frozenset(" -.,:" + _DASHES)
_BOUNDARY_SEPARATORS = frozenset(" .,/:-" + _DASHES)
_IBAN_SEPARATORS = frozenset(" -." + _DASHES)
_DATE_ISO = re.compile(r"(20[0-9]{2})-([0-9]{2})-([0-9]{2})", re.ASCII)
_DATE_DMY = re.compile(r"([0-9]{2})([./-])([0-9]{2})\2(20[0-9]{2})", re.ASCII)
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?", re.ASCII)
_DECIMAL_AMOUNT = re.compile(
    r"(?:PLN|EUR|USD|GBP|CHF) {0,3}[+-]?[0-9]{1,9}[.,][0-9]{2}(?![.,0-9])"
    r"|(?<![0-9.,])[+-]?[0-9]{1,9}[.,][0-9]{2} {0,3}(?:PLN|EUR|USD|GBP|CHF|Z[Łł])",
    re.IGNORECASE,
)


def _is_nd(char: str) -> bool:
    return unicodedata.category(char) == "Nd"


def _valid_calendar_date(year: str, month: str, day: str) -> bool:
    try:
        date(int(year), int(month), int(day))
        return True
    except ValueError:
        return False


def _consume_iban_body(line: str, cursor: int, expected_len: int, mask: str) -> tuple[str, int] | None:
    compact = []
    while cursor < len(line) and len(compact) < expected_len - 2:
        current = line[cursor]
        if current.isascii() and current.isalnum():
            upper = current.upper()
            if not _iban_char_matches(upper, mask[len(compact)]):
                return None
            compact.append(upper)
            cursor += 1
            continue
        if current in _IBAN_SEPARATORS:
            cursor += 1
            continue
        return None
    if len(compact) != expected_len - 2:
        return None
    return "".join(compact), cursor


def _iban_end(line: str, start: int) -> int | None:
    if start > 0 and line[start - 1].isalnum():
        return None
    prefix = line[start:start + 2]
    if len(prefix) < 2 or not prefix.isascii() or not prefix.isalpha():
        return None
    spec = _IBAN_COUNTRY_SPECS.get(prefix.upper())
    if spec is None:
        return None
    consumed = _consume_iban_body(line, start + 2, spec[0], spec[1])
    if consumed is None:
        return None
    body, cursor = consumed
    token = prefix.upper() + body
    glued = cursor < len(line) and line[cursor].isascii() and line[cursor].isalnum()
    return cursor if (token[:2] == "PL" and not glued) or _iban_checksum(token) else None


def _mask_line_ibans(line: str) -> str:
    parts = []
    index = 0
    while index < len(line):
        end = _iban_end(line, index)
        if end is not None:
            parts.append(_MASK)
            index = end
        else:
            parts.append(line[index])
            index += 1
    return "".join(parts)


def _candidate_spans(line: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for match in _DATE_ISO.finditer(line):
        if _valid_calendar_date(*match.groups()):
            spans.append((match.start(), match.end(), "date"))
    for match in _DATE_DMY.finditer(line):
        day, _sep, month, year = match.groups()
        if _valid_calendar_date(year, month, day):
            spans.append((match.start(), match.end(), "date"))
    for match in _TIME.finditer(line):
        spans.append((match.start(), match.end(), "time"))
    for match in _DECIMAL_AMOUNT.finditer(line):
        spans.append((match.start(), match.end(), "amount"))
    body = _nip_body_span(line)
    if body is not None and valid_nip(re.sub(r"[ -]", "", line[body[0]:body[1]])):
        spans.append((_NIP_LABEL.search(line).start(), body[1], "nip"))
    ordered: list[tuple[int, int, str]] = []
    limit = 0
    for start, end, kind in sorted(spans, key=lambda item: (item[0], item[0] - item[1])):
        if start >= limit:
            ordered.append((start, end, kind))
            limit = end
    return ordered


def _is_only_x_word(text: str, index: int) -> bool:
    left = index
    while left > 0 and text[left - 1].isalpha():
        left -= 1
    right = index + 1
    while right < len(text) and text[right].isalpha():
        right += 1
    return all(ch in "xX" for ch in text[left:right])


def _neighbor_is_number_or_mask(line: str, index: int) -> bool:
    ch = line[index]
    return _is_nd(ch) or ch in "*•" or (ch.isalpha() and _is_only_x_word(line, index))


def _direct_neighbor_blocks(char: str) -> bool:
    return char.isalnum() or _is_nd(char) or char in "*•"


def _cluster_stands_alone(line: str, start: int, end: int) -> bool:
    if (start > 0 and _direct_neighbor_blocks(line[start - 1])) or (
        end < len(line) and _direct_neighbor_blocks(line[end])
    ):
        return False
    left = start - 1
    while left >= 0 and line[left] in _BOUNDARY_SEPARATORS:
        left -= 1
    if left >= 0 and _neighbor_is_number_or_mask(line, left):
        return False
    right = end
    while right < len(line) and line[right] in _BOUNDARY_SEPARATORS:
        right += 1
    return not (right < len(line) and _neighbor_is_number_or_mask(line, right))


def _can_join_structured(line: str, prev: tuple[int, int, str], curr: tuple[int, int, str]) -> bool:
    gap = line[prev[1]:curr[0]]
    if prev[2] == "date" and curr[2] == "time" and gap == "T":
        return True
    return prev[2] != curr[2] and gap in (" ", "  ", ", ")


def _standalone_exempt_spans(line: str) -> list[tuple[int, int]]:
    ordered = _candidate_spans(line)
    if not ordered:
        return []
    clusters: list[list[tuple[int, int, str]]] = [[ordered[0]]]
    for item in ordered[1:]:
        if _can_join_structured(line, clusters[-1][-1], item):
            clusters[-1].append(item)
        else:
            clusters.append([item])
    exempt: list[tuple[int, int]] = []
    for cluster in clusters:
        if _cluster_stands_alone(line, cluster[0][0], cluster[-1][1]):
            exempt.extend((start, end) for start, end, _kind in cluster)
    return exempt


def _is_core(segment: str, index: int) -> tuple[bool, bool]:
    ch = segment[index]
    if _is_nd(ch):
        return True, True
    if ch in "*•" or (ch in "xX" and _is_only_x_word(segment, index)):
        return True, False
    return False, False


def _scan_run(segment: str, start: int) -> tuple[int, int, int]:
    core, is_digit = _is_core(segment, start)
    digits = int(is_digit)
    masks = int(core and not is_digit)
    run_end = start + 1
    cursor = run_end
    while cursor < len(segment):
        c_core, c_digit = _is_core(segment, cursor)
        if c_core:
            digits += int(c_digit)
            masks += int(not c_digit)
            cursor += 1
            run_end = cursor
        elif segment[cursor] in _GROUP_SEPARATORS:
            cursor += 1
        else:
            break
    return run_end, digits, masks


def _touches_slash(segment: str, start: int, end: int) -> bool:
    left = start - 1
    while left >= 0 and segment[left] in _GROUP_SEPARATORS:
        left -= 1
    if left >= 0 and segment[left] == "/":
        return True
    right = end
    while right < len(segment) and segment[right] in _GROUP_SEPARATORS:
        right += 1
    return right < len(segment) and segment[right] == "/"


def _mask_segment_runs(segment: str) -> tuple[str, str]:
    display_out = []
    scan_out = []
    index = 0
    while index < len(segment):
        core, _is_digit = _is_core(segment, index)
        if not core:
            display_out.append(segment[index])
            scan_out.append(segment[index])
            index += 1
            continue
        run_end, digits, masks = _scan_run(segment, index)
        raw = segment[index:run_end]
        if digits >= 8 or (digits >= 4 and digits + masks >= 12):
            display_out.append(_MASK)
            scan_out.append(raw if _touches_slash(segment, index, run_end) else _MASK)
        else:
            display_out.append(raw)
            scan_out.append(raw)
        index = run_end
    return "".join(display_out), "".join(scan_out)


def _mask_line(raw_line: str) -> tuple[str, str]:
    line = _mask_line_ibans(raw_line)
    exempt = _standalone_exempt_spans(line)
    display_parts = []
    scan_parts = []
    cursor = 0
    for start, end in exempt:
        disp_gap, scan_gap = _mask_segment_runs(line[cursor:start])
        display_parts.extend((disp_gap, line[start:end]))
        scan_parts.extend((scan_gap, "x" * (end - start)))
        cursor = end
    disp_tail, scan_tail = _mask_segment_runs(line[cursor:])
    display_parts.append(disp_tail)
    scan_parts.append(scan_tail)
    return "".join(display_parts), "".join(scan_parts)


def _clip_private_text(text: str) -> str:
    if len(text) <= _MAX_LEN:
        return text
    marker = "\n" + _REMOVED
    start = max(0, _MAX_LEN - len(marker) + 1)
    cut = text.find(marker, start, _MAX_LEN + len(marker) - 1)
    return text[:cut] if cut != -1 else text[:_MAX_LEN]


def private_text(value):
    """At most 240 characters without card and account numbers, or None if nothing can be shown."""
    # Spaces and invisible characters alone are no name.
    if not value or not any(char.isprintable() and not char.isspace() for char in value):
        return None
    try:
        normalized = _receipt_text(value)
    except ReceiptError:
        return None
    if not any(char.isprintable() and not char.isspace() for char in normalized):
        return None
    pairs = [_mask_line(line) for line in normalized.split("\n")]
    display_lines = [pair[0] for pair in pairs]
    scan_lines = [pair[1] for pair in pairs]
    cross_line_secrets = _secret_lines("\n".join(scan_lines))
    for index, scan_line in enumerate(scan_lines):
        if index in cross_line_secrets or _nd_digits(scan_line) >= _SECRET_DIGITS:
            display_lines[index] = _REMOVED
    return _clip_private_text("\n".join(display_lines))


def payment_titles(payload):
    """The title of a payment and its remittance lines, as the bank sent them."""
    title = payload.get("title") or payload.get("description")
    lines = payload.get("remittance_information")
    titles = [title] if isinstance(title, str) and title else []
    if isinstance(lines, list):
        titles.extend(line for line in lines if isinstance(line, str) and line)
    return titles


def suggestion_texts(payload, party):
    """``counterparty`` and ``title`` of a suggested transaction, without the ones the bank didn't send (#568)."""
    texts = {"counterparty": private_text(party), "title": private_text("\n".join(payment_titles(payload)))}
    return {name: value for name, value in texts.items() if value}
