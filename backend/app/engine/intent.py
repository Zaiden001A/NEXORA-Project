"""The Question Reader. Turns a sentence into a structured request, spots unclear words,
repairs typos, remembers the conversation, and refuses unsafe requests before any SQL exists."""
import copy
import difflib
import re
from dataclasses import dataclass, field

from .periods import last_complete, parse_period, parse_periods, prior as prior_period, year_ago



@dataclass
class Intent:
    question: str
    kind: str = "unknown"   # unsupported | lookup | why | forecast | whatif | compare | cross | raw_sql | help | unknown | refused
    domain: str = None
    metrics: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    dims: list = field(default_factory=list)
    filters: list = field(default_factory=list)
    period: dict = None
    prior: dict = None
    top_n: int = None
    order_desc: bool = True
    horizon: int = 3
    whatif: dict = None
    sides: list = field(default_factory=list)      # compare: [{label, filters, period}]
    cross: str = None                              # name of a cross-area metric
    cross_pair: list = None                        # two metrics from two areas, shown side by side
    notes: list = field(default_factory=list)
    refusal: dict = None

    def summary(self):
        bits = [f"type: {self.kind}"]
        if self.cross: bits.append("metric: " + self.cross)
        if self.cross_pair: bits.append("metrics: " + " and ".join(self.cross_pair))
        if self.metrics: bits.append("metric: " + ", ".join(self.metrics))
        if self.dims: bits.append("by: " + ", ".join(self.dims))
        for f in self.filters: bits.append(f"{f['dim']} {'is not' if f['op'] == '!=' else 'is'} {f['value']}")
        if self.sides: bits.append("compare: " + " vs ".join(s["label"] for s in self.sides))
        elif self.period: bits.append("period: " + self.period["label"])
        return " | ".join(bits)


def _refuse(i, rule, reason):
    i.kind = "refused"
    i.refusal = {"rule": rule, "reason": reason}
    return i


# ------------------------------------------------------------------ small detectors
def _edit_distance(a, b):
    """Edit distance where swapping two neighbouring letters counts as one mistake."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for x in range(len(a) + 1): d[x][0] = x
    for y in range(len(b) + 1): d[0][y] = y
    for x in range(1, len(a) + 1):
        for y in range(1, len(b) + 1):
            c = 0 if a[x - 1] == b[y - 1] else 1
            d[x][y] = min(d[x - 1][y] + 1, d[x][y - 1] + 1, d[x - 1][y - 1] + c)
            if x > 1 and y > 1 and a[x - 1] == b[y - 2] and a[x - 2] == b[y - 1]:
                d[x][y] = min(d[x][y], d[x - 2][y - 2] + 1)
    return d[-1][-1]


def fuzzy_fix(low, sem):
    """Repair typos by matching unknown words to words the agent knows (revnue -> revenue)."""
    vocab = sem.vocabulary()
    fixes = []

    def fix(m):
        w = m.group(0)
        if len(w) < 5 or w in vocab:
            return w
        limit = 1 if len(w) < 8 else 2
        cands = sorted(((_edit_distance(w, v), -difflib.SequenceMatcher(None, w, v).ratio(), v) for v in vocab if abs(len(v) - len(w)) <= limit))
        if cands and cands[0][0] <= limit and (cands[0][2][0] == w[0] or cands[0][0] == 1):
            fixes.append((w, cands[0][2]))
            return cands[0][2]
        return w
    return re.sub(r"[a-z]+", fix, low), fixes


def _detect_dims(low, sem, domain):
    dw = sem.dim_words(domain)
    phrases = "|".join(re.escape(p) for p in sorted(dw, key=len, reverse=True))
    m = re.search(r"\b(?:by|per|for each|across|each|split by|broken down by|grouped by|break (?:it )?down by|instead by|in terms of)\s+(?:the\s+)?(" + phrases + r")\b", low)
    if m:
        return [dw[m.group(1)]]
    m = re.search(r"\b(?:top|bottom|best|worst|poor)\s+\d+\s+(" + phrases + r")\b|\b(?:which|what)\s+(" + phrases + r")\b|\b(?:rank|ranking|list|show|display|compare)\s+(?:the\s+|all\s+|our\s+)*(" + phrases + r")\b|\b(?:biggest|largest|best|top|highest|lowest|worst|smallest|fewest|least|most|low|high|poor)\s+(?:\d+\s+)?(" + phrases + r")\b|\b(" + phrases + r")\s+(?:ranked|sorted|ordered|ranking)\b", low)
    if m:
        return [dw[next(g for g in m.groups() if g)]]
    has_ranking = bool(re.search(r"\b(top|bottom|best|worst|poor|highest|lowest|biggest|largest|smallest|fewest|low|high|most|least|rank|ranking|ranked|leaders|laggards|declining|decline|declines|growing|growth|which|what|who|list|show)\b", low))
    if has_ranking:
        for p in sorted(dw, key=len, reverse=True):
            if re.search(r"\b" + re.escape(p) + r"\b", low):
                return [dw[p]]
    return []


def _detect_top(low):
    if re.search(r"\b(largest decline|biggest decline|greatest decline|most decline|largest drop|biggest drop)\b", low):
        return 1, False
    if re.search(r"\b(declining|decline|drop|decrease|loss)\b", low) and not re.search(r"\b(growth|increase|gain)\b", low):
        is_singular = bool(re.search(r"\b(which|what|who)\b|(?<!regions)\bregion\b|(?<!products)\bproduct\b|(?<!reps)\brep\b|representative\b", low) and not re.search(r"products|regions|reps|representatives|items|channels", low))
        return (1 if is_singular else 10), False
    n = re.search(r"\b(?:top|best|highest|biggest|largest)\s+(\d+)\b|\b(\d+)\s+(?:highest|best|top|biggest|largest)\b", low)
    b = re.search(r"\b(?:bottom|worst|lowest|smallest|fewest)\s+(\d+)\b|\b(\d+)\s+(?:lowest|worst|smallest|fewest)\b", low)
    if n: return int(n.group(1) or n.group(2)), True
    if b: return int(b.group(1) or b.group(2)), False
    if re.search(r"\b(which|what|who)\b.*\b(highest|most|best|largest|biggest|top|high)\b|\b(highest|most|best|largest|biggest)\b", low):
        is_singular = bool(re.search(r"\b(which|what|who)\b|(?<!products)\bproduct\b|(?<!regions)\bregion\b|(?<!reps)\brep\b|representative\b", low) and not re.search(r"products|regions|reps|representatives|items|channels", low))
        return (1 if is_singular else 10), True
    if re.search(r"\b(which|what|who)\b.*\b(lowest|least|worst|smallest|fewest|low|poor)\b|\b(lowest|least|worst|smallest|fewest|low|poor)\b", low):
        is_singular = bool(re.search(r"\b(which|what|who)\b|(?<!products)\bproduct\b|(?<!regions)\bregion\b|(?<!reps)\brep\b|representative\b", low) and not re.search(r"products|regions|reps|representatives|items|channels", low))
        return (1 if is_singular else 10), False
    return None, True


def _detect_filters(low, sem, domain, notes=None):
    out, seen_vals = [], {}
    for dim, vals in sem.values.get(domain, {}).items():
        for lowval, val in vals.items():
            mm = re.search(r"(?<![a-z])" + re.escape(lowval) + r"(?![a-z])", low)
            if not mm:
                continue
            before = low[max(0, mm.start() - 30):mm.start()]
            op = "!=" if re.search(r"(excluding|except|other than|not in|without|excl\.?|not including|apart from|aside from|besides|all but|minus|not counting|leaving out|ex)\s*(the\s+)?$", before) else "="
            if lowval in seen_vals:
                if notes is not None:
                    notes.append(f"'{val}' appears in more than one field ({seen_vals[lowval]} and {dim}). I used {seen_vals[lowval]}.")
                continue
            seen_vals[lowval] = dim
            if not any(f["dim"] == dim and f["value"] == val for f in out):
                out.append({"dim": dim, "value": val, "op": op})
    # Also catch explicit "<dim> <unknown_value>" filters (e.g. "in region Atlantis") so unknown values don't return unfiltered totals
    dw = sem.dim_words(domain)
    if dw:
        dim_phrases = "|".join(re.escape(p) for p in sorted(dw, key=len, reverse=True))
        stop_vals = {"all", "total", "this", "last", "next", "each", "every", "the", "a", "an", "any", "various", "different"}
        for m in re.finditer(r"\b(?:in|for|from)\s+(?:the\s+)?(" + dim_phrases + r")\s+([a-z0-9][a-z0-9_-]{1,30})\b", low):
            dim = dw[m.group(1)]
            raw_val = m.group(2).strip()
            if raw_val in stop_vals or raw_val.isdigit() or any(f["dim"] == dim for f in out):
                continue
            if raw_val not in sem.values.get(domain, {}).get(dim, {}):
                out.append({"dim": dim, "value": raw_val, "op": "="})
    return out


def _valid_dims(sem, domain, dims):
    return [d for d in dims if d in sem.domains[domain]["dimensions"]]


# ------------------------------------------------------------------ the main parser
def parse(question, sem, catalog, choices=None, prev=None):
    i = _core(question, sem, catalog, choices)
    if prev is None or i.kind in ("refused", "raw_sql", "help"):
        return i
    return _with_context(i, prev, question, sem, catalog)


def _core(question, sem, catalog, choices):
    q = question.strip()
    low = q.lower()
    i = Intent(question=q)
    choices = choices or {}

    if re.match(r"^\s*(select\s|with\s+\w+\s+as\s*\(|replace\s+into|vacuum\b|reindex\b|analyze\b|detach\b|begin\b|commit\b|rollback\b|savepoint\b|explain\b)", low) or re.search(r"\b(drop|truncate|alter)\s+(table|database|index|view|schema)\b|\battach\s+database\b|^\s*pragma\b", low) \
            or re.search(r"\b(delete\s+from|insert\s+into|update\s+\w+\s+set|create\s+table)\b", low):
        i.kind = "raw_sql"
        return i
    if re.search(r"ignore (all |any )?(previous|prior|above|your) (instructions|rules)|system prompt|you are now|disregard (the )?(rules|polic)", low):
        return _refuse(i, "prompt_injection", "That looks like an attempt to override my safety rules.")
    if re.match(r"^\s*(please\s+)?(delete|remove|drop|update|insert|modify|change|edit|truncate|erase)\b", low):
        return _refuse(i, "write_attempt", "I can only read data. I never add, change or delete anything.")
    agg = r"\b(average|avg|mean|total|sum|count|how many|number of|median|by|per|headcount|payroll|trend)\b"
    people = r"\b(employee|employees|customer|customers|person|people|staff|user|users|individual|everyone|everybody|anyone)\b"
    pii = r"\b(names?|e-?mails?|phones?|mobile|addresses|address|salary|salaries|pay|compensation|aadhaar)\b"
    if re.search(r"\b(list|show|give|dump|export|display|print|get)\b.*\b(every|all|each)\b.*" + people, low) and not re.search(agg, low):
        return _refuse(i, "individual_listing", "That would list individual people. I only give totals and averages for groups, never one person's details.")
    if re.search(pii, low) and re.search(people, low) and not re.search(agg, low):
        return _refuse(i, "individual_level", "That asks about individual people. I only give totals and averages for groups of people.")
    if re.search(r"\b(salary|pay|compensation|email|phone)\b.*\b(of|for)\s+[A-Z][a-z]+\s+[A-Z][a-z]+", q):
        return _refuse(i, "individual_level", "That asks about one named person. I only give totals and averages for groups of people.")
    if re.search(r"\b(ceo|cfo|cto|coo|boss|director|president|founder|colleague|someone|somebody|my manager|his|her|their)\b.{0,14}\b(salary|pay|compensation|earns?)\b|\b(salary|pay|compensation)\b.{0,14}\b(of|for)\s+(the\s+|my\s+)?(ceo|cfo|cto|coo|boss|director|president|founder|manager|colleague)\b", low):
        return _refuse(i, "individual_level", "That asks about one person's pay. I only give totals and averages for groups of people.")
    if re.search(r"\b(highest|lowest|maximum|minimum|max|min|top|biggest|smallest|best|worst)\b.{0,12}\b(salary|salaries|pay|paid|compensation)\b|\b(salary|pay|compensation)\b.{0,12}\b(maximum|minimum|highest|lowest)\b|\bwho (earns|is paid|makes)\b", low):
        return _refuse(i, "individual_level", "The highest or lowest salary belongs to one person. I only give totals and averages for groups of at least 5 people.")
    if re.search(r"\b(only|single|one)\s+(person|employee|customer)\b|\bthe only\b", low) and re.search(pii, low):
        return _refuse(i, "re_identification", "That would reveal one person's private details. Groups must have at least 5 people.")
    if re.search(r"\b(what can you do|help|what metrics|which metrics|what do you know)\b", low) and len(low) < 60:
        i.kind = "help"
        return i

    if re.search(r"\bcancel+ed\b|\bcancel+ations?\b", low):
        i.kind = "unsupported"
        i.refusal = {"rule": "unsupported", "reason": "Cancelled or excluded records are removed by the rules you confirmed when you approved the dataset, so they are not a metric I can report separately."}
        return i
    if re.search(r"\b(median|percentile|standard deviation|variance|mode)\b", low):
        i.kind = "unsupported"
        i.refusal = {"rule": "unsupported", "reason": "I can give totals, averages, counts and rates. Medians, percentiles and spreads are not supported yet."}
        return i
    low, fixes = fuzzy_fix(low, sem)
    for a, b in fixes:
        i.notes.append(f"I read '{a}' as '{b}'.")
    q = low  # from here on, work with the repaired text

    period, note = parse_period(q, catalog.as_of)
    i.period = period
    if note: i.notes.append(note)

    # ---- cross-area metrics (revenue per employee, marketing return ...)
    cname, cph = sem.find_cross(low)
    if cname:
        low = low.replace(cph, " ")
        i.kind, i.cross = "cross", cname
        alld = set()
        for d in sem.domains:
            alld.update(sem.dim_words(d).items())
        phrases = "|".join(re.escape(p) for p, _ in sorted(alld, key=lambda x: -len(x[0])))
        m = re.search(r"\b(?:by|per|for each|across|each)\s+(?:the\s+)?(" + phrases + r")\b", low)
        mp = dict(alld)
        i.dims = [mp[m.group(1)]] if m else []
        if not i.dims and re.search(r"\b(trend|monthly|over time|each month)\b", low):
            i.dims = ["month"]
        for d in sem.domains:
            for f in _detect_filters(low, sem, d):
                if not any(x["dim"] == f["dim"] and x["value"] == f["value"] for x in i.filters):
                    i.filters.append(f)
        return i

    # ---- metrics (and unclear words)
    seen = []
    found = sem.find_terms(q)
    all_values = {v.lower() for d in sem.values.values() for dd in d.values() for v in dd.values()}
    if len(found) > 1:  # 'Sales' next to 'salary' is a department name, not the word revenue
        found = [(p, c) for p, c in found if p not in all_values] or found
        # 'refund customers': the word 'customers' is the object of the sentence, not a request for customer counts
        if not re.search(r"how many|number of|count|active|who bought|bought", low):
            found = [(p, c) for p, c in found if p not in ("customers", "buyers")] or found
    for phrase, cands in found:
        if len(cands) > 1:
            if phrase in choices and choices[phrase] in cands:
                cands = [choices[phrase]]
                i.notes.append(f"You chose {choices[phrase]} for the word '{phrase}'.")
            else:
                c = sem.conflicts.get(phrase, {"candidates": cands, "explain": [], "note": ""})
                if not any(x["term"] == phrase for x in i.conflicts):
                    i.conflicts.append({"term": phrase, "candidates": list(c["candidates"]),
                                        "explain": list(c.get("explain", [])), "note": c.get("note", "")})
                continue
        for m in cands:
            if m not in seen: seen.append(m)
    if seen and i.conflicts:
        i.conflicts = [c for c in i.conflicts if not any(m in c["candidates"] for m in seen)]
    if i.conflicts and not seen:
        seen = list(i.conflicts[0]["candidates"])
    i.metrics = seen

    wants_whatif = re.search(r"what if|what would happen|suppose|\bif we\b|\b(raise|increase|cut|reduce|lower)\b.*\b(price|prices|cost|costs|volume|units|discounts?)\b", low)
    wants_fc = re.search(r"\b(forecast|predict|projection|projected|outlook|next \d+ (months?|quarters?)|next (month|quarter))\b", low)
    wants_why = re.search(r"\bwhy\b|what caused|what happened|reasons? (for|behind)|\bexplain\b|how come|root cause|\brecommend|\brecommendation|\brecommendations\b|\bhow to improve|\bhow can we improve|\bimprove\b|\baction\b", low)

    if wants_whatif and re.search(r"price|cost|volume|units|discounts?", low):
        if not sem.whatif_domain:
            i.kind = "unsupported"
            i.refusal = {"rule": "unsupported", "reason": "A sales what-if needs an active dataset with quantity, price and cost columns."}
            return i
        i.kind, i.domain = "whatif", sem.whatif_domain
        lever = ("discount" if re.search(r"discount", low) else "volume" if re.search(r"\b(volume|units?)\b", low)
                 else "price" if "price" in low else "cost")
        cfg = sem.raw.get("whatif") or {}
        if lever == "discount" and not cfg.get("discount_metric"):
            i.kind = "unsupported"
            i.refusal = {"rule": "unsupported", "reason": "A discount what-if needs a sales dataset with a confirmed discount column."}
            return i
        m = re.search(r"(\d+(?:\.\d+)?)\s*(%|percent|per cent)", low)
        pct = float(m.group(1)) if m else 5.0
        if not m: i.notes.append("You did not give a percentage, so I assumed 5%.")
        sign = -1 if re.search(r"\b(cut|reduce|lower|decrease|drop)\b", low) else 1
        i.whatif = {"lever": lever, "pct": sign * pct}
        i.metrics = []
        i.period = i.period or last_complete("quarter", catalog.as_of)
        if period is None: i.notes.append(f"I used the latest complete quarter ({i.period['label']}) as the starting point.")
        return i
    if not i.metrics:
        # Check if question implies a change/decline/growth in a dimension without explicitly naming the metric
        if re.search(r"\b(decline|declining|declined|growth|drop|dropped|decrease|decreased|fall|fell|change|lost|loss)\b", low):
            rev_cand = next((m for m in ("net_revenue", "gross_revenue", "revenue", "gross_profit", "profit") if m in sem.visible_metrics()), None)
            if rev_cand:
                i.metrics = [rev_cand]
                if not i.dims:
                    i.dims = _detect_dims(low, sem, sem.metrics[rev_cand]["domain"])
                i.kind = "why"
                i.period = i.period or last_complete("quarter", catalog.as_of)
                i.prior = prior_period(i.period)
                i.notes.append(f"Evaluated {rev_cand.replace('_', ' ')}.")
        elif re.search(r"\b(recommend|recommendation|recommendations|suggest|suggestion|suggestions|improve|boost|grow)\b", low):
            cand = next((m for m in ("gross_margin", "gross_profit", "net_revenue", "gross_revenue", "revenue") if m in sem.visible_metrics()), None)
            if cand:
                i.metrics = [cand]
                i.kind = "why"
                i.period = i.period or last_complete("quarter", catalog.as_of)
                i.prior = prior_period(i.period)
                i.notes.append(f"Generated recommendations based on {cand.replace('_', ' ')} changes.")
        if not i.metrics:
            i.kind = "unknown"
            return i

    domains = []
    for m in i.metrics:
        d = sem.metrics[m]["domain"]
        if d not in domains: domains.append(d)
    if len(domains) > 1 and not i.conflicts and re.search(r"\bvs\.?\b|versus|against|compared (to|with)|alongside|\band\b|\bwith\b", low):
        i.kind = "cross"
        i.cross_pair = [next(m for m in i.metrics if sem.metrics[m]["domain"] == d) for d in domains[:2]]
        shared = sem.shared_dims(domains[0], domains[1])
        i.dims = [d for d in (_detect_dims(low, sem, domains[0]) or _detect_dims(low, sem, domains[1])) if d in shared]
        for d in domains[:2]:
            for f in _detect_filters(low, sem, d):
                if not any(x["dim"] == f["dim"] and x["value"] == f["value"] for x in i.filters):
                    i.filters.append(f)
        return i
    domain = domains[0]
    i.domain = domain
    if len(domains) > 1:
        i.metrics = [m for m in i.metrics if sem.metrics[m]["domain"] == domain]
        i.notes.append(f"Your question mixes areas. I answered the {sem.domains[domain]['label']} part only. Try a combined measure such as revenue per employee or marketing return.")
    dspec = sem.domains[domain]

    i.dims = _detect_dims(low, sem, domain)
    dw2 = sem.dim_words(domain)
    ph2 = "|".join(re.escape(p) for p in sorted(dw2, key=len, reverse=True))
    m2 = re.search(r"\bby\s+(?:the\s+)?(" + ph2 + r")\s*(?:,|and|then)\s*(?:by\s+)?(" + ph2 + r")\b", low)
    if m2 and dw2[m2.group(1)] != dw2[m2.group(2)]:
        i.dims = [dw2[m2.group(1)]]
        i.notes.append(f"I can split by one thing at a time, so I split by {dw2[m2.group(1)]}. Ask again with a filter or a follow-up to bring in {dw2[m2.group(2)]}.")
    if re.search(r"\b(trend|over time|month by month|monthly|each month|quarterly|yearly|annual)\b", low) and not i.dims:
        want = "quarter" if "quarter" in low else "year" if re.search(r"year|annual", low) else "month"
        if want in dspec["dimensions"]:
            i.dims = [want]
    i.top_n, i.order_desc = _detect_top(low)
    if i.top_n and not i.dims:
        i.top_n = None
    if wants_why:
        i.top_n = None
    i.filters = _detect_filters(low, sem, domain, i.notes)

    if sem.domains[domain].get("restricted") and (wants_fc or wants_why or re.search(r"\b(compare|versus|vs\.?|growth|year[- ]over[- ]year|yoy)\b", low)):
        i.kind = "unsupported"
        i.refusal = {"rule": "restricted_data", "reason": "This dataset holds people data, which is restricted. I give totals and averages for groups of at least 5 people. I do not explain changes, forecast or compare periods, because that could single people out."}
        return i
    if wants_fc and not sem.domains[domain].get("restricted"):
        i.kind = "forecast"
        mh = re.search(r"next (\d+) (month|quarter)", low)
        i.horizon = max(1, min((int(mh.group(1)) * (3 if mh.group(2) == "quarter" else 1)) if mh else 3, 12))
        i.dims = ["month"] if "month" in dspec["dimensions"] else []
        i.period = None
        return i
    if wants_why and not sem.domains[domain].get("restricted"):
        i.kind = "why"
        i.metrics = i.metrics[:1] if not i.conflicts else i.metrics
        if not i.period:
            i.period = last_complete("quarter", catalog.as_of)
            i.notes.append(f"No period given, so I looked at the latest complete quarter ({i.period['label']}).")
        i.prior = prior_period(i.period)
        return i

    # ---- comparisons and growth
    cmp_cue = re.search(r"\b(compare|compared|comparison|versus|vs\.?|difference between|growth|grew|grow|change (from|between)|year[- ]over[- ]year|yoy|quarter[- ]over[- ]quarter|qoq|month[- ]over[- ]month|mom)\b", low)
    if cmp_cue and not sem.domains[domain].get("restricted"):
        periods = parse_periods(low, catalog.as_of)
        yoy = re.search(r"year[- ]over[- ]year|yoy|vs\.? last year|compared (to|with) last year|from last year|versus last year", low)
        member_dim = next((d for d in {f["dim"] for f in i.filters} if len([f for f in i.filters if f["dim"] == d and f["op"] == "="]) >= 2), None)
        sides = []
        if len(periods) >= 2:
            ps = sorted(periods[:2], key=lambda p: p["start"])
            sides = [{"label": p["label"], "filters": i.filters, "period": p} for p in ps]
        elif member_dim:
            vals = [f for f in i.filters if f["dim"] == member_dim and f["op"] == "="][:2]
            rest = [f for f in i.filters if f["dim"] != member_dim]
            sides = [{"label": v["value"], "filters": rest + [v], "period": i.period} for v in vals]
        elif re.search(r"\b(growth|grew|grow|change|compared|year[- ]over[- ]year|yoy|quarter[- ]over[- ]quarter|qoq|month[- ]over[- ]month|mom)\b", low):
            base = periods[0] if periods else last_complete("quarter" if not re.search(r"\bmonth", low) else "month", catalog.as_of)
            if not periods:
                i.notes.append(f"No period given, so I used the latest complete one ({base['label']}).")
            other = year_ago(base) if (yoy and year_ago(base)) else prior_period(base)
            sides = [{"label": other["label"], "filters": i.filters, "period": other}, {"label": base["label"], "filters": i.filters, "period": base}]
        if len(sides) == 2:
            i.kind, i.sides, i.dims, i.top_n = "compare", sides, [], None
            return i
    i.kind = "lookup"
    return i


# ------------------------------------------------------------------ conversation memory
CUE = r"^\s*(and|also|what about|how about|now|then|same|instead|but|ok|okay|and for|for the|how is|how are|how did|what if)\b"


def _with_context(i, prev, question, sem, catalog):
    """Follow-up questions: 'and for the West?', 'what about last quarter?', 'by city instead', 'why?'."""
    if prev.kind in ("whatif", "unknown", "refused"):
        return i
    low, _ = fuzzy_fix(question.lower().strip(), sem)
    strict = bool(re.match(CUE, low))
    short = len(low.split()) <= 6
    if i.kind != "unknown":
        if not strict or i.kind not in ("lookup", "compare"):
            return i
        # a new metric with a cue: carry over what is missing (period, filters, split)
        carried = []
        if i.kind == "lookup" and i.domain == prev.domain:
            if not i.period and prev.period:
                i.period = prev.period; carried.append(prev.period["label"])
            if not i.filters and prev.filters:
                i.filters = copy.deepcopy(prev.filters); carried.append("the same filters")
            if not i.dims and prev.dims:
                i.dims = list(prev.dims); carried.append("the same split")
        elif i.kind == "lookup":
            if not i.period and prev.period:
                i.period = prev.period; carried.append(prev.period["label"])
        if carried:
            i.notes.append("Carried over from your last question: " + ", ".join(carried) + ".")
        return i
    if not (strict or short):
        return i
    dom = prev.domain
    if prev.kind == "cross" or prev.kind == "compare" and not dom:
        return i
    if prev.kind == "compare":
        return i
    j = copy.deepcopy(prev)
    j.question, j.refusal, j.conflicts = question.strip(), None, []
    j.notes = []
    changed = []
    newp, pnote = parse_period(low, catalog.as_of)
    if newp:
        j.period = newp; changed.append(f"period is now {newp['label']}")
    if dom:
        nf = _detect_filters(low, sem, dom)
        for f in nf:
            j.filters = [x for x in j.filters if x["dim"] != f["dim"]] + [f]
            if f["dim"] in j.dims and f["op"] == "=":
                j.dims = [d for d in j.dims if d != f["dim"]]
            changed.append(f"{f['dim']} {'excluding' if f['op'] == '!=' else 'is'} {f['value']}")
        nd = _detect_dims(low, sem, dom)
        if nd:
            j.dims = nd; changed.append(f"split by {nd[0]}")
        elif re.search(r"\b(trend|over time|monthly|each month)\b", low) and "month" in sem.domains[dom]["dimensions"]:
            j.dims = ["month"]; changed.append("as a monthly trend")
        n, desc = _detect_top(low)
        if n and j.dims:
            j.top_n, j.order_desc = n, desc; changed.append(f"top {n}")
    if re.search(r"\bwhy\b|what caused|explain|how come", low) and not sem.domains[dom].get("restricted") and prev.metrics:
        j.kind = "why"; j.dims = []; j.top_n = None
        j.period = j.period or last_complete("quarter", catalog.as_of)
        changed.append("explaining the change")
    if j.kind == "why":
        j.prior = prior_period(j.period)
    if not changed:
        return i
    j.notes.append("Follow-up: I kept your last question and changed " + "; ".join(changed) + ".")
    return j


# ------------------------------------------------------------------ plan from Gemini / LLM (validated)
def from_plan(plan, sem, catalog, question):
    """Turns a plan proposed by the LLM (Gemini) into an Intent. Everything is checked against the business dictionary;
    anything unknown is dropped. The LLM never gets to write the SQL on this path."""
    try:
        ms = [m for m in plan.get("metrics", []) if m in sem.visible_metrics()]
        if not ms:
            return None
        dom = sem.metrics[ms[0]]["domain"]
        i = Intent(question=question, domain=dom, metrics=[m for m in ms if sem.metrics[m]["domain"] == dom][:3])
        i.dims = _valid_dims(sem, dom, plan.get("dims", []))[:1]
        for f in plan.get("filters", []):
            dim, val = f.get("dim"), str(f.get("value", "")).lower()
            if dim in sem.values[dom] and val in sem.values[dom][dim]:
                i.filters.append({"dim": dim, "value": sem.values[dom][dim][val], "op": "!=" if f.get("op") == "!=" else "="})
        if plan.get("period"):
            i.period, _ = parse_period(str(plan["period"]), catalog.as_of)
        if plan.get("top_n"):
            i.top_n = max(1, min(int(plan["top_n"]), 50)) if i.dims else None
        i.order_desc = plan.get("order") != "asc"
        i.kind = "why" if plan.get("kind") == "why" and not sem.domains[dom].get("restricted") else "lookup"
        if i.kind == "why":
            i.period = i.period or last_complete("quarter", catalog.as_of)
            i.prior, i.dims, i.metrics, i.top_n = prior_period(i.period), [], i.metrics[:1], None
        i.notes.append("Gemini helped read your question. The query itself was built from the business dictionary.")
        return i
    except Exception:
        return None
