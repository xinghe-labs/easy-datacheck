"""Deterministic, bounded rule validation over streamed dataset rows."""
from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import closing
from pathlib import Path

from .common import DataError, clipped, is_missing_key, is_secret_name, redact, sanitize, typed, value_digest
from .profile import tabular_profile

RULES_MAX_BYTES = 1024 * 1024
UNIQUE_BYTES = 32 * 1024 * 1024
UNIQUE_ENTRY_BYTES = 128
TYPE_KINDS = ("int", "float", "number", "bool", "datetime", "string")
UNIQUE_CHECKS = ("unique", "unique_raw")
VALUELESS_CHECKS = ("not_null", *UNIQUE_CHECKS)
ROW_CHECKS = frozenset((*VALUELESS_CHECKS, "max_null_rate", "type", "min", "max", "regex", "allowed"))
CHECK_NAMES = ROW_CHECKS.union(("required_columns", "min_rows", "max_rows"))
# Formats whose column set is fixed by a header or result description, so a rule
# column missing from it can never appear in a later row. JSONL/JSON keys are
# discovered row by row and are therefore validated after the scan instead.
FIXED_COLUMN_FORMATS = frozenset(("csv", "tsv", "xlsx", "sqlite", "parquet"))
COLUMN_PREVIEW = 20
MISSING_RULE_PREVIEW = 2
# Proposed `unique` rules are limited to key-shaped column names: a column that
# merely looks unique in a sample (a timestamp, an amount, a free-text field) is
# usually not a key, and a wrong `unique` rule fails on the next real batch.
IDENTIFIER_NAME_RE = re.compile(r"(?:^|[_-])(?:id|uuid|guid|key|sku|isbn|serial|imei|hash|token|code)$", re.IGNORECASE)
# Error messages are clipped to common.DEFAULT_CELL (200) characters on output,
# so the unknown-column report must fit that budget and clip itself first.
MESSAGE_BUDGET = 190
_NO_ROW = object()


def _invalid(index, message):
    return DataError("invalid_rule", "Rule " + str(index) + ": " + message)


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return True
    return math.isfinite(value)


def _as_number(value, index, label):
    if _is_number(value):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                raise _invalid(index, label + " must be numeric.")
            if math.isfinite(number):
                return number
    raise _invalid(index, label + " must be a finite number.")


def _as_int(value, index, label):
    number = _as_number(value, index, label)
    if isinstance(number, float):
        if not number.is_integer():
            raise _invalid(index, label + " must be an integer.")
        number = int(number)
    return number


def _parse_shorthand(spec):
    parts = spec.split(":", 2)
    name = parts[0].strip().lower()
    if not name:
        raise DataError("invalid_rule", "Rule spec is missing a check name.")
    if name not in CHECK_NAMES:
        raise DataError("invalid_rule", "Unknown check: " + name)
    if name == "required_columns":
        if len(parts) < 2 or not parts[1].strip():
            raise DataError("invalid_rule", "required_columns needs at least one column.")
        return {"check": name, "columns": parts[1].split(",")}
    if name in ("min_rows", "max_rows"):
        if len(parts) < 2 or not parts[1].strip():
            raise DataError("invalid_rule", name + " needs a numeric value.")
        return {"check": name, "value": parts[1]}
    if len(parts) < 2 or not parts[1].strip():
        raise DataError("invalid_rule", name + " needs a column name.")
    rule = {"check": name, "column": parts[1]}
    if name in VALUELESS_CHECKS:
        return rule
    if len(parts) < 3:
        raise DataError("invalid_rule", name + " needs a value, e.g. " + name + ":column:value")
    rule["value"] = parts[2]
    return rule


def _parse_rule_spec(spec):
    if not isinstance(spec, str) or not spec.strip():
        raise DataError("invalid_rule", "Each --rule must be a non-empty JSON object or shorthand.")
    text = spec.strip()
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise DataError("invalid_rule", "Rule JSON is invalid: " + str(exc)) from exc
        if not isinstance(value, dict):
            raise DataError("invalid_rule", "A JSON --rule must be an object.")
        return value
    return _parse_shorthand(text)


def _load_rules_file(path):
    target = Path(path).expanduser()
    if not target.is_file():
        raise DataError("file_not_found", "Rules file is not a readable file: " + str(target))
    try:
        # Check the size before reading so an oversized file is never loaded.
        if target.stat().st_size > RULES_MAX_BYTES:
            raise DataError("resource_limit", "Rules file exceeds the 1 MiB limit.")
        data = target.read_bytes()
    except DataError:
        raise
    except OSError as exc:
        raise DataError("file_not_found", "Cannot read rules file: " + str(exc)) from exc
    if len(data) > RULES_MAX_BYTES:
        raise DataError("resource_limit", "Rules file exceeds the 1 MiB limit.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DataError("invalid_rule", "Rules file is not valid UTF-8 JSON: " + str(exc)) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise DataError("invalid_rule", "Rules file is not valid JSON: " + str(exc)) from exc
    if isinstance(payload, dict):
        if "rules" not in payload:
            raise DataError("invalid_rule", "Rules file object must contain a rules list.")
        payload = payload["rules"]
    if not isinstance(payload, list):
        raise DataError("invalid_rule", "Rules file must contain a list of rules or a rules object.")
    return payload


def _prepare_allowed(rule):
    texts, lowers, numbers = set(), set(), set()
    for item in rule["values"]:
        text = str(item).strip()
        texts.add(text)
        lowers.add(text.lower())
        if _is_number(item):
            numbers.add(float(item))
        else:
            try:
                numbers.add(float(text))
            except (TypeError, ValueError):
                pass
    rule["allowed_text"] = texts
    rule["allowed_lower"] = lowers
    rule["allowed_numbers"] = numbers


def _pick(raw, *names):
    for name in names:
        if name in raw:
            return raw[name]
    return None


def _normalize_rule(raw, index):
    if not isinstance(raw, dict):
        raise _invalid(index, "A rule must be a JSON object.")
    name = raw.get("check", raw.get("name"))
    if not isinstance(name, str) or not name.strip():
        raise _invalid(index, "Rule is missing a check name.")
    name = name.strip().lower()
    if name not in CHECK_NAMES:
        raise _invalid(index, "Unknown check: " + name)
    rule = {"check": name}
    if name == "required_columns":
        columns = _pick(raw, "columns", "required_columns", "value")
        if isinstance(columns, str):
            columns = columns.split(",")
        if not isinstance(columns, (list, tuple)) or not columns:
            raise _invalid(index, "required_columns needs a non-empty columns list.")
        cleaned = []
        for item in columns:
            if not isinstance(item, str) or not item.strip():
                raise _invalid(index, "required_columns entries must be non-empty strings.")
            cleaned.append(item.strip())
        rule["columns"] = cleaned
        return rule
    if name in ("min_rows", "max_rows"):
        value = _pick(raw, "value", name)
        if value is None:
            raise _invalid(index, name + " needs a value.")
        value = _as_int(value, index, name + " value")
        if value < 0:
            raise _invalid(index, name + " value must be >= 0.")
        rule["value"] = value
        return rule
    column = raw.get("column")
    if not isinstance(column, str) or not column.strip():
        raise _invalid(index, name + " needs a non-empty column.")
    rule["column"] = column.strip()
    if name in VALUELESS_CHECKS:
        return rule
    if name == "max_null_rate":
        value = _pick(raw, "value", "max_null_rate", "threshold")
        if value is None:
            raise _invalid(index, "max_null_rate needs a threshold.")
        value = _as_number(value, index, "max_null_rate")
        if not 0 <= value <= 1:
            raise _invalid(index, "max_null_rate must be between 0 and 1.")
        rule["value"] = float(value)
        return rule
    if name == "type":
        value = _pick(raw, "value", "kind", "expected_type")
        if not isinstance(value, str) or value.strip().lower() not in TYPE_KINDS:
            raise _invalid(index, "type expects one of: " + ", ".join(TYPE_KINDS) + ".")
        rule["value"] = value.strip().lower()
        return rule
    if name in ("min", "max"):
        value = _pick(raw, "value", name)
        if value is None:
            raise _invalid(index, name + " needs a numeric bound.")
        rule["value"] = _as_number(value, index, name + " bound")
        return rule
    if name == "regex":
        pattern = _pick(raw, "pattern", "regex", "value")
        if not isinstance(pattern, str) or not pattern:
            raise _invalid(index, "regex needs a non-empty pattern.")
        try:
            rule["regex"] = re.compile(pattern)
        except re.error as exc:
            raise _invalid(index, "Invalid regular expression: " + str(exc)) from exc
        rule["pattern"] = pattern
        return rule
    if name == "allowed":
        values = _pick(raw, "values", "allowed", "value")
        if isinstance(values, str):
            values = values.split(",")
        if not isinstance(values, (list, tuple)) or not values:
            raise _invalid(index, "allowed needs a non-empty values list.")
        cleaned = []
        for item in values:
            if item is None or isinstance(item, (dict, list, tuple)):
                raise _invalid(index, "allowed values must be scalars.")
            if isinstance(item, str) and not item.strip():
                raise _invalid(index, "allowed values must be non-empty.")
            cleaned.append(item.strip() if isinstance(item, str) else item)
        rule["values"] = cleaned
        _prepare_allowed(rule)
        return rule
    raise _invalid(index, "Unsupported check: " + name)


def load_rules(args):
    raw_rules = []
    rules_path = getattr(args, "rules", None)
    specs = getattr(args, "rule", None) or []
    if not rules_path and not specs:
        raise DataError("invalid_arguments", "Specify --rules or at least one --rule.")
    if rules_path:
        raw_rules.extend(_load_rules_file(rules_path))
    for spec in specs:
        raw_rules.append(_parse_rule_spec(spec))
    if not raw_rules:
        raise DataError("invalid_rule", "Rules file must contain at least one rule.")
    return [_normalize_rule(raw, index) for index, raw in enumerate(raw_rules, 1)]


def _ordered_columns(*groups):
    """Merge column groups into one order-preserving, duplicate-free list."""
    seen, ordered = set(), []
    for group in groups:
        for column in group:
            if column not in seen:
                seen.add(column)
                ordered.append(column)
    return ordered


def _column_preview(columns, budget):
    """Render available column names within a character budget."""
    if not columns:
        return "(none)"
    shown, used = [], 0
    for column in columns[:COLUMN_PREVIEW]:
        piece = column if not shown else ", " + column
        if used + len(piece) > budget:
            break
        shown.append(column)
        used += len(piece)
    if not shown:
        return "(" + str(len(columns)) + " columns, names too long to list)"
    text = ", ".join(shown)
    remaining = len(columns) - len(shown)
    if remaining:
        marker = " (and " + str(remaining) + " more column" + ("s" if remaining != 1 else "") + ")"
        text = text + marker if len(text) + len(marker) <= budget else text + " ..."
    return text


def _unknown_rule_columns(rules, columns):
    """Return (index, check, column) for every row rule naming an absent column."""
    known = set(columns)
    return [(index, rule["check"], rule["column"])
            for index, rule in enumerate(rules, 1)
            if rule.get("column") is not None and rule["column"] not in known]


def _unknown_column_error(missing, columns):
    details = ["Rule " + str(index) + " (" + name + "): unknown column "
               + json.dumps(clipped(column, 60), ensure_ascii=False)
               for index, name, column in missing[:MISSING_RULE_PREVIEW]]
    if len(missing) > MISSING_RULE_PREVIEW:
        details.append(str(len(missing) - MISSING_RULE_PREVIEW)
                       + " more rule(s) reference unknown columns")
    prefix = ". Available columns: "
    # Reserve room for the available-column list so the head never crowds it
    # out of the 200-character cell budget.
    head = clipped("; ".join(details), max(40, MESSAGE_BUDGET - len(prefix) - 40))
    return DataError("invalid_rule", head + prefix
                     + _column_preview(columns, max(32, MESSAGE_BUDGET - len(head) - len(prefix))))


def _digest(kind, value):
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256((kind + ":" + serialized).encode("utf-8")).digest()


def _type_matches(kind, expected):
    if expected == "int":
        return kind == "int"
    if expected in ("float", "number"):
        return kind in ("int", "float")
    return kind == expected


def _allowed_match(raw, rule):
    kind, value = typed(raw)
    text = str(raw).strip()
    if text in rule["allowed_text"] or text.lower() in rule["allowed_lower"]:
        return True
    if kind == "bool" and str(value).lower() in rule["allowed_lower"]:
        return True
    if kind in ("int", "float"):
        try:
            if float(value) in rule["allowed_numbers"]:
                return True
        except (OverflowError, ValueError):
            pass
    if isinstance(value, str):
        candidate = value.strip()
        if candidate in rule["allowed_text"] or candidate.lower() in rule["allowed_lower"]:
            return True
    return False


def _parameters(rule):
    name = rule["check"]
    if name in VALUELESS_CHECKS:
        return {}
    if name == "max_null_rate":
        return {"max_null_rate": rule["value"]}
    if name == "type":
        return {"expected_type": rule["value"]}
    if name == "min":
        return {"min": rule["value"]}
    if name == "max":
        return {"max": rule["value"]}
    if name == "regex":
        return {"pattern": rule["pattern"]}
    if name == "allowed":
        return {"allowed": [str(item) for item in rule["values"]]}
    if name == "required_columns":
        return {"columns": list(rule["columns"])}
    if name == "min_rows":
        return {"min_rows": rule["value"]}
    return {"max_rows": rule["value"]}


def _example(column, raw, row_index, cell_chars):
    if is_secret_name(column):
        value = "[REDACTED]" if raw is not None else None
    else:
        value = sanitize(raw, cell_chars)
    return {"row": row_index, "value": value}


def _public(state):
    return {key: value for key, value in state.items() if key not in ("seen", "retained")}


def _record_failure(state, raw, row_index, max_examples, cell_chars):
    state["failed_rows"] += 1
    if state["examples_suppressed"]:
        return
    if len(state["examples"]) < max_examples:
        state["examples"].append(_example(state["column"], raw, row_index, cell_chars))


def _check_unique(state, digest, raw, row_index, max_examples, cell_chars):
    if digest in state["seen"]:
        _record_failure(state, raw, row_index, max_examples, cell_chars)
        return
    state["seen"].add(digest)
    state["retained"] += UNIQUE_ENTRY_BYTES
    if state["retained"] > UNIQUE_BYTES:
        raise DataError(
            "resource_limit",
            state["check"] + " check for column " + state["column"] + " exceeds the 32 MiB memory budget; "
            "reduce --max-scan-rows or validate a narrower column.",
        )


def _evaluate_row(state, rule, row, row_index, max_examples, cell_chars):
    name = state["check"]
    if name not in ROW_CHECKS:
        return
    raw = row.get(state["column"])
    if name == "unique_raw":
        if not is_missing_key(raw):
            _check_unique(state, value_digest(raw), raw, row_index, max_examples, cell_chars)
        return
    kind, value = typed(raw)
    if name == "not_null":
        if kind == "null":
            _record_failure(state, raw, row_index, max_examples, cell_chars)
        return
    if name == "max_null_rate":
        if kind == "null":
            state["null_count"] += 1
            if not state["examples_suppressed"] and len(state["examples"]) < max_examples:
                state["examples"].append(_example(state["column"], raw, row_index, cell_chars))
        return
    if kind == "null":
        return
    if name == "unique":
        _check_unique(state, _digest(kind, value), raw, row_index, max_examples, cell_chars)
        return
    if name == "type":
        if not _type_matches(kind, rule["value"]):
            _record_failure(state, raw, row_index, max_examples, cell_chars)
        return
    if name in ("min", "max"):
        if kind not in ("int", "float"):
            _record_failure(state, raw, row_index, max_examples, cell_chars)
        elif (name == "min" and value < rule["value"]) or (name == "max" and value > rule["value"]):
            _record_failure(state, raw, row_index, max_examples, cell_chars)
        return
    if name == "regex":
        if not rule["regex"].search(str(raw)):
            _record_failure(state, raw, row_index, max_examples, cell_chars)
        return
    if name == "allowed":
        if not _allowed_match(raw, rule):
            _record_failure(state, raw, row_index, max_examples, cell_chars)


def _new_state(rule, index, suppressed):
    state = {
        "index": index,
        "check": rule["check"],
        "column": rule.get("column"),
        "parameters": _parameters(rule),
        "passed": True,
        "failed_rows": 0,
        "examples": [],
        "examples_suppressed": suppressed,
    }
    if rule["check"] in UNIQUE_CHECKS:
        state["seen"] = set()
        state["retained"] = 0
    elif rule["check"] == "max_null_rate":
        state["null_count"] = 0
    return state


def _finalize(state, rule, scanned, truncated, columns):
    name = rule["check"]
    if name == "required_columns":
        missing = [column for column in rule["columns"] if column not in columns]
        state["missing_columns"] = missing
        state["passed"] = not missing
        state["failed_rows"] = len(missing)
        return
    if name == "min_rows":
        state["scanned_rows"] = scanned
        state["passed"] = scanned >= rule["value"]
        state["failed_rows"] = 0 if state["passed"] else max(0, rule["value"] - scanned)
        return
    if name == "max_rows":
        state["scanned_rows"] = scanned
        state["scan_truncated"] = truncated
        if truncated:
            state["passed"] = scanned < rule["value"]
        else:
            state["passed"] = scanned <= rule["value"]
        if not state["passed"]:
            state["failed_rows"] = max(1, scanned - rule["value"])
            if truncated:
                state["note"] = "Another valid row exists beyond the scan cap, so the dataset exceeds max_rows."
        elif truncated:
            state["note"] = "Scan cap reached; the total row count is unknown and may exceed max_rows."
        return
    if name == "max_null_rate":
        rate = (state["null_count"] / scanned) if scanned else 0.0
        state["null_rate"] = rate
        state["passed"] = rate <= rule["value"]
        if state["passed"]:
            state["failed_rows"] = 0
            state["examples"] = []
        else:
            state["failed_rows"] = state["null_count"]
        return
    state["passed"] = state["failed_rows"] == 0


def _looks_like_identifier(name):
    """True for key-shaped names (id, order_id, uuid, customer_key, ...)."""
    return bool(IDENTIFIER_NAME_RE.search(str(name)))


def propose_rules(source, args):
    strict_privacy = bool(getattr(args, "strict_privacy", False))
    cell_chars = getattr(args, "cell_chars", 200)
    hints = {}
    profile = tabular_profile(source, getattr(args, "max_scan_rows", 100000), top_k=20,
                              strict_privacy=strict_privacy, hints=hints)
    rules = []
    truncated = bool(profile["truncated"])
    warnings = list(source.warnings)
    skipped_unique = []
    long_names = [name for name in profile["column_names"] if len(name) > cell_chars]
    required = [name for name in profile["column_names"] if len(name) <= cell_chars]
    if required:
        rules.append({"check": "required_columns", "columns": required})
    scanned_rows = profile["scanned_rows"]
    if scanned_rows > 0:
        rules.append({"check": "min_rows", "value": 1})
    for column in profile["columns"]:
        name = column["name"]
        if len(name) > cell_chars:
            continue
        if column["null_count"] == 0 and scanned_rows > 0:
            rules.append({"column": name, "check": "not_null"})
        elif scanned_rows > 0 and column["null_rate"] < 0.5:
            rules.append({"column": name, "check": "max_null_rate",
                          "value": round(min(1.0, column["null_rate"] + 0.05), 4)})
        if column["is_unique"] is True and _looks_like_identifier(name):
            rules.append({"column": name, "check": "unique"})
        elif column["is_unique"] is True:
            skipped_unique.append(name)
        if column["type"] in ("int", "float", "bool", "datetime", "string"):
            rules.append({"column": name, "check": "type", "value": column["type"]})
        numeric = column.get("numeric")
        if (not truncated and column["type"] in ("int", "float") and numeric is not None
                and not numeric.get("redacted") and not numeric.get("strict_privacy")):
            hint = hints.get(name, {})
            minimum, maximum = hint.get("min"), hint.get("max")
            if minimum is None or maximum is None:
                minimum, maximum = numeric["min"], numeric["max"]
            rules.append({"column": name, "check": "min", "value": minimum})
            rules.append({"column": name, "check": "max", "value": maximum})
        if (not truncated
                and column.get("suggested_role") == "dimension"
                and not column["top_values_approximate"]
                and not is_secret_name(name)
                and not strict_privacy
                and 1 <= column["distinct_count"] <= 20):
            values = hints.get(name, {}).get("values")
            if values is not None and any(len(value) > cell_chars for value in values):
                warnings.append(
                    "allowed was not proposed for " + name + ": values exceed --cell-chars and would be "
                    "truncated in the output. Raise --cell-chars to include them.")
            elif values is not None and any(redact(value) != value for value in values):
                warnings.append(
                    "allowed was not proposed for " + name + ": values would be redacted in the output. "
                    "Inspect top_values manually.")
            elif values is not None:
                rules.append({"column": name, "check": "allowed", "values": values})
            else:
                warnings.append(
                    "allowed was not proposed for " + name + ": frequent values exceed the 1 KiB proposal "
                    "limit. Inspect top_values manually.")
    if truncated:
        warnings.append(
            "Only %s rows were scanned; min, max and allowed rules were omitted because unseen rows can "
            "fall outside the sample. Re-run without --max-scan-rows to propose bound rules."
            % profile["scanned_rows"])
    if skipped_unique:
        warnings.append(
            "unique was not proposed for columns that only look unique in the sample: "
            + ", ".join(skipped_unique) + ". Add it manually when the column really is a key.")
    if long_names:
        warnings.append(
            "Rules for %d column(s) with names longer than --cell-chars were omitted because the output "
            "would truncate the names. Raise --cell-chars to include them." % len(long_names))
    return {
        **source.metadata(),
        "mode": "propose",
        "scanned_rows": scanned_rows,
        "truncated": truncated,
        "strict_privacy": strict_privacy,
        "inference": {
            "sampled_rows": scanned_rows,
            "sample_complete": not truncated,
            "bounds_from_sample": not truncated,
            "unique_requires_identifier_name": True,
        },
        "warnings": warnings,
        "rule_count": len(rules),
        "rules": rules,
    }


def _data_integrity(source, strict_malformed, truncated):
    """Report whether the input itself was readable, not just rule-conformant.

    A malformed record can be skipped and a spreadsheet error read as null.
    `--strict-malformed` rejects either condition even if all rules pass.
    """
    malformed = int(getattr(source, "malformed_rows", 0) or 0)
    error_cells = int(getattr(source, "error_cells", 0) or 0)
    complete = not (malformed or error_cells)
    return {
        "malformed_rows": malformed,
        "error_cells": error_cells,
        "complete": complete,
        "passed": complete or not strict_malformed,
        "strict": bool(strict_malformed),
        "truncated": bool(truncated),
    }


def check_source(source, args):
    rules = load_rules(args)
    max_examples = getattr(args, "max_examples", 3)
    max_scan_rows = getattr(args, "max_scan_rows", 100000)
    cell_chars = getattr(args, "cell_chars", 200)
    strict_privacy = bool(getattr(args, "strict_privacy", False))
    strict_malformed = bool(getattr(args, "strict_malformed", False))
    suppressed = strict_privacy or max_examples == 0
    states = [_new_state(rule, index, suppressed) for index, rule in enumerate(rules, 1)]
    scanned = 0
    truncated = False
    fixed_columns = source.format in FIXED_COLUMN_FORMATS
    observed = set()
    with closing(source.rows()) as iterator:
        pending = next(iterator, _NO_ROW)
        if fixed_columns:
            columns = _ordered_columns(source.columns)
            unknown = _unknown_rule_columns(rules, columns)
            if unknown:
                raise _unknown_column_error(unknown, columns)
        while pending is not _NO_ROW:
            if scanned >= max_scan_rows:
                truncated = True
                break
            scanned += 1
            if not fixed_columns:
                observed.update(pending)
            for state, rule in zip(states, rules):
                _evaluate_row(state, rule, pending, scanned, max_examples, cell_chars)
            pending = next(iterator, _NO_ROW)
    unverified = []
    if not fixed_columns:
        columns = [column for column in source.columns if column in observed]
        unverified = _unknown_rule_columns(rules, columns)
        if unverified and not truncated:
            raise _unknown_column_error(unverified, columns)
    warnings = list(source.warnings)
    if unverified:
        names = ", ".join(sorted({column for _, _, column in unverified}))
        warnings.append(
            "Rule column(s) not observed before the scan stopped at %s rows: %s. "
            "A missing column is rejected as invalid_rule only after a complete scan; "
            "raise --max-scan-rows to verify." % (scanned, clipped(names, 160)))
    unverified_indexes = {index for index, _, _ in unverified}
    for state, rule in zip(states, rules):
        _finalize(state, rule, scanned, truncated, columns)
        if state["index"] in unverified_indexes:
            state["passed"] = False
            state["note"] = "Column was not observed in the scanned rows."
    failed = sum(1 for state in states if not state["passed"])
    integrity = _data_integrity(source, strict_malformed, truncated)
    return {
        **source.metadata(),
        "passed": failed == 0 and integrity["passed"],
        "total_rules": len(rules),
        "passed_rules": len(rules) - failed,
        "failed_rules": failed,
        "scanned_rows": scanned,
        "truncated": truncated,
        "strict_privacy": strict_privacy,
        "data_integrity": integrity,
        "unverified_columns": [column for _, _, column in unverified],
        "warnings": warnings,
        "results": [_public(state) for state in states],
    }
