"""Bounded multiline log grouping, normalized error clusters, and redaction."""
from __future__ import annotations

import re
import datetime as dt
import ipaddress
import json
from collections import Counter, deque

from .common import DataError, clipped, redact, timestamp
from .source import DataSource, bounded_lines_with_prefix

LEVEL_RE = re.compile(r"\b(TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b", re.I)
TIMESTAMP_HEADER_RE = re.compile(r"^\s*[\[{]?\d{4}(?:-\d{2}-\d{2}|/\d{2}/\d{2})[T ]")
LEVEL_HEADER_RE = re.compile(r"^\s*\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b", re.I)
HEADER_RE = re.compile(r"^\s*(?:[\[{]?\d{4}(?:-\d{2}-\d{2}|/\d{2}/\d{2})[T ]|\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b)", re.I)
EXCEPTION_RE = re.compile(r"^(?:[\w.$]*(?:Error|Exception)(?::|\b)|panic:|fatal error:|Exception in thread)")
ACCESS_STATUS_RE = re.compile(r'"[A-Z]+\s+[^"]+"\s+(\d{3})\b')
ID_KEYS = ("request_id", "req_id", "trace_id", "traceId", "correlation_id", "correlationId")
ID_RE = re.compile(r"\b(?:request_id|req_id|trace_id|correlation_id)\s*[:=]\s*([^\s,;\]\"']+)")
GROUP_CAP = 1024
EVENT_CHARS = 8192
JSON_LOG_KEYS = frozenset({"level", "severity", "lvl", "msg", "message", "error", "err", "stack",
                           "traceback", "exception", "ts", "time", "timestamp", "@timestamp"})


def access_log_severity(line):
    match = ACCESS_STATUS_RE.search(line)
    if not match:
        return None
    status = int(match.group(1))
    if 500 <= status <= 599:
        return "ERROR"
    if 400 <= status <= 499:
        return "WARN"
    if 100 <= status <= 399:
        return "INFO"
    return None


TRACEBACK_HEAD = "Traceback (most recent call last):"


def exception_head(event):
    """Return the terminal exception line of a stack, normalized."""
    for line in reversed(event["first"] + list(event["last"])):
        if EXCEPTION_RE.match(line):
            return line
    return ""


def event_signature(event):
    """Group key: the normalized first line, never the stack body.

    Stack frames carry line numbers and ids, so including them split the same
    message into separate groups depending on whether a traceback followed it.
    A header-less traceback has no message of its own, so it keys on its
    terminal exception line instead (otherwise all such stacks would merge).
    """
    head = event["first"][0] if event["first"] else ""
    if not head or head.startswith(TRACEBACK_HEAD):
        head = exception_head(event) or head
    return clipped(head, 2048)


def extract_ids_from_text(text):
    return {match.group(1) for match in ID_RE.finditer(text)}


def extract_ids_from_payload(payload):
    ids = set()
    for key in ID_KEYS:
        value = payload.get(key)
        if value not in (None, ""):
            ids.add(str(value))
    return ids



def json_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def json_time(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if 1e9 <= value < 1e11:
            seconds = value
        elif 1e12 <= value < 1e14:
            seconds = value / 1000
        else:
            return None
        return dt.datetime.fromtimestamp(seconds, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, str):
        return timestamp(value)
    return None


def canonical(text):
    text = redact(text)
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?", "<time>", text)
    text = re.sub(r"\b\d{4}/\d{2}/\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "<time>", text)
    text = re.sub(r"\b\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2}(?: [+-]\d{4})?", "<time>", text)
    text = re.sub(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", "<ip>", text)
    def ipv6(match):
        try:
            ipaddress.IPv6Address(match.group())
            return "<ip>"
        except ValueError:
            return match.group()

    text = re.sub(r"(?i)(?<![\w:])(?:[0-9a-f]*:){2,}[0-9a-f]*(?:%[\w.-]+)?(?![\w:])", ipv6, text)
    text = re.sub(r"(?i)\b0x[0-9a-f]+\b", "<hex>", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text)
    return re.sub(r"\s+", " ", text).strip()


def time_key(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _looks_like_header(line):
    return bool(TIMESTAMP_HEADER_RE.match(line)) or (
        bool(LEVEL_HEADER_RE.match(line))
        and (line.startswith("fatal error:") or not EXCEPTION_RE.match(line)))


class LogReader:
    def __init__(self, sources, max_lines, grep=None):
        self.sources = list(sources) if isinstance(sources, (list, tuple)) else [sources]
        self.source = self.sources[0]
        self.max_lines, self.grep = max_lines, grep
        self.lines = self.oversized_lines = 0
        self.truncated = False

    def events(self):
        for source in self.sources:
            if self.truncated:
                break
            yield from self._events(source)

    def _events(self, source):
        current = None
        skip_body = False
        with source.open_text() as stream:
            for line, prefix in bounded_lines_with_prefix(stream):
                if self.lines >= self.max_lines:
                    self.truncated = True
                    if current is not None:
                        current["sample_truncated"] = True
                    break
                self.lines += 1
                if line is None:
                    # Oversized lines are counted, never turned into synthetic
                    # events. A dropped header also drops its continuation lines;
                    # otherwise the dropped line interrupted the current event.
                    self.oversized_lines += 1
                    if prefix is not None and _looks_like_header(prefix):
                        skip_body = True
                    elif current is not None:
                        current["sample_truncated"] = True
                    continue
                structured = self._json_event(line)
                if skip_body:
                    if structured is None and not _looks_like_header(line):
                        continue
                    skip_body = False
                if structured is not None:
                    if current:
                        yield current
                        current = None
                    yield structured
                    continue
                is_traceback = line.startswith("Traceback (most recent call last):")
                is_exception = bool(EXCEPTION_RE.match(line))
                # A bare "Error: ..." line continues the ERROR/FATAL event above it
                # (Node/Java/Python stacks) instead of starting a new event, unless
                # that event already ended in an exception or is not an error.
                exception_detail = bool(is_exception and not line.startswith("fatal error:")
                                        and current and not current["terminal"]
                                        and current["severity"] in ("ERROR", "FATAL"))
                is_header = bool(TIMESTAMP_HEADER_RE.match(line)) or (
                    bool(LEVEL_HEADER_RE.match(line)) and not exception_detail)
                continuation = (line[:1].isspace() or line.startswith(("Caused by:", "Suppressed:", "goroutine ", "...", "During handling", "The above exception"))
                                or bool(current and current["go_stack"]))
                boundary = current and (is_header or (is_traceback and current["traceback"] and not current["chain"]) or
                                        (not continuation and not is_traceback and not is_exception and line.strip()))
                if is_exception and current and (current["terminal"] or (not current["stack"] and current["severity"] not in ("ERROR", "FATAL"))):
                    boundary = True
                if boundary:
                    yield current
                    current = None
                if current is None:
                    if not line.strip():
                        continue
                    level = LEVEL_RE.search(line)
                    if level:
                        severity = level.group(1).upper()
                    elif is_exception or is_traceback:
                        severity = "ERROR"
                    else:
                        severity = access_log_severity(line) or "UNKNOWN"
                    severity = {"WARNING": "WARN", "CRITICAL": "FATAL"}.get(severity, severity)
                    current = {"severity": severity, "time": timestamp(line), "text": "", "first": [],
                               "last": deque(maxlen=8), "traceback": False, "stack": False, "terminal": False,
                               "grep_match": self.grep is None, "sample_truncated": False,
                               "go_stack": line.startswith(("panic:", "fatal error:")), "chain": False,
                               "ids": set(), "root_cause": None}
                if line.startswith(("During handling", "The above exception")):
                    current["chain"] = True
                    current["terminal"] = False
                if is_traceback and current["chain"]:
                    current["terminal"] = False
                    current["chain"] = False
                current["traceback"] |= is_traceback
                current["stack"] |= is_traceback or is_exception or continuation
                if is_exception:
                    current["terminal"] = True
                    if current["severity"] == "UNKNOWN":
                        current["severity"] = "ERROR"
                if line.lstrip().startswith("Caused by:"):
                    current["root_cause"] = line.lstrip()[len("Caused by:"):].strip() or None
                current["ids"].update(extract_ids_from_text(line))
                if self.grep and self.grep.search(line):
                    current["grep_match"] = True
                available = EVENT_CHARS - len(current["text"])
                current["text"] += line[:max(0, available)]
                current["sample_truncated"] |= len(line) > available
                normalized = canonical(line)
                if normalized:
                    normalized = clipped(normalized, 512)
                    if len(current["first"]) < 4:
                        current["first"].append(normalized)
                    else:
                        current["last"].append(normalized)
            if current:
                yield current

    def _json_event(self, line):
        stripped = line.strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            return None
        try:
            payload = json.loads(stripped)
        except ValueError:
            return None
        if not isinstance(payload, dict) or not JSON_LOG_KEYS.intersection(payload):
            return None
        severity = None
        for key in ("level", "severity", "lvl"):
            value = payload.get(key)
            if value is None:
                continue
            match = LEVEL_RE.search(str(value))
            if match:
                severity = match.group(1).upper()
                break
        if severity is None:
            severity = "ERROR" if any(payload.get(key) for key in
                                      ("error", "err", "stack", "traceback", "exception")) else "UNKNOWN"
        severity = {"WARNING": "WARN", "CRITICAL": "FATAL"}.get(severity, severity)
        time = None
        for key in ("ts", "time", "timestamp", "@timestamp"):
            value = payload.get(key)
            if value is None:
                continue
            time = json_time(value)
            if time is not None:
                break
        lines = []
        for key in ("msg", "message"):
            if payload.get(key) not in (None, ""):
                lines.append(json_text(payload[key]))
        for key in ("error", "err", "exception", "stack", "traceback"):
            if payload.get(key) not in (None, ""):
                lines.append(json_text(payload[key]))
        text = "\n".join(lines)
        event = {"severity": severity, "time": time, "text": text[:EVENT_CHARS], "first": [],
                 "last": deque(maxlen=8), "traceback": False,
                 "stack": any(payload.get(key) for key in ("stack", "traceback")), "terminal": False,
                 "grep_match": self.grep is None or any(self.grep.search(item) for item in lines),
                 "sample_truncated": len(text) > EVENT_CHARS, "go_stack": False, "chain": False,
                 "ids": extract_ids_from_payload(payload), "root_cause": None}
        for item in lines:
            event["ids"].update(extract_ids_from_text(item))
        for item in lines:
            normalized = canonical(item)
            if normalized:
                normalized = clipped(normalized, 512)
                if len(event["first"]) < 4:
                    event["first"].append(normalized)
                else:
                    event["last"].append(normalized)
        return event


def time_filter(value, name):
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?", value) or not timestamp(value):
        raise DataError("invalid_time", name + " must be an ISO date or datetime; timezone-less values mean UTC.")
    return timestamp(value)


def _trace_match(event, trace):
    if trace in event["ids"]:
        return True
    return re.search(r"\b" + re.escape(trace) + r"\b", event["text"]) is not None


def _root_cause(value, redact_secrets):
    if value is None:
        return None
    text = clipped(value.strip(), 512)
    return canonical(text) if redact_secrets else text


def analyze_logs(source, args, profile=False):
    if source.format != "log":
        raise DataError("unsupported_operation", "logs expects .log/.txt (optionally .gz).")
    sources = [source] + [DataSource(path) for path in getattr(args, "also", [])]
    extra_sources = sources[1:]
    for extra in extra_sources:
        if extra.format != "log":
            raise DataError("unsupported_operation", "logs --also expects .log/.txt (optionally .gz): " + str(extra.path))
    try:
        grep = re.compile(getattr(args, "grep", None)) if getattr(args, "grep", None) is not None else None
    except re.error as exc:
        raise DataError("invalid_regex", str(exc)) from exc
    since = time_filter(getattr(args, "since", None), "--since")
    until = time_filter(getattr(args, "until", None), "--until")
    if since and until and time_key(since) > time_key(until):
        raise DataError("invalid_time", "--since must be before or equal to --until.")
    trace = getattr(args, "trace", None)
    level_arg = getattr(args, "level", None)
    if level_arg is None:
        levels = {"TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL", "UNKNOWN"} if trace is not None else {"ERROR", "FATAL"}
    else:
        levels = {value.strip().upper() for value in level_arg.split(",")}
        levels = {{"WARNING": "WARN", "CRITICAL": "FATAL"}.get(value, value) for value in levels}
    if not levels <= {"TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL", "UNKNOWN"}:
        raise DataError("invalid_level", "Unknown severity in --level.")
    redact_secrets = getattr(args, "redact", True)
    reader = LogReader(sources, args.max_scan_rows, grep)
    severities, groups = Counter(), {}
    first = last = None
    events = matched = 0
    approximate = False
    first_error = None
    first_error_untimed = None
    timeline = []
    for order, event in enumerate(reader.events()):
        events += 1
        severities[event["severity"]] += 1
        time = event["time"]
        if time:
            first = min(first, time, key=time_key) if first else time
            last = max(last, time, key=time_key) if last else time
        if event["severity"] in ("ERROR", "FATAL"):
            candidate = {"severity": event["severity"], "time": time,
                         "signature": event_signature(event),
                         "sample": redact(event["text"].strip()) if redact_secrets else event["text"].strip(),
                         "sample_truncated": event["sample_truncated"]}
            if time:
                if first_error is None or time_key(time) < time_key(first_error["time"]):
                    first_error = candidate
            elif first_error_untimed is None:
                first_error_untimed = candidate
        if event["severity"] not in levels:
            continue
        if since and (not time or time_key(time) < time_key(since)) or until and (not time or time_key(time) > time_key(until)):
            continue
        if not event["grep_match"] and not (grep and grep.search(event["text"])):
            continue
        if trace is not None and not _trace_match(event, trace):
            continue
        matched += 1
        if trace is not None:
            timeline.append((order, {"severity": event["severity"], "time": time,
                                     "signature": event_signature(event),
                                     "sample": redact(event["text"].strip()) if redact_secrets else event["text"].strip(),
                                     "sample_truncated": event["sample_truncated"]}))
        signature = event_signature(event)
        if signature not in groups:
            count = error = 0
            if len(groups) >= GROUP_CAP:
                least = min(groups, key=lambda key: groups[key]["count"])
                count = error = groups.pop(least)["count"]
                approximate = True
            sample = event["text"].strip()
            groups[signature] = {"signature": signature, "severity": event["severity"], "count": count,
                                 "max_count_error": error, "first_seen": time, "last_seen": time,
                                 "sample": redact(sample) if redact_secrets else sample,
                                 "sample_truncated": event["sample_truncated"]}
        group = groups[signature]
        group["count"] += 1
        if event["stack"] and "\n" not in group["sample"]:
            # A merged group may start with the bare message and later gain a
            # stack; keep the richer sample so the operator sees the frames.
            sample = event["text"].strip()
            group["sample"] = redact(sample) if redact_secrets else sample
            group["sample_truncated"] = event["sample_truncated"]
        root_cause = _root_cause(event["root_cause"], redact_secrets)
        if root_cause is not None:
            group["root_cause"] = root_cause
        if time:
            group["first_seen"] = min(group["first_seen"], time, key=time_key) if group["first_seen"] else time
            group["last_seen"] = max(group["last_seen"], time, key=time_key) if group["last_seen"] else time
    if first_error is None:
        first_error = first_error_untimed
    strict_privacy = bool(getattr(args, "strict_privacy", False))
    top = args.top_k if profile else min(args.top, args.limit)
    top_groups = sorted(groups.values(), key=lambda value: (-value["count"], value["signature"]))[:top]
    if strict_privacy:
        for group in top_groups:
            group["signature"] = "[STRICT_PRIVACY]"
            group["sample"] = "[STRICT_PRIVACY]"
            if group.get("root_cause") is not None:
                group["root_cause"] = "[STRICT_PRIVACY]"
        if first_error is not None:
            first_error["signature"] = "[STRICT_PRIVACY]"
            first_error["sample"] = "[STRICT_PRIVACY]"
    result = {**source.metadata(), "line_count": None if reader.truncated else reader.lines,
              "scanned_lines": reader.lines, "truncated": reader.truncated, "event_count": events,
              "matched_events": matched, "time_range": {"first": first, "last": last},
              "severity_counts": dict(severities), "oversized_lines": reader.oversized_lines,
              "groups_approximate": approximate, "groups_truncated": len(groups) > top,
              "groups": top_groups,
              "first_error": first_error,
              "redacted": redact_secrets}
    if strict_privacy:
        result["strict_privacy"] = True
    if trace is not None:
        timed = sorted((item for item in timeline if item[1]["time"] is not None),
                       key=lambda item: (time_key(item[1]["time"]), item[0]))
        untimed = [item for item in timeline if item[1]["time"] is None]
        ordered = [entry for _, entry in timed] + [entry for _, entry in untimed]
        result["trace_id"] = trace
        result["trace_timeline"] = ordered[:args.limit]
    if extra_sources:
        result["extra_paths"] = [str(item.path) for item in extra_sources]
        for extra in extra_sources:
            for warning in extra.warnings:
                if warning not in result["warnings"] and len(result["warnings"]) < 10:
                    result["warnings"].append(warning)
    if reader.oversized_lines:
        result["warnings"].append("Oversized log lines were omitted.")
    return result
