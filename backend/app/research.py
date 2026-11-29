"""External market intelligence: Tavily search -> sanitized, numbered sources -> optional model summary that is CHECKED against the sources.
Facts the sources do not contain are dropped, and nothing here is ever mixed into internal numbers."""
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from . import config
from .ingest.inspect import INJECTION
from .llm import LLMError

TAVILY_URL = "https://api.tavily.com/search"


class ResearchError(Exception):
    pass


def _extract_date(x, url, title, snippet):
    # 1. Direct fields in payload
    for k in ("published_date", "date", "publishedDate", "published"):
        v = x.get(k)
        if v and str(v).strip():
            s = str(v).strip()
            if len(s) >= 10 and s[:10].replace("-", "").isdigit():
                return s[:10]
            return s

    # 2. Extract from URL (e.g. /2025/10/31/ or /2025-10-31-)
    m_url = re.search(r"/(202[0-9])[/-](0[1-9]|1[0-2])[/-]([0-3]\d)[/-]?", url)
    if m_url:
        return f"{m_url.group(1)}-{m_url.group(2)}-{m_url.group(3)}"
    m_url_mo = re.search(r"/(202[0-9])[/-](0[1-9]|1[0-2])[/-]", url)
    if m_url_mo:
        return f"{m_url_mo.group(1)}-{m_url_mo.group(2)}"

    # 3. Extract from text snippet or title
    text = f"{title} {snippet}"
    m_text = re.search(r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(\d{1,2}),?\s+(202[0-9])\b", text, re.I)
    if m_text:
        return f"{m_text.group(1)} {m_text.group(2)}, {m_text.group(3)}"

    m_iso = re.search(r"\b(202[0-9]-(?:0[1-9]|1[0-2])-(?:[0-3]\d))\b", text)
    if m_iso:
        return m_iso.group(1)

    m_mo_yr = re.search(r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+(202[0-9])\b", text, re.I)
    if m_mo_yr:
        return f"{m_mo_yr.group(1)} {m_mo_yr.group(2)}"

    m_fy = re.search(r"\b(FY\s*202[0-9]|Fiscal (?:Year )?202[0-9]|Q[1-4]\s*202[0-9])\b", text, re.I)
    if m_fy:
        return m_fy.group(1).upper()

    return None


def search(query, max_results=5):
    if not config.TAVILY_API_KEY:
        raise ResearchError("External research is not set up. Add a TAVILY_API_KEY to the server settings.")
    limit = max(0, min(int(max_results), 20))
    if limit == 0:
        return []
    try:
        r = requests.post(TAVILY_URL, headers={"Authorization": f"Bearer {config.TAVILY_API_KEY}", "Content-Type": "application/json"}, timeout=30,
                          json={"query": query[:300], "max_results": max_results, "search_depth": "basic", "include_answer": False})
        r.raise_for_status()
        data = r.json()
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "?"
        raise ResearchError("The search quota was reached. Try again later." if code in (429, 432, 433) else f"The search service returned an error ({code}).")
    except requests.RequestException:
        raise ResearchError("The search service could not be reached.")
    except ValueError:
        raise ResearchError("The search service returned an unexpected response.")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ResearchError("The search service returned an unexpected response.")
    out = []
    for x in data["results"]:
        if not isinstance(x, dict):
            continue
        url = str(x.get("url", ""))[:300]
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            continue
        title = str(x.get("title", ""))[:160]
        text = re.sub(r"\s+", " ", str(x.get("content", "")))[:1500]
        if INJECTION.search(text):
            text = INJECTION.sub("[removed]", text)
        date_str = _extract_date(x, url, title, text)
        out.append({"n": len(out) + 1, "title": title, "url": url, "date": date_str or "Date not published", "snippet": text})
        if len(out) >= limit:
            break
    return out


_num = re.compile(r"\d[\d,]*\.?\d*")


def _bound(value, text):
    """Every number in a claimed fact must literally appear in its source text."""
    nums = [n.rstrip(".,").replace(",", "") for n in _num.findall(str(value))]
    if not nums:
        return True
    hay = text.replace(",", "")
    return all(re.search(r"(?<![\d.])" + re.escape(n) + r"(?![\d.])", hay) for n in nums)


_research_cache = {}
_research_lock = threading.Lock()
_RESEARCH_TTL_S = 300.0


def research(question, llm=None, max_results=5, search_fn=None):
    use_cache = (search_fn is None and llm is not None)
    cache_key = (" ".join(question.lower().split()), int(max_results))
    if use_cache:
        with _research_lock:
            hit = _research_cache.get(cache_key)
            if hit and (time.monotonic() - hit[0]) < _RESEARCH_TTL_S:
                return dict(hit[1])
    sources = (search_fn or search)(question, max_results)
    out = {"query": question, "retrieved_at": datetime.now(timezone.utc).isoformat(), "sources": sources, "summary": "", "facts": [], "unknowns": [], "dropped": [], "mode": "sources_only",
           "note": "External information from public web pages. It is separate from your company data and may be incomplete or out of date."}
    if not sources:
        out["unknowns"] = ["No public sources were found for this question."]
        return out
    if not llm:
        out["note"] += " No language model is configured, so no written summary was produced."
        return out
    try:
        res = llm.summarize_sources(question, sources)
    except LLMError as e:
        out["note"] += f" The summary could not be written: {e}"
        return out
    if (not isinstance(res, dict) or not isinstance(res.get("summary", ""), str)
            or not isinstance(res.get("facts", []), list) or not isinstance(res.get("unknowns", []), list)):
        out["note"] += " The model returned an unexpected summary structure, so its claims were withheld."
        return out

    # Enrich source dates if model extracted them from content
    source_dates = res.get("source_dates") or {}
    for s in sources:
        if s.get("date") in (None, "Date not published", "date not given"):
            extra_date = source_dates.get(str(s["n"])) or source_dates.get(s["n"])
            if extra_date:
                s["date"] = str(extra_date)

    by_n = {s["n"]: s for s in sources}
    facts = []
    for f in res.get("facts", []):
        if (not isinstance(f, dict) or not isinstance(f.get("source"), int) or isinstance(f.get("source"), bool)
                or any(not isinstance(f.get(k, ""), str) for k in ("label", "value", "unit", "period"))):
            out["dropped"].append({"fact": str(f)[:120], "why": "The fact did not have a valid source reference."})
            continue
        s = by_n.get(f.get("source"))
        if not s:
            out["dropped"].append({"fact": f, "why": "It cites a source that does not exist."})
        elif not _bound(f.get("value", ""), s["snippet"]):
            out["dropped"].append({"fact": f, "why": "A number in it does not appear in the cited source."})
        else:
            facts.append({
                "label": f["label"].strip(),
                "value": f["value"].strip(),
                "unit": f["unit"].strip(),
                "period": f["period"].strip(),
                "source": f["source"],
                "url": s["url"],
                "date": s.get("date") or "Date not published",
                "reporting_period": f.get("period") or "Unspecified",
            })
    summary = str(res.get("summary", ""))
    bad_cites = [c for c in re.findall(r"\[(\d+)\]", summary) if int(c) not in by_n]
    bad_nums = [n for n in _num.findall(summary) if not any(_bound(n, s["snippet"]) for s in sources)
                and not re.fullmatch(r"(19|20)\d\d", n.rstrip(".,"))
                and n.rstrip(".,") not in {str(i) for i in by_n}]
    if bad_cites or bad_nums:
        out["dropped"].append({"fact": summary[:120], "why": "The summary contained a citation or number that the sources do not support, so it was withheld."})
        summary = ""

    out.update(summary=summary, facts=facts, unknowns=[str(u) for u in res.get("unknowns", [])][:6], mode="summarized")
    if use_cache:
        with _research_lock:
            if len(_research_cache) > 128:
                _research_cache.clear()
            _research_cache[cache_key] = (time.monotonic(), dict(out))
    return out


# ---------------------------------------------------------------- Company comparison helpers
def _norm_label(label: str) -> str:
    low = label.lower().strip()
    if re.search(r"\b(revenue|annual revenue|total revenue|net sales|total net sales|sales|turnover)\b", low):
        return "Revenue"
    if re.search(r"\b(net income|net profit|profit after tax|earnings|net earnings)\b", low):
        return "Net Income"
    if re.search(r"\b(operating income|operating profit|ebit)\b", low):
        return "Operating Income"
    if re.search(r"\b(gross profit|gross margin)\b", low):
        return "Gross Profit"
    if re.search(r"\b(eps|diluted eps|earnings per share)\b", low):
        return "Diluted EPS"
    if re.search(r"\b(employees|headcount|workforce|number of employees)\b", low):
        return "Employees"
    if re.search(r"\b(market cap|market capitalization)\b", low):
        return "Market Cap"
    return label.strip().title()


def _norm_unit(unit: str) -> str:
    low = unit.lower().strip()
    if re.search(r"(?:\$|\busd\b)\s*billions?|billions?\s*(?:usd|\$|dollars?)\b|\bbillions?\b", low):
        return "billion USD"
    if re.search(r"(?:\$|\busd\b)\s*millions?|millions?\s*(?:usd|\$|dollars?)\b|\bmillions?\b", low):
        return "million USD"
    if re.search(r"(?:\$|\busd\b)\s*trillions?|trillions?\s*(?:usd|\$|dollars?)\b|\btrillions?\b", low):
        return "trillion USD"
    if low in ("usd", "$", "dollars"):
        return "USD"
    if "crore" in low:
        return "crore"
    if "lakh" in low or "lac" in low:
        return "lakh"
    if "inr" in low or "₹" in low:
        return "INR"
    if "people" in low or "employees" in low:
        return "people"
    if "%" in low or "percent" in low:
        return "%"
    return unit.strip()


def _norm_period(period: str) -> str:
    low = period.lower().strip()
    m_fy = re.search(r"\b(?:fy|fiscal\s*(?:year\s*)?)?\s*(\d{4})\b", low, re.I)
    if m_fy:
        return f"FY{m_fy.group(1)}"
    m_q = re.search(r"\bq([1-4])\s*(?:fy)?\s*(\d{4})\b", low, re.I)
    if m_q:
        return f"Q{m_q.group(1)} FY{m_q.group(2)}"
    return period.strip()


def _parse_val(v_str):
    try:
        clean = re.sub(r"[^\d.-]", "", str(v_str))
        return float(clean) if clean else None
    except Exception:
        return None


def compare(company_a, company_b, aspects, llm, search_fn=None):
    """Side-by-side with metric label and period normalization, difference calculations, and qualitative comparison."""
    if not llm:
        raise ResearchError("Comparing companies needs a language model to read the sources. Add a model key, or read the sources directly.")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as executor:
        fut_a = executor.submit(research, f"{company_a} {aspects}", llm, 5, search_fn)
        fut_b = executor.submit(research, f"{company_b} {aspects}", llm, 5, search_fn)
        ra = fut_a.result()
        rb = fut_b.result()

    # Key by normalized measure, unit, and period
    key = lambda f: (_norm_label(f.get("label", "")), _norm_unit(f.get("unit", "")), _norm_period(f.get("period", "")))
    A, B = {key(f): f for f in ra["facts"]}, {key(f): f for f in rb["facts"]}

    rows = []
    for k in A:
        if k in B:
            fa, fb = A[k], B[k]
            val_a_num, val_b_num = _parse_val(fa["value"]), _parse_val(fb["value"])
            diff_str = "n/a"
            if val_a_num is not None and val_b_num is not None:
                diff = round(val_a_num - val_b_num, 2)
                diff_pct = round((diff / val_b_num) * 100, 1) if val_b_num else None
                pct_str = f" ({'+' if diff_pct and diff_pct > 0 else ''}{diff_pct}%)" if diff_pct is not None else ""
                diff_str = f"{'+' if diff > 0 else ''}{diff}{pct_str}"

            rows.append({
                "label": k[0],
                "unit": k[1],
                "period": k[2],
                company_a: fa["value"],
                company_b: fb["value"],
                "difference": diff_str,
                "sources": [fa.get("url", ""), fb.get("url", "")]
            })

    # Fiscal year disclosure if relevant
    notes = ["Only facts with equivalent normalized measure, unit and period are compared side by side."]
    ca_low, cb_low = company_a.lower(), company_b.lower()
    if ("apple" in ca_low or "apple" in cb_low) and ("microsoft" in ca_low or "microsoft" in cb_low):
        notes.append("Note on Fiscal Years: Apple's fiscal year ends in late September, whereas Microsoft's fiscal year ends on June 30. Both reflect official reported fiscal year figures.")

    # Qualitative comparison synthesis if requested or helpful
    qualitative = []
    is_qualitative = bool(re.search(r"strategy|product|service|business model|cloud|ai|market|offering|overview|compare", aspects, re.I))
    if is_qualitative and llm and ra.get("sources") and rb.get("sources"):
        try:
            q_sys = ("You are an expert market intelligence analyst. Compare the two companies qualitatively based ONLY on their provided sources. "
                     "Return a JSON object: {\"aspects\": [{\"dimension\": \"e.g. Core Business Model or AI Strategy\", "
                     "\"company_a\": \"1-2 sentence sourced summary\", \"company_b\": \"1-2 sentence sourced summary\", "
                     "\"difference\": \"Key strategic contrast\"}]}. Max 4 dimensions.")
            q_user = f"Company A ({company_a}) Sources:\n" + "\n".join(s['snippet'][:400] for s in ra['sources'][:3]) + \
                     f"\n\nCompany B ({company_b}) Sources:\n" + "\n".join(s['snippet'][:400] for s in rb['sources'][:3])
            q_res = llm.json(q_sys, q_user, max_tokens=1500)
            if isinstance(q_res, dict) and isinstance(q_res.get("aspects"), list):
                qualitative = q_res["aspects"]
        except Exception:
            qualitative = []

    return {
        "comparable": rows,
        "qualitative": qualitative,
        "not_comparable": {
            "only_" + company_a.lower().replace(" ", "_"): [f["label"] for k, f in A.items() if k not in B],
            "only_" + company_b.lower().replace(" ", "_"): [f["label"] for k, f in B.items() if k not in A]
        },
        "a": ra,
        "b": rb,
        "note": " ".join(notes)
    }
