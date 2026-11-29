"""The Chart Maker. Every chart stores a 'source' recipe, so its numbers can be rebuilt from saved queries."""
from . import fmt, insights


def _r(v):
    return None if v is None else round(float(v), 4)


def chart_from(source, qmap):
    t = source["type"]
    if t == "rows":
        rec = qmap[source["q"]]
        xi = rec["columns"].index(source["x"])
        labels = [str(r[xi]) for r in rec["rows"]][: source.get("limit", 60)]
        series = []
        for y in source["y"]:
            yi = rec["columns"].index(y)
            vals = [_r(r[yi]) for r in rec["rows"]][: source.get("limit", 60)]
            series.append({"name": y.replace("_", " "), "values": vals})
        return {"labels": labels, "series": series}
    if t == "delta":
        cur, pri = qmap[source["q_cur"]], qmap[source["q_prior"]]
        cs = insights.contributions(source["kind"], source["metric"], cur, pri, source["dim"])
        cs.sort(key=lambda c: c["contrib"])
        cs = cs[: source.get("limit", 8)] if source["negative"] else cs[::-1][: source.get("limit", 8)]
        return {"labels": [str(c["member"]) for c in cs], "series": [{"name": "contribution to change", "values": [_r(c["contrib"]) for c in cs]}]}
    if t == "forecast":
        rec = qmap[source["q"]]
        vals = [r[rec["columns"].index(source["metric"])] for r in rec["rows"]]
        keys = [r[0] for r in rec["rows"]]
        offset = insights.monthly_season_offset(keys)
        fc = insights.linear_forecast(vals, source["horizon"], offset or 0, offset is not None)
        if not fc:
            return {"labels": keys, "series": [{"name": "history", "values": [_r(v) for v in vals]}]}
        y, m = int(keys[-1][:4]), int(keys[-1][5:7])
        fl = []
        for _ in range(source["horizon"]):
            m += 1
            if m > 12: y, m = y + 1, 1
            fl.append(f"{y}-{m:02d}")
        hist = [_r(v) for v in vals] + [None] * source["horizon"]
        pad = [None] * len(vals)
        return {"labels": keys + fl, "series": [
            {"name": "history", "values": hist},
            {"name": "forecast", "values": pad + [_r(f["mid"]) for f in fc["forecast"]]},
            {"name": "low", "values": pad + [_r(f["low"]) for f in fc["forecast"]]},
            {"name": "high", "values": pad + [_r(f["high"]) for f in fc["forecast"]]}]}
    if t == "whatif":
        rec = qmap[source["q"]]
        net, cg = rec["rows"][0][rec["columns"].index(source["rev"])], rec["rows"][0][rec["columns"].index(source["cost"])]
        get = lambda name: rec["rows"][0][rec["columns"].index(name)] if name and name in rec["columns"] else None
        w = insights.whatif_scenarios(net, cg, source["lever"], source["pct"], get(source.get("units")),
                                      get(source.get("gross")), get(source.get("discount")))
        labels = ["Today"] + [s["label"] for s in w["scenarios"]]
        return {"labels": labels, "series": [{"name": "profit", "values": [_r(w["base_profit"])] + [_r(s["profit"]) for s in w["scenarios"]]}]}
    if t == "sides":
        labels, vals = [], []
        for lab, qid in zip(source["labels"], source["queries"]):
            rec = qmap[qid]
            labels.append(lab); vals.append(_r(rec["rows"][0][rec["columns"].index(source["metric"])]) if rec["rows"] else None)
        return {"labels": labels, "series": [{"name": source["metric"].replace("_", " "), "values": vals}]}
    if t == "cross":
        num, den = qmap[source["q_num"]], qmap[source["q_den"]]
        joined = join_cross(num, den, source["dims"], source["num_metric"], source["den_metric"])
        joined = joined[: source.get("limit", 40)]
        return {"labels": [j["label"] for j in joined], "series": [{"name": source["name"], "values": [_r(j["value"]) for j in joined]}]}
    raise ValueError(t)


def join_cross(num, den, dims, nm, dm):
    """Join two query results on shared labels and divide. Labels missing on either side are dropped (and reported by the caller)."""
    ni = [num["columns"].index(d) for d in dims]; di = [den["columns"].index(d) for d in dims]
    a = {tuple(r[i] for i in ni): r[num["columns"].index(nm)] for r in num["rows"]}
    b = {tuple(r[i] for i in di): r[den["columns"].index(dm)] for r in den["rows"]}
    out = []
    for k in sorted(set(a) & set(b), key=lambda x: tuple(str(v) for v in x)):
        n, d = a[k], b[k]
        out.append({"key": k, "label": " / ".join(str(x) for x in k) or "total", "num": n, "den": d,
                    "value": (n / d) if n is not None and d else None})
    out.sort(key=lambda j: (dims and dims[0] == "month") and j["label"] or 0)
    return out


def make(cid, title, kind, fmt_name, source, qmap, query_ids):
    data = chart_from(source, qmap)
    for s in data["series"]:
        s["display"] = [fmt.by_format(fmt_name, v) if v is not None else "" for v in s["values"]]
    return {"id": cid, "title": title, "chart": kind, "format": fmt_name, "source": source, "query_ids": query_ids, **data}
