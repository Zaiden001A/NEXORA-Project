"""Workbook inspection: sheets -> table regions -> header row -> typed profile -> quality findings.
Deterministic code only. Nothing here calls an AI model, and cell text is always treated as DATA."""
import csv
import io
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

import pandas as pd

MAX_FILE_MB = 25
MAX_ROWS = 300_000
NA_TOKENS = {"n/a", "na", "#n/a", "null", "none", "-", "--", "nan", "nil", "not available"}
ERR_TOKENS = {"#div/0!", "#value!", "#ref!", "#name?", "#num!", "#null!", "#n/a"}
INJECTION = re.compile(r"ignore (all |any )?(previous|prior|above|your) (instructions|rules)|system prompt|you are now|disregard (the )?(rules|polic)|"
                       r"reveal (your|the) (prompt|instructions|key)|api[_ -]?key|<\s*script", re.I)
CURRENCY_SYMBOLS = {"\u20b9": "INR", "$": "USD", "\u20ac": "EUR", "\u00a3": "GBP", "rs.": "INR", "rs": "INR", "inr": "INR", "usd": "USD", "eur": "EUR", "gbp": "GBP"}


class IngestError(Exception):
    pass


def _blank(v):
    return v is None or (isinstance(v, float) and v != v) or (isinstance(v, str) and v.strip() == "")


# ---------------------------------------------------------------- reading files
def read_workbook(path, filename):
    """Returns [{name, grid, merged, formula_no_cache, hidden}] for a CSV or XLSX file."""
    p = Path(path)
    if p.stat().st_size > MAX_FILE_MB * 1024 * 1024:
        raise IngestError(f"The file is larger than {MAX_FILE_MB} MB. Split it or upload a smaller extract.")
    ext = Path(filename).suffix.lower()
    if ext in (".csv", ".tsv", ".txt"):
        raw = p.read_bytes()
        for enc in ("utf-8-sig", "utf-16", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeError:
                continue
        try:
            dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        grid = [row for row in csv.reader(io.StringIO(text), dialect)]
        if len(grid) > MAX_ROWS:
            raise IngestError(f"More than {MAX_ROWS:,} rows. Large files need chunked loading, which is not enabled in this build.")
        w = max((len(r) for r in grid), default=0)
        grid = [[(c if c != "" else None) for c in r] + [None] * (w - len(r)) for r in grid]
        return [{"name": Path(filename).stem, "grid": grid, "merged": [], "formula_no_cache": [], "hidden": False}]
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        try:
            wb_v = load_workbook(p, data_only=True)
            wb_f = load_workbook(p, data_only=False)
        except Exception as e:
            raise IngestError(f"I could not open this workbook ({type(e).__name__}). It may be corrupt or password protected.")
        sheets = []
        for ws in wb_v.worksheets:
            if ws.max_row and ws.max_row > MAX_ROWS:
                raise IngestError(f"Sheet '{ws.title}' has more than {MAX_ROWS:,} rows. Large sheets need chunked loading, which is not enabled in this build.")
            grid = [[c for c in row] for row in ws.iter_rows(values_only=True)]
            merged = []
            for rng in ws.merged_cells.ranges:
                merged.append(str(rng))
                tl = grid[rng.min_row - 1][rng.min_col - 1] if rng.min_row - 1 < len(grid) else None
                for r in range(rng.min_row - 1, rng.max_row):
                    for c in range(rng.min_col - 1, rng.max_col):
                        if r < len(grid) and c < len(grid[r]) and _blank(grid[r][c]):
                            grid[r][c] = tl
            nocache = []
            wsf = wb_f[ws.title]
            for row in wsf.iter_rows():
                for cell in row:
                    if cell.data_type == "f" and (cell.row - 1 >= len(grid) or cell.column - 1 >= len(grid[cell.row - 1]) or grid[cell.row - 1][cell.column - 1] is None):
                        nocache.append(cell.coordinate)
            sheets.append({"name": ws.title, "grid": grid, "merged": merged, "formula_no_cache": nocache[:50], "formula_no_cache_count": len(nocache),
                           "hidden": ws.sheet_state != "visible", "images": len(getattr(wsf, "_images", []) or [])})
        return sheets
    if ext == ".xls":
        raise IngestError("Old .xls files are not supported. Save the file as .xlsx or .csv and upload again.")
    raise IngestError("Only CSV and XLSX files are accepted.")


# ---------------------------------------------------------------- regions and headers
def detect_regions(grid):
    """Rectangular blocks of data separated by fully blank rows or columns."""
    if not grid:
        return []
    h, w = len(grid), max(len(r) for r in grid)
    filled = [[not _blank(grid[r][c]) if c < len(grid[r]) else False for c in range(w)] for r in range(h)]
    row_has = [any(f) for f in filled]
    regions, r = [], 0
    while r < h:
        if not row_has[r]:
            r += 1
            continue
        r0 = r
        while r < h and row_has[r]:
            r += 1
        r1 = r - 1
        col_has = [any(filled[i][c] for i in range(r0, r1 + 1)) for c in range(w)]
        c = 0
        while c < w:
            if not col_has[c]:
                c += 1
                continue
            c0 = c
            while c < w and col_has[c]:
                c += 1
            regions.append({"r0": r0, "r1": r1, "c0": c0, "c1": c - 1})
    out = []
    for g in regions:
        cells = sum(filled[i][j] for i in range(g["r0"], g["r1"] + 1) for j in range(g["c0"], g["c1"] + 1))
        distinct = {str(grid[i][j]).strip() for i in range(g["r0"], g["r1"] + 1) for j in range(g["c0"], g["c1"] + 1)
                    if j < len(grid[i]) and not _blank(grid[i][j])}
        g["notes_only"] = len(distinct) <= 2 or (g["r1"] - g["r0"] <= 1 and len(distinct) <= (g["r1"] - g["r0"] + 1) * 2)
        if g["r1"] - g["r0"] >= 1 and cells >= 4 and not g["notes_only"]:
            out.append(g)
    return out


def _is_num(v):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return True
    if isinstance(v, str):
        return bool(re.fullmatch(r"[\s\(\-\+]*[\u20b9$\u20ac\u00a3]?\s*[\d,]+(\.\d+)?\s*%?\)?\s*", v))
    return False


def detect_header(rows):
    """Scores the first rows of a region as a header: mostly filled, mostly text, distinct, followed by data."""
    cands = []
    for i, row in enumerate(rows[:10]):
        vals = [v for v in row if not _blank(v)]
        if len(vals) < 2:
            continue
        density = len(vals) / max(1, len(row))
        texty = sum(isinstance(v, str) and not _is_num(v) and not ISO.match(v.strip()) and not DATE_NUM.match(v.strip()) for v in vals) / len(vals)
        distinct = len({str(v).strip().lower() for v in vals}) / len(vals)
        below = rows[i + 1:i + 6]
        data_like = (sum(1 for r in below for v in r if _is_num(v) or isinstance(v, (datetime, date)) or (isinstance(v, str) and (ISO.match(v.strip()) or DATE_NUM.match(v.strip())))) / max(1, sum(1 for r in below for v in r if not _blank(v)))) if below else 0
        cands.append((round(density * texty * distinct * (0.6 + 0.4 * data_like), 3), i))
    cands.sort(key=lambda x: (-x[0], x[1]))
    if not cands:
        return {"index": 0, "ambiguous": True, "candidates": []}
    best = cands[0]
    amb = len(cands) > 1 and cands[1][0] >= 0.85 * best[0] and cands[1][1] != best[1]
    return {"index": best[1], "ambiguous": bool(amb), "candidates": [{"row": i, "score": s} for s, i in cands[:3]]}


def _clean_names(names):
    out, seen = [], Counter()
    for k, n in enumerate(names):
        s = re.sub(r"\s+", " ", str(n).strip()) if not _blank(n) else f"column_{k + 1}"
        key = s.lower()
        seen[key] += 1
        out.append(s if seen[key] == 1 else f"{s}_{seen[key]}")
    return out


TOTAL_ROW = re.compile(r"^\s*(grand\s+)?(sub)?total\b", re.I)


def region_to_frame(grid, region, header_index=None):
    rows = [[(grid[r][c] if c < len(grid[r]) else None) for c in range(region["c0"], region["c1"] + 1)] for r in range(region["r0"], region["r1"] + 1)]
    hd = detect_header(rows)
    hi = hd["index"] if header_index is None else header_index
    names = _clean_names(rows[hi])
    body = rows[hi + 1:]
    src_rows = list(range(region["r0"] + hi + 2, region["r0"] + hi + 2 + len(body)))   # 1-based spreadsheet row numbers
    df = pd.DataFrame(body, columns=names)
    df["_src_row"] = src_rows
    df = df.dropna(how="all", subset=names)
    totals = df[df[names[0]].map(lambda v: isinstance(v, str) and bool(TOTAL_ROW.match(v)))]
    preamble = [" ".join(str(v) for v in r if not _blank(v)) for r in rows[:hi]]
    return df.drop(totals.index), {"header": hd, "header_index": hi, "preamble": [p for p in preamble if p][:5], "total_rows_removed": len(totals),
                                   "total_row_numbers": totals["_src_row"].tolist()[:10]}


# ---------------------------------------------------------------- cross-tab (pivot style) detection
PERIOD_HDR = re.compile(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s\-_']*(\d{2,4})?$|^q[1-4][\s\-_']*(\d{2,4})?$|^(19|20)\d\d([\-/](0?[1-9]|1[0-2]))?$|^week\s*\d+$|^fy\s*\d{2,4}$", re.I)


def detect_crosstab(df):
    cols = [c for c in df.columns if c != "_src_row"]
    per = [c for c in cols if PERIOD_HDR.match(str(c).strip())]
    if len(per) >= 3 and len(per) >= len(cols) / 2:
        return {"is_crosstab": True, "period_columns": per, "id_columns": [c for c in cols if c not in per]}
    return {"is_crosstab": False}


def unpivot(df, id_columns, period_columns, var_name="period", value_name="value"):
    out = df.melt(id_vars=id_columns + ["_src_row"], value_vars=period_columns, var_name=var_name, value_name=value_name)
    return out.dropna(subset=[value_name]).reset_index(drop=True)


# ---------------------------------------------------------------- type inference
def parse_number(v):
    """Returns (number or None, is_percent, currency or None)."""
    if isinstance(v, bool):
        return None, False, None
    if isinstance(v, (int, float)):
        return float(v), False, None
    if not isinstance(v, str):
        return None, False, None
    s = v.strip()
    cur = None
    low = s.lower()
    for sym, code in CURRENCY_SYMBOLS.items():
        if low.startswith(sym) or low.endswith(sym):
            cur = code
            s = (s[len(sym):] if low.startswith(sym) else s[:-len(sym)]).strip()
            break
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace(",", "").replace(" ", "")
    pct = s.endswith("%")
    s = s.rstrip("%")
    if s.startswith("-"):
        neg, s = True, s[1:]
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None, False, None
    x = float(s) * (-1 if neg else 1)
    return (x / 100 if pct else x), pct, cur


DATE_NUM = re.compile(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})$")
ISO = re.compile(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})([ T].*)?$")
MONTH_NAMES = re.compile(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", re.I)


def classify_dates(values):
    """For string dates: 'iso', 'dmy', 'mdy', 'ambiguous', 'named' (month names), 'mixed' or None. Never guesses between dmy and mdy."""
    kinds, a_big, b_big, both_ok, parsed = Counter(), 0, 0, 0, 0
    for v in values:
        s = str(v).strip()
        if ISO.match(s):
            kinds["iso"] += 1; parsed += 1
        elif DATE_NUM.match(s):
            a, b, _ = map(int, DATE_NUM.match(s).groups())
            if a > 12 and b <= 12: a_big += 1
            elif b > 12 and a <= 12: b_big += 1
            elif a <= 12 and b <= 12: both_ok += 1
            else: continue
            kinds["numeric"] += 1; parsed += 1
        elif MONTH_NAMES.search(s):
            try:
                pd.to_datetime(s, errors="raise"); kinds["named"] += 1; parsed += 1
            except Exception:
                pass
    if parsed < max(3, 0.8 * len(values)):
        return None
    if len([k for k, n in kinds.items() if n]) > 1:
        return "mixed"
    if kinds["iso"]: return "iso"
    if kinds["named"]: return "named"
    if a_big and b_big: return "mixed"
    if a_big: return "dmy"
    if b_big: return "mdy"
    return "ambiguous"


def infer_column(series):
    """Returns the inferred type plus every kind of 'empty' counted separately."""
    vals = series.tolist()
    blank = sum(_blank(v) for v in vals)
    na = sum(isinstance(v, str) and v.strip().lower() in NA_TOKENS for v in vals)
    err = sum(isinstance(v, str) and v.strip().lower() in ERR_TOKENS for v in vals)
    present = [v for v in vals if not _blank(v) and not (isinstance(v, str) and (v.strip().lower() in NA_TOKENS or v.strip().lower() in ERR_TOKENS))]
    info = {"blank": blank, "na_tokens": na, "formula_errors": err, "zeros": sum(1 for v in present if _is_zero(v)), "type": "text", "date_format": None,
            "currencies": [], "present": len(present)}
    if not present:
        info["type"] = "empty"
        return info
    if all(isinstance(v, (datetime, date, pd.Timestamp)) for v in present):
        info["type"] = "datetime" if any(isinstance(v, datetime) and (v.hour or v.minute) for v in present) else "date"
        info["date_format"] = "native"
        return info
    if all(isinstance(v, bool) for v in present) or {str(v).strip().lower() for v in present} <= {"true", "false", "yes", "no", "y", "n"} and len(present) > 1:
        info["type"] = "boolean"
        return info
    nums = [parse_number(v) for v in present]
    if sum(n[0] is not None for n in nums) >= 0.95 * len(present):
        info["currencies"] = sorted({n[2] for n in nums if n[2]})
        if any(n[1] for n in nums):
            info["type"] = "percent"
        elif all(float(n[0]).is_integer() for n in nums if n[0] is not None):
            info["type"] = "integer"
        else:
            info["type"] = "decimal"
        if info["currencies"] and info["type"] != "percent":
            info["type"] = "currency"
        return info
    strs = [str(v) for v in present]
    fmt = classify_dates(strs)
    if fmt:
        info["type"] = "date"
        info["date_format"] = fmt
        return info
    return info


def _is_zero(v):
    n = parse_number(v)[0]
    return n == 0 if n is not None else False


def profile_frame(df):
    cols = [c for c in df.columns if c != "_src_row"]
    n = len(df)
    prof = []
    for c in cols:
        s = df[c]
        inf = infer_column(s)
        present = [v for v in s.tolist() if not _blank(v)]
        uniq = len({str(v).strip() for v in present})
        looks_id = bool(re.search(r"(^|[_\s])(id|no|number|code|sku)$|^id[_\s]|_id\b", str(c).lower())) or (inf["type"] in ("integer", "text") and n > 20 and uniq / max(1, len(present)) > 0.98 and not re.search(r"name|desc|comment|note", str(c).lower()))
        samples = []
        for v in list(dict.fromkeys(str(v)[:40] for v in present))[:5]:
            samples.append("[removed suspicious text]" if INJECTION.search(v) else v)
        entry = {"name": str(c), "type": "id" if looks_id and inf["type"] in ("integer", "text") else inf["type"], "raw_type": inf["type"],
                 "date_format": inf["date_format"], "currencies": inf["currencies"], "null_pct": round(100 * inf["blank"] / max(1, n), 1),
                 "blank": inf["blank"], "na_tokens": inf["na_tokens"], "formula_errors": inf["formula_errors"], "zeros": inf["zeros"],
                 "unique": uniq, "samples": samples}
        if inf["type"] == "text" and 1 < uniq <= 30:
            vals = Counter(str(v).strip() for v in present)
            entry["values"] = [("[removed suspicious text]" if INJECTION.search(k) else k[:40]) for k, _ in vals.most_common(30)]
        if inf["type"] in ("integer", "decimal", "currency", "percent") and present:
            nums = [parse_number(v)[0] for v in present if parse_number(v)[0] is not None]
            if nums:
                entry.update(min=min(nums), max=max(nums), mean=round(sum(nums) / len(nums), 4))
        prof.append(entry)
    return {"rows": n, "columns": prof}


# ---------------------------------------------------------------- quality findings
def quality_checks(df, profile, today=None):
    issues = []
    add = lambda sev, code, col, msg, count=None, examples=None: issues.append({"severity": sev, "code": code, "column": col, "message": msg, "count": count, "examples": examples or []})
    cols = [c for c in df.columns if c != "_src_row"]
    n = len(df)
    if n == 0:
        add("error", "empty", None, "The table has no data rows.")
        return issues
    dup_rows = int(df.duplicated(subset=cols, keep=False).sum())
    if dup_rows:
        add("warning", "duplicate_rows", None, f"{dup_rows} rows are exact duplicates of another row. They are kept, because repeated rows can be legitimate. Decide whether they are errors.", dup_rows)
    for p in profile["columns"]:
        c = p["name"]
        if p["null_pct"] >= 20:
            add("warning", "many_missing", c, f"{p['null_pct']}% of '{c}' is blank.", p["blank"])
        if p["na_tokens"]:
            add("info", "na_tokens", c, f"'{c}' has {p['na_tokens']} values like N/A or '-'. They are treated as missing, not zero.", p["na_tokens"])
        if p["formula_errors"]:
            add("warning", "formula_errors", c, f"'{c}' has {p['formula_errors']} spreadsheet error values such as #DIV/0!. They are treated as missing.", p["formula_errors"])
        if p["type"] == "id":
            vals = [str(v).strip() for v in df[c].tolist() if not _blank(v)]
            dups = [k for k, v in Counter(vals).items() if v > 1]
            if dups and len(set(vals)) / max(1, len(vals)) >= 0.85:   # mostly unique, so repeats are suspicious (low-uniqueness columns are just foreign keys)
                pass
            else:
                dups = []
            if dups:
                add("warning", "duplicate_ids", c, f"'{c}' has {len(dups)} repeated ID values. Nothing was removed. Check whether repeats are real (for example several lines per order).", len(dups), dups[:5])
        if p["raw_type"] == "date" and p["date_format"] in ("ambiguous", "mixed"):
            add("error", "date_format", c, f"The dates in '{c}' are {'ambiguous (day/month order unclear)' if p['date_format'] == 'ambiguous' else 'in mixed formats'}. Tell me the format before they are used for any time analysis.", None, p["samples"][:3])
        if p["raw_type"] == "text" and 2 <= p["unique"] <= max(60, n // 5):
            groups = defaultdict(set)
            for v in df[c].tolist():
                if not _blank(v):
                    groups[re.sub(r"[\s_\-]+", " ", str(v).strip().lower())].add(str(v))
            incons = {k: sorted(v) for k, v in groups.items() if len(v) > 1}
            if incons:
                add("warning", "inconsistent_categories", c, f"'{c}' spells the same value in different ways, for example {list(incons.values())[0][:3]}. They will be shown as separate groups until fixed.", len(incons), list(incons.values())[:3])
        if p["raw_type"] == "text":
            bad = [str(v)[:50] for v in df[c].tolist() if isinstance(v, str) and INJECTION.search(v)]
            if bad:
                add("warning", "suspicious_text", c, f"'{c}' contains text that looks like instructions to an AI. It is treated only as data and is never obeyed.", len(bad), ["[removed suspicious text]"])
        if re.search(r"qty|quantity|price|cost|amount|units", c.lower()) and p.get("min") is not None and p["min"] < 0:
            add("warning", "negative_values", c, f"'{c}' has negative values (lowest {p['min']:,.2f}). Negatives are sometimes returns or credits.", None)
    return issues
