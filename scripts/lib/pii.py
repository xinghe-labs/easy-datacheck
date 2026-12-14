"""Bounded PII detection and masking for tabular data and plain text logs."""
from __future__ import annotations

import re
from contextlib import closing

from .source import bounded_lines

MAX_FINDINGS = 1000

PII_COLUMN_NAMES = frozenset((
    "full_name", "first_name", "last_name", "middle_name",
    "phone", "phone_number", "mobile", "mobile_number", "telephone", "cell_phone",
    "email", "email_address", "e_mail",
    "address", "street", "street_address", "mailing_address", "home_address", "postal_address",
    "birth_date", "birthdate", "dob", "date_of_birth",
    "ssn", "social_security_number",
    "id_card", "id_card_number", "national_id", "national_id_number",
    "passport", "passport_number",
    "credit_card", "credit_card_number", "card_number", "pan",
    "iban", "bank_account", "bank_account_number", "account_number",
    "tax_id", "driver_license", "license_number", "ip_address",
))

PII_COLUMN_PREFIXES = frozenset((
    "user", "customer", "buyer", "seller", "contact", "billing", "shipping",
    "primary", "secondary", "backup", "work", "home", "personal", "business",
    "account", "owner", "recipient", "payer", "employee", "member", "client",
    "vendor", "supplier", "mobile", "cell", "office", "alternate", "alt",
    "other", "emergency", "registered",
))

PII_COLUMN_SUFFIXES = frozenset((
    "primary", "secondary", "backup", "work", "home", "personal", "business",
    "office", "mobile", "cell", "alt", "other", "line", "lines", "no", "num",
    "number", "text", "value", "info", "date",
))

CARD_RE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
CN_ID_PATTERN = (r"[1-8]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])"
                 r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]")
CN_ID_RE = re.compile(r"(?<!\d)" + CN_ID_PATTERN + r"(?![\dXx])")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
PHONE_CN_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
PHONE_INTL_RE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[-.\s]?)?(?:\(\d{2,4}\)[-.\s]?|\d{3}[-.\s])\d{3,4}[-.\s]\d{4}(?!\d)")
IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b")
PHONE_E164_RE = re.compile(r"(?<![\d+])\+\d{8,15}(?!\d)")
PHONE_SEPARATORS_RE = re.compile(r"[\s().\-]")
CN_MOBILE_RE = re.compile(r"1[3-9]\d{9}")
WHOLE_FLOAT_RE = re.compile(r"\d+\.0+")

CN_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
CN_ID_CHECK = "10X98765432"


def _normalize_column(name):
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name))
    text = text.strip().lower()
    text = re.sub(r"[\s\-]+", "_", text)
    return re.sub(r"_+", "_", text).strip("_")


def is_pii_column(name):
    text = _normalize_column(name)
    if text in PII_COLUMN_NAMES:
        return True
    tokens = text.split("_")
    while tokens and (tokens[0] in PII_COLUMN_PREFIXES or tokens[0].isdigit()):
        tokens.pop(0)
    while tokens and (tokens[-1] in PII_COLUMN_SUFFIXES or tokens[-1].isdigit()):
        tokens.pop()
    return "_".join(tokens) in PII_COLUMN_NAMES


def _luhn_valid(digits):
    digits = re.sub(r"\D", "", str(digits))
    if not 13 <= len(digits) <= 19:
        return False
    if len(set(digits)) == 1:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = ord(char) - 48
        if index % 2:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _iban_valid(token):
    token = re.sub(r"\s+", "", str(token)).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", token):
        return False
    remainder = 0
    for char in token[4:] + token[:4]:
        if "0" <= char <= "9":
            remainder = (remainder * 10 + (ord(char) - 48)) % 97
        elif "A" <= char <= "Z":
            remainder = (remainder * 100 + (ord(char) - 55)) % 97
        else:
            return False
    return remainder == 1


def _cn_id_valid(token):
    token = str(token).strip()
    if not re.fullmatch(CN_ID_PATTERN, token):
        return False
    total = sum((ord(token[index]) - 48) * CN_ID_WEIGHTS[index] for index in range(17))
    return token[17].upper() == CN_ID_CHECK[total % 11]


def _mask_value(pii_type, raw):
    text = "" if raw is None else str(raw)
    if pii_type == "email":
        local, _, domain = text.rpartition("@")
        return (local[:1] or "*") + "***@" + domain
    digits = re.sub(r"\D", "", text)
    if pii_type == "credit_card":
        return "****" + digits[-4:]
    if pii_type == "iban":
        if len(text) > 8:
            return text[:4] + "*" * (len(text) - 8) + text[-4:]
        return "****"
    if pii_type == "ssn":
        return "***-**-" + digits[-4:]
    if pii_type == "cn_id":
        if len(text) > 8:
            return text[:4] + "*" * (len(text) - 8) + text[-4:]
        return "****"
    if pii_type == "phone":
        if len(digits) >= 8:
            return digits[:3] + "*" * (len(digits) - 7) + digits[-4:]
        if len(digits) >= 4:
            return "****" + digits[-4:]
        return "****"
    if pii_type == "ipv4":
        octets = text.split(".")
        if len(octets) == 4:
            return octets[0] + "." + octets[1] + ".*.*"
        return "x.x.*.*"
    return "***"


def _detect(text):
    matches = []
    accepted = []

    def take(start, end, pii_type, raw):
        for left, right in accepted:
            if start < right and left < end:
                return
        accepted.append((start, end))
        matches.append((pii_type, raw))

    for match in EMAIL_RE.finditer(text):
        take(match.start(), match.end(), "email", match.group())
    for match in CN_ID_RE.finditer(text):
        if _cn_id_valid(match.group()):
            take(match.start(), match.end(), "cn_id", match.group())
    for match in IBAN_RE.finditer(text):
        if _iban_valid(match.group()):
            take(match.start(), match.end(), "iban", match.group())
    for match in SSN_RE.finditer(text):
        take(match.start(), match.end(), "ssn", match.group())
    for match in CARD_RE.finditer(text):
        raw = match.group()
        if _luhn_valid(raw) and not _cn_id_valid(raw):
            take(match.start(), match.end(), "credit_card", raw)
    for pattern in (PHONE_CN_RE, PHONE_E164_RE, PHONE_INTL_RE):
        for match in pattern.finditer(text):
            take(match.start(), match.end(), "phone", match.group())
    for match in IPV4_RE.finditer(text):
        take(match.start(), match.end(), "ipv4", match.group())
    return matches


def _plausible_phone(value):
    """True when a phone-named column holds something that looks like a phone number.

    The regex detectors need separators or a leading ``+``; exported spreadsheets
    often store ``8613700138000`` as a plain integer, so a phone-named column is
    trusted for the compact country-code form while other columns are not.
    """
    text = "" if value is None else str(value).strip()
    if WHOLE_FLOAT_RE.fullmatch(text):
        text = text.split(".")[0]
    text = PHONE_SEPARATORS_RE.sub("", text)
    plus = text.startswith("+")
    digits = text.lstrip("+")
    if not digits.isdigit() or not 7 <= len(digits) <= 15:
        return False
    if plus or CN_MOBILE_RE.fullmatch(digits):
        return True
    return len(digits) == 13 and digits.startswith("86") and CN_MOBILE_RE.fullmatch(digits[2:]) is not None


def _record(findings, type_counts, column, pii_type, index, raw, max_examples, suppressed):
    type_counts[pii_type] = type_counts.get(pii_type, 0) + 1
    key = (column, pii_type)
    finding = findings.get(key)
    if finding is None:
        finding = {"pii_type": pii_type, "column": column, "count": 0,
                   "examples": [], "examples_suppressed": suppressed}
        findings[key] = finding
    finding["count"] += 1
    if suppressed or len(finding["examples"]) >= max_examples:
        return
    label = "line" if column is None else "row"
    finding["examples"].append({label: index, "masked": _mask_value(pii_type, raw)})


def scan_pii(source, args):
    max_scan_rows = getattr(args, "max_scan_rows", 100000)
    max_examples = getattr(args, "max_examples", 3)
    strict_privacy = bool(getattr(args, "strict_privacy", False))
    suppressed = strict_privacy or max_examples == 0
    findings = {}
    type_counts = {}
    columns = set()
    scanned = 0
    truncated = False
    if source.format == "log":
        with source.open_text() as stream:
            for line in bounded_lines(stream):
                if scanned >= max_scan_rows:
                    truncated = True
                    break
                scanned += 1
                if line is None:
                    continue
                for pii_type, raw in _detect(line):
                    _record(findings, type_counts, None, pii_type, scanned, raw, max_examples, suppressed)
    else:
        with closing(source.rows()) as iterator:
            for row in iterator:
                if scanned >= max_scan_rows:
                    truncated = True
                    break
                scanned += 1
                columns.update(row.keys())
                for name, value in row.items():
                    if value is None:
                        continue
                    text = value if isinstance(value, str) else str(value)
                    if not text or ("@" not in text and not any(char.isdigit() for char in text)):
                        continue
                    detected = _detect(text)
                    for pii_type, raw in detected:
                        _record(findings, type_counts, name, pii_type, scanned, raw, max_examples, suppressed)
                    if (not any(pii_type == "phone" for pii_type, _ in detected)
                            and is_pii_column(name) and _plausible_phone(value)):
                        _record(findings, type_counts, name, "phone", scanned, value, max_examples, suppressed)
        columns.update(source.columns)
    pii_columns = sorted(name for name in columns if is_pii_column(name))
    ordered = sorted(findings.values(), key=lambda item: (item["column"] or "", item["pii_type"]))
    findings_truncated = len(ordered) > MAX_FINDINGS
    return {
        **source.metadata(),
        "has_pii": bool(ordered or pii_columns),
        "scanned_rows": scanned,
        "truncated": truncated,
        "strict_privacy": strict_privacy,
        "pii_type_counts": {key: type_counts[key] for key in sorted(type_counts)},
        "pii_columns": pii_columns,
        "findings": ordered[:MAX_FINDINGS],
        "findings_truncated": findings_truncated,
    }
