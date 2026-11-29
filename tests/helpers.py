import itertools
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
_n = itertools.count(1)


def register(client, company="Acme", email=None):
    email = email or f"owner{next(_n)}@example.com"
    r = client.post("/auth/register", json={"email": email, "password": "password123", "name": "Owner", "company_name": company})
    assert r.status_code == 200, r.text
    return r.json()["token"], email


def H(token):
    return {"Authorization": f"Bearer {token}"}


def upload(client, token, filename):
    with open(SAMPLES / filename, "rb") as f:
        r = client.post("/data-sources/uploads", headers=H(token), files={"file": (filename, f.read())})
    return r


def mapping_from(detail, **over):
    cols = [{"name": c["name"], "role": c["role"], "include": True} for c in detail["suggestions"]["columns"]]
    m = {"name": detail["name"], "columns": cols, "settings": {"amount_meaning": "revenue", "currency": "INR", "excluded_statuses": []}}
    m.update(over)
    return m


def activate(client, token, ds_id, **over):
    d = client.get(f"/data-sources/datasets/{ds_id}", headers=H(token)).json()
    return client.post(f"/data-sources/{ds_id}/activate", headers=H(token), json=mapping_from(d, **over))


def onboard(client, token):
    """Uploads and approves the clean demo set, approves the proposed relationships, and rebuilds the workspace."""
    plan = [("orders.csv", {"settings": {"amount_meaning": "revenue", "currency": "INR", "excluded_statuses": ["cancelled", "returned"]}}),
            ("order_items.csv", {}), ("products.csv", {}), ("customers.csv", {}), ("inventory.csv", {}),
            ("expenses.csv", {"settings": {"amount_meaning": "expense", "currency": "INR", "excluded_statuses": []}}), ("marketing_campaigns.csv", {})]
    for fn, over in plan:
        up = upload(client, token, fn)
        assert up.status_code == 200, up.text
        for d in up.json()["datasets"]:
            r = activate(client, token, d["id"], **over)
            assert r.status_code == 200, (fn, r.text)
    rels = client.post("/relationships/propose", headers=H(token)).json()
    for r in rels:
        client.post(f"/relationships/{r['id']}", headers=H(token), json={"status": "approved"})
    r = client.post("/workspace/rebuild", headers=H(token))
    assert r.status_code == 200, r.text
    return r.json()
