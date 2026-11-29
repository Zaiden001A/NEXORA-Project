import sys
import os
sys.path.insert(0, os.path.abspath("."))

from backend.app.db import session, Organization
from backend.app.workspace import get_engine

db = session()
try:
    org = db.query(Organization).filter(Organization.name.ilike("%Northstar%")).first()
    eng = get_engine(org)
    user = {"id": 1, "company_id": org.id, "role": "owner"}
    for q in ["Which products have a profit margin below 20%?", "Which products have a profit margin below 15%?"]:
        print(f"\n--- Testing: {q} ---")
        resp = eng.ask(q, user)
        print("Text:\n", resp.get("text"))
finally:
    db.close()
