"""Multi-format log ingestion.

Every line of every file in a bundle becomes an Event with a stable id
"<file>:<lineno>" (1-based). Supported line formats:

* ISO-8601:  2026-12-01T10:00:00.123Z ERROR [component] message
* syslog:    Dec  1 10:00:00 host proc[pid]: message   (year from bundle, UTC)
* ROS 2:     [ERROR] [1764583200.123456] [node]: message
* plain:     anything else, inherits the previous timestamp of the same file
"""
from __future__ import annotations

import calendar
import os
import re
from dataclasses import asdict, dataclass, field

LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40, "FATAL": 50, "CRITICAL": 50}
LEVEL_NAMES = {10: "DEBUG", 20: "INFO", 30: "WARN", 40: "ERROR", 50: "FATAL"}
MONTHS = {m: i for i, m in enumerate(calendar.month_abbr) if m}

ISO_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2}:\d{2})(?P<frac>\.\d+)?(?P<tz>Z|[+-]\d{2}:?\d{2})?\s+"
    r"(?:(?P<level>DEBUG|INFO|WARNING|WARN|ERROR|FATAL|CRITICAL)\s+)?"
    r"(?:\[(?P<comp>[^\]]+)\]\s*|(?P<comp2>[\w.\-/]+):\s+)?(?P<msg>.*)$"
)
SYSLOG_RE = re.compile(
    r"^(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+(?P<time>\d{2}:\d{2}:\d{2})\s+(?P<host>\S+)\s+"
    r"(?P<proc>[\w.\-/@]+)(?:\[(?P<pid>\d+)\])?:\s*(?P<msg>.*)$"
)
ROS2_RE = re.compile(
    r"^\[(?P<level>DEBUG|INFO|WARN|WARNING|ERROR|FATAL)\]\s+\[(?P<ts>\d+(?:\.\d+)?)\]\s+\[(?P<node>[^\]]+)\]:\s*(?P<msg>.*)$"
)

_FATAL_WORDS = re.compile(r"\b(fatal|panic|kernel bug)\b", re.I)
_ERROR_WORDS = re.compile(
    r"\b(error|errno|failed|failure|exception|killed|out of memory|refused|denied|expired|timed out|"
    r"timeout|no space|unreachable|e-stop|overcurrent|under-voltage)\b",
    re.I,
)
_WARN_WORDS = re.compile(r"\b(warn|warning|degraded|retry|retrying|throttl\w*|wrong by|link is down|high|late)\b", re.I)


@dataclass
class Event:
    id: str
    ts: float
    source: str  # file name
    level: str
    component: str
    msg: str
    lineno: int = 0
    raw: str = ""
    fmt: str = "plain"

    @property
    def level_num(self) -> int:
        return LEVELS.get(self.level, 20)

    def to_dict(self) -> dict:
        return asdict(self)


def infer_level(msg: str) -> str:
    if _FATAL_WORDS.search(msg):
        return "FATAL"
    if _ERROR_WORDS.search(msg):
        return "ERROR"
    if _WARN_WORDS.search(msg):
        return "WARN"
    return "INFO"


def _norm_level(level: str | None, msg: str) -> str:
    if not level:
        return infer_level(msg)
    return LEVEL_NAMES[LEVELS[level.upper()]]


def _iso_to_epoch(date: str, time_s: str, frac: str | None, tz: str | None) -> float:
    y, mo, d = (int(x) for x in date.split("-"))
    hh, mm, ss = (int(x) for x in time_s.split(":"))
    ts = calendar.timegm((y, mo, d, hh, mm, ss, 0, 0, 0)) + (float(frac) if frac else 0.0)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        digits = tz[1:].replace(":", "")
        ts -= sign * (int(digits[:2]) * 3600 + int(digits[2:4]) * 60)
    return ts


def parse_line(line: str, source: str, lineno: int, year: int = 2026, prev_ts: float | None = None) -> Event:
    """Parse one raw line. Never raises: unknown formats fall back to 'plain'."""
    raw = line.rstrip("\r\n")
    eid = f"{source}:{lineno}"
    m = ROS2_RE.match(raw)
    if m:
        msg = m.group("msg")
        return Event(eid, float(m.group("ts")), source, _norm_level(m.group("level"), msg), m.group("node"), msg, lineno, raw, "ros2")
    m = ISO_RE.match(raw)
    if m:
        msg = m.group("msg")
        ts = _iso_to_epoch(m.group("date"), m.group("time"), m.group("frac"), m.group("tz"))
        comp = m.group("comp") or m.group("comp2") or ""
        return Event(eid, ts, source, _norm_level(m.group("level"), msg), comp, msg, lineno, raw, "iso8601")
    m = SYSLOG_RE.match(raw)
    if m and m.group("mon") in MONTHS:
        hh, mm, ss = (int(x) for x in m.group("time").split(":"))
        ts = float(calendar.timegm((year, MONTHS[m.group("mon")], int(m.group("day")), hh, mm, ss, 0, 0, 0)))
        msg = m.group("msg")
        return Event(eid, ts, source, infer_level(msg), m.group("proc"), msg, lineno, raw, "syslog")
    return Event(eid, prev_ts if prev_ts is not None else 0.0, source, infer_level(raw), "", raw.strip(), lineno, raw, "plain")


def parse_text(text: str, source: str, year: int = 2026) -> list[Event]:
    events: list[Event] = []
    prev: float | None = None
    for i, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        ev = parse_line(line, source, i, year, prev)
        prev = ev.ts if ev.fmt != "plain" or prev is None else prev
        events.append(ev)
    # plain lines at the top of a file get the first real timestamp of that file
    first_real = next((e.ts for e in events if e.fmt != "plain"), None)
    if first_real is not None:
        for e in events:
            if e.fmt != "plain":
                break
            e.ts = first_real
    return events


@dataclass
class Bundle:
    name: str
    events: list[Event] = field(default_factory=list)
    files: dict[str, list[str]] = field(default_factory=dict)  # file -> raw lines (index = lineno - 1)

    def __post_init__(self) -> None:
        self.by_id = {e.id: e for e in self.events}

    def get(self, line_id: str) -> Event | None:
        return self.by_id.get(line_id)

    def line_text(self, line_id: str) -> str | None:
        src, _, num = line_id.rpartition(":")
        lines = self.files.get(src)
        if lines is None or not num.isdigit() or not 1 <= int(num) <= len(lines):
            return None
        return lines[int(num) - 1]


LOG_EXTS = (".log", ".txt", "syslog", ".out")


def load_texts(texts: dict[str, str], name: str = "bundle", year: int = 2026) -> Bundle:
    """Build a Bundle from {filename: text}. Used by the CLI and by browser (Pyodide) callers."""
    events: list[Event] = []
    files: dict[str, list[str]] = {}
    for fname in sorted(texts):
        files[fname] = texts[fname].splitlines()
        events.extend(parse_text(texts[fname], fname, year))
    events.sort(key=lambda e: (e.ts, e.source, e.lineno))
    return Bundle(name, events, files)


def load_bundle(path: str, year: int | None = None) -> Bundle:
    """Load every log-looking file in a directory (ground_truth.json is ignored)."""
    texts = {}
    for fname in sorted(os.listdir(path)):
        full = os.path.join(path, fname)
        if not os.path.isfile(full) or fname.endswith(".json"):
            continue
        if not fname.endswith(LOG_EXTS):
            continue
        with open(full, encoding="utf-8", errors="replace") as fh:
            texts[fname] = fh.read()
    if year is None:
        year = _guess_year(texts)
    return load_texts(texts, os.path.basename(os.path.normpath(path)), year)


def _guess_year(texts: dict[str, str]) -> int:
    """Syslog has no year: borrow it from any ISO or epoch line in the bundle."""
    for text in texts.values():
        m = re.search(r"^(\d{4})-\d{2}-\d{2}[T ]", text, re.M)
        if m:
            return int(m.group(1))
    for text in texts.values():
        m = re.search(r"^\[\w+\]\s+\[(\d{9,})", text, re.M)
        if m:
            import time

            return time.gmtime(float(m.group(1))).tm_year
    return 2026
