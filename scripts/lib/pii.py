"""Bounded PII detection and masking for tabular data and plain text logs."""
from __future__ import annotations

import re
import unicodedata
from contextlib import closing

from .source import bounded_lines

MAX_FINDINGS = 1000

PHONE_COLUMN_NAMES = frozenset(("phone", "phone_number", "mobile", "mobile_number", "telephone",
                                "telephone_number", "cell_phone", "cell_phone_number"))
PII_COLUMN_NAMES = PHONE_COLUMN_NAMES | frozenset((
    "full_name", "first_name", "last_name", "middle_name",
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

ZH_PHONE_COLUMN_NAMES = frozenset((
    "手机", "手机号", "手机号码", "手機", "手機號", "手機號碼", "电话", "电话号码", "電話", "電話號碼",
    "座机", "座机号码", "座機", "座機號碼", "联系电话", "联络电话", "聯繫電話", "聯絡電話",
))
PHONE_COLUMN_ALIASES = PHONE_COLUMN_NAMES | ZH_PHONE_COLUMN_NAMES
ZH_PII_COLUMN_NAMES = ZH_PHONE_COLUMN_NAMES | frozenset((
    "姓名", "全名", "姓氏", "名字", "真实姓名", "真實姓名", "住址", "地址", "居住地", "通讯地址", "通訊地址",
    "电子邮件", "電子郵件", "电邮", "電郵", "邮箱", "郵箱", "电子邮箱", "電子郵箱", "電子信箱", "邮件地址", "郵件地址",
    "身份证", "身份证号", "身份证号码", "身份證", "身份證號碼", "身分證", "身分證號碼",
    "护照", "护照号", "护照号码", "護照", "護照號碼", "生日", "出生日期", "出生年月日",
    "银行账号", "銀行帳號", "银行卡号", "銀行卡號", "信用卡号", "信用卡號", "ip地址", "ip位址",
))
ZH_PII_COLUMN_PREFIXES = tuple(sorted((
    "用户", "用戶", "客户", "客戶", "联系", "聯繫", "联络", "聯絡", "联系人", "聯絡人", "聯繫人", "个人", "個人",
    "家庭", "住宅", "常住", "户籍", "戶籍", "员工", "員工", "会员", "會員", "买家", "買家", "卖家", "賣家",
    "本人", "紧急", "緊急", "收货", "收貨", "收货人", "收貨人", "收件人", "发货人", "發貨人", "寄件人", "备用", "備用",
), key=len, reverse=True))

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
    text = unicodedata.normalize("NFKC", str(name))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    text = text.strip().lower()
    return re.sub(r"[\s_.-]+", "_", text).strip("_")


def _column_alias(name):
    text = _normalize_column(name)
    if text in PII_COLUMN_NAMES:
        return text
    tokens = text.split("_")
    while tokens and (tokens[0] in PII_COLUMN_PREFIXES or tokens[0].isdigit()):
        tokens.pop(0)
    while tokens:
        candidate = "_".join(tokens)
        if candidate in PII_COLUMN_NAMES:
            return candidate
        if tokens[-1] not in PII_COLUMN_SUFFIXES and not tokens[-1].isdigit():
            break
        tokens.pop()
    localized = "".join(tokens)
    while localized:
        if localized in ZH_PII_COLUMN_NAMES:
            return localized
        prefix = next((prefix for prefix in ZH_PII_COLUMN_PREFIXES if localized.startswith(prefix)), None)
        if prefix is None:
            break
        localized = localized[len(prefix):]
    return None


def is_pii_column(name):
    return _column_alias(name) is not None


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
    columns = {}
    scanned = 0
    oversized_lines = 0
    truncated = False
    if source.format == "log":
        with source.open_text() as stream:
            for line in bounded_lines(stream):
                if scanned >= max_scan_rows:
                    truncated = True
                    break
                scanned += 1
                if line is None:
                    oversized_lines += 1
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
                for name, value in row.items():
                    if name not in columns:
                        columns[name] = _column_alias(name)
                    if value is None:
                        continue
                    text = value if isinstance(value, str) else str(value)
                    if not text or ("@" not in text and not any(char.isdigit() for char in text)):
                        continue
                    detected = _detect(text)
                    for pii_type, raw in detected:
                        _record(findings, type_counts, name, pii_type, scanned, raw, max_examples, suppressed)
                    if (not any(pii_type == "phone" for pii_type, _ in detected)
                            and columns[name] in PHONE_COLUMN_ALIASES and _plausible_phone(value)):
                        _record(findings, type_counts, name, "phone", scanned, value, max_examples, suppressed)
        for name in source.columns:
            if name not in columns:
                columns[name] = _column_alias(name)
    if oversized_lines:
        source.warn("Oversized log lines were omitted.")
    pii_columns = sorted(name for name, alias in columns.items() if alias is not None)
    ordered = sorted(findings.values(), key=lambda item: (item["column"] or "", item["pii_type"]))
    findings_truncated = len(ordered) > MAX_FINDINGS
    return {
        **source.metadata(),
        "has_pii": bool(ordered or pii_columns),
        "scanned_rows": scanned,
        "truncated": truncated,
        **({"oversized_lines": oversized_lines} if source.format == "log" else {}),
        "strict_privacy": strict_privacy,
        "pii_type_counts": {key: type_counts[key] for key in sorted(type_counts)},
        "pii_columns": pii_columns,
        "findings": ordered[:MAX_FINDINGS],
        "findings_truncated": findings_truncated,
    }
