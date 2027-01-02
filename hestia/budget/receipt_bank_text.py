"""What the bank calls the other party and the payment, masked for the receipt screens."""
from __future__ import annotations

from datetime import date
import re
import unicodedata

from .receipt_parser import (
    ReceiptError, _IBAN_COUNTRY_SPECS, _JOIN_SEPARATORS, _NIP_LABEL, _REMOVED, _SECRET_DIGITS,
    _iban_char_matches, _iban_checksum, _mark_ibans, _nd_digits, _nip_body_span, _pesel,
    _receipt_text, valid_nip,
)

_MASK = "••••"
_MAX_LEN = 240
_DASHES = "‐‑‒–—―"
_GROUP_SEPARATORS = frozenset(" -.,:" + _DASHES)
_MASK_CHARS = frozenset("*•∗●×")
_IBAN_SEPARATORS = _JOIN_SEPARATORS - {"\n"}
_DATE_SUFFIX = r"(?: ?r\.(?![0-9A-Za-z_])|r(?![0-9A-Za-z_]))?"
_DATE_ISO = re.compile(r"(20[0-9]{2})-([0-9]{2})-([0-9]{2})" + _DATE_SUFFIX, re.ASCII)
_DATE_DMY = re.compile(
    r"([0-9]{2})([./-])([0-9]{2})\2(20[0-9]{2}|[0-9]{2})" + _DATE_SUFFIX,
    re.ASCII,
)
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?", re.ASCII)
_DECIMAL_AMOUNT = re.compile(
    r"(?<![0-9A-Za-z])(?:PLN|EUR|USD|GBP|CHF) {0,3}[+-]?[0-9]{1,6}[.,][0-9]{2}(?![.,0-9A-Za-z])"
    r"|(?<![0-9.,A-Za-z])[+-]?[0-9]{1,6}[.,][0-9]{2} {0,3}(?:PLN|EUR|USD|GBP|CHF|Z[Łł])(?![0-9A-Za-z])",
    re.IGNORECASE,
)


def _is_nd(char: str) -> bool:
    return unicodedata.category(char) == "Nd"


def _valid_calendar_date(year: str, month: str, day: str) -> bool:
    full_year = int("20" + year if len(year) == 2 else year)
    try:
        date(full_year, int(month), int(day))
        return True
    except ValueError:
        return False


def _x_mask_positions(text: str) -> bytearray:
    flags = bytearray(len(text))
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if ch in "#_":
            end = index + 1
            while end < length and text[end] == ch:
                end += 1
            if end - index >= 2:
                flags[index:end] = b"\x01" * (end - index)
            index = end
            continue
        if not ch.isalpha():
            index += 1
            continue
        end = index + 1
        only_x = ch in "xX"
        while end < length and text[end].isalpha():
            only_x = only_x and (text[end] in "xX")
            end += 1
        if only_x:
            flags[index:end] = b"\x01" * (end - index)
        index = end
    return flags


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


def _mask_line_ibans(line: str) -> tuple[str, bool]:
    parts = []
    found = False
    index = 0
    while index < len(line):
        end = _iban_end(line, index)
        if end is not None:
            parts.append(_MASK)
            found = True
            index = end
        else:
            parts.append(line[index])
            index += 1
    return "".join(parts), found


def _line_candidate_spans(line: str, offset: int) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for match in _DATE_ISO.finditer(line):
        if _valid_calendar_date(*match.groups()):
            spans.append((offset + match.start(), offset + match.end(), "date"))
    for match in _DATE_DMY.finditer(line):
        day, _sep, month, year = match.groups()
        if _valid_calendar_date(year, month, day):
            spans.append((offset + match.start(), offset + match.end(), "date"))
    for match in _TIME.finditer(line):
        spans.append((offset + match.start(), offset + match.end(), "time"))
    for match in _DECIMAL_AMOUNT.finditer(line):
        spans.append((offset + match.start(), offset + match.end(), "amount"))
    body = _nip_body_span(line)
    if body is not None and valid_nip(re.sub(r"[ -]", "", line[body[0]:body[1]])):
        spans.append((offset + _NIP_LABEL.search(line).start(), offset + body[1], "nip"))
    ordered: list[tuple[int, int, str]] = []
    limit = offset
    for start, end, kind in sorted(spans, key=lambda item: (item[0], item[0] - item[1])):
        if start >= limit:
            ordered.append((start, end, kind))
            limit = end
    return ordered


def _side_has_number_or_mask(text: str, index: int, step: int, x_flags: bytearray) -> bool:
    while 0 <= index < len(text) and not text[index].isalpha() and not _is_nd(text[index]):
        if text[index] in _MASK_CHARS:
            return True
        index += step
    return 0 <= index < len(text) and (_is_nd(text[index]) or bool(x_flags[index]))


def _cluster_stands_alone(text: str, start: int, end: int, x_flags: bytearray) -> bool:
    if start > 0 and (text[start - 1].isalpha() or _is_nd(text[start - 1])):
        return False
    if end < len(text) and (text[end].isalpha() or _is_nd(text[end])):
        return False
    return not (
        _side_has_number_or_mask(text, start - 1, -1, x_flags)
        or _side_has_number_or_mask(text, end, 1, x_flags)
    )


def _can_join_structured(text: str, prev: tuple[int, int, str], curr: tuple[int, int, str]) -> bool:
    gap = text[prev[1]:curr[0]]
    if prev[2] == "date" and curr[2] == "time" and gap == "T":
        return True
    return prev[2] != curr[2] and gap in (" ", "  ", ", ", "\n")


def _standalone_exempt_by_line(text: str, lines: list[str]) -> list[list[tuple[int, int]]]:
    ordered: list[tuple[int, int, str]] = []
    line_starts: list[int] = []
    offset = 0
    for line in lines:
        line_starts.append(offset)
        ordered.extend(_line_candidate_spans(line, offset))
        offset += len(line) + 1
    per_line: list[list[tuple[int, int]]] = [[] for _ in lines]
    if not ordered:
        return per_line
    x_flags = _x_mask_positions(text)
    clusters: list[list[tuple[int, int, str]]] = [[ordered[0]]]
    for item in ordered[1:]:
        if _can_join_structured(text, clusters[-1][-1], item):
            clusters[-1].append(item)
        else:
            clusters.append([item])
    line_idx = 0
    for cluster in clusters:
        if not _cluster_stands_alone(text, cluster[0][0], cluster[-1][1], x_flags):
            continue
        for start, end, _kind in cluster:
            while line_idx + 1 < len(line_starts) and line_starts[line_idx + 1] <= start:
                line_idx += 1
            base = line_starts[line_idx]
            per_line[line_idx].append((start - base, end - base))
    return per_line


def _is_core(segment: str, index: int, x_flags: bytearray) -> tuple[bool, bool]:
    ch = segment[index]
    if _is_nd(ch):
        return True, True
    if ch in _MASK_CHARS or bool(x_flags[index]):
        return True, False
    return False, False


def _should_mask_run(digits: int, masks: int, joined: str) -> bool:
    return digits >= 8 or (digits >= 4 and digits + masks >= 12) or _pesel(joined)


def _scan_run(
    segment: str, start: int, x_flags: bytearray, *, any_separator: bool = False
) -> tuple[int, int, int, str]:
    core, is_digit = _is_core(segment, start, x_flags)
    digits = int(is_digit)
    masks = int(core and not is_digit)
    ascii_digits = [unicodedata.normalize("NFKC", segment[start])] if is_digit else []
    run_end = start + 1
    cursor = run_end
    while cursor < len(segment):
        c_core, c_digit = _is_core(segment, cursor, x_flags)
        if c_core:
            digits += int(c_digit)
            masks += int(not c_digit)
            if c_digit:
                ascii_digits.append(unicodedata.normalize("NFKC", segment[cursor]))
            cursor += 1
            run_end = cursor
        elif segment[cursor] in _GROUP_SEPARATORS or (any_separator and not segment[cursor].isalpha()):
            cursor += 1
        else:
            break
    return run_end, digits, masks, "".join(ascii_digits)


def _mask_segment_runs(segment: str) -> tuple[str, int]:
    x_flags = _x_mask_positions(segment)
    display_out = []
    remaining_digits = 0
    index = 0
    no_mask_until = 0
    while index < len(segment):
        core, _is_digit = _is_core(segment, index, x_flags)
        if not core:
            display_out.append(segment[index])
            index += 1
            continue
        run_end, digits, masks, joined = _scan_run(segment, index, x_flags)
        should_mask = _should_mask_run(digits, masks, joined)
        if index >= no_mask_until:
            ext_end, ext_digits, ext_masks, ext_joined = _scan_run(segment, index, x_flags, any_separator=True)
            if ext_masks > 0 and _should_mask_run(ext_digits, ext_masks, ext_joined):
                run_end, should_mask = ext_end, True
            else:
                no_mask_until = ext_end
        if should_mask:
            display_out.append(_MASK)
        else:
            display_out.append(segment[index:run_end])
            remaining_digits += digits
        index = run_end
    return "".join(display_out), remaining_digits


def _mask_line_with_exempt(raw_line: str, exempt: list[tuple[int, int]]) -> tuple[str, str, int, bool]:
    non_exempt_parts = []
    display_parts = []
    remaining_digits = 0
    had_iban = False
    cursor = 0
    for start, end in exempt:
        gap = raw_line[cursor:start]
        non_exempt_parts.extend((gap, "a" * (end - start)))
        iban_masked, seg_iban = _mask_line_ibans(gap)
        had_iban = had_iban or seg_iban
        disp_gap, rem = _mask_segment_runs(iban_masked)
        display_parts.extend((disp_gap, raw_line[start:end]))
        remaining_digits += rem
        cursor = end
    tail = raw_line[cursor:]
    non_exempt_parts.append(tail)
    iban_masked, seg_iban = _mask_line_ibans(tail)
    had_iban = had_iban or seg_iban
    disp_tail, rem = _mask_segment_runs(iban_masked)
    display_parts.append(disp_tail)
    remaining_digits += rem
    return "".join(display_parts), "".join(non_exempt_parts), remaining_digits, had_iban


def _secret_line_failures(non_exempt_lines: list[str], remaining_by_line: list[int]) -> tuple[set[int], set[int]]:
    iban_lines, digit_scan_text = _mark_ibans("\n".join(non_exempt_lines))
    x_flags = _x_mask_positions(digit_scan_text)
    bad = {idx for idx in iban_lines if remaining_by_line[idx] > 0}
    digits: list[str] = []
    masks = 0
    touched: set[int] = set()
    line = 0

    def flush() -> None:
        nonlocal masks
        joined = "".join(digits)
        cross_line_masked = len(touched) > 1 and masks > 0 and _should_mask_run(len(joined), masks, joined)
        unmasked_secret = (len(joined) >= _SECRET_DIGITS or _pesel(joined)) and (
            len(touched) > 1 or any(remaining_by_line[idx] > 0 for idx in touched)
        )
        if cross_line_masked or unmasked_secret:
            bad.update(touched)
        digits.clear()
        masks = 0
        touched.clear()

    for index, char in enumerate(digit_scan_text):
        if char == "\n":
            line += 1
        elif _is_nd(char):
            digits.append(unicodedata.normalize("NFKC", char))
            touched.add(line)
        elif char in _MASK_CHARS or bool(x_flags[index]):
            masks += 1
            touched.add(line)
        elif char.isalpha():
            flush()
    flush()
    return bad, set(iban_lines)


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
    lines = normalized.split("\n")
    exempt_by_line = _standalone_exempt_by_line(normalized, lines)
    masked = [_mask_line_with_exempt(line, exempt) for line, exempt in zip(lines, exempt_by_line)]
    display_lines = [item[0] for item in masked]
    non_exempt_lines = [item[1] for item in masked]
    remaining_by_line = [item[2] for item in masked]
    had_iban_by_line = [item[3] for item in masked]
    original_by_line = [_nd_digits(line) for line in non_exempt_lines]
    run_bad, all_iban_lines = _secret_line_failures(non_exempt_lines, remaining_by_line)
    for index in range(len(lines)):
        multiline_iban = index in all_iban_lines and not had_iban_by_line[index]
        line_ambiguous = original_by_line[index] >= _SECRET_DIGITS and remaining_by_line[index] > 0
        if index in run_bad or multiline_iban or line_ambiguous:
            display_lines[index] = _REMOVED
            remaining_by_line[index] = 0
    if sum(original_by_line) >= _SECRET_DIGITS and sum(remaining_by_line) > 0:
        return _REMOVED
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
