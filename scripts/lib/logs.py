"""Bounded multiline log grouping, normalized error clusters, and redaction."""
from __future__ import annotations

import re
import datetime as dt
import ipaddress
import json
from collections import Counter, deque

from .common import DataError, clipped, redact, timestamp
from .source import DataSource, bounded_lines, text_open

LEVEL_RE = re.compile(r"\b(TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b", re.I)
HEADER_RE = re.compile(r"^\s*(?:[\[{]?\d{4}(?:-\d{2}-\d{2}|/\d{2}/\d{2})[T ]|\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b)", re.I)
EXCEPTION_RE = re.compile(r"^(?:[\w.$]*(?:Error|Exception)(?::|\b)|panic:|fatal error:|Exception in thread)")
GROUP_CAP = 1024
EVENT_CHARS = 8192
JSON_LOG_KEYS = frozenset({"level", "severity", "lvl", "msg", "message", "error", "err", "stack",
                           "traceback", "exception", "ts", "time", "timestamp", "@timestamp"})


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
        with text_open(source.path, source.encoding) as stream:
            for line in bounded_lines(stream):
                if self.lines >= self.max_lines:
                    self.truncated = True
                    break
                self.lines += 1
                if line is None:
                    self.oversized_lines += 1
                    line = "[oversized log line omitted]\n"
                structured = self._json_event(line)
                if structured is not None:
                    if current:
                        yield current
                        current = None
                    yield structured
                    continue
                is_header = bool(HEADER_RE.match(line))
                is_traceback = line.startswith("Traceback (most recent call last):")
                is_exception = bool(EXCEPTION_RE.match(line))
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
                    severity = level.group(1).upper() if level else "ERROR" if is_exception or is_traceback else "UNKNOWN"
                    severity = {"WARNING": "WARN", "CRITICAL": "FATAL"}.get(severity, severity)
                    current = {"severity": severity, "time": timestamp(line), "text": "", "first": [],
                               "last": deque(maxlen=8), "traceback": False, "stack": False, "terminal": False,
                               "grep_match": self.grep is None, "sample_truncated": False,
                               "go_stack": line.startswith(("panic:", "fatal error:")), "chain": False}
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
                 "last": deque(maxlen=8), "traceback": False, "stack": False, "terminal": False,
                 "grep_match": self.grep is None or any(self.grep.search(item) for item in lines),
                 "sample_truncated": len(text) > EVENT_CHARS, "go_stack": False, "chain": False}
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
    levels = {value.strip().upper() for value in getattr(args, "level", "ERROR,FATAL").split(",")}
    levels = {{"WARNING": "WARN", "CRITICAL": "FATAL"}.get(value, value) for value in levels}
    if not levels <= {"TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL", "UNKNOWN"}:
        raise DataError("invalid_level", "Unknown severity in --level.")
    reader = LogReader(sources, args.max_scan_rows, grep)
    severities, groups = Counter(), {}
    first = last = None
    events = matched = 0
    approximate = False
    for event in reader.events():
        events += 1
        severities[event["severity"]] += 1
        time = event["time"]
        if time:
            first = min(first, time, key=time_key) if first else time
            last = max(last, time, key=time_key) if last else time
        if event["severity"] not in levels:
            continue
        if since and (not time or time_key(time) < time_key(since)) or until and (not time or time_key(time) > time_key(until)):
            continue
        if not event["grep_match"] and not (grep and grep.search(event["text"])):
            continue
        matched += 1
        signature = clipped(" | ".join(event["first"] + list(event["last"])), 2048)
        if signature not in groups:
            count = error = 0
            if len(groups) >= GROUP_CAP:
                least = min(groups, key=lambda key: groups[key]["count"])
                count = error = groups.pop(least)["count"]
                approximate = True
            sample = event["text"].strip()
            groups[signature] = {"signature": signature, "severity": event["severity"], "count": count,
                                 "max_count_error": error, "first_seen": time, "last_seen": time,
                                 "sample": redact(sample) if getattr(args, "redact", True) else sample,
                                 "sample_truncated": event["sample_truncated"]}
        group = groups[signature]
        group["count"] += 1
        if time:
            group["first_seen"] = min(group["first_seen"], time, key=time_key) if group["first_seen"] else time
            group["last_seen"] = max(group["last_seen"], time, key=time_key) if group["last_seen"] else time
    top = args.top_k if profile else min(args.top, args.limit)
    result = {**source.metadata(), "line_count": None if reader.truncated else reader.lines,
              "scanned_lines": reader.lines, "truncated": reader.truncated, "event_count": events,
              "matched_events": matched, "time_range": {"first": first, "last": last},
              "severity_counts": dict(severities), "oversized_lines": reader.oversized_lines,
              "groups_approximate": approximate, "groups_truncated": len(groups) > top,
              "groups": sorted(groups.values(), key=lambda value: (-value["count"], value["signature"]))[:top],
              "redacted": getattr(args, "redact", True)}
    if extra_sources:
        result["extra_paths"] = [str(item.path) for item in extra_sources]
        for extra in extra_sources:
            for warning in extra.warnings:
                if warning not in result["warnings"] and len(result["warnings"]) < 10:
                    result["warnings"].append(warning)
    if reader.oversized_lines:
        result["warnings"].append("Oversized log lines were omitted.")
    return result
