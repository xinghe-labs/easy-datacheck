"""Shared limits, value conversion, redaction, and bounded output."""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import math
import re

MAX_RECORD = 4 * 1024 * 1024
MAX_FIELD = 1024 * 1024
MAX_COLUMNS = 256
DEFAULT_CHARS = 20000
DEFAULT_CELL = 200
VERDICT_FIELDS = ("passed", "has_pii", "drift_detected", "coverage_complete", "coverage_issues",
                  "key_comparison_complete", "drift_severity")
SECRET_NAME = re.compile(
    r"(?i)(?:.*[-_])?(?:api[-_]?key|(?:access|secret|private|signing|auth)[-_]?key|password|passwd|pwd|token|secret|authorization)"
)
NON_SECRET_TOKEN = re.compile(
    r"(?i)(?:input|output|prompt|completion|total|max|min|avg|num|count|page|next|prev|word|subword|bpe|lexical)[-_]?token"
)
MONTH_NAMES = {name: number for number, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
TIMESTAMP_RE = re.compile(
    r"\b(?P<iso>\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?)"
    r"|\b(?P<slash>\d{4}/\d{2}/\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"|\b(?P<clf>\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})"
)
CLF_RE = re.compile(r"(\d{2})/([A-Za-z]{3})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})")


def is_secret_name(name):
    return bool(SECRET_NAME.fullmatch(name) and not NON_SECRET_TOKEN.fullmatch(name))


def is_missing_key(value):
    return (value is None or isinstance(value, str) and not value.strip()
            or isinstance(value, float) and not math.isfinite(value))


def value_digest(value, *, trim=False, ignore_case=False, hash_key=None):
    if isinstance(value, bytes):
        normalized = {"bytes": value.hex()}
    elif isinstance(value, str):
        normalized = value.strip() if trim else value
        if ignore_case:
            normalized = normalized.lower()
    elif isinstance(value, float) and not math.isfinite(value):
        normalized = None
    else:
        normalized = value
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=_json_default).encode("utf-8")
    if hash_key is not None:
        return hashlib.blake2b(encoded, key=hash_key, digest_size=16).digest()
    return hashlib.sha256(encoded).digest()[:16]


def incomplete_input_reasons(sources, truncated):
    reasons = ["scan_truncated"] if truncated else []
    reasons.extend(field for field in ("malformed_rows", "cells_truncated", "error_cells", "oversized_lines")
                   if any(source.get(field) for source in sources))
    return reasons


class DataError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _redact_value(match):
    return match[1] + "[REDACTED]"


def _redact_url_credentials(match):
    return match[1] + "[REDACTED]@"


_REDACT_END = r"""(?=$|[\s,;&}\]\)>'"])"""
REDACTIONS = (
    (re.compile(r"(?i)(https?://)[^\s/@:]+:[^\s/@]+@"), _redact_url_credentials),
    # Consume an optional auth scheme (and wrapping brackets/quotes) with the value
    # so "Authorization: Bearer x" and "[Bearer x]" become one redaction.
    (re.compile(
        r"(?i)([\"']?(?:api[-_]?key|access[-_]?key|secret[-_]?key|password|passwd|pwd|"
        r"(?:access[-_]?|refresh[-_]?|auth[-_]?)?token|secret|authorization)[\"']?\s*[:=]\s*)"
        r"(?:(?:[A-Za-z_][A-Za-z0-9_]*)?[\[({<][^)\]}>\n]*[)\]}>]" + _REDACT_END +
        r"|\"[^\"]*\"|'[^']*'|(?:[\[({<]\s*)?(?:(?:Bearer|Basic|Token)\s+)?[^\s,;&]*[^\s,;&}'\"])"
    ), _redact_value),
    (re.compile(r"""(?i)\bBearer\s+(?:[\[({<][^)\]}>\n]*[)\]}>]|[^\s,;&]*[^\s,;&}'"\])}])"""),
     "Bearer [REDACTED]"),
    (re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|AKIA[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{16,})\b"), "[REDACTED]"),
)


def redact(text):
    text = str(text)
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def clipped(value, limit=DEFAULT_CELL):
    text = str(value)
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def value_shape(text):
    """Mask a value's structure: letters/digits become A/a/9, other ASCII stays."""
    if text is None:
        return ""
    text = str(text)
    if not text or not text.strip():
        return ""
    result = []
    for char in text:
        if char.isspace():
            result.append(" ")
        elif "A" <= char <= "Z":
            result.append("A")
        elif "a" <= char <= "z":
            result.append("a")
        elif "0" <= char <= "9":
            result.append("9")
        elif ord(char) < 128:
            result.append(char)
        else:
            result.append("*")
        if len(result) >= 40:
            break
    return "".join(result)[:40]


def timestamp(value):
    if not isinstance(value, str):
        return None
    match = TIMESTAMP_RE.search(value)
    if not match:
        return None
    text = match.group()
    try:
        if match.lastgroup == "clf":
            day, month, year, hour, minute, second, sign, offset_hour, offset_minute = CLF_RE.fullmatch(text).groups()
            month_number = MONTH_NAMES.get(month.capitalize())
            if month_number is None:
                return None
            offset = dt.timedelta(hours=int(offset_hour), minutes=int(offset_minute))
            parsed = dt.datetime(int(year), month_number, int(day), int(hour), int(minute), int(second),
                                 tzinfo=dt.timezone(-offset if sign == "-" else offset))
        else:
            if "/" in text:
                date_part, clock = re.split(r"[T ]", text, 1)
                text = date_part.replace("/", "-") + " " + clock
            text = text.replace(",", ".")
            text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text)
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            elif re.search(r"[+-]\d{4}$", text):
                text = text[:-5] + text[-5:-2] + ":" + text[-2:]
            parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, AttributeError):
        return None


def typed(value):
    if value is None:
        return "null", None
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, (dict, list)):
        return "string", json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if isinstance(value, bytes):
        return "string", value.hex()
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(value):
                return "null", None
        except OverflowError:
            return "string", str(value)
        return ("int" if isinstance(value, int) else "float"), value
    text = str(value).strip()
    if text.lower() in ("", "null", "none", "n/a", "nan"):
        return "null", None
    if text.lower() in ("true", "false"):
        return "bool", text.lower() == "true"
    if re.fullmatch(r"[+-]?\d+", text) and len(text) < 310:
        number = int(text)
        try:
            if math.isfinite(number):
                return "int", number
        except OverflowError:
            pass
    if re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", text):
        number = float(text)
        if math.isfinite(number):
            return "float", number
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?", text) and timestamp(text):
        return "datetime", value
    return "string", value


def quote_identifier(name):
    if not isinstance(name, str) or not name or "\0" in name:
        raise DataError("invalid_identifier", "Column/table names must be nonempty and contain no NUL.")
    return '"' + name.replace('"', '""') + '"'


def sanitize(value, cell_chars, secrets=True, changed=None):
    """Make a value JSON-safe; append to ``changed`` when redaction/clipping altered it.

    Plain scalar conversion (date/time/Decimal/bytes-to-hex excepted) is not
    reported as a change, so output_truncated only reflects real loss.
    """
    def mark():
        if changed is not None:
            changed.append(True)

    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key_text = str(key)
            safe_key = clipped(redact(key_text) if secrets else key_text, cell_chars)
            base, suffix = safe_key, 2
            while safe_key in result:
                safe_key = clipped(base, max(1, cell_chars - len(str(suffix)) - 1)) + "_" + str(suffix)
                suffix += 1
            if safe_key != key_text:
                mark()
            if secrets and is_secret_name(key_text):
                if item is not None:
                    mark()
                result[safe_key] = "[REDACTED]" if item is not None else None
            else:
                result[safe_key] = sanitize(item, cell_chars, secrets, changed)
        return result
    if isinstance(value, (list, tuple)):
        if isinstance(value, tuple):
            mark()
        return [sanitize(item, cell_chars, secrets, changed) for item in value]
    if isinstance(value, bytes):
        text = value.hex()
        result = clipped(text, cell_chars)
        if result != text:
            mark()
        return result
    if isinstance(value, str):
        result = clipped(redact(value) if secrets else value, cell_chars)
        if result != value:
            mark()
        return result
    if isinstance(value, float) and not math.isfinite(value):
        mark()
        return None
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (dt.timedelta, decimal.Decimal)):
        text = str(value)
        result = clipped(text, cell_chars)
        if result != text:
            mark()
        return result
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    result = clipped(redact(text) if secrets else text, cell_chars)
    if result != text:
        mark()
    return result


def _json_default(value):
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    return str(value)


def _fallback(identity, max_chars, verdict):
    """Smallest envelope that still tells the caller what ran and why it failed."""
    result = {"ok": bool(identity.get("ok")), **verdict}
    if identity.get("skill") is not None:
        result["skill"] = identity["skill"]
    if identity.get("command") is not None:
        result["command"] = identity["command"]
    result["output_truncated"] = True
    result["message"] = "Output exceeded --max-chars; increase the budget."
    error = identity.get("error")
    if isinstance(error, dict):
        result["error"] = {"code": error.get("code") or "error"}
        text = str(error.get("message") or "").strip()
        if text:
            result["error"]["message"] = text
    def encode():
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=_json_default) + "\n"

    encoded = encode()
    while len(encoded) > max_chars and result.get("error", {}).get("message"):
        text = result["error"]["message"]
        result["error"]["message"] = text[: len(text) // 2]
        if not result["error"]["message"]:
            result["error"].pop("message", None)
        encoded = encode()
    if verdict:
        for key in ("message", "skill", "key_comparison_complete", "command", "drift_severity"):
            if len(encoded) <= max_chars:
                break
            result.pop(key, None)
            encoded = encode()
    return encoded


def render(payload, max_chars, cell_chars=DEFAULT_CELL, secrets=True):
    """Return valid JSON including its newline within the character budget."""
    verdict = {key: payload[key] for key in VERDICT_FIELDS if key in payload}
    display = {key: item for key, item in payload.items() if key not in verdict} if verdict else payload
    result = sanitize(display, cell_chars, secrets)
    result.update(verdict)
    if isinstance(payload.get("error"), dict) and "code" in payload["error"]:
        result["error"]["code"] = payload["error"]["code"]
    result["output_truncated"] = bool(payload.get("output_truncated")) or result != payload
    identity = {key: result[key] for key in ("ok", "skill", "command", "error") if key in result}

    def encode():
        if isinstance(result.get("rows"), list):
            result["rows_returned"] = len(result["rows"])
        if isinstance(result.get("groups"), list):
            result["groups_returned"] = len(result["groups"])
        return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                          default=_json_default) + "\n"

    encoded = encode()
    while len(encoded) > max_chars:
        result["output_truncated"] = True
        candidates = []

        def visit(obj):
            if isinstance(obj, dict):
                for key, item in obj.items():
                    if obj is result and key in verdict:
                        continue
                    if obj is result and key == "error":
                        # The error envelope is the answer, not payload bulk:
                        # halving it would drop the message the caller needs.
                        continue
                    if isinstance(item, (dict, list)) and item:
                        candidates.append((len(json.dumps(item, ensure_ascii=False, default=_json_default)), obj, key))
                    if isinstance(item, (dict, list)):
                        visit(item)
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, (dict, list)):
                        visit(item)

        visit(result)
        if candidates:
            _, parent, key = max(candidates, key=lambda item: item[0])
            container = parent[key]
            keep = len(container) // 2
            parent[key] = container[:keep] if isinstance(container, list) else dict(list(container.items())[:keep])
        else:
            return _fallback(identity, max_chars, verdict)
        encoded = encode()
    return encoded
