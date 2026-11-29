import sys
import os
sys.path.insert(0, os.path.abspath("."))

from datetime import date
from backend.app.engine.periods import parse_periods
from backend.app.db import session, Organization
from backend.app.workspace import get_engine

as_of = date(2026, 10, 31)
ps = parse_periods("Compare September and October revenue.", as_of)
print("Parsed periods:", [(p["label"], p["start"], p["end"]) for p in ps])

db = session()
try:
    org = db.query(Organization).filter(Organization.name.ilike("%Northstar%")).first()
    print("Org found:", org.name if org else None)
    eng = get_engine(org)
    user = {"id": 1, "company_id": org.id, "role": "owner"}
    resp = eng.ask("Compare September and October revenue.", user)
    print("\nResponse status:", resp.get("status"))
    print("Response text:\n", resp.get("text"))
    if "tables" in resp and resp["tables"]:
        print("\nTable:", resp["tables"][0]["title"])
        print("Columns:", resp["tables"][0]["columns"])
        for r in resp["tables"][0]["rows"]:
            print("Row:", r)
    if "choices" in resp and resp["choices"]:
        print("\nChoices:", resp["choices"])
finally:
    db.close()
