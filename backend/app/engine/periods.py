"""Turns words like 'Q3', 'last quarter', 'March 2026' into exact date ranges.

Relative words ('last quarter', 'this year') are relative to the LATEST DATE IN THE DATA,
not today's date, so answers stay meaningful for the sample dataset.
"""
import calendar
import re
from datetime import date, timedelta

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


def _qr(y, q):
    s = date(y, 3 * q - 2, 1)
    e = date(y, 3 * q, calendar.monthrange(y, 3 * q)[1])
    return s, e


def _mr(y, m):
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def make(kind, y, n=None):
    if kind == "quarter":
        s, e = _qr(y, n); label, key = f"Q{n} {y}", f"{y}-Q{n}"
    elif kind == "month":
        s, e = _mr(y, n); label, key = f"{calendar.month_name[n]} {y}", f"{y}-{n:02d}"
    else:
        s, e = date(y, 1, 1), date(y, 12, 31); label, key = str(y), str(y)
    return {"kind": kind, "year": y, "n": n, "label": label, "key": key, "start": s.isoformat(), "end": e.isoformat()}


def prior(p):
    if p["kind"] == "quarter":
        y, q = (p["year"], p["n"] - 1) if p["n"] > 1 else (p["year"] - 1, 4)
        return make("quarter", y, q)
    if p["kind"] == "month":
        y, m = (p["year"], p["n"] - 1) if p["n"] > 1 else (p["year"] - 1, 12)
        return make("month", y, m)
    if p["kind"] == "year":
        return make("year", p["year"] - 1)
    s = date.fromisoformat(p["start"]); e = date.fromisoformat(p["end"])
    span = (e - s).days + 1
    ps, pe = s - timedelta(days=span), s - timedelta(days=1)
    return {"kind": "range", "label": f"{ps} to {pe}", "key": f"{ps}:{pe}", "start": ps.isoformat(), "end": pe.isoformat()}


def year_ago(p):
    if p["kind"] in ("quarter", "month"):
        return make(p["kind"], p["year"] - 1, p["n"])
    if p["kind"] == "year":
        return make("year", p["year"] - 1)
    return None


def last_complete(kind, as_of):
    if kind == "quarter":
        q = (as_of.month + 2) // 3
        if as_of == _qr(as_of.year, q)[1]:
            return make("quarter", as_of.year, q)
        return prior(make("quarter", as_of.year, q))
    if kind == "month":
        if as_of == _mr(as_of.year, as_of.month)[1]:
            return make("month", as_of.year, as_of.month)
        return prior(make("month", as_of.year, as_of.month))
    return make("year", as_of.year if as_of == date(as_of.year, 12, 31) else as_of.year - 1)


def parse_period(text, as_of):
    """Returns (period or None, note or None)."""
    t = text.lower()
    ym = re.search(r"\b(20\d\d)\b", t)
    year = int(ym.group(1)) if ym else None
    m = re.search(r"\bq([1-4])\b", t)
    if m:
        q = int(m.group(1))
        if year is None:
            cur_q = (as_of.month + 2) // 3
            year = as_of.year if q <= cur_q else as_of.year - 1
            return make("quarter", year, q), f"No year given, so I used {year}."
        return make("quarter", year, q), None
    for w, n in MONTHS.items():
        if re.search(r"\b" + w + r"\b", t) and not re.search(r"\bmay\b(?!\s+(?:20\d\d|be|i|we|you))", t if w == "may" else ""):
            if w == "may" and not re.search(r"\bmay\s+20\d\d\b|\bin may\b|\bfor may\b", t):
                continue
            if year is None:
                year = as_of.year if n <= as_of.month else as_of.year - 1
                return make("month", year, n), f"No year given, so I used {year}."
            return make("month", year, n), None
    if re.search(r"last quarter|previous quarter", t):
        return last_complete("quarter", as_of), "Last quarter means the latest complete quarter in the data."
    if re.search(r"this quarter|current quarter", t):
        p = make("quarter", as_of.year, (as_of.month + 2) // 3)
        return p, "This quarter means the quarter of the latest date in the data."
    if re.search(r"last month|previous month", t):
        return last_complete("month", as_of), "Last month means the latest complete month in the data."
    if re.search(r"this month|current month", t):
        return make("month", as_of.year, as_of.month), None
    if re.search(r"last year|previous year", t):
        return make("year", as_of.year - 1), None
    if re.search(r"this year|current year|year to date|ytd", t):
        p = make("year", as_of.year); p["end"] = as_of.isoformat(); p["label"] = f"{as_of.year} to date"
        return p, None
    m = re.search(r"last (\d+) months?", t)
    if m:
        n = int(m.group(1)); s = (as_of.replace(day=1) - timedelta(days=1)).replace(day=1)
        y, mo = as_of.year, as_of.month - n + 1
        while mo <= 0:
            mo += 12; y -= 1
        s = date(y, mo, 1)
        return {"kind": "range", "label": f"last {n} months", "key": f"last{n}m", "start": s.isoformat(), "end": as_of.isoformat()}, None
    if year is not None:
        return make("year", year), None
    return None, None


def shift_key(key, years=-1):
    """'2026-Q3' -> '2025-Q3', '2026-09' -> '2025-09', '2026' -> '2025'."""
    y = int(key[:4]) + years
    return f"{y}{key[4:]}"


def prior_key(key):
    if "-Q" in key:
        y, q = int(key[:4]), int(key[-1])
        return f"{y}-Q{q-1}" if q > 1 else f"{y-1}-Q4"
    if len(key) == 7:
        y, m = int(key[:4]), int(key[5:])
        return f"{y}-{m-1:02d}" if m > 1 else f"{y-1}-12"
    return str(int(key) - 1)


def parse_periods(text, as_of):
    """All periods mentioned, in the order written. 'Q2 and Q3 2026' -> [Q2 2026, Q3 2026]."""
    t = text.lower()
    found, used = [], []
    for m in re.finditer(r"\bq([1-4])\b(?:\s+(?:of\s+)?(20\d\d))?", t):
        found.append((m.start(), "q", int(m.group(1)), int(m.group(2)) if m.group(2) else None))
        used.append((m.start(), m.end()))
    for m in re.finditer(r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b(?:\s+(?:of\s+)?(20\d\d))?", t):
        w = m.group(1)
        if w == "may" and not re.search(r"\bmay\s+(?:20\d\d|of\s+20\d\d)\b|\bin may\b|\bfor may\b|\band may\b|\bmay and\b", t):
            continue
        y_val = int(m.group(2)) if m.group(2) else None
        found.append((m.start(), "m", MONTHS[w], y_val))
        used.append((m.start(), m.end()))
    for m in re.finditer(r"\b(20\d\d)\b", t):
        if not any(a <= m.start() < b for a, b in used):
            found.append((m.start(), "y", None, int(m.group(1))))
    found.sort()
    out = []
    for idx, (pos, kind, n, y) in enumerate(found):
        if kind == "q":
            if y is None:
                y = next((f[3] for f in found[idx + 1:] if f[3]), None)
                if y is None:
                    y = next((f[3] for f in found[:idx] if f[3]), None)
                if y is None:
                    cur_q = (as_of.month + 2) // 3
                    y = as_of.year if n <= cur_q else as_of.year - 1
            out.append(make("quarter", y, n))
        elif kind == "m":
            if y is None:
                y = next((f[3] for f in found[idx + 1:] if f[3]), None)
                if y is None:
                    y = next((f[3] for f in found[:idx] if f[3]), None)
                if y is None:
                    y = as_of.year if n <= as_of.month else as_of.year - 1
            out.append(make("month", y, n))
        else:
            out.append(make("year", y))
    if not out:
        for pat, kind in ((r"last quarter|previous quarter", "quarter"), (r"last month|previous month", "month")):
            if re.search(pat, t):
                out.append(last_complete(kind, as_of))
    uniq = []
    for p_ in out:
        if p_["key"] not in [u["key"] for u in uniq]:
            uniq.append(p_)
    return uniq
