"""The Explainer. Writes the answer in plain words. Every number comes from a registered fact
(a real result cell or a value derived from one). A final check rejects any number that is not registered."""
import re

from . import fmt


class Facts:
    def __init__(self):
        self.items, self.tokens = {}, set()

    def add(self, text, source):
        """Register a formatted number and where it came from. Returns the text unchanged."""
        key = f"f{len(self.items) + 1}"
        self.items[key] = {"text": text, "source": source}
        for t in re.findall(r"\d[\d,]*\.?\d*", text):
            self.tokens.add(t.rstrip(".,"))
        return text

    def allow(self, *vals):
        for v in vals:
            self.tokens.add(str(v))

    def money(self, v, src): return self.add(fmt.money(v), src)
    def pct(self, v, src, signed=False): return self.add(fmt.pct(v, signed), src)
    def pts(self, v, src): return self.add(fmt.pts(v), src)
    def num(self, v, src): return self.add(fmt.num(v), src)
    def by(self, kind, v, src): return self.add(fmt.by_format(kind, v), src)

    def unbound(self, text, strip=()):
        for s in sorted(strip, key=len, reverse=True):
            text = text.replace(s, " ")
        text = re.sub(r"\d{4}-\d{2}(-\d{2})?", " ", text)
        bad = []
        for t in re.findall(r"(?<![A-Za-z])\d[\d,]*\.?\d*", text):
            t = t.rstrip(".,")
            if t in self.tokens or re.fullmatch(r"(19|20)\d\d", t) or re.fullmatch(r"(19|20)\d\d-\d\d", t):
                continue
            bad.append(t)
        return bad


def _label(rec_meta, name):
    return name.replace("_", " ")


def conflict_text(F, sem, conflict, rows_by_metric, explain_vals, period_label, q_ids):
    t = conflict["term"]
    lines = [f"The word '{t}' has more than one official meaning here, so I will not pick one silently."]
    for m in conflict["candidates"]:
        v = rows_by_metric.get(m)
        mi = sem.metrics[m]
        lines.append(f"- {mi['name'].replace('_', ' ').title()} (definition version {mi['version']}, owner {mi['owner']}): "
                     f"{F.by(mi['format'], v, f'{q_ids}:{m}')}. {mi['description']}")
    if len(conflict["candidates"]) == 2 and sem.metrics[conflict["candidates"][0]]["format"] == "money":
        a, b = (rows_by_metric.get(x) for x in conflict["candidates"])
        if a is not None and b is not None:
            lines.append(f"They differ by {F.money(abs(a - b), 'derived: difference of the two values above')}"
                         + (f" in {period_label}." if period_label else "."))
            for e in conflict.get("explain", []):
                if explain_vals.get(e) is not None:
                    lines.append(f"- {e.replace('_', ' ').title()}: {F.money(explain_vals[e], f'{q_ids}:{e}')} explains part of the gap.")
    elif len(conflict["candidates"]) == 2:
        a, b = (rows_by_metric.get(x) for x in conflict["candidates"])
        if a is not None and b is not None:
            lines.append(f"They differ by {F.pts(abs(a - b), 'derived: difference of the two values above')} because they divide by different totals.")
    if conflict.get("note"):
        lines.append(conflict["note"])
    return lines


def why_text(F, sem, ins, intent, style, filters_label):
    m, fmtk = ins["metric"], ins["format"]
    mname = m.replace("_", " ")
    if ins.get("no_data"):
        return [f"I found no {mname} data for {ins['period']['label']} or {ins['prior']['label']}{filters_label}, so I cannot explain a change."]
    src = f"{ins['queries']['total_cur']},{ins['queries']['total_prior']}"
    cur, prev = ins["cur"], ins["prev"]
    word = "fell" if ins["delta"] < 0 else "rose"
    if fmtk == "pct":
        head = (f"{mname.title()}{filters_label} {word} from {F.pct(prev, src)} in {ins['prior']['label']} to {F.pct(cur, src)} in "
                f"{ins['period']['label']}, a change of {F.pts(ins['delta'], 'derived from ' + src)}.")
    else:
        head = (f"{mname.title()}{filters_label} {word} from {F.by(fmtk, prev, src)} in {ins['prior']['label']} to {F.by(fmtk, cur, src)} in "
                f"{ins['period']['label']}, a change of {F.pct(ins['change'], 'derived from ' + src, signed=True)}.")
    lines = [head]
    pr = ins.get("primary")
    if pr:
        a = abs(pr["share"])
        lines.append(f"The biggest driver is {pr['dim']} {pr['member']}: it accounts for about {F.pct(a, 'derived: its movement / all movement in the same direction')} of all the {'downward' if ins['delta'] < 0 else 'upward'} movement across {pr['dim']} groups.")
        d = ins.get("drill")
        if d and abs(d["share"]) >= 0.5:
            lines.append(f"Inside {pr['member']}, {d['dim']} {d['member']} accounts for about {F.pct(abs(d['share']), 'derived: contribution within the driver')} of that movement.")
        st = ins.get("story")
        if st:
            sq = f"{st['q_cur']},{st['q_prior']}"
            where = " / ".join([str(pr["member"])] + ([str(d["member"])] if d and abs(d["share"]) >= 0.6 else []))
            parts = []
            for rm in st["metrics"]:
                a, b2, fk = st["prior"].get(rm), st["cur"].get(rm), st["formats"][rm]
                if a is None or b2 is None:
                    continue
                label = rm.replace("_", " ")
                if fk == "pct":
                    parts.append(f"{label} went from {F.pct(a, sq)} to {F.pct(b2, sq)}")
                else:
                    ch = (b2 - a) / a if a else None
                    parts.append(f"{label} went from {F.by(fk, a, sq)} to {F.by(fk, b2, sq)}" + (f" ({F.pct(ch, 'derived from ' + sq, signed=True)})" if ch is not None else ""))
            if parts:
                lines.append(f"In {where}, " + "; ".join(parts) + ".")
        cf = ins.get("counterfactual")
        if cf:
            if fmtk == "pct":
                lines.append(f"If {cf['member']} had stayed at its earlier level, {mname} would have been about {F.pct(cf['value'], 'derived: actual minus the driver contribution')} instead of {F.pct(cur, src)}.")
            else:
                lines.append(f"If {cf['member']} had stayed at its earlier level, {mname} would have been about {F.by(fmtk, cf['value'], 'derived: actual minus the driver contribution')} instead of {F.by(fmtk, cur, src)}.")
    return lines


def recommendations(F, ins):
    """Ranked actions with an estimate, a risk and the evidence behind each. Measured facts only; causes stay hypotheses."""
    recs = []
    if ins.get("no_data") or not ins.get("primary"):
        return recs
    pr, st, d = ins["primary"], ins.get("story"), ins.get("drill")
    where = f"{pr['member']}" + (f" {d['member']}" if d and abs(d["share"]) >= 0.6 else "")
    if st:
        moves = []
        for rm in st["metrics"]:
            a, b2 = st["prior"].get(rm), st["cur"].get(rm)
            if a in (None, 0) or b2 is None:
                continue
            moves.append(((b2 - a) / abs(a), rm))
        for chg, rm in sorted(moves, key=lambda x: -abs(x[0]))[:2]:
            if abs(chg) < 0.2:
                continue
            label = rm.replace("_", " ")
            src = st["q_cur"] + "," + st["q_prior"]
            recs.append({"title": f"Find out why {label} {'fell' if chg < 0 else 'rose'} in {where}",
                         "why": f"{label.capitalize()} moved {F.pct(abs(chg), 'derived from ' + src)} between the two periods. This is a measured change, not a proven cause.",
                         "impact": f"Estimated effect: up to {F.by(ins['format'], abs(pr['contrib']), 'derived: driver contribution') if ins['format'] != 'pct' else F.pts(abs(pr['contrib']), 'derived: driver contribution')} per period if it returns to the earlier level (an estimate, not a promise).",
                         "risk": "Medium. The data shows what moved, not why.", "evidence": [st["q_cur"], st["q_prior"]]})
    h = ins.get("history") or {}
    if h.get("within_noise"):
        recs.insert(0, {"title": "Watch for another period before acting", "why": "The change is within normal movement, so it may not be a real trend.",
                        "impact": "Avoids reacting to noise.", "risk": "Low.", "evidence": [h["q"]]})
    return recs


def apply_style(lines, style):
    """Executives get the headline and top driver; managers get actions; analysts get everything."""
    if style == "executive":
        return lines[:3]
    return lines
