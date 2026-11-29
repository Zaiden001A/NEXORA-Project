
from backend.app.db import session, Organization, Dataset
db = session()
org = db.query(Organization).filter_by(name="Northstar Office & Tech").first()
print("ORG:", org.id, org.name)
print("METRICS IN SEMANTIC_JSON:")
for k, v in org.semantic_json.get("metrics", {}).items():
    print(k, "-> expr:", v.get("expr"), "alt:", v.get("alt"), "ratio_of:", v.get("ratio_of"))
ds = db.query(Dataset).filter_by(org_id=org.id).all()
for d in ds:
    print("DATASET:", d.name, "columns in suggestions:")
    for c in d.suggestions_json.get("columns", []):
        print("  ", c["name"], "-> role:", c["role"], "type:", c["raw_type"])
