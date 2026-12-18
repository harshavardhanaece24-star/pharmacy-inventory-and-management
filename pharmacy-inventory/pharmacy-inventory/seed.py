"""Load demo data: 3 branches, suppliers, ~24 products, batches (some near-expiry / expired),
one open purchase order and a few sales.  Usage: python seed.py [--reset]"""
import os
import sys
from datetime import date, timedelta

import app as pharmacy

if "--reset" in sys.argv and os.path.exists(pharmacy.DB_PATH):
    os.remove(pharmacy.DB_PATH)
    for ext in ("-wal", "-shm"):
        if os.path.exists(pharmacy.DB_PATH + ext):
            os.remove(pharmacy.DB_PATH + ext)
pharmacy.init_db()

db = pharmacy.connect()
if db.execute("SELECT COUNT(*) FROM branches").fetchone()[0]:
    sys.exit("Database already has data. Run `python seed.py --reset` to start over.")

BRANCHES = [
    ("BLR01", "MedPlus Indiranagar", "100 Feet Rd, Indiranagar, Bengaluru", "29AAAAA0000A1Z5", "KA-BLR-20-1001"),
    ("BLR02", "MedPlus Koramangala", "80 Feet Rd, Koramangala, Bengaluru", "29AAAAA0000A1Z5", "KA-BLR-20-1002"),
    ("MYS01", "MedPlus Mysuru", "Sayyaji Rao Rd, Mysuru", "29AAAAA0000A1Z5", "KA-MYS-20-2001"),
]
SUPPLIERS = [
    ("Sri Lakshmi Pharma Distributors", "29BBBBB1111B1Z2", "KA-DL-4521", "080-41112222"),
    ("Karnataka Medico Agencies", "29CCCCC2222C1Z3", "KA-DL-7788", "080-23334444"),
]
# sku, name, generic, manufacturer, hsn, gst, schedule, unit, reorder_level, reorder_qty
# GST rates are examples: verify each product's HSN/rate against the current GST notification.
PRODUCTS = [
    ("P001", "Paracetamol 650mg", "Paracetamol", "Micro Labs", "3004", 5, "OTC", "strip", 40, 200),
    ("P002", "Azithromycin 500mg", "Azithromycin", "Cipla", "3004", 5, "H", "strip", 20, 100),
    ("P003", "Amoxicillin + Clavulanic 625", "Amoxicillin/Clavulanate", "Mankind", "3004", 5, "H", "strip", 20, 100),
    ("P004", "Metformin 500mg", "Metformin", "USV", "3004", 5, "H", "strip", 30, 150),
    ("P005", "Atorvastatin 10mg", "Atorvastatin", "Sun Pharma", "3004", 5, "H", "strip", 25, 100),
    ("P006", "Amlodipine 5mg", "Amlodipine", "Cipla", "3004", 5, "H", "strip", 25, 100),
    ("P007", "Pantoprazole 40mg", "Pantoprazole", "Alkem", "3004", 5, "H", "strip", 30, 150),
    ("P008", "Cetirizine 10mg", "Cetirizine", "Dr Reddy's", "3004", 5, "OTC", "strip", 30, 150),
    ("P009", "ORS Sachet", "Oral rehydration salts", "FDC", "3004", 5, "OTC", "sachet", 50, 300),
    ("P010", "Cough Syrup 100ml", "Dextromethorphan", "Cipla", "3004", 5, "OTC", "bottle", 15, 60),
    ("P011", "Alprazolam 0.25mg", "Alprazolam", "Sun Pharma", "3004", 5, "H1", "strip", 10, 30),
    ("P012", "Tramadol 50mg", "Tramadol", "Intas", "3004", 5, "H1", "strip", 10, 30),
    ("P013", "Clonazepam 0.5mg", "Clonazepam", "Abbott", "3004", 5, "H1", "strip", 10, 30),
    ("P014", "Codeine Phosphate Syrup", "Codeine", "Knoll", "3004", 5, "NDPS", "bottle", 5, 20),
    ("P015", "Insulin Glargine 100IU/ml", "Insulin glargine", "Sanofi", "3004", 5, "H", "vial", 8, 24),
    ("P016", "Omeprazole 20mg", "Omeprazole", "Dr Reddy's", "3004", 5, "H", "strip", 25, 100),
    ("P017", "Vitamin D3 60000 IU", "Cholecalciferol", "Mankind", "3004", 5, "OTC", "capsule pack", 20, 80),
    ("P018", "Multivitamin Tablets", "Multivitamin", "Himalaya", "2106", 18, "OTC", "strip", 20, 80),
    ("P019", "Digital Thermometer", "", "Omron", "9025", 18, "OTC", "piece", 5, 20),
    ("P020", "Glucometer Test Strips (50)", "", "Accu-Chek", "3822", 5, "OTC", "box", 8, 30),
    ("P021", "Surgical Mask (50)", "", "3M", "6307", 5, "OTC", "box", 10, 40),
    ("P022", "Betadine Ointment 20g", "Povidone iodine", "Win-Medicare", "3004", 5, "OTC", "tube", 10, 40),
    ("P023", "Ibuprofen 400mg", "Ibuprofen", "Cipla", "3004", 5, "OTC", "strip", 30, 150),
    ("P024", "Levothyroxine 50mcg", "Levothyroxine", "Abbott", "3004", 5, "H", "strip", 20, 80),
]
MRP = {"P001": 32, "P002": 118, "P003": 215, "P004": 28, "P005": 95, "P006": 42, "P007": 145, "P008": 24,
       "P009": 21, "P010": 98, "P011": 38, "P012": 62, "P013": 52, "P014": 135, "P015": 780, "P016": 54,
       "P017": 160, "P018": 180, "P019": 220, "P020": 950, "P021": 190, "P022": 115, "P023": 36, "P024": 140}


def months_from_now(n):
    return (date.today() + timedelta(days=30 * n)).isoformat()


with pharmacy.tx(db):
    for b in BRANCHES:
        db.execute("INSERT INTO branches (code, name, address, gstin, drug_license) VALUES (?,?,?,?,?)", b)
    for s in SUPPLIERS:
        db.execute("INSERT INTO suppliers (name, gstin, drug_license, phone) VALUES (?,?,?,?)", s)
    for p in PRODUCTS:
        db.execute("INSERT INTO products (sku, name, generic, manufacturer, hsn, gst_rate, schedule, unit,"
                   " reorder_level, reorder_qty) VALUES (?,?,?,?,?,?,?,?,?,?)", p)

pid = {r["sku"]: r["id"] for r in db.execute("SELECT id, sku FROM products")}
bid = {r["code"]: r["id"] for r in db.execute("SELECT id, code FROM branches")}


def add_batch(branch, sku, batch_no, expiry_months, qty, supplier=1):
    mrp = MRP[sku]
    db.execute("INSERT INTO batches (product_id, branch_id, batch_no, expiry_date, mrp, purchase_price, qty_on_hand,"
               " supplier_id, received_date) VALUES (?,?,?,?,?,?,?,?,?)",
               (pid[sku], bid[branch], batch_no, months_from_now(expiry_months), mrp, round(mrp * 0.72, 2),
                qty, supplier, date.today().isoformat()))
    b = db.execute("SELECT id FROM batches WHERE product_id=? AND branch_id=? AND batch_no=?",
                   (pid[sku], bid[branch], batch_no)).fetchone()
    db.execute("INSERT INTO stock_movements (ts, branch_id, product_id, batch_id, type, qty, ref, note)"
               " VALUES (?,?,?,?,'RECEIPT',?,?,?)", (pharmacy.now(), bid[branch], pid[sku], b["id"], qty,
                                                     "OPENING", "Opening stock"))


with pharmacy.tx(db):
    for sku, *_ in PRODUCTS:
        add_batch("BLR01", sku, f"{sku[1:]}A24", 14, 60 if sku not in ("P011", "P012", "P013", "P014") else 25)
        add_batch("BLR02", sku, f"{sku[1:]}B24", 10, 45 if sku not in ("P011", "P012", "P013", "P014") else 20)
        add_batch("MYS01", sku, f"{sku[1:]}C24", 12, 30 if sku not in ("P011", "P012", "P013", "P014") else 15)
    # demo alert situations
    add_batch("BLR01", "P002", "2A23NEAR", 2, 18)       # expires in ~60 days (sold first via FEFO)
    add_batch("BLR01", "P010", "10A23NEAR", 1, 12)      # ~30 days
    add_batch("BLR01", "P009", "9X22OLD", -1, 25)       # already expired
    add_batch("BLR02", "P015", "15B23OLD", -2, 4)       # expired insulin
    add_batch("MYS01", "P003", "3C23NEAR", 3, 22)
    # low stock at BLR01 so reorder suggestions show up
    db.execute("UPDATE batches SET qty_on_hand=6 WHERE branch_id=? AND product_id=?", (bid["BLR01"], pid["P008"]))
    db.execute("UPDATE batches SET qty_on_hand=3 WHERE branch_id=? AND product_id=?", (bid["BLR01"], pid["P015"]))
    # open purchase order for BLR01
    po = db.execute("INSERT INTO purchase_orders (po_no, branch_id, supplier_id, created_at, notes)"
                    " VALUES (?,?,?,?,?)", ("PO/BLR01/DEMO/00001", bid["BLR01"], 1, pharmacy.now(), "Demo PO")).lastrowid
    for sku, qty in (("P001", 200), ("P004", 150)):
        db.execute("INSERT INTO po_items (po_id, product_id, qty_ordered, rate) VALUES (?,?,?,?)",
                   (po, pid[sku], qty, round(MRP[sku] * 0.7, 2)))
db.close()

# a few sales through the real API so invoices, GST and register entries are genuine
client = pharmacy.app.test_client()
H = {"X-Actor": "Demo Pharmacist"}
client.post("/api/sales", headers=H, json={"branch_id": bid["BLR01"], "payment_mode": "upi", "items": [
    {"product_id": pid["P001"], "qty": 4}, {"product_id": pid["P008"], "qty": 2, "discount_pct": 5}]})
client.post("/api/sales", headers=H, json={
    "branch_id": bid["BLR01"], "customer_name": "Ravi Kumar", "doctor_name": "Dr. S. Rao",
    "doctor_reg_no": "KMC-45821", "items": [{"product_id": pid["P002"], "qty": 1}, {"product_id": pid["P007"], "qty": 2}]})
client.post("/api/sales", headers=H, json={
    "branch_id": bid["BLR01"], "customer_name": "Anita Sharma", "patient_address": "12, 4th Cross, Jayanagar, Bengaluru",
    "doctor_name": "Dr. M. Iyer", "doctor_reg_no": "KMC-30977", "prescription_no": "RX-2026-1187",
    "items": [{"product_id": pid["P011"], "qty": 1}]})
print("Seeded demo data. Start the app with:  python app.py")
