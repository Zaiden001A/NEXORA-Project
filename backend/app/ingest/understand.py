"""Suggests what columns MEAN. Name patterns plus value types. Suggestions are never final: a person confirms them."""
import re
from collections import Counter

NUM = {"integer", "decimal", "currency", "percent"}
TXT = {"text", "id", "integer"}
ROLES = [  # (role, name pattern, allowed types)
    ("order_id", r"(order|invoice|txn|transaction|bill)[\s_]*(id|no|number|num|code)\b|^(order|invoice)$", TXT),
    ("customer_id", r"(customer|client|buyer|cust)[\s_]*(id|no|code)\b|^customer$", TXT),
    ("employee_id", r"(employee|emp|staff)[\s_]*(id|no|code)\b", TXT),
    ("start_date", r"start|begin|from[\s_]*date", {"date", "datetime"}),
    ("end_date", r"end[\s_]*date|to[\s_]*date|finish", {"date", "datetime"}),
    ("due_date", r"due|deadline|target[\s_]*date", {"date", "datetime"}),
    ("hire_date", r"hire|joining|doj|join[\s_]*date", {"date", "datetime"}),
    ("date", r"date|day|time|month|period|created|updated|ordered|invoice[\s_]*dt|\bdt\b", {"date", "datetime"}),
    ("quantity", r"qty|quantity|units?[\s_]*(sold)?\b|pcs|pieces", NUM),
    ("unit_cost", r"(unit|purchase|buy|product|item)[\s_]*cost|cogs|purchase[\s_]*price|cost[\s_]*price|\bcost\b", NUM),
    ("unit_price", r"(selling|unit|list|sale|sales|retail)[\s_]*price|\bprice\b|\brate\b|\bmrp\b", NUM),
    ("discount", r"discount|rebate|markdown", NUM),
    ("returns", r"return|returned|is_returned|refund|refunded", NUM | {"text"}),
    ("on_hand", r"inventory_on_hand|on[\s_]*hand|stock|inventory|available[\s_]*qty|closing[\s_]*qty", NUM),
    ("reorder_point", r"reorder|reorder[\s_]*level|min[\s_]*stock|safety[\s_]*stock", NUM),
    ("lead_days", r"lead", NUM),
    ("salary", r"salary|ctc|wage|compensation|\bpay\b", NUM),
    ("attributed_revenue", r"attributed|campaign[\s_]*revenue|revenue", NUM),
    ("spend", r"spend|budget|ad[\s_]*cost|media[\s_]*cost", NUM),
    ("expense_amount", r"expense", NUM),
    ("measure", r"^(net_|gross_|operating_)?profit$|^ebitda$", NUM),
    ("amount", r"amount|total|value|sales|net|gross|balance", NUM),
    ("rating", r"customer_satisfaction|rating|score|nps|stars|satisfaction|csat", NUM),
    ("duration", r"duration|hours|cycle|turnaround|throughput", NUM),
    ("defects", r"defect|reject|scrap|error|fail", NUM),
    ("delay", r"delay|late|overdue", NUM),
    ("progress", r"progress|complet|percent[\s_]*done", NUM),
    ("campaign", r"campaign", TXT),
    ("product", r"product|sku|item|article|material", TXT),
    ("department", r"dept|department|team|function|division", {"text"}),
    ("status", r"status|order_status|stage|state\b", {"text"}),
    ("channel", r"sales_channel|channel|source|medium|platform", {"text"}),
    ("region", r"region|zone|territory|country|city|area|location|store|branch|state", {"text"}),
    ("sales_rep", r"sales[\s_]*(rep|representative|person|agent)|rep[\s_]*name|^rep$", {"text"}),
    ("category", r"categor|type|family|class|segment|brand|group", {"text"}),
    ("feedback_text", r"comment|feedback|review|remark|note|description", {"text"}),
]
SENSITIVE_ROLES = {"salary"}
PII_PATTERN = re.compile(r"(first|last|full|middle|customer|client|employee|staff|person|contact|user|patient|guardian)[\s_]*name|^name$|e-?mail|phone|mobile|address|aadhaar|\bpan\b|ssn|passport|\bdob\b|birth", re.I)
DIM_ROLES = {"product", "category", "region", "channel", "status", "department", "campaign", "customer_id", "order_id", "employee_id", "sales_rep"}
AMOUNT_MEANINGS = ["revenue", "expense", "tax", "balance", "other"]


def suggest_columns(profile, df=None):
    out = []
    for p in profile["columns"]:
        name, typ, raw = p["name"], p["type"], p["raw_type"]
        types = {typ, raw}
        scored = []
        for role, pat, allowed in ROLES:
            m = re.search(pat, name.lower())
            if m and (types & allowed):
                scored.append((0.9 if re.fullmatch(pat, name.lower()) or name.lower().startswith(m.group(0)) else 0.75, role))
            elif m:
                scored.append((0.35, role))
        scored.sort(key=lambda x: -x[0])
        weak = [r for s, r in scored if s < 0.5]
        scored = [(s, r) for s, r in scored if s >= 0.5] + [(s, r) for s, r in scored if s < 0.5]
        role, conf, reason = None, 0.0, ""
        if scored and scored[0][0] >= 0.5:
            conf, role = scored[0]
            reason = f"The column name '{name}' looks like {role.replace('_', ' ')} and its values are {raw}."
        elif raw in ("integer", "decimal", "currency", "percent"):
            role, conf, reason = "measure", 0.5, "A number column with no recognised name. Treated as a measure you can total or average."
        elif typ == "id":
            role, conf, reason = "id", 0.5, "Mostly unique values, so it looks like an identifier."
        elif raw == "text":
            card = p["unique"]
            if card <= 60:
                role, conf, reason = "dimension", 0.5, "Text with a small set of values, so it can be used to group results."
            else:
                role, conf, reason = "text", 0.4, "Free text. Not used for totals."
        elif raw in ("date", "datetime"):
            role, conf, reason = "date", 0.6, "Date values."
        else:
            role, conf, reason = "ignore", 0.3, "No clear meaning."
        needs = []
        if role == "amount":
            needs.append("meaning_and_currency")
        if p["currencies"]:
            needs.append("currency")
        if p["date_format"] in ("ambiguous", "mixed"):
            needs.append("date_format")
        out.append({"name": name, "role": role, "confidence": round(conf, 2), "reason": reason, "alternatives": ([r for _, r in scored[1:4]] if scored and scored[0][0] >= 0.5 else weak[:3]),
                    "pii": bool(PII_PATTERN.search(name)) and raw == "text", "sensitive": role in SENSITIVE_ROLES, "needs_confirmation": needs,
                    "type": typ, "raw_type": raw, "date_format": p["date_format"], "currencies": p["currencies"]})
    # one primary date: keep the best date column as 'date', demote the others to dimensions-by-date
    dates = [c for c in out if c["role"] == "date"]
    if len(dates) > 1:
        dates.sort(key=lambda c: (-(bool(re.search(r"order|invoice|transaction|sale|date$", c["name"].lower()))), -c["confidence"]))
        for c in dates[1:]:
            c["role"], c["reason"] = "other_date", c["reason"] + " Another date column is the main one."
    if not any(c["role"] == "date" for c in out):
        starts = [c for c in out if c["role"] == "start_date"]
        if starts:
            starts[0]["role"], starts[0]["reason"] = "date", starts[0]["reason"] + " Used as the main date because no other date column exists."
    return out


def detect_category(cols):
    roles = Counter(c["role"] for c in cols)
    has = set(roles)
    scores = {
        "sales": 3 * ({"quantity", "unit_price"} <= has) + 2 * ("amount" in has and bool(has & {"order_id", "product", "customer_id"})) + ("date" in has) + (("product" in has) and ("quantity" in has)),
        "inventory": 3 * ("on_hand" in has) + ("product" in has) + ("reorder_point" in has) + ("lead_days" in has),
        "marketing": 3 * ("spend" in has) + 2 * ("campaign" in has) + 2 * ("attributed_revenue" in has) + ("channel" in has),
        "finance": 2 * ("expense_amount" in has) + 2 * ("amount" in has and "department" in has and "quantity" not in has) + ("category" in has and "amount" in has and "quantity" not in has),
        "hr": 3 * ("salary" in has) + 2 * ("employee_id" in has) + 2 * ("hire_date" in has) + ("department" in has and "quantity" not in has and "amount" not in has),
        "feedback": 3 * ("feedback_text" in has) + 2 * ("rating" in has),
        "operations": 2 * ("duration" in has) + 2 * ("defects" in has) + 2 * ("delay" in has),
        "projects": 2 * ("due_date" in has) + 2 * ("progress" in has) + ("start_date" in has and "end_date" in has),
    }
    ranked = sorted(((s, c) for c, s in scores.items() if s > 0), key=lambda x: -x[0])
    if not ranked or ranked[0][0] < 2:
        measures = has & {"quantity", "amount", "spend", "on_hand", "salary", "rating", "duration", "defects", "delay", "progress", "measure", "expense_amount", "attributed_revenue"}
        if not measures:
            return {"category": "reference", "confidence": 0.6, "alternatives": [], "needs_confirmation": False,
                    "reason": "Descriptions of products, customers or similar (no totals to add up). Used to add labels to other tables."}
        return {"category": "generic", "confidence": 0.3, "alternatives": [c for _, c in ranked[:2]], "needs_confirmation": True,
                "reason": "No clear business pattern, so the table is treated as general data (totals, averages and groups)."}
    top = ranked[0]
    amb = len(ranked) > 1 and ranked[1][0] >= top[0] - 1
    return {"category": top[1], "confidence": round(min(0.95, 0.4 + 0.1 * top[0]), 2), "alternatives": [c for _, c in ranked[1:3]], "needs_confirmation": bool(amb),
            "reason": f"Columns found: {', '.join(sorted(r for r in has if r in ('quantity','unit_price','amount','on_hand','spend','salary','rating','duration','campaign','employee_id')))}."}


def propose_relationships(tables):
    """tables: {name: {"df": DataFrame, "profile": {...}}}. Proposals only. A person approves them."""
    norm = lambda s: re.sub(r"[^a-z0-9]", "", str(s).lower())
    props = []
    names = list(tables)
    for child in names:
        for parent in names:
            if child == parent:
                continue
            cdf, pdf = tables[child]["df"], tables[parent]["df"]
            for cc in [c for c in cdf.columns if c != "_src_row"]:
                for pc in [c for c in pdf.columns if c != "_src_row"]:
                    a, b = norm(cc), norm(pc)
                    if not (a == b or (b == "id" and a.endswith(norm(parent).rstrip("s") + "id")) or (a == "id" and False)):
                        continue
                    if not re.search(r"id|code|no$|number|sku|key", a):
                        continue
                    pv = [str(v).strip() for v in pdf[pc].tolist() if v is not None and str(v).strip() != ""]
                    if not pv or len(set(pv)) / len(pv) < 0.99:
                        continue
                    cv = [str(v).strip() for v in cdf[cc].tolist() if v is not None and str(v).strip() != ""]
                    if not cv:
                        continue
                    cov = sum(v in set(pv) for v in cv) / len(cv)
                    if cov >= 0.5:
                        props.append({"child_table": child, "child_column": cc, "parent_table": parent, "parent_column": pc, "coverage": round(cov, 3),
                                      "orphans": sum(v not in set(pv) for v in cv), "confidence": round(0.5 + 0.5 * cov, 2),
                                      "reason": f"'{child}.{cc}' has the same name as the unique column '{parent}.{pc}' and {cov*100:.1f}% of its values appear there."})
    props.sort(key=lambda p: -p["confidence"])
    return props
