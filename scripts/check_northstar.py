import sqlite3

db_path = "data/tenants/tenant-5def6abe6f374c2e802d0dd941781f8d/analytics.db"
conn = sqlite3.connect(db_path)
cur = conn.cursor()
tbl = "t_northstar_office_tech_test_data_v1"

cur.execute(f'SELECT units_sold, unit_price, discount_pct, revenue, unit_cost, total_cost, profit FROM "{tbl}" LIMIT 5')
for r in cur.fetchall():
    print(r)

cur.execute(f'SELECT SUM(units_sold * unit_price), SUM(revenue), SUM(units_sold * unit_price * (discount_pct / 100.0)), SUM(units_sold * unit_price * (1 - discount_pct / 100.0)) FROM "{tbl}"')
print("CALCULATED:", cur.fetchall())

cur.execute(f'SELECT COUNT(*), SUM(CASE WHEN discount_pct > 0 THEN 1 ELSE 0 END), SUM(discount_pct) FROM "{tbl}"')
print("DISCOUNT STATS:", cur.fetchall())
