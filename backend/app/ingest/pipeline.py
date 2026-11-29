"""The data onboarding service: inspect an upload -> draft datasets -> a person confirms the meaning -> typed tables -> workspace catalog."""
import re
from datetime import datetime, timezone

import pandas as pd

from .. import audit, storage
from ..db import Dataset, MetricDefinition, Organization, Relationship, Upload
from ..engine.semantic_gen import build_semantic
from . import inspect as I
from . import normalize as N
from . import understand as U

BLOCKED_PARENT_ROLES = {"amount", "discount", "spend", "expense_amount", "salary", "on_hand", "measure", "quantity", "attributed_revenue", "rating", "duration", "defects", "delay"}
STANDALONE_ROLES = {"on_hand", "spend", "salary", "rating", "duration", "defects", "delay", "expense_amount", "attributed_revenue"}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "data"


# ------------------------------------------------------------------ 1. inspect
def inspect_upload(db, org, user, filename, data: bytes):
    path, sha = storage.save_upload(org.id, filename, data, org.storage_key)
    up = Upload(org_id=org.id, user_id=user.id, filename=filename, stored_path=str(path), size=len(data), sha256=sha)
    db.add(up)
    db.commit()
    try:
        sheets = I.read_workbook(path, filename)
    except I.IngestError as e:
        up.status, up.inspection_json = "rejected", {"error": str(e)}
        db.commit()
        audit.log(db, org.id, user.id, "upload_rejected", {"filename": filename, "reason": str(e)})
        raise
    warnings, drafts = [], []
    for sh in sheets:
        if sh["hidden"]:
            warnings.append(f"Sheet '{sh['name']}' is hidden. It was inspected, so check that you meant to include it.")
        if sh["merged"]:
            warnings.append(f"Sheet '{sh['name']}' has merged cells ({', '.join(sh['merged'][:4])}). Merged values were copied into every covered cell.")
        if sh.get("images"):
            warnings.append(f"Sheet '{sh['name']}' contains {sh['images']} image(s). Images and scanned pages are not read in this build, only the cell data.")
        if sh.get("formula_no_cache_count"):
            warnings.append(f"Sheet '{sh['name']}' has {sh['formula_no_cache_count']} formula cells with no saved result (for example {', '.join(sh['formula_no_cache'][:3])}). "
                            "Open and save the file in Excel to store the results. Those values are treated as missing, not calculated by me.")
        regs = I.detect_regions(sh["grid"])
        if not regs:
            warnings.append(f"Sheet '{sh['name']}' has no table-like data.")
        for k, rg in enumerate(regs):
            df, info = I.region_to_frame(sh["grid"], rg)
            ct = I.detect_crosstab(df)
            work = df
            if ct["is_crosstab"]:
                work = I.unpivot(df, ct["id_columns"], ct["period_columns"])
            prof = I.profile_frame(work)
            quality = I.quality_checks(work, prof)
            sug = U.suggest_columns(prof, work)
            sug = _llm_refine(org, sug, prof)
            cat = U.detect_category(sug)
            name = sh["name"] if len(regs) == 1 else f"{sh['name']} (table {k + 1})"
            if len(sheets) == 1 and Path_stem(filename):
                name = Path_stem(filename) if len(regs) == 1 else f"{Path_stem(filename)} (table {k + 1})"
            ds = Dataset(org_id=org.id, upload_id=up.id, name=name, sheet=sh["name"], region_json={k2: rg[k2] for k2 in ("r0", "r1", "c0", "c1")},
                         header_index=info["header_index"], crosstab_json={**ct, "decision": None}, category=cat["category"], status="draft",
                         profile_json={**prof, "header": info["header"], "preamble": info["preamble"], "total_rows_removed": info["total_rows_removed"],
                                       "total_row_numbers": info["total_row_numbers"]},
                         quality_json=quality, suggestions_json={"columns": sug, "category": cat,
                                                                 "preview": _preview(work)})
            db.add(ds)
            drafts.append(ds)
    up.inspection_json = {"sheets": [{"name": s["name"], "rows": len(s["grid"]), "hidden": s["hidden"]} for s in sheets], "warnings": warnings}
    db.commit()
    audit.log(db, org.id, user.id, "upload", {"filename": filename, "size": len(data), "tables_found": len(drafts), "sha256": sha[:12]})
    return up, drafts


def _llm_refine(org, sug, prof):
    """Optional: a language model proposes meanings for columns the rules were unsure about. Its answer is validated against the
    allowed list and the real column names, and a person still confirms. Only column names go out unless the workspace allows samples."""
    try:
        from ..llm import get_llm
        llm = get_llm()
    except Exception:
        return sug
    st = org.settings_json or {}
    if not llm or not st.get("llm_mapping", True):
        return sug
    weak = [c for c in sug if c["confidence"] < 0.6 and c["role"] in ("measure", "dimension", "text", "id", "ignore")]
    if not weak:
        return sug
    cols = [{**c, "samples": next((p["samples"] for p in prof["columns"] if p["name"] == c["name"]), [])} for c in weak]
    found = llm.refine_roles(cols, U_ROLES, bool(st.get("llm_share_samples", False)))
    for c in sug:
        f = found.get(c["name"])
        if f and f.get("role") in U_ROLES and f["role"] != c["role"] and c["name"] in {w["name"] for w in weak}:
            c.update(role=f["role"], confidence=0.55, reason="Suggested by the language model: " + str(f.get("reason", ""))[:160] + " Please confirm.", source="llm")
    return sug


U_ROLES = [r for r, _, _ in U.ROLES] + ["measure", "dimension", "id", "text", "ignore", "date"]


def Path_stem(fn):
    from pathlib import Path
    return Path(fn).stem


def _preview(df, n=8):
    cols = [c for c in df.columns if c != "_src_row"]
    cell = lambda v: "" if I._blank(v) else ("[removed suspicious text]" if I.INJECTION.search(str(v)) else str(v)[:40])
    return {"columns": [str(c) for c in cols], "rows": [[cell(v) for v in r] for r in df[cols].head(n).values.tolist()]}


# ------------------------------------------------------------------ 2. activate (a person has confirmed the meaning)
def _load_frame(db, ds, storage_key=None):
    up = db.get(Upload, ds.upload_id)
    if not up:
        raise I.IngestError("The original uploaded file record could not be found. Please re-upload the file.")
    if storage_key is None:
        org = db.get(Organization, ds.org_id)
        storage_key = org.storage_key if org else None
    local_up = storage.ensure_upload(ds.org_id, up.stored_path, storage_key)
    if not local_up.exists():
        raise I.IngestError("The uploaded source file could not be restored from cloud storage. Please re-upload the file.")
    sheets = I.read_workbook(str(local_up), up.filename)
    sh = next((s for s in sheets if s["name"] == ds.sheet), None)
    if not sh:
        raise I.IngestError(f"Sheet '{ds.sheet}' was not found in '{up.filename}'.")
    df, info = I.region_to_frame(sh["grid"], ds.region_json, ds.header_index)
    ct = ds.crosstab_json or {}
    if ct.get("is_crosstab") and ct.get("decision") == "unpivot":
        df = I.unpivot(df, ct["id_columns"], ct["period_columns"])
    return df, info


def activate_dataset(db, org, user, ds_id, mapping):
    ds = db.get(Dataset, ds_id)
    if not ds or ds.org_id != org.id:
        raise I.IngestError("Dataset not found in this workspace.")
    ct = dict(ds.crosstab_json or {})
    if ct.get("is_crosstab") and mapping.get("crosstab_decision") not in ("unpivot", "keep"):
        raise I.IngestError("This table looks like a cross-tab (periods across the columns). Choose whether to reshape it into one row per period, or keep it as it is.")
    if ct.get("is_crosstab"):
        ct["decision"] = mapping["crosstab_decision"]
        ds.crosstab_json = ct
    hd = (ds.profile_json or {}).get("header", {})
    if hd.get("ambiguous") and not mapping.get("header_confirmed"):
        raise I.IngestError(f"More than one row could be the header (rows {[c['row'] + 1 for c in hd.get('candidates', [])]}). Confirm which row is the header.")
    df, info = _load_frame(db, ds, storage_key=org.storage_key)
    # the person's column choices, merged with what the profile found
    sug = {c["name"]: c for c in ds.suggestions_json["columns"]}
    cols, problems = [], []
    for c in mapping["columns"]:
        base = sug.get(c["name"])
        if not base:
            continue
        item = {**base, "role": c.get("role", base["role"]), "include": c.get("include", True), "pii": c.get("pii", base["pii"]),
                "sensitive": c.get("sensitive", base["sensitive"]), "date_format_confirmed": c.get("date_format")}
        if item["role"] == "salary":
            item["sensitive"] = True
        cols.append(item)
        if not item["include"] or item["role"] == "ignore":
            continue
        if item["raw_type"] == "date" and item["date_format"] in ("ambiguous", "mixed") and item["date_format_confirmed"] not in ("dmy", "mdy"):
            problems.append(f"Confirm the date format of '{item['name']}' (day-first or month-first).")
        if item["currencies"] and len(item["currencies"]) > 1:
            problems.append(f"'{item['name']}' mixes currencies {item['currencies']}. Split or convert them first.")
    settings = mapping.get("settings", {})
    if any(c["role"] == "amount" and c["include"] for c in cols):
        if settings.get("amount_meaning") not in U.AMOUNT_MEANINGS:
            problems.append("An 'Amount' column is not automatically revenue. Say what it means: revenue, expense, tax, balance or other.")
        if not settings.get("currency"):
            problems.append("Confirm the currency of the amount column.")
        elif settings["currency"].upper() != org.currency.upper():
            problems.append(f"The amount is in {settings['currency']} but the workspace currency is {org.currency}. Convert it first, or change the workspace currency.")
    cat = mapping.get("category") or ds.category
    if cat not in ("sales", "finance", "inventory", "marketing", "hr", "feedback", "operations", "projects", "generic", "reference"):
        problems.append("Choose a dataset category.")
    if ds.suggestions_json["category"].get("needs_confirmation") and not mapping.get("category"):
        problems.append("The dataset category is uncertain. Choose one.")
    if problems:
        raise I.IngestError(" ".join(problems))
    typed, colmap, notes = N.normalize_frame(df, cols)
    prev = db.query(Dataset).filter_by(org_id=org.id, name=mapping.get("name", ds.name), status="active").first()
    version = (prev.version + 1) if prev else 1
    previous_rows = prev.row_count if prev else None
    name = mapping.get("name", ds.name)
    table = f"t_{slug(name)}_v{version}"
    primary_date = next((colmap[c["name"]] for c in cols if c["role"] == "date" and c["name"] in colmap), None)
    dbp = storage.ensure_analytics_db(org.id, org.storage_key)
    N.write_table(str(dbp), table, typed, None, primary_date)
    storage.sync_analytics_db(org.id, org.storage_key)
    resolved = []
    for c in cols:
        if c["name"] in colmap:
            resolved.append({"name": colmap[c["name"]], "label": c["name"], "role": c["role"], "raw_type": c["raw_type"], "pii": c["pii"], "sensitive": c["sensitive"],
                             "unique": next((p["unique"] for p in ds.profile_json["columns"] if p["name"] == c["name"]), 0)})
    if prev:
        prev.status = "archived"
    ds.name, ds.category, ds.status, ds.version, ds.table_name, ds.row_count = name, cat, "active", version, table, len(typed)
    ds.use_as = mapping.get("use_as") or ("lookup" if cat == "reference" else ds.use_as)
    ds.activated_at = datetime.now(timezone.utc)
    ds.mapping_json = {"columns": resolved, "settings": settings, "original_columns": cols_summary(cols)}
    ds.lineage_json = {"source_file": db.get(Upload, ds.upload_id).filename, "sheet": ds.sheet, "region": ds.region_json, "header_row": ds.header_index + ds.region_json["r0"] + 1,
                       "rows_read": len(df), "rows_stored": len(typed), "total_rows_removed": info["total_rows_removed"], "total_row_numbers": info["total_row_numbers"],
                       "row_volume_change": ({"previous_rows": previous_rows, "current_rows": len(typed), "delta": len(typed) - previous_rows,
                                              "percent": (len(typed) - previous_rows) / previous_rows if previous_rows else None} if previous_rows is not None else None),
                       "crosstab": ct.get("decision"), "imported_at": ds.activated_at.isoformat(), "notes": notes,
                       "transformations": ["dates stored as ISO text", "numbers parsed (currency symbols, commas and % removed)", "N/A and error values stored as empty", "original file kept unchanged"]}
    db.commit()
    audit.log(db, org.id, user.id, "dataset_activated", {"dataset": name, "version": version, "rows": len(typed), "category": cat})
    return ds


def cols_summary(cols):
    return [{"name": c["name"], "role": c["role"], "include": c["include"]} for c in cols]


# ------------------------------------------------------------------ 3. relationships (proposed, then approved by a person)
def propose_relationships(db, org):
    actives = db.query(Dataset).filter_by(org_id=org.id, status="active").all()
    if len(actives) < 2:
        return []
    import sqlite3
    con = sqlite3.connect(str(storage.ensure_analytics_db(org.id, org.storage_key)))
    tables = {}
    for ds in actives:
        df = pd.read_sql(f"SELECT * FROM [{ds.table_name}]", con)
        tables[ds.name] = {"df": df, "profile": I.profile_frame(df.assign(_src_row=df["_src_row"]))}
    con.close()
    props = U.propose_relationships(tables)
    existing = {(r.child_name, r.child_column, r.parent_name, r.parent_column): r for r in db.query(Relationship).filter_by(org_id=org.id).all()}
    out = []
    for p in props:
        key = (p["child_table"], p["child_column"], p["parent_table"], p["parent_column"])
        if key in existing:
            out.append(existing[key])
            continue
        r = Relationship(org_id=org.id, child_name=key[0], child_column=key[1], parent_name=key[2], parent_column=key[3], coverage=p["coverage"], orphans=p["orphans"], reason=p["reason"])
        db.add(r)
        out.append(r)
    db.commit()
    return out


# ------------------------------------------------------------------ 4. build the workspace catalog
def rebuild_workspace(db, org, user=None):
    actives = {d.name: d for d in db.query(Dataset).filter_by(org_id=org.id, status="active").all()}
    rels = db.query(Relationship).filter_by(org_id=org.id, status="approved").all()
    by_child = {}
    for r in rels:
        if r.child_name in actives and r.parent_name in actives:
            by_child.setdefault(r.child_name, []).append(r)
    dbp = str(storage.ensure_analytics_db(org.id, org.storage_key))
    notes, cache = [], {}

    def materialize(ds, prefix="x"):
        if ds.name in cache:
            return cache[ds.name]
        own = [dict(c) for c in ds.mapping_json["columns"]]
        parents = by_child.get(ds.name, [])
        if not parents:
            cache[ds.name] = (ds.table_name, own)
            return cache[ds.name]
        joins, pcols = [], {}
        for r in parents:
            p = actives[r.parent_name]
            pt, pc = materialize(p, "x")
            pcn = N.snake(r.parent_column)
            joins.append({"child_column": N.snake(r.child_column) if N.snake(r.child_column) in [c["name"] for c in own] else r.child_column,
                          "parent_table": pt, "parent_column": r.parent_column if r.parent_column in [c["name"] for c in pc] else pcn, "alias": slug(r.parent_name)})
            pcols[pt] = pc
        fact = f"{prefix}_{slug(ds.name)}"
        res = N.build_fact(dbp, fact, ds.table_name, joins)
        cols = list(own)
        own_names = {c["name"] for c in own}
        for fname, (otab, ocol) in res["origin"].items():
            if fname in own_names or fname == "_src_row":
                continue
            src = next((c for c in pcols.get(otab, []) if c["name"] == ocol), None)
            if not src:
                continue
            c = dict(src)
            c["name"] = fname
            if c["role"] in BLOCKED_PARENT_ROLES:
                notes.append(f"'{ocol}' from '{otab}' is recorded once per parent row, so it is not summed across the lines of '{ds.name}' (that would double count).")
                c["role"] = "parent_measure"
            cols.append(c)
        cache[ds.name] = (fact, cols)
        return cache[ds.name]

    def collect_settings(ds, seen=()):
        """Settings a person confirmed on a parent table (such as which order statuses to leave out) apply to the analysis built on it."""
        st = dict(ds.mapping_json.get("settings", {}))
        merged = {"excluded_statuses": list(st.get("excluded_statuses", [])), **{k: v for k, v in st.items() if k != "excluded_statuses"}}
        for r in by_child.get(ds.name, []):
            if r.parent_name in seen:
                continue
            ps = collect_settings(actives[r.parent_name], seen + (ds.name,))
            merged["excluded_statuses"] = list(dict.fromkeys(merged["excluded_statuses"] + ps.get("excluded_statuses", [])))
            for k, v in ps.items():
                if k != "excluded_statuses" and not merged.get(k):
                    merged[k] = v
        return merged

    sources = []
    for name, ds in actives.items():
        if ds.use_as == "lookup":
            continue
        table, cols = materialize(ds, "f")
        if by_child.get(name):
            # the final analysis table is the joined fact; rename intermediate 'x_' to 'f_'
            pass
        sources.append({"key": slug(name), "label": name, "category": ds.category, "table": table, "columns": cols,
                        "settings": collect_settings(ds), "version": ds.version})
    raw, meta = build_semantic(sources)
    allowed = [s["table"] for s in sources]
    pii, agg = [], []
    for s in sources:
        for c in s["columns"]:
            if c.get("pii"):
                pii.append(f"{s['table']}.{c['name']}")
            if c.get("sensitive"):
                agg.append(f"{s['table']}.{c['name']}")
    org.semantic_json = raw
    org.meta_json = {"meta": meta, "pii": pii, "aggregate_only": agg, "allowed_tables": allowed, "notes": list(dict.fromkeys(notes)),
                     "lookup_tables": [d.table_name for d in actives.values() if d.use_as == "lookup"]}
    db.query(MetricDefinition).filter_by(org_id=org.id).delete()
    for n, m in raw["metrics"].items():
        if not m.get("hidden"):
            db.add(MetricDefinition(org_id=org.id, name=n, domain=m["domain"], definition_json=m, approved_by=user.id if user else None))
    db.commit()
    audit.log(db, org.id, user.id if user else None, "workspace_rebuilt", {"domains": list(raw["domains"]), "metrics": len(raw["metrics"])})
    return {"domains": list(raw["domains"]), "metrics": [n for n, m in raw["metrics"].items() if not m.get("hidden")], "notes": org.meta_json["notes"]}


def approve_relationship(db, org, rel, status="approved"):
    rel.status = status
    if status == "approved":   # a table that only describes another one is a lookup, not something to total up on its own
        parent = db.query(Dataset).filter_by(org_id=org.id, name=rel.parent_name, status="active").first()
        if parent and not any(m["role"] in STANDALONE_ROLES for m in parent.mapping_json.get("columns", [])) and parent.use_as == "analysis":
            parent.use_as = "lookup"
    db.commit()
