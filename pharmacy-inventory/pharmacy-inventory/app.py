"""Pharmacy Inventory Management System - multi-branch chain.

Flask + SQLite. Features: batch & expiry tracking (FEFO), purchases & suppliers
(PO / GRN), GST billing, inter-branch transfers, controlled-drug register.

Run:  python app.py        (http://localhost:5000)
Seed: python seed.py       (demo data)
"""
import calendar
import csv
import io
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from flask import Flask, Response, g, jsonify, request, send_from_directory

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("PHARMACY_DB", os.path.join(BASE, "pharmacy.db"))

SCHEDULES = ["OTC", "H", "H1", "X", "NDPS"]
RX_SCHEDULES = {"H", "H1", "X", "NDPS"}      # prescription needed at sale
CONTROLLED = {"H1", "X", "NDPS"}             # separate register entries

app = Flask(__name__, static_folder=os.path.join(BASE, "static"), static_url_path="/static")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counters (key TEXT PRIMARY KEY, value INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS branches (
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  address TEXT, gstin TEXT, drug_license TEXT, active INTEGER NOT NULL DEFAULT 1);

CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, generic TEXT,
  manufacturer TEXT, hsn TEXT, gst_rate REAL NOT NULL DEFAULT 5,
  schedule TEXT NOT NULL DEFAULT 'OTC', unit TEXT NOT NULL DEFAULT 'strip',
  reorder_level INTEGER NOT NULL DEFAULT 10, reorder_qty INTEGER NOT NULL DEFAULT 50,
  active INTEGER NOT NULL DEFAULT 1);

CREATE TABLE IF NOT EXISTS suppliers (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, gstin TEXT, drug_license TEXT,
  phone TEXT, address TEXT, active INTEGER NOT NULL DEFAULT 1);

CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL REFERENCES products(id),
  branch_id INTEGER NOT NULL REFERENCES branches(id), batch_no TEXT NOT NULL,
  expiry_date TEXT NOT NULL, mrp REAL NOT NULL, purchase_price REAL NOT NULL DEFAULT 0,
  qty_on_hand INTEGER NOT NULL DEFAULT 0 CHECK (qty_on_hand >= 0),
  supplier_id INTEGER REFERENCES suppliers(id), received_date TEXT,
  UNIQUE (product_id, branch_id, batch_no));
CREATE INDEX IF NOT EXISTS ix_batches_lookup ON batches(branch_id, product_id, expiry_date);

CREATE TABLE IF NOT EXISTS stock_movements (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, branch_id INTEGER NOT NULL,
  product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, type TEXT NOT NULL,
  qty INTEGER NOT NULL, ref TEXT, note TEXT, actor TEXT);

CREATE TABLE IF NOT EXISTS purchase_orders (
  id INTEGER PRIMARY KEY, po_no TEXT UNIQUE NOT NULL, branch_id INTEGER NOT NULL,
  supplier_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL, notes TEXT);
CREATE TABLE IF NOT EXISTS po_items (
  id INTEGER PRIMARY KEY, po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
  product_id INTEGER NOT NULL, qty_ordered INTEGER NOT NULL, rate REAL NOT NULL DEFAULT 0,
  qty_received INTEGER NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS grns (
  id INTEGER PRIMARY KEY, grn_no TEXT UNIQUE NOT NULL, po_id INTEGER NOT NULL,
  branch_id INTEGER NOT NULL, supplier_id INTEGER NOT NULL, supplier_invoice_no TEXT,
  received_at TEXT NOT NULL, taxable REAL NOT NULL DEFAULT 0, tax REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS grn_items (
  id INTEGER PRIMARY KEY, grn_id INTEGER NOT NULL REFERENCES grns(id),
  product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  purchase_price REAL NOT NULL, gst_rate REAL NOT NULL, taxable REAL NOT NULL, tax REAL NOT NULL);

CREATE TABLE IF NOT EXISTS sales (
  id INTEGER PRIMARY KEY, invoice_no TEXT UNIQUE NOT NULL, branch_id INTEGER NOT NULL,
  ts TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'completed', void_reason TEXT,
  customer_name TEXT, customer_phone TEXT, patient_address TEXT,
  doctor_name TEXT, doctor_reg_no TEXT, prescription_no TEXT,
  payment_mode TEXT NOT NULL DEFAULT 'cash', cashier TEXT,
  gross REAL NOT NULL, discount REAL NOT NULL, taxable REAL NOT NULL,
  cgst REAL NOT NULL, sgst REAL NOT NULL, round_off REAL NOT NULL, total REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sale_items (
  id INTEGER PRIMARY KEY, sale_id INTEGER NOT NULL REFERENCES sales(id),
  product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  mrp REAL NOT NULL, discount_pct REAL NOT NULL DEFAULT 0, gst_rate REAL NOT NULL,
  gross REAL NOT NULL, discount REAL NOT NULL, taxable REAL NOT NULL, tax REAL NOT NULL,
  line_total REAL NOT NULL);

CREATE TABLE IF NOT EXISTS transfers (
  id INTEGER PRIMARY KEY, transfer_no TEXT UNIQUE NOT NULL,
  from_branch_id INTEGER NOT NULL, to_branch_id INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_transit', created_at TEXT NOT NULL,
  received_at TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS transfer_items (
  id INTEGER PRIMARY KEY, transfer_id INTEGER NOT NULL REFERENCES transfers(id),
  product_id INTEGER NOT NULL, source_batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL,
  expiry_date TEXT NOT NULL, mrp REAL NOT NULL, purchase_price REAL NOT NULL, qty INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS controlled_register (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, branch_id INTEGER NOT NULL,
  product_id INTEGER NOT NULL, batch_id INTEGER NOT NULL, batch_no TEXT NOT NULL,
  entry_type TEXT NOT NULL, qty INTEGER NOT NULL, balance_after INTEGER NOT NULL, ref TEXT,
  patient_name TEXT, patient_address TEXT, doctor_name TEXT, doctor_reg_no TEXT,
  prescription_no TEXT, actor TEXT, note TEXT);
"""


# ----------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.message, self.status, self.extra = message, status, extra


@app.errorhandler(ApiError)
def _api_error(e):
    return jsonify({"error": e.message, **e.extra}), e.status


@app.errorhandler(sqlite3.IntegrityError)
def _integrity(e):
    return jsonify({"error": f"Database constraint failed: {e}"}), 409


def connect():
    db = sqlite3.connect(DB_PATH, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    return db


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def _close(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = connect()
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO settings VALUES ('near_expiry_days', '90')")
    db.close()


@contextmanager
def tx(db):
    """One write transaction; BEGIN IMMEDIATE serialises concurrent writers."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def d2(x):
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def today():
    return date.today().isoformat()


def now():
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def one(cur):
    r = cur.fetchone()
    return dict(r) if r else None


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("Request body must be a JSON object")
    return data


def need(data, *fields):
    missing = [f for f in fields if data.get(f) in (None, "")]
    if missing:
        raise ApiError("Missing required field(s): " + ", ".join(missing))


def to_int(v, name, minimum=None):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ApiError(f"{name} must be a whole number")
    if minimum is not None and n < minimum:
        raise ApiError(f"{name} must be at least {minimum}")
    return n


def to_num(v, name, minimum=0.0):
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise ApiError(f"{name} must be a number")
    if n < minimum:
        raise ApiError(f"{name} must be at least {minimum}")
    return n


def parse_expiry(v):
    """Accepts YYYY-MM (-> last day of month, as printed on packs) or YYYY-MM-DD."""
    s = str(v or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if not 1 <= mo <= 12:
            raise ApiError("Invalid expiry month")
        return date(y, mo, calendar.monthrange(y, mo)[1]).isoformat()
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise ApiError("Expiry must be YYYY-MM or YYYY-MM-DD")


def setting_int(db, key, default):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    try:
        return int(r["value"]) if r else default
    except ValueError:
        return default


def fiscal_year(d=None):
    d = d or date.today()
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[2:]}"


def next_number(db, prefix, scope=""):
    """Gap-free-ish document numbers; must be called inside tx()."""
    key = f"{prefix}/{scope}/{fiscal_year()}"
    db.execute("INSERT OR IGNORE INTO counters VALUES (?, 0)", (key,))
    db.execute("UPDATE counters SET value = value + 1 WHERE key=?", (key,))
    n = db.execute("SELECT value FROM counters WHERE key=?", (key,)).fetchone()["value"]
    return f"{prefix}/{scope}/{fiscal_year()}/{n:05d}" if scope else f"{prefix}/{fiscal_year()}/{n:05d}"


def actor():
    return (request.headers.get("X-Actor") or "").strip()[:80] or None


def branch_arg(required=True):
    v = request.args.get("branch_id")
    if not v:
        if required:
            raise ApiError("branch_id is required")
        return None
    return to_int(v, "branch_id", 1)


def get_branch(db, bid):
    b = one(db.execute("SELECT * FROM branches WHERE id=?", (bid,)))
    if not b:
        raise ApiError("Branch not found", 404)
    return b


def get_product(db, pid):
    p = one(db.execute("SELECT * FROM products WHERE id=?", (pid,)))
    if not p:
        raise ApiError(f"Product {pid} not found", 404)
    return p


# ------------------------------------------------------- stock primitives
def log_move(db, branch_id, product_id, batch_id, mtype, qty, ref=None, note=None):
    db.execute(
        "INSERT INTO stock_movements (ts, branch_id, product_id, batch_id, type, qty, ref, note, actor)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (now(), branch_id, product_id, batch_id, mtype, qty, ref, note, actor()))


def change_qty(db, batch_id, delta):
    """Atomically change a batch quantity; refuses to go negative."""
    cur = db.execute(
        "UPDATE batches SET qty_on_hand = qty_on_hand + ? WHERE id=? AND qty_on_hand + ? >= 0",
        (delta, batch_id, delta))
    if cur.rowcount != 1:
        raise ApiError("Insufficient stock in batch", 409, batch_id=batch_id)


def register_entry(db, product, batch, branch_id, entry_type, qty, ref=None, **who):
    """Controlled-drug register line (qty signed). No-op for non-controlled products."""
    if product["schedule"] not in CONTROLLED:
        return
    bal = db.execute(
        "SELECT COALESCE(SUM(qty_on_hand),0) s FROM batches WHERE branch_id=? AND product_id=?",
        (branch_id, product["id"])).fetchone()["s"]
    db.execute(
        "INSERT INTO controlled_register (ts, branch_id, product_id, batch_id, batch_no, entry_type, qty,"
        " balance_after, ref, patient_name, patient_address, doctor_name, doctor_reg_no, prescription_no,"
        " actor, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (now(), branch_id, product["id"], batch["id"], batch["batch_no"], entry_type, qty, bal, ref,
         who.get("patient_name"), who.get("patient_address"), who.get("doctor_name"),
         who.get("doctor_reg_no"), who.get("prescription_no"), actor(), who.get("note")))


def fefo_allocate(db, branch_id, product, qty):
    """Allocate qty across non-expired batches, earliest expiry first."""
    batches = rows(db.execute(
        "SELECT * FROM batches WHERE branch_id=? AND product_id=? AND qty_on_hand>0 AND expiry_date>=?"
        " ORDER BY expiry_date, id", (branch_id, product["id"], today())))
    available = sum(b["qty_on_hand"] for b in batches)
    if available < qty:
        raise ApiError(f"Insufficient non-expired stock for {product['name']}: "
                       f"requested {qty}, available {available}", 409,
                       product_id=product["id"], available=available)
    out, left = [], qty
    for b in batches:
        take = min(left, b["qty_on_hand"])
        out.append((b, take))
        left -= take
        if left == 0:
            break
    return out


def upsert_batch(db, product_id, branch_id, batch_no, expiry, mrp, price, qty, supplier_id=None):
    b = one(db.execute("SELECT * FROM batches WHERE product_id=? AND branch_id=? AND batch_no=?",
                       (product_id, branch_id, batch_no)))
    if b:
        if b["expiry_date"] != expiry:
            raise ApiError(f"Batch {batch_no} already exists with expiry {b['expiry_date']}", 409)
        change_qty(db, b["id"], qty)
        return b["id"]
    cur = db.execute(
        "INSERT INTO batches (product_id, branch_id, batch_no, expiry_date, mrp, purchase_price,"
        " qty_on_hand, supplier_id, received_date) VALUES (?,?,?,?,?,?,?,?,?)",
        (product_id, branch_id, batch_no, expiry, mrp, price, qty, supplier_id, today()))
    return cur.lastrowid


# ------------------------------------------------------------- static / meta
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/meta")
def meta():
    db = get_db()
    return jsonify({
        "branches": rows(db.execute("SELECT * FROM branches WHERE active=1 ORDER BY code")),
        "schedules": SCHEDULES, "rx_schedules": sorted(RX_SCHEDULES),
        "controlled_schedules": sorted(CONTROLLED),
        "near_expiry_days": setting_int(db, "near_expiry_days", 90), "today": today()})


@app.put("/api/settings")
def put_settings():
    d = body()
    db = get_db()
    if "near_expiry_days" in d:
        n = to_int(d["near_expiry_days"], "near_expiry_days", 1)
        db.execute("INSERT OR REPLACE INTO settings VALUES ('near_expiry_days', ?)", (str(n),))
    return jsonify({"near_expiry_days": setting_int(db, "near_expiry_days", 90)})


# ------------------------------------------------------------------ masters
@app.get("/api/branches")
def list_branches():
    return jsonify(rows(get_db().execute("SELECT * FROM branches ORDER BY code")))


@app.post("/api/branches")
def add_branch():
    d = body()
    need(d, "code", "name")
    db = get_db()
    cur = db.execute("INSERT INTO branches (code, name, address, gstin, drug_license) VALUES (?,?,?,?,?)",
                     (d["code"].strip().upper(), d["name"].strip(), d.get("address"), d.get("gstin"),
                      d.get("drug_license")))
    return jsonify(get_branch(db, cur.lastrowid)), 201


def product_fields(d, partial=False):
    out = {}
    if not partial:
        need(d, "sku", "name")
    if "sku" in d:
        out["sku"] = str(d["sku"]).strip()
    for k in ("name", "generic", "manufacturer", "hsn", "unit"):
        if k in d:
            out[k] = (str(d[k]).strip() if d[k] is not None else None)
    if "gst_rate" in d:
        r = to_num(d["gst_rate"], "gst_rate")
        if r > 40:
            raise ApiError("gst_rate looks wrong (max 40)")
        out["gst_rate"] = r
    if "schedule" in d:
        if d["schedule"] not in SCHEDULES:
            raise ApiError("schedule must be one of " + ", ".join(SCHEDULES))
        out["schedule"] = d["schedule"]
    for k in ("reorder_level", "reorder_qty"):
        if k in d:
            out[k] = to_int(d[k], k, 0)
    if "active" in d:
        out["active"] = 1 if d["active"] else 0
    return out


@app.get("/api/products")
def list_products():
    q = (request.args.get("q") or "").strip()
    sql, args = "SELECT * FROM products WHERE active=1", []
    if q:
        sql += " AND (name LIKE ? OR generic LIKE ? OR sku LIKE ?)"
        args += [f"%{q}%"] * 3
    return jsonify(rows(get_db().execute(sql + " ORDER BY name LIMIT 500", args)))


@app.post("/api/products")
def add_product():
    f = product_fields(body())
    db = get_db()
    cols = ", ".join(f)
    cur = db.execute(f"INSERT INTO products ({cols}) VALUES ({', '.join('?' * len(f))})", list(f.values()))
    return jsonify(get_product(db, cur.lastrowid)), 201


@app.put("/api/products/<int:pid>")
def edit_product(pid):
    f = product_fields(body(), partial=True)
    db = get_db()
    get_product(db, pid)
    if f:
        db.execute(f"UPDATE products SET {', '.join(k + '=?' for k in f)} WHERE id=?", [*f.values(), pid])
    return jsonify(get_product(db, pid))


@app.get("/api/suppliers")
def list_suppliers():
    return jsonify(rows(get_db().execute("SELECT * FROM suppliers WHERE active=1 ORDER BY name")))


@app.post("/api/suppliers")
def add_supplier():
    d = body()
    need(d, "name")
    db = get_db()
    cur = db.execute("INSERT INTO suppliers (name, gstin, drug_license, phone, address) VALUES (?,?,?,?,?)",
                     (d["name"].strip(), d.get("gstin"), d.get("drug_license"), d.get("phone"), d.get("address")))
    return jsonify(one(db.execute("SELECT * FROM suppliers WHERE id=?", (cur.lastrowid,)))), 201


# -------------------------------------------------------------------- stock
@app.get("/api/stock")
def stock():
    db = get_db()
    bid = branch_arg()
    q = (request.args.get("q") or "").strip()
    near = setting_int(db, "near_expiry_days", 90)
    limit = (date.today() + timedelta(days=near)).isoformat()
    sql = ("SELECT p.*, COALESCE(SUM(CASE WHEN b.expiry_date>=:t THEN b.qty_on_hand END),0) qty_valid,"
           " COALESCE(SUM(CASE WHEN b.expiry_date<:t THEN b.qty_on_hand END),0) qty_expired,"
           " COALESCE(SUM(CASE WHEN b.expiry_date>=:t AND b.expiry_date<=:l THEN b.qty_on_hand END),0) qty_near_expiry"
           " FROM products p LEFT JOIN batches b ON b.product_id=p.id AND b.branch_id=:b"
           " WHERE p.active=1")
    args = {"t": today(), "l": limit, "b": bid}
    if q:
        sql += " AND (p.name LIKE :q OR p.generic LIKE :q OR p.sku LIKE :q)"
        args["q"] = f"%{q}%"
    items = rows(db.execute(sql + " GROUP BY p.id ORDER BY p.name LIMIT 500", args))
    by_prod = {}
    for b in rows(db.execute("SELECT * FROM batches WHERE branch_id=? AND qty_on_hand>0 ORDER BY expiry_date",
                             (bid,))):
        by_prod.setdefault(b["product_id"], []).append(b)
    for it in items:
        it["batches"] = by_prod.get(it["id"], [])
        it["low"] = it["qty_valid"] <= it["reorder_level"]
    return jsonify(items)


@app.get("/api/batches")
def batches():
    db = get_db()
    bid = branch_arg()
    sql = ("SELECT b.*, p.name product_name, p.schedule FROM batches b JOIN products p ON p.id=b.product_id"
           " WHERE b.branch_id=?")
    args = [bid]
    if request.args.get("product_id"):
        sql += " AND b.product_id=?"
        args.append(to_int(request.args["product_id"], "product_id", 1))
    if request.args.get("in_stock", "1") == "1":
        sql += " AND b.qty_on_hand>0"
    return jsonify(rows(db.execute(sql + " ORDER BY p.name, b.expiry_date", args)))


@app.get("/api/alerts")
def alerts():
    db = get_db()
    bid = branch_arg()
    near = setting_int(db, "near_expiry_days", 90)
    limit = (date.today() + timedelta(days=near)).isoformat()
    base = ("SELECT b.*, p.name product_name, p.schedule, p.sku FROM batches b JOIN products p ON p.id=b.product_id"
            " WHERE b.branch_id=? AND b.qty_on_hand>0 AND ")
    expired = rows(db.execute(base + "b.expiry_date<? ORDER BY b.expiry_date", (bid, today())))
    near_exp = rows(db.execute(base + "b.expiry_date>=? AND b.expiry_date<=? ORDER BY b.expiry_date",
                               (bid, today(), limit)))
    for r in expired:
        r["days_left"] = (date.fromisoformat(r["expiry_date"]) - date.today()).days
    for r in near_exp:
        r["days_left"] = (date.fromisoformat(r["expiry_date"]) - date.today()).days
    return jsonify({"near_expiry_days": near, "expired": expired, "near_expiry": near_exp,
                    "low_stock": low_stock(db, bid)})


def low_stock(db, bid):
    items = rows(db.execute(
        "SELECT p.id product_id, p.sku, p.name product_name, p.reorder_level, p.reorder_qty,"
        " COALESCE(SUM(CASE WHEN b.expiry_date>=? THEN b.qty_on_hand END),0) qty_valid"
        " FROM products p LEFT JOIN batches b ON b.product_id=p.id AND b.branch_id=?"
        " WHERE p.active=1 GROUP BY p.id HAVING qty_valid <= p.reorder_level ORDER BY p.name",
        (today(), bid)))
    on_order = {r["product_id"]: r["q"] for r in db.execute(
        "SELECT i.product_id, SUM(i.qty_ordered - i.qty_received) q FROM po_items i"
        " JOIN purchase_orders o ON o.id=i.po_id WHERE o.branch_id=? AND o.status IN ('open','partial')"
        " GROUP BY i.product_id", (bid,))}
    elsewhere = {}
    for r in db.execute(
            "SELECT b.product_id, br.id branch_id, br.code, SUM(b.qty_on_hand) q FROM batches b"
            " JOIN branches br ON br.id=b.branch_id WHERE b.branch_id<>? AND b.expiry_date>=?"
            " AND b.qty_on_hand>0 GROUP BY b.product_id, br.id", (bid, today())):
        elsewhere.setdefault(r["product_id"], []).append(
            {"branch_id": r["branch_id"], "code": r["code"], "qty": r["q"]})
    for it in items:
        it["on_order"] = on_order.get(it["product_id"], 0)
        it["available_elsewhere"] = elsewhere.get(it["product_id"], [])
        it["suggested_qty"] = max(it["reorder_qty"], it["reorder_level"] * 2 - it["qty_valid"] - it["on_order"])
    return items


@app.get("/api/reorder-suggestions")
def reorder():
    """Low-stock items not already covered by open purchase orders."""
    db = get_db()
    return jsonify([i for i in low_stock(db, branch_arg())
                    if i["qty_valid"] + i["on_order"] <= i["reorder_level"]])


@app.post("/api/batches/<int:batch_id>/adjust")
def adjust(batch_id):
    d = body()
    need(d, "delta", "reason")
    delta = to_int(d["delta"], "delta")
    if delta == 0:
        raise ApiError("delta must not be zero")
    db = get_db()
    with tx(db):
        b = one(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)))
        if not b:
            raise ApiError("Batch not found", 404)
        p = get_product(db, b["product_id"])
        change_qty(db, batch_id, delta)
        log_move(db, b["branch_id"], p["id"], batch_id, "ADJUST", delta, note=d["reason"])
        register_entry(db, p, b, b["branch_id"], "ADJUST", delta, note=d["reason"])
    return jsonify(one(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,))))


@app.post("/api/batches/<int:batch_id>/writeoff")
def writeoff(batch_id):
    """Remove an expired/damaged batch from stock (logged; destruction for controlled drugs)."""
    d = body()
    need(d, "reason")
    db = get_db()
    with tx(db):
        b = one(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)))
        if not b:
            raise ApiError("Batch not found", 404)
        if b["qty_on_hand"] == 0:
            raise ApiError("Batch has no stock to write off", 409)
        p = get_product(db, b["product_id"])
        qty = b["qty_on_hand"]
        change_qty(db, batch_id, -qty)
        log_move(db, b["branch_id"], p["id"], batch_id, "WRITEOFF", -qty, note=d["reason"])
        register_entry(db, p, b, b["branch_id"], "DESTROY", -qty, note=d["reason"])
    return jsonify({"written_off": qty, "batch_id": batch_id})


# -------------------------------------------------------------------- sales
RX_NOTE = "Schedule {s} drug '{n}' needs "


def validate_prescription(products, d):
    scheds = {p["schedule"] for p in products}
    if scheds & RX_SCHEDULES:
        for f, label in (("customer_name", "patient name"), ("doctor_name", "prescriber name"),
                         ("doctor_reg_no", "prescriber registration number")):
            if not str(d.get(f) or "").strip():
                raise ApiError(f"Prescription drug in bill: {label} is required", 422, field=f)
    if scheds & CONTROLLED:
        for f, label in (("patient_address", "patient address"), ("prescription_no", "prescription number")):
            if not str(d.get(f) or "").strip():
                raise ApiError(f"Controlled drug (Schedule H1/X/NDPS) in bill: {label} is required", 422, field=f)


@app.post("/api/sales")
def create_sale():
    d = body()
    need(d, "branch_id", "items")
    if not isinstance(d["items"], list) or not d["items"]:
        raise ApiError("items must be a non-empty list")
    db = get_db()
    bid = to_int(d["branch_id"], "branch_id", 1)
    get_branch(db, bid)
    if d.get("payment_mode", "cash") not in ("cash", "card", "upi", "credit"):
        raise ApiError("payment_mode must be cash, card, upi or credit")
    with tx(db):
        lines, products = [], {}
        for it in d["items"]:
            need(it, "product_id", "qty")
            pid, qty = to_int(it["product_id"], "product_id", 1), to_int(it["qty"], "qty", 1)
            disc = to_num(it.get("discount_pct", 0), "discount_pct")
            if disc > 100:
                raise ApiError("discount_pct cannot exceed 100")
            p = products.setdefault(pid, get_product(db, pid))
            if it.get("batch_id"):
                b = one(db.execute("SELECT * FROM batches WHERE id=? AND branch_id=? AND product_id=?",
                                   (it["batch_id"], bid, pid)))
                if not b:
                    raise ApiError("Batch not found for this product/branch", 404)
                if b["expiry_date"] < today():
                    raise ApiError(f"Batch {b['batch_no']} is expired and cannot be sold", 409)
                if b["qty_on_hand"] < qty:
                    raise ApiError(f"Batch {b['batch_no']} has only {b['qty_on_hand']} in stock", 409)
                alloc = [(b, qty)]
            else:
                alloc = fefo_allocate(db, bid, p, qty)
            for b, take in alloc:
                lines.append((p, b, take, disc))
        # a product listed on several lines must still be covered by stock in total
        need_by_batch = {}
        for _, b, take, _ in lines:
            need_by_batch[b["id"]] = need_by_batch.get(b["id"], 0) + take
        for b_id, total in need_by_batch.items():
            cur = db.execute("SELECT qty_on_hand FROM batches WHERE id=?", (b_id,)).fetchone()
            if cur["qty_on_hand"] < total:
                raise ApiError("Insufficient stock for the combined quantities on this bill", 409, batch_id=b_id)
        validate_prescription(list(products.values()), d)

        inv = next_number(db, "INV", get_branch(db, bid)["code"])
        tot = dict(gross=Decimal(0), discount=Decimal(0), taxable=Decimal(0), tax=Decimal(0), net=Decimal(0))
        calc = []
        for p, b, take, disc in lines:
            gross = Decimal(str(b["mrp"])) * take
            dsc = (gross * Decimal(str(disc)) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
            net = gross - dsc                           # MRP is GST-inclusive in India
            rate = Decimal(str(p["gst_rate"]))
            taxable = (net / (1 + rate / 100)).quantize(Decimal("0.01"), ROUND_HALF_UP)
            tax = net - taxable
            calc.append((p, b, take, disc, gross, dsc, taxable, tax, net))
            for k, v in (("gross", gross), ("discount", dsc), ("taxable", taxable), ("tax", tax), ("net", net)):
                tot[k] += v
        total = tot["net"].quantize(Decimal("1"), ROUND_HALF_UP)
        round_off = total - tot["net"]
        cgst = (tot["tax"] / 2).quantize(Decimal("0.01"), ROUND_HALF_UP)
        sgst = tot["tax"] - cgst
        cur = db.execute(
            "INSERT INTO sales (invoice_no, branch_id, ts, customer_name, customer_phone, patient_address,"
            " doctor_name, doctor_reg_no, prescription_no, payment_mode, cashier, gross, discount, taxable,"
            " cgst, sgst, round_off, total) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (inv, bid, now(), d.get("customer_name"), d.get("customer_phone"), d.get("patient_address"),
             d.get("doctor_name"), d.get("doctor_reg_no"), d.get("prescription_no"),
             d.get("payment_mode", "cash"), actor(), d2(tot["gross"]), d2(tot["discount"]), d2(tot["taxable"]),
             d2(cgst), d2(sgst), d2(round_off), d2(total)))
        sale_id = cur.lastrowid
        who = dict(patient_name=d.get("customer_name"), patient_address=d.get("patient_address"),
                   doctor_name=d.get("doctor_name"), doctor_reg_no=d.get("doctor_reg_no"),
                   prescription_no=d.get("prescription_no"))
        for p, b, take, disc, gross, dsc, taxable, tax, net in calc:
            db.execute(
                "INSERT INTO sale_items (sale_id, product_id, batch_id, qty, mrp, discount_pct, gst_rate, gross,"
                " discount, taxable, tax, line_total) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (sale_id, p["id"], b["id"], take, b["mrp"], disc, p["gst_rate"], d2(gross), d2(dsc),
                 d2(taxable), d2(tax), d2(net)))
            change_qty(db, b["id"], -take)
            log_move(db, bid, p["id"], b["id"], "SALE", -take, ref=inv)
            register_entry(db, p, b, bid, "SALE", -take, ref=inv, **who)
    return jsonify(sale_detail(db, sale_id)), 201


def sale_detail(db, sale_id):
    s = one(db.execute("SELECT s.*, b.code branch_code, b.name branch_name, b.gstin branch_gstin,"
                       " b.address branch_address FROM sales s JOIN branches b ON b.id=s.branch_id WHERE s.id=?",
                       (sale_id,)))
    if not s:
        raise ApiError("Sale not found", 404)
    s["items"] = rows(db.execute(
        "SELECT i.*, p.name product_name, p.hsn, p.schedule, b.batch_no, b.expiry_date FROM sale_items i"
        " JOIN products p ON p.id=i.product_id JOIN batches b ON b.id=i.batch_id WHERE i.sale_id=? ORDER BY i.id",
        (sale_id,)))
    return s


@app.get("/api/sales")
def list_sales():
    db = get_db()
    sql, args = ("SELECT id, invoice_no, ts, status, customer_name, payment_mode, total FROM sales"
                 " WHERE branch_id=?"), [branch_arg()]
    if request.args.get("from"):
        sql += " AND date(ts)>=?"
        args.append(request.args["from"])
    if request.args.get("to"):
        sql += " AND date(ts)<=?"
        args.append(request.args["to"])
    return jsonify(rows(db.execute(sql + " ORDER BY id DESC LIMIT 300", args)))


@app.get("/api/sales/<int:sale_id>")
def get_sale(sale_id):
    return jsonify(sale_detail(get_db(), sale_id))


@app.post("/api/sales/<int:sale_id>/void")
def void_sale(sale_id):
    d = body()
    need(d, "reason")
    db = get_db()
    with tx(db):
        s = one(db.execute("SELECT * FROM sales WHERE id=?", (sale_id,)))
        if not s:
            raise ApiError("Sale not found", 404)
        if s["status"] == "void":
            raise ApiError("Sale is already void", 409)
        for it in rows(db.execute("SELECT * FROM sale_items WHERE sale_id=?", (sale_id,))):
            b = one(db.execute("SELECT * FROM batches WHERE id=?", (it["batch_id"],)))
            p = get_product(db, it["product_id"])
            change_qty(db, b["id"], it["qty"])
            log_move(db, s["branch_id"], p["id"], b["id"], "SALE_VOID", it["qty"], ref=s["invoice_no"],
                     note=d["reason"])
            register_entry(db, p, b, s["branch_id"], "RETURN", it["qty"], ref=s["invoice_no"],
                           patient_name=s["customer_name"], patient_address=s["patient_address"],
                           doctor_name=s["doctor_name"], doctor_reg_no=s["doctor_reg_no"],
                           prescription_no=s["prescription_no"], note="Void: " + d["reason"])
        db.execute("UPDATE sales SET status='void', void_reason=? WHERE id=?", (d["reason"], sale_id))
    return jsonify(sale_detail(db, sale_id))


# ---------------------------------------------------------------- purchasing
def po_detail(db, po_id):
    po = one(db.execute(
        "SELECT o.*, s.name supplier_name, b.code branch_code FROM purchase_orders o"
        " JOIN suppliers s ON s.id=o.supplier_id JOIN branches b ON b.id=o.branch_id WHERE o.id=?", (po_id,)))
    if not po:
        raise ApiError("Purchase order not found", 404)
    po["items"] = rows(db.execute(
        "SELECT i.*, p.name product_name, p.sku, p.gst_rate, p.schedule FROM po_items i"
        " JOIN products p ON p.id=i.product_id WHERE i.po_id=? ORDER BY i.id", (po_id,)))
    return po


@app.get("/api/purchase-orders")
def list_pos():
    db = get_db()
    sql, args = ("SELECT o.id, o.po_no, o.status, o.created_at, s.name supplier_name,"
                 " (SELECT SUM(qty_ordered) FROM po_items WHERE po_id=o.id) qty_ordered,"
                 " (SELECT SUM(qty_received) FROM po_items WHERE po_id=o.id) qty_received"
                 " FROM purchase_orders o JOIN suppliers s ON s.id=o.supplier_id WHERE o.branch_id=?"), [branch_arg()]
    if request.args.get("status"):
        sql += " AND o.status=?"
        args.append(request.args["status"])
    return jsonify(rows(db.execute(sql + " ORDER BY o.id DESC LIMIT 200", args)))


@app.get("/api/purchase-orders/<int:po_id>")
def get_po(po_id):
    return jsonify(po_detail(get_db(), po_id))


@app.post("/api/purchase-orders")
def create_po():
    d = body()
    need(d, "branch_id", "supplier_id", "items")
    if not isinstance(d["items"], list) or not d["items"]:
        raise ApiError("items must be a non-empty list")
    db = get_db()
    bid = to_int(d["branch_id"], "branch_id", 1)
    br = get_branch(db, bid)
    if not db.execute("SELECT 1 FROM suppliers WHERE id=?", (d["supplier_id"],)).fetchone():
        raise ApiError("Supplier not found", 404)
    with tx(db):
        po_no = next_number(db, "PO", br["code"])
        cur = db.execute("INSERT INTO purchase_orders (po_no, branch_id, supplier_id, created_at, notes)"
                         " VALUES (?,?,?,?,?)", (po_no, bid, d["supplier_id"], now(), d.get("notes")))
        for it in d["items"]:
            need(it, "product_id", "qty")
            get_product(db, to_int(it["product_id"], "product_id", 1))
            db.execute("INSERT INTO po_items (po_id, product_id, qty_ordered, rate) VALUES (?,?,?,?)",
                       (cur.lastrowid, it["product_id"], to_int(it["qty"], "qty", 1),
                        to_num(it.get("rate", 0), "rate")))
    return jsonify(po_detail(db, cur.lastrowid)), 201


@app.post("/api/purchase-orders/<int:po_id>/receive")
def receive_po(po_id):
    """Goods receipt: items = [{po_item_id, qty, batch_no, expiry_date, mrp, purchase_price}]."""
    d = body()
    need(d, "items")
    if not isinstance(d["items"], list) or not d["items"]:
        raise ApiError("items must be a non-empty list")
    db = get_db()
    with tx(db):
        po = one(db.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)))
        if not po:
            raise ApiError("Purchase order not found", 404)
        if po["status"] not in ("open", "partial"):
            raise ApiError(f"Purchase order is {po['status']}; cannot receive", 409)
        grn_no = next_number(db, "GRN", get_branch(db, po["branch_id"])["code"])
        cur = db.execute("INSERT INTO grns (grn_no, po_id, branch_id, supplier_id, supplier_invoice_no, received_at)"
                         " VALUES (?,?,?,?,?,?)", (grn_no, po_id, po["branch_id"], po["supplier_id"],
                                                   d.get("supplier_invoice_no"), now()))
        grn_id, sum_tax, sum_taxable = cur.lastrowid, Decimal(0), Decimal(0)
        for it in d["items"]:
            need(it, "po_item_id", "qty", "batch_no", "expiry_date", "mrp")
            pi = one(db.execute("SELECT * FROM po_items WHERE id=? AND po_id=?", (it["po_item_id"], po_id)))
            if not pi:
                raise ApiError(f"po_item_id {it['po_item_id']} is not on this purchase order", 404)
            qty = to_int(it["qty"], "qty", 1)
            if pi["qty_received"] + qty > pi["qty_ordered"]:
                raise ApiError(f"Receiving {qty} exceeds the outstanding {pi['qty_ordered'] - pi['qty_received']}",
                               409, po_item_id=pi["id"])
            expiry = parse_expiry(it["expiry_date"])
            if expiry < today():
                raise ApiError(f"Batch {it['batch_no']} is already expired ({expiry}); reject it at the dock", 422)
            mrp = to_num(it["mrp"], "mrp")
            price = to_num(it.get("purchase_price", pi["rate"]), "purchase_price")
            p = get_product(db, pi["product_id"])
            batch_no = str(it["batch_no"]).strip()
            batch_id = upsert_batch(db, p["id"], po["branch_id"], batch_no, expiry, mrp, price, qty, po["supplier_id"])
            b = one(db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)))
            taxable = (Decimal(str(price)) * qty).quantize(Decimal("0.01"), ROUND_HALF_UP)
            tax = (taxable * Decimal(str(p["gst_rate"])) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
            sum_taxable += taxable
            sum_tax += tax
            db.execute("INSERT INTO grn_items (grn_id, product_id, batch_id, qty, purchase_price, gst_rate, taxable, tax)"
                       " VALUES (?,?,?,?,?,?,?,?)", (grn_id, p["id"], batch_id, qty, price, p["gst_rate"],
                                                    d2(taxable), d2(tax)))
            db.execute("UPDATE po_items SET qty_received = qty_received + ? WHERE id=?", (qty, pi["id"]))
            log_move(db, po["branch_id"], p["id"], batch_id, "RECEIPT", qty, ref=grn_no)
            sup = one(db.execute("SELECT name FROM suppliers WHERE id=?", (po["supplier_id"],)))
            register_entry(db, p, b, po["branch_id"], "RECEIPT", qty, ref=grn_no,
                           note=f"From {sup['name']} inv {d.get('supplier_invoice_no') or '-'}")
        db.execute("UPDATE grns SET taxable=?, tax=? WHERE id=?", (d2(sum_taxable), d2(sum_tax), grn_id))
        left = db.execute("SELECT COUNT(*) c FROM po_items WHERE po_id=? AND qty_received<qty_ordered",
                          (po_id,)).fetchone()["c"]
        db.execute("UPDATE purchase_orders SET status=? WHERE id=?", ("partial" if left else "received", po_id))
    return jsonify({"grn_no": grn_no, "purchase_order": po_detail(db, po_id)}), 201


@app.post("/api/purchase-orders/<int:po_id>/cancel")
def cancel_po(po_id):
    db = get_db()
    with tx(db):
        po = one(db.execute("SELECT * FROM purchase_orders WHERE id=?", (po_id,)))
        if not po:
            raise ApiError("Purchase order not found", 404)
        if po["status"] != "open":
            raise ApiError("Only purchase orders with nothing received can be cancelled", 409)
        db.execute("UPDATE purchase_orders SET status='cancelled' WHERE id=?", (po_id,))
    return jsonify(po_detail(db, po_id))


# ---------------------------------------------------------------- transfers
def transfer_detail(db, tid):
    t = one(db.execute(
        "SELECT t.*, f.code from_code, f.name from_name, r.code to_code, r.name to_name FROM transfers t"
        " JOIN branches f ON f.id=t.from_branch_id JOIN branches r ON r.id=t.to_branch_id WHERE t.id=?", (tid,)))
    if not t:
        raise ApiError("Transfer not found", 404)
    t["items"] = rows(db.execute(
        "SELECT i.*, p.name product_name FROM transfer_items i JOIN products p ON p.id=i.product_id"
        " WHERE i.transfer_id=? ORDER BY i.id", (tid,)))
    return t


@app.get("/api/transfers")
def list_transfers():
    bid = branch_arg()
    return jsonify(rows(get_db().execute(
        "SELECT t.id, t.transfer_no, t.status, t.created_at, t.received_at, f.code from_code, r.code to_code,"
        " t.from_branch_id, t.to_branch_id,"
        " (SELECT SUM(qty) FROM transfer_items WHERE transfer_id=t.id) qty FROM transfers t"
        " JOIN branches f ON f.id=t.from_branch_id JOIN branches r ON r.id=t.to_branch_id"
        " WHERE t.from_branch_id=? OR t.to_branch_id=? ORDER BY t.id DESC LIMIT 200", (bid, bid))))


@app.get("/api/transfers/<int:tid>")
def get_transfer(tid):
    return jsonify(transfer_detail(get_db(), tid))


@app.post("/api/transfers")
def create_transfer():
    d = body()
    need(d, "from_branch_id", "to_branch_id", "items")
    fb, tb = to_int(d["from_branch_id"], "from_branch_id", 1), to_int(d["to_branch_id"], "to_branch_id", 1)
    if fb == tb:
        raise ApiError("Source and destination branch must differ")
    if not isinstance(d["items"], list) or not d["items"]:
        raise ApiError("items must be a non-empty list")
    db = get_db()
    src, dst = get_branch(db, fb), get_branch(db, tb)
    with tx(db):
        no = next_number(db, "TRF", src["code"])
        tid = db.execute("INSERT INTO transfers (transfer_no, from_branch_id, to_branch_id, created_at, notes)"
                         " VALUES (?,?,?,?,?)", (no, fb, tb, now(), d.get("notes"))).lastrowid
        for it in d["items"]:
            need(it, "product_id", "qty")
            p = get_product(db, to_int(it["product_id"], "product_id", 1))
            qty = to_int(it["qty"], "qty", 1)
            for b, take in fefo_allocate(db, fb, p, qty):
                change_qty(db, b["id"], -take)
                db.execute("INSERT INTO transfer_items (transfer_id, product_id, source_batch_id, batch_no, expiry_date,"
                           " mrp, purchase_price, qty) VALUES (?,?,?,?,?,?,?,?)",
                           (tid, p["id"], b["id"], b["batch_no"], b["expiry_date"], b["mrp"], b["purchase_price"], take))
                log_move(db, fb, p["id"], b["id"], "TRANSFER_OUT", -take, ref=no, note=f"to {dst['code']}")
                register_entry(db, p, b, fb, "TRANSFER_OUT", -take, ref=no, note=f"to {dst['code']}")
    return jsonify(transfer_detail(db, tid)), 201


@app.post("/api/transfers/<int:tid>/receive")
def receive_transfer(tid):
    db = get_db()
    with tx(db):
        t = one(db.execute("SELECT * FROM transfers WHERE id=?", (tid,)))
        if not t:
            raise ApiError("Transfer not found", 404)
        if t["status"] != "in_transit":
            raise ApiError(f"Transfer is {t['status']}", 409)
        src = get_branch(db, t["from_branch_id"])
        for it in rows(db.execute("SELECT * FROM transfer_items WHERE transfer_id=?", (tid,))):
            p = get_product(db, it["product_id"])
            bid = upsert_batch(db, p["id"], t["to_branch_id"], it["batch_no"], it["expiry_date"], it["mrp"],
                               it["purchase_price"], it["qty"])
            b = one(db.execute("SELECT * FROM batches WHERE id=?", (bid,)))
            log_move(db, t["to_branch_id"], p["id"], bid, "TRANSFER_IN", it["qty"], ref=t["transfer_no"],
                     note=f"from {src['code']}")
            register_entry(db, p, b, t["to_branch_id"], "TRANSFER_IN", it["qty"], ref=t["transfer_no"],
                           note=f"from {src['code']}")
        db.execute("UPDATE transfers SET status='received', received_at=? WHERE id=?", (now(), tid))
    return jsonify(transfer_detail(db, tid))


@app.post("/api/transfers/<int:tid>/cancel")
def cancel_transfer(tid):
    db = get_db()
    with tx(db):
        t = one(db.execute("SELECT * FROM transfers WHERE id=?", (tid,)))
        if not t:
            raise ApiError("Transfer not found", 404)
        if t["status"] != "in_transit":
            raise ApiError(f"Transfer is {t['status']}", 409)
        for it in rows(db.execute("SELECT * FROM transfer_items WHERE transfer_id=?", (tid,))):
            p = get_product(db, it["product_id"])
            b = one(db.execute("SELECT * FROM batches WHERE id=?", (it["source_batch_id"],)))
            change_qty(db, b["id"], it["qty"])
            log_move(db, t["from_branch_id"], p["id"], b["id"], "TRANSFER_CANCEL", it["qty"], ref=t["transfer_no"])
            register_entry(db, p, b, t["from_branch_id"], "TRANSFER_IN", it["qty"], ref=t["transfer_no"],
                           note="Transfer cancelled, stock returned")
        db.execute("UPDATE transfers SET status='cancelled' WHERE id=?", (tid,))
    return jsonify(transfer_detail(db, tid))


# --------------------------------------------------------- controlled register
@app.get("/api/controlled-register")
def controlled_register():
    db = get_db()
    sql = ("SELECT r.*, p.name product_name, p.schedule FROM controlled_register r"
           " JOIN products p ON p.id=r.product_id WHERE r.branch_id=?")
    args = [branch_arg()]
    for key, col in (("product_id", "r.product_id"),):
        if request.args.get(key):
            sql += f" AND {col}=?"
            args.append(to_int(request.args[key], key, 1))
    if request.args.get("from"):
        sql += " AND date(r.ts)>=?"
        args.append(request.args["from"])
    if request.args.get("to"):
        sql += " AND date(r.ts)<=?"
        args.append(request.args["to"])
    data = rows(db.execute(sql + " ORDER BY r.id DESC LIMIT 2000", args))
    if request.args.get("format") == "csv":
        cols = ["ts", "product_name", "schedule", "batch_no", "entry_type", "qty", "balance_after", "ref",
                "patient_name", "patient_address", "doctor_name", "doctor_reg_no", "prescription_no", "actor", "note"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for r in reversed(data):
            w.writerow([r[c] for c in cols])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=controlled_register.csv"})
    return jsonify(data)


# ------------------------------------------------------------------ reports
def date_range():
    return (request.args.get("from") or "0000-01-01"), (request.args.get("to") or "9999-12-31")


@app.get("/api/reports/sales-summary")
def sales_summary():
    db = get_db()
    f, t = date_range()
    r = rows(db.execute(
        "SELECT date(ts) day, COUNT(*) invoices, ROUND(SUM(gross),2) gross, ROUND(SUM(discount),2) discount,"
        " ROUND(SUM(taxable),2) taxable, ROUND(SUM(cgst+sgst),2) tax, ROUND(SUM(total),2) total FROM sales"
        " WHERE branch_id=? AND status='completed' AND date(ts)>=? AND date(ts)<=? GROUP BY date(ts)"
        " ORDER BY day DESC", (branch_arg(), f, t)))
    top = rows(db.execute(
        "SELECT p.name product_name, SUM(i.qty) qty, ROUND(SUM(i.line_total),2) revenue FROM sale_items i"
        " JOIN sales s ON s.id=i.sale_id JOIN products p ON p.id=i.product_id WHERE s.branch_id=?"
        " AND s.status='completed' AND date(s.ts)>=? AND date(s.ts)<=? GROUP BY p.id ORDER BY revenue DESC LIMIT 10",
        (branch_arg(), f, t)))
    return jsonify({"days": r, "top_products": top})


@app.get("/api/reports/gst-summary")
def gst_summary():
    """Output tax (sales) vs input tax (purchases) by GST rate. Indicative only."""
    db = get_db()
    bid, (f, t) = branch_arg(), date_range()
    out = rows(db.execute(
        "SELECT i.gst_rate, ROUND(SUM(i.taxable),2) taxable, ROUND(SUM(i.tax),2) tax FROM sale_items i"
        " JOIN sales s ON s.id=i.sale_id WHERE s.branch_id=? AND s.status='completed'"
        " AND date(s.ts)>=? AND date(s.ts)<=? GROUP BY i.gst_rate ORDER BY i.gst_rate", (bid, f, t)))
    inp = rows(db.execute(
        "SELECT i.gst_rate, ROUND(SUM(i.taxable),2) taxable, ROUND(SUM(i.tax),2) tax FROM grn_items i"
        " JOIN grns g ON g.id=i.grn_id WHERE g.branch_id=? AND date(g.received_at)>=? AND date(g.received_at)<=?"
        " GROUP BY i.gst_rate ORDER BY i.gst_rate", (bid, f, t)))
    for r in out:
        r["cgst"] = d2(r["tax"] / 2)
        r["sgst"] = d2(r["tax"] - r["cgst"])
    return jsonify({"output": out, "input": inp,
                    "net_payable": d2(sum(r["tax"] for r in out) - sum(r["tax"] for r in inp))})


@app.get("/api/reports/valuation")
def valuation():
    db = get_db()
    bid = request.args.get("branch_id")
    sql = ("SELECT br.code branch_code,"
           " ROUND(SUM(CASE WHEN b.expiry_date>=:t THEN b.qty_on_hand*b.purchase_price END),2) cost_valid,"
           " ROUND(SUM(CASE WHEN b.expiry_date>=:t THEN b.qty_on_hand*b.mrp END),2) mrp_valid,"
           " ROUND(SUM(CASE WHEN b.expiry_date<:t THEN b.qty_on_hand*b.purchase_price END),2) cost_expired,"
           " SUM(b.qty_on_hand) units FROM batches b JOIN branches br ON br.id=b.branch_id WHERE b.qty_on_hand>0")
    args = {"t": today()}
    if bid:
        sql += " AND b.branch_id=:b"
        args["b"] = to_int(bid, "branch_id", 1)
    return jsonify(rows(db.execute(sql + " GROUP BY br.id ORDER BY br.code", args)))


@app.get("/api/reports/movements")
def movements():
    db = get_db()
    sql = ("SELECT m.*, p.name product_name, b.batch_no FROM stock_movements m JOIN products p ON p.id=m.product_id"
           " JOIN batches b ON b.id=m.batch_id WHERE m.branch_id=?")
    args = [branch_arg()]
    if request.args.get("product_id"):
        sql += " AND m.product_id=?"
        args.append(to_int(request.args["product_id"], "product_id", 1))
    return jsonify(rows(db.execute(sql + " ORDER BY m.id DESC LIMIT 300", args)))


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)), debug=False)
