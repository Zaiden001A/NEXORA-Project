import sys
import os
import requests
from dotenv import load_dotenv

load_dotenv(".env")
sys.path.insert(0, os.path.abspath("."))

from backend.app.db import session, Organization, User, Membership
from backend.app.security import make_token

db = session()
try:
    org = db.query(Organization).filter(Organization.name.ilike("%Northstar%")).first()
    mem = db.query(Membership).filter_by(org_id=org.id).first()
    user = db.get(User, mem.user_id)
    token = make_token(user.id, org.id)
    headers = {"Authorization": f"Bearer {token}"}
    
    r = requests.get("http://127.0.0.1:8080/competitors/compare", headers=headers)
    print("Status code:", r.status_code)
    print("Response text:", r.text[:500])
    
    r2 = requests.get("http://127.0.0.1:8080/competitors", headers=headers)
    print("\nGET /competitors status:", r2.status_code)
    print("Competitors:", r2.text[:500])
finally:
    db.close()
