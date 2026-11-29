"""Report generation: a self-contained HTML report (print it to PDF from the browser), a CSV of the KPIs, and an XLSX workbook."""
import csv
import html
import io
import uuid
from datetime import datetime, timezone

from . import audit, storage
from .db import Anomaly, Investigation, Recommendation, Report
from .engine import fmt
from .dashboard import kpis, trend

esc = lambda s: html.escape(str(s if s is not None else ""))


def _svg_line(chart, w=640, h=220):
    s0 = chart["series"][0]
    vals = [v for v in s0["values"] if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.12 or abs(hi) * 0.1 or 1
    lo, hi = lo - pad, hi + pad
    L, R, T, B = 60, 14, 12, 28
    n = len(s0["values"])
    X = lambda i: L + (w - L - R) * i / max(1, n - 1)
    Y = lambda v: T + (h - T - B) * (1 - (v - lo) / (hi - lo))
    pts = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in enumerate(s0["values"]) if v is not None)
    ticks = "".join(f'<text x="{L - 6}" y="{Y(lo + (hi - lo) * k / 3) + 4:.1f}" text-anchor="end">{esc(fmt.by_format(chart["format"], lo + (hi - lo) * k / 3))}</text>' for k in range(4))
    labels = "".join(f'<text x="{X(i):.1f}" y="{h - 8}" text-anchor="middle">{esc(str(chart["labels"][i])[-7:])}</text>' for i in range(0, n, max(1, n // 6)))
    return f'<svg viewBox="0 0 {w} {h}" width="100%"><polyline fill="none" stroke="#4f46e5" stroke-width="2.2" points="{pts}"/>{ticks}{labels}</svg>'


def build(db, org, engine, user_obj, title="Business performance report", investigation_ids=None, external=None, engine_user=None):
    user = engine_user or {"id": f"u{user_obj.id}", "role": "admin", "row_scope": None}
    cards = kpis(engine, user)
    chart = None
    for c in cards:
        if engine.sem.domains[engine.sem.metrics[c["metric"]]["domain"]].get("date_column"):
            try:
                chart = trend(engine, user, c["metric"])
            except Exception:
                pass
            break
    alerts = db.query(Anomaly).filter(Anomaly.org_id == org.id, Anomaly.status.in_(["open", "acknowledged"])).order_by(Anomaly.id.desc()).limit(10).all()
    q = db.query(Investigation).filter_by(org_id=org.id)
    if user.get("row_scope"):
        q = q.filter(Investigation.user_id == user_obj.id)
    invs = q.filter(Investigation.id.in_(investigation_ids)).all() if investigation_ids else q.order_by(Investigation.id.desc()).limit(3).all()
    recs = db.query(Recommendation).filter_by(org_id=org.id).order_by(Recommendation.id.desc()).limit(10).all()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    sem = engine.sem
    defs = "".join(f"<tr><td>{esc(c['label'])}</td><td>{esc(c['definition'])}</td><td>{esc(c['comparison'])}</td><td>{esc(c.get('data_through') or 'n/a')}</td></tr>" for c in cards)
    kp = "".join(f"<tr><td>{esc(c['label'])}</td><td class=n>{esc(c['display'])}</td><td class=n>{esc(c.get('prior_display', ''))}</td><td class=n>{esc(c.get('change_display', ''))}</td></tr>" for c in cards)
    ex = "".join(f"<li>{esc(c['label'])}: {esc(c['display'])}" + (f" ({esc(c['change_display'])} vs {esc(c['comparison'].split(' vs ')[-1])})" if c.get("change_display") not in (None, "n/a") else "") + "</li>" for c in cards[:4])
    findings = "".join(f"<li><b>{esc(a.severity)}</b> {esc(a.title)}<br><span class=m>{esc(a.why)}</span></li>" for a in alerts) or "<li>No open alerts.</li>"
    inv_html = "".join(f"<h3>{esc(i.objective)}</h3><p>{esc((i.conclusion_json or {}).get('headline', ''))}</p><p class=m>{esc((i.conclusion_json or {}).get('note', ''))} Status: {esc(i.status)}. Proof ID: {esc(i.answer_id)}.</p>" for i in invs) or "<p>No investigations yet.</p>"
    rec_html = "".join(f"<tr><td>{esc(r.title)}</td><td>{esc(r.kind)}</td><td>{esc(r.rationale)}</td><td>{esc(r.benefit)}</td><td>{esc(r.effort)}</td><td>{esc(r.risk)}</td><td>{esc(r.status)}</td></tr>" for r in recs) or "<tr><td colspan=7>None yet.</td></tr>"
    cites = ""
    for e in (external or []):
        cites += "".join(f"<li>{esc(s['title'])}. {esc(s['url'])} ({esc(s.get('date') or 'date not given')})</li>" for s in e.get("sources", []))
    notes = (org.meta_json or {}).get("notes", [])
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>NEXORA — {esc(title)}</title><style>
body{{font:15px/1.55 system-ui,'Segoe UI',sans-serif;color:#1b2030;max-width:900px;margin:30px auto;padding:0 22px}}h1{{font-size:26px;margin:0}}h2{{font-size:18px;margin:30px 0 6px;color:#8a641d;border-bottom:1px solid #e6dcc7;padding-bottom:4px}}
table{{border-collapse:collapse;width:100%;font-size:13.5px}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid #ece7dc;vertical-align:top}}td.n{{text-align:right}}.m{{color:#667}}.note{{background:#faf6ec;border-left:4px solid #D4A853;padding:8px 12px;margin:10px 0}}svg text{{font:11px system-ui;fill:#667}}
.brand-hdr{{font-size:11px;letter-spacing:1.6px;text-transform:uppercase;color:#9a7122;font-weight:700;margin-bottom:6px}}
@media print{{body{{margin:10px}}}}</style></head><body>
<div class="brand-hdr">NEXORA &middot; Next-generation intelligence for organizations</div>
<h1>{esc(title)}</h1><p class=m>{esc(org.name)} · generated {now} · data snapshot {esc(engine.catalog.snapshot_id)}</p>
<h2>Executive summary</h2><ul>{ex}</ul>
<h2>Key figures</h2><table><thead><tr><th>Measure</th><th>Latest</th><th>Previous</th><th>Change</th></tr></thead><tbody>{kp}</tbody></table>
{('<h2>Trend</h2>' + _svg_line(chart)) if chart else ''}
<h2>Findings and alerts</h2><ul>{findings}</ul>
<h2>Investigations</h2>{inv_html}
<h2>Recommendations</h2><table><thead><tr><th>Action</th><th>Type</th><th>Why</th><th>Expected benefit</th><th>Effort</th><th>Risk</th><th>Status</th></tr></thead><tbody>{rec_html}</tbody></table>
<div class=note>Measured findings come from your data. Estimates rest on stated assumptions. Hypotheses are possible explanations that the data cannot prove.</div>
<h2>Method and definitions</h2><table><thead><tr><th>Measure</th><th>Definition</th><th>Comparison</th><th>Data through</th></tr></thead><tbody>{defs}</tbody></table>
<p class=m>Every figure comes from a saved, read-only query on your approved datasets. {esc(' '.join(notes))}</p>
<h2>Caveats</h2><ul><li>Only complete periods are compared.</li><li>Data is only as fresh as the latest upload.</li><li>Contributors found by an investigation are not proven causes.</li></ul>
{('<h2>External sources</h2><ul>' + cites + '</ul><p class=m>Public web information, kept separate from company data.</p>') if cites else ''}
</body></html>"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    base = f"report_{stamp}_{uuid.uuid4().hex[:6]}"
    p_html = storage.save_report_file(org.id, f"{base}.html", page.encode("utf-8"), org.storage_key)

    csv_buf = io.StringIO()
    w = csv.writer(csv_buf)
    w.writerow(["measure", "latest", "previous", "change", "comparison", "definition", "data_through"])
    for c in cards:
        w.writerow([c["label"], c["display"], c.get("prior_display", ""), c.get("change_display", ""), c["comparison"], c["definition"], c.get("data_through", "")])
    p_csv = storage.save_report_file(org.id, f"{base}.csv", csv_buf.getvalue().encode("utf-8"), org.storage_key)

    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.title = "Key figures"
    ws.append(["Measure", "Latest", "Previous", "Change", "Comparison", "Definition", "Data through"])
    for c in cards:
        ws.append([c["label"], c["display"], c.get("prior_display", ""), c.get("change_display", ""), c["comparison"], c["definition"], c.get("data_through", "")])
    w2 = wb.create_sheet("Alerts"); w2.append(["Severity", "Title", "Why"])
    for a in alerts:
        w2.append([a.severity, a.title, a.why])
    w3 = wb.create_sheet("Recommendations"); w3.append(["Action", "Type", "Why", "Benefit", "Effort", "Risk", "Status"])
    for r in recs:
        w3.append([r.title, r.kind, r.rationale, r.benefit, r.effort, r.risk, r.status])
    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    p_xlsx = storage.save_report_file(org.id, f"{base}.xlsx", xlsx_buf.getvalue(), org.storage_key)
    rep = Report(org_id=org.id, user_id=user_obj.id, title=title, kind="summary", storage_path=str(p_html), params_json={"files": {"html": p_html.name, "csv": p_csv.name, "xlsx": p_xlsx.name}})
    db.add(rep)
    db.commit()
    audit.log(db, org.id, user_obj.id, "report_created", {"report": rep.id, "title": title})
    return rep
