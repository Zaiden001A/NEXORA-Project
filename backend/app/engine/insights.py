"""The Insight Agent: why did it change, what would have happened, forecasts, what-ifs."""
import math
from . import builder, periods
from .fmt import by_format


def col(rec, name):
    return rec["columns"].index(name) if name in rec["columns"] else None


def total_of(rec, metric):
    if not rec["rows"]:
        return None
    return rec["rows"][0][col(rec, metric)]


def monthly_season_offset(keys):
    """Return the first calendar-month slot only for a contiguous monthly series."""
    parsed = []
    for key in keys:
        if not isinstance(key, str) or len(key) != 7 or key[4] != "-":
            return None
        try:
            year, month = int(key[:4]), int(key[5:])
        except ValueError:
            return None
        if month < 1 or month > 12:
            return None
        parsed.append(year * 12 + month - 1)
    if not parsed or any(cur != prev + 1 for prev, cur in zip(parsed, parsed[1:])):
        return None
    return parsed[0] % 12


def contributions(metric_kind, metric, cur, prior, dim):
    """How much each member of a dimension added to (or took from) the total change.
    Sums: change of the member. Ratios: member's share of the numerator over the total denominator, current minus prior."""
    ci, pi = cur["columns"].index(dim), prior["columns"].index(dim)
    members = {}
    for r in cur["rows"]:
        members.setdefault(r[ci], {})["cur"] = r
    for r in prior["rows"]:
        members.setdefault(r[pi], {})["prior"] = r
    out = []
    if metric_kind == "ratio":
        dc = sum(r[cur["columns"].index(f"{metric}__den")] or 0 for r in cur["rows"]) or 1
        dp = sum(r[prior["columns"].index(f"{metric}__den")] or 0 for r in prior["rows"]) or 1
        for m, d in members.items():
            nc = (d["cur"][cur["columns"].index(f"{metric}__num")] or 0) if "cur" in d else 0
            np_ = (d["prior"][prior["columns"].index(f"{metric}__num")] or 0) if "prior" in d else 0
            vc = d["cur"][cur["columns"].index(metric)] if "cur" in d else None
            vp = d["prior"][prior["columns"].index(metric)] if "prior" in d else None
            dpi = (d["prior"][prior["columns"].index(f"{metric}__den")] or 0) if "prior" in d else 0
            out.append({"member": m, "cur": vc, "prior": vp, "contrib": nc / dc - np_ / dp, "weight": dpi})
    else:
        for m, d in members.items():
            vc = (d["cur"][cur["columns"].index(metric)] or 0) if "cur" in d else 0
            vp = (d["prior"][prior["columns"].index(metric)] or 0) if "prior" in d else 0
            out.append({"member": m, "cur": vc, "prior": vp, "contrib": vc - vp, "weight": abs(vp)})
    return out


def _pick_score(cs, share):
    """Prefer a driver that explains a lot while being a SMALL part of the base (a specific cause, not 'everything')."""
    tot = sum(c["weight"] for c in cs) or 1
    base = max(cs[0]["weight"] / tot, 0.05)
    return abs(share) * (abs(share) / max(base, 0.1)) ** 0.5 if abs(share) >= 0.25 else abs(share) * 0.1


def _dir_share(cs, delta):
    """Share of the movement in the direction of the total change that the top member accounts for (never above 100%)."""
    same = sum(c["contrib"] for c in cs if (c["contrib"] < 0) == (delta < 0))
    return cs[0]["contrib"] / same if same else 0.0


def change(fmt, a, b):
    """Change from b (before) to a (after). Percent metrics use percentage points."""
    if a is None or b is None:
        return None
    return a - b if fmt == "pct" else ((a - b) / b if b else None)


def explain_change(run, sem, catalog, intent, metric, filters, period, prior):
    mi = sem.metrics[metric]; kind, fmt, dom = mi["kind"], mi["format"], intent.domain
    out = {"metric": metric, "format": fmt, "period": period, "prior": prior, "dims": [], "queries": {}}

    def q(label, dims, flt, per, metrics=None):
        sql = builder.build(sem, dom, metrics or [metric], dims, flt, per, parts=True)
        return run.q(label, sql)

    tc, tp = q(f"{metric} total, {period['label']}", [], filters, period), q(f"{metric} total, {prior['label']}", [], filters, prior)
    vc, vp = total_of(tc, metric), total_of(tp, metric)
    out.update(cur=vc, prev=vp, queries={"total_cur": tc["id"], "total_prior": tp["id"]})
    if vc is None or vp is None or (tc["rows"][0][col(tc, "_n")] == 0) or (tp["rows"][0][col(tp, "_n")] == 0):
        out["no_data"] = True
        return out
    delta = vc - vp
    out["delta"], out["change"] = delta, change(fmt, vc, vp)
    fixed = {f["dim"] for f in filters if f.get("op") == "="}
    requested_dims = [d for d in (intent.dims or []) if d in sem.domains[dom]["dimensions"] and d not in fixed]
    cand = requested_dims + [d for d in sem.domains[dom]["explain_dimensions"] if d not in fixed and d not in requested_dims]
    best = None
    for d in cand:
        qc, qp = q(f"{metric} by {d}, {period['label']}", [d], filters, period), q(f"{metric} by {d}, {prior['label']}", [d], filters, prior)
        cs = contributions(kind, metric, qc, qp, d)
        if not cs or not delta:
            continue
        cs.sort(key=lambda x: x["contrib"], reverse=delta > 0)
        top = cs[0]
        share = _dir_share(cs, delta)
        entry = {"dim": d, "top": cs[:3], "all": cs, "top_share": share, "q_cur": qc["id"], "q_prior": qp["id"]}
        out["dims"].append(entry)
        entry["score"] = _pick_score(cs, share)
        # If user explicitly asked for this dimension, strongly prioritize it as primary driver
        if requested_dims and d == requested_dims[0]:
            entry["score"] = 999.0
        if best is None or entry["score"] > best["score"]:
            best = entry
    if not best or not delta:
        return out
    out["primary"] = {"dim": best["dim"], "member": best["top"][0]["member"], "share": best["top_share"],
                      "contrib": best["top"][0]["contrib"], "cur": best["top"][0]["cur"], "prior": best["top"][0]["prior"]}
    out["counterfactual"] = {"value": vc - best["top"][0]["contrib"], "member": out["primary"]["member"], "dim": best["dim"]}
    # drill one level deeper inside the biggest driver
    base2 = filters + [{"dim": best["dim"], "value": str(out["primary"]["member"]), "op": "="}]
    slice_filters = base2
    d2best = None
    for d in [x for x in cand if x != best["dim"]]:
        qc, qp = q(f"{metric} in {out['primary']['member']} by {d}, {period['label']}", [d], base2, period), \
                 q(f"{metric} in {out['primary']['member']} by {d}, {prior['label']}", [d], base2, prior)
        cs = contributions(kind, metric, qc, qp, d)
        sub_delta = sum(c["contrib"] for c in cs)
        if not cs or not sub_delta:
            continue
        cs.sort(key=lambda x: x["contrib"], reverse=sub_delta > 0)
        share = _dir_share(cs, sub_delta)
        sc = _pick_score(cs, share)
        if d2best is None or sc > d2best["score"]:
            d2best = {"dim": d, "member": cs[0]["member"], "share": share, "score": sc}
    if d2best:
        out["drill"] = d2best
        if abs(d2best["share"]) >= 0.6:
            slice_filters = base2 + [{"dim": d2best["dim"], "value": str(d2best["member"]), "op": "="}]
    # the story inside the main slice: related measures from the same dataset
    rel = sem.related_metrics(metric)
    if rel:
        sc, sp = q("related measures, current", [], slice_filters, period, rel), q("related measures, prior", [], slice_filters, prior, rel)
        if sc["rows"] and sp["rows"]:
            out["story"] = {"slice": slice_filters, "q_cur": sc["id"], "q_prior": sp["id"], "metrics": rel,
                            "formats": {m: sem.metrics[m]["format"] for m in rel},
                            "cur": {m: total_of(sc, m) for m in rel}, "prior": {m: total_of(sp, m) for m in rel}}
    # noise and seasonality (is this change normal?)
    if period["kind"] in ("quarter", "month", "year"):
        sdim = period["kind"]
        if sdim in sem.domains[dom]["dimensions"]:
            sr = run.q(f"{metric} history by {sdim}", builder.build(sem, dom, [metric], [sdim], filters, None, parts=True))
            ser = {r[0]: r[sr["columns"].index(metric)] for r in sr["rows"]}
            keys = sorted(ser)
            chg = []
            for a, b in zip(keys[1:], keys[:-1]):
                c = change(fmt, ser[a], ser[b])
                if c is not None and a != period["key"]:
                    chg.append(c)
            std = None
            if len(chg) >= 3:
                mean = sum(chg) / len(chg)
                std = math.sqrt(sum((x - mean) ** 2 for x in chg) / (len(chg) - 1))
            cur_chg = change(fmt, ser.get(period["key"]), ser.get(prior["key"]))
            ya, yp = periods.shift_key(period["key"]), periods.shift_key(prior["key"])
            ya_chg = change(fmt, ser.get(ya), ser.get(yp)) if ya in ser and yp in ser else None
            out["history"] = {"q": sr["id"], "series": {k: ser[k] for k in keys}, "std": std, "cur_change": cur_chg,
                              "within_noise": (std is not None and cur_chg is not None and abs(cur_chg) < std),
                              "year_ago_change": ya_chg, "year_ago_key": ya,
                              "seasonal": (ya_chg is not None and cur_chg is not None and ya_chg * cur_chg > 0
                                           and abs(ya_chg) >= 0.5 * abs(cur_chg))}
    return out


def _fit_forecast(pts, horizon, seasonal=True, season_offset=0):
    n = len(pts)
    if n < 4:
        return None
    seasonal_indices = [0.0] * 12
    use_seasonal = seasonal and n >= 24
    if use_seasonal:
        years = [pts[i:i + 12] for i in range(0, n - 11, 12)]
        deviations = [[] for _ in range(12)]
        for year in years:
            mean = sum(year) / 12
            for i, value in enumerate(year):
                deviations[(season_offset + i) % 12].append(value - mean)
        seasonal_indices = [sum(x) / len(x) for x in deviations]
        deseasonalized = [value - seasonal_indices[(season_offset + i) % 12] for i, value in enumerate(pts)]
    else:
        deseasonalized = pts
    xs = list(range(n)); mx, my = sum(xs) / n, sum(deseasonalized) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, deseasonalized)) / sxx
    a = my - b * mx
    resid = [y - (a + b * x) for x, y in zip(xs, deseasonalized)]
    s = math.sqrt(sum(r * r for r in resid) / max(1, n - 2))
    fc = []
    for h in range(horizon):
        mid = a + b * (n + h)
        if use_seasonal:
            mid += seasonal_indices[(season_offset + n + h) % 12]
        fc.append({"mid": mid, "low": mid - 1.28 * s, "high": mid + 1.28 * s})
    return {"forecast": fc, "slope": b, "points_used": n, "model": "seasonal trend" if use_seasonal else "straight-line trend"}


def linear_forecast(values, horizon, season_offset=0, allow_seasonal=True):
    pts = values[-36:]
    n = len(pts)
    if n < 4:
        return None
    fit = _fit_forecast(pts, horizon, allow_seasonal, season_offset)
    err = None
    if n >= 7:
        tested = _fit_forecast(pts[:-3], 3, allow_seasonal, season_offset)
        errs = [abs(tested["forecast"][h]["mid"] - pts[n - 3 + h]) / abs(pts[n - 3 + h])
                for h in range(3) if pts[n - 3 + h]]
        err = sum(errs) / len(errs) if errs else None
    return {**fit, "backtest_error": err}


def whatif_scenarios(base_net, base_cogs, lever, pct, base_units=None, base_gross=None, base_discount=None):
    """Simple, transparent scenarios. The elasticity values are ASSUMPTIONS, not measured from the data."""
    p = pct / 100.0
    out = []
    if lever == "price":
        for e in (-0.5, -1.0, -1.5):
            uf = max(0.0, 1 + e * p)
            rev = base_net * (1 + p) * uf
            cg = base_cogs * uf
            out.append({"label": f"Customers react {abs(e)}x", "elasticity": e, "net_revenue": rev, "profit": rev - cg})
    elif lever == "volume":
        if base_units is None:
            raise ValueError("A volume scenario needs a measured units-sold baseline.")
        factor = max(0.0, 1 + p)
        rev, cg = base_net * factor, base_cogs * factor
        out.append({"label": "Price and unit cost unchanged", "units_sold": base_units * factor, "net_revenue": rev, "profit": rev - cg})
    elif lever == "discount":
        if base_gross is None or base_discount is None:
            raise ValueError("A discount scenario needs measured gross revenue and discount totals.")
        discount = base_discount * (1 + p)
        rev = base_gross - discount
        out.append({"label": "Sales volume unchanged", "discount_total": discount, "net_revenue": rev, "profit": rev - base_cogs})
    else:
        out.append({"label": "Costs change, volume unchanged", "elasticity": 0.0, "net_revenue": base_net, "profit": base_net - base_cogs * (1 + p)})
    return {"base_profit": base_net - base_cogs, "base_net": base_net, "scenarios": out}
