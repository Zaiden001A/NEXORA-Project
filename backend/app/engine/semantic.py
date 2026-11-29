"""Loads the business dictionary and answers: which metric does this word mean?"""
import re
import yaml


class Semantic:
    def __init__(self, source):
        self.raw = source if isinstance(source, dict) else yaml.safe_load(open(source, encoding="utf-8"))
        self.domains = self.raw["domains"]
        self.metrics = self.raw["metrics"]
        self.tables = self.raw.get("tables", {})
        self.conflicts = self.raw.get("term_conflicts", {})
        self.examples = self.raw.get("examples", [])
        self.cross = self.raw.get("cross_metrics", {})
        self.whatif_domain = self.raw.get("whatif_domain")
        for domain in self.domains.values():
            date_column = domain.get("date_column")
            if date_column:
                domain["dimensions"].setdefault("day", {
                    "expr": f"substr({date_column}, 1, 10)",
                    "words": ["day", "daily"],
                    "time": True,
                })
        for n, c in self.cross.items():
            c["name"] = n
        self.cross_terms = {ph.lower(): n for n, c in self.cross.items()
                            for ph in [n.replace("_", " ")] + list(c.get("synonyms", []))}
        self._vocab = None
        self.values = {d: {} for d in self.domains}  # domain -> dim -> {lowercase: Value}
        self.terms = {}
        for name, m in self.metrics.items():
            m["name"] = name
            if m.get("hidden"):
                continue
            for ph in [name.replace("_", " ")] + list(m.get("synonyms", [])):
                self.terms.setdefault(ph.lower(), [])
                if name not in self.terms[ph.lower()]:
                    self.terms[ph.lower()].append(name)
        for term, c in self.conflicts.items():
            self.terms[term.lower()] = list(c["candidates"])

    # ---- metric helpers -------------------------------------------------
    def visible_metrics(self):
        return {n: m for n, m in self.metrics.items() if not m.get("hidden")}

    def ratio_exprs(self, name):
        a, b = self.metrics[name]["ratio_of"]
        return self.metrics[a]["expr"], self.metrics[b]["expr"]

    def components(self, name):
        m = self.metrics[name]
        return list(m["ratio_of"]) if m["kind"] == "ratio" else [name]

    def related_metrics(self, name, limit=3):
        """Other measures from the same dataset that help explain a change (listed by the catalog, else any sums, counts and rates)."""
        m = self.metrics[name]
        if m.get("related"):
            return [r for r in m["related"] if r in self.metrics][:limit]
        skip = {name, *m.get("ratio_of", [])}
        return [n for n, x in self.metrics.items() if x["domain"] == m["domain"] and n not in skip and not x.get("hidden")
                and not x.get("sensitive")][:limit]

    def is_sensitive(self, name):
        m = self.metrics[name]
        if m.get("sensitive"):
            return True
        return any(self.metrics[c].get("sensitive") for c in m.get("ratio_of", []))

    def find_terms(self, text):
        """Find business words in a sentence. Longest phrase first, so 'net revenue' wins over 'revenue'."""
        t = " " + text.lower() + " "
        found = []
        for ph in sorted(self.terms, key=len, reverse=True):
            m = re.search(r"(?<![a-z])" + re.escape(ph) + r"(?:s|es)?(?![a-z])", t)
            if m:
                found.append((m.start(), ph, self.terms[ph]))
                t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]
        found.sort()
        return [(ph, c) for _, ph, c in found]

    def shared_dims(self, d1, d2):
        a, b = self.domains[d1]["dimensions"], self.domains[d2]["dimensions"]
        return [d for d in a if d in b and (a[d].get("time") or a[d].get("values"))]

    def find_cross(self, text):
        t = " " + text.lower() + " "
        for ph in sorted(self.cross_terms, key=len, reverse=True):
            m = re.search(r"(?<![a-z])" + re.escape(ph) + r"(?![a-z])", t)
            if m:
                return self.cross_terms[ph], ph
        return None, None

    def vocabulary(self):
        """Every word the agent knows. Used to repair typos."""
        if self._vocab is None:
            words = set()
            phrases = list(self.terms) + list(self.cross_terms) + list(self.conflicts)
            for d in self.domains.values():
                for dim, spec in d["dimensions"].items():
                    phrases += [dim] + spec.get("words", [])
            for p in phrases:
                words.update(re.findall(r"[a-z]+", p.lower()))
            for d in self.values.values():
                for dd in d.values():
                    words.update(dd.keys())
            words |= {w for w in list(words)} | {w + "s" for w in words} | {w[:-1] for w in words if w.endswith("s")}
            self._vocab = words
        return self._vocab

    # ---- dimension helpers ----------------------------------------------
    def dim_words(self, domain):
        out = {}
        for d, spec in self.domains[domain]["dimensions"].items():
            for w in spec.get("words", []) + [d]:
                out.setdefault(w.lower(), d)   # the first field that claims a word keeps it
        return out

    def load_values(self, conn):
        """Remember the real values (South, Chennai, Electronics...) so questions can be matched to them."""
        for dom, dspec in self.domains.items():
            for dim, spec in dspec["dimensions"].items():
                if not spec.get("values"):
                    continue
                rows = conn.execute(f"SELECT DISTINCT {spec['expr']} FROM {dspec['from']} LIMIT 500").fetchall()
                self.values[dom][dim] = {str(r[0]).lower(): str(r[0]) for r in rows
                                         if r[0] is not None and not str(r[0]).startswith("(")}
