"""
Victory in Christ Enterprise - Flask API (SQLite)
Run locally:   python app.py         (then open http://localhost:5000)
Run on Render: gunicorn app:app

Environment variables
  ADMIN_PIN            required for /api/admin/* (if empty, admin is disabled)
  PAYSTACK_SECRET_KEY  optional; enables MoMo deposit payments + webhook
  FRONTEND_ORIGIN      e.g. https://your-site.netlify.app  (default "*")
  DB_PATH              optional; path of the SQLite file (use a persistent disk on Render)
"""
import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

from flask import Flask, g, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(os.path.dirname(BASE_DIR), "frontend")
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "storefront.db"))
ADMIN_PIN = os.environ.get("ADMIN_PIN", "")
PAYSTACK_SECRET = os.environ.get("PAYSTACK_SECRET_KEY", "")
FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "*")
PAY_EMAIL_DOMAIN = os.environ.get("PAY_EMAIL_DOMAIN", "customers.example.com")

SHOP = {
    "name": "Victory in Christ Enterprise",
    "location": "Hobor, Ga South, Greater Accra",
    "whatsapp": "233546660530",
}

ROD_LENGTH_M = 12      # standard rod length sold
STARTER_ALLOWANCE_M = 0.30   # extra length on each main bar (lap / starter)
COVER_MM = 25          # concrete cover each side of a ring
HOOK_ALLOWANCE_M = 0.20      # two hooks per ring
ORDER_STATUSES = ["Pending", "Fabricating", "Dispatched", "Completed", "Cancelled"]
PAY_STATUSES = ["Unpaid", "Deposit Paid", "Paid"]

# PLACEHOLDER defaults - the owner changes these from the Admin page.
DEFAULT_SETTINGS = {
    "labour_per_kg": 1.5,
    "deposit_percent": 50,
    "delivery_zones": {
        "Hobor / Kasoa axis": 150,
        "Weija / McCarthy Hill": 250,
        "Dansoman / Mallam": 350,
        "Accra Central": 450,
    },
}

# PLACEHOLDER prices (GHS per 12 m rod / per roll). Replace with today's depot rates.
SEED_PRODUCTS = [
    ("RB-8", "8mm Iron Rod", "Iron Rods", "8mm x 12m High-Tensile Ribbed Bar", 8, 62, 58, 20, "In Stock", "Stirrup size"),
    ("RB-10", "10mm Iron Rod", "Iron Rods", "10mm x 12m High-Tensile Ribbed Bar", 10, 98, 93, 20, "In Stock", None),
    ("RB-12", "12mm Iron Rod", "Iron Rods", "12mm x 12m High-Tensile Ribbed Bar", 12, 142, 136, 10, "In Stock", "Best seller"),
    ("RB-16", "16mm Iron Rod", "Iron Rods", "16mm x 12m High-Tensile Ribbed Bar", 16, 250, 240, 10, "In Stock", None),
    ("RB-20", "20mm Iron Rod", "Iron Rods", "20mm x 12m High-Tensile Ribbed Bar", 20, 390, 375, 5, "In Stock", None),
    ("BW-1", "Binding Wire 1kg", "Binding Wire", "Annealed binding wire, 1kg coil", None, 28, 26, 10, "In Stock", None),
    ("BW-25", "Binding Wire 25kg", "Binding Wire", "Annealed binding wire, 25kg roll", None, 625, 590, 4, "In Stock", None),
]

app = Flask(__name__)


# ----------------------------------------------------------------- helpers
def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sku TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  spec TEXT NOT NULL,
  size_mm INTEGER,
  unit_price REAL NOT NULL,
  bulk_price REAL NOT NULL,
  bulk_min_qty INTEGER DEFAULT 10,
  stock_status TEXT DEFAULT 'In Stock',
  image_url TEXT,
  badge TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS customers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  customer_type TEXT DEFAULT 'Builder',
  tier TEXT DEFAULT 'Standard',          -- 'Standard' or 'Priority'
  last_zone TEXT,
  last_landmark TEXT,
  order_count INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_code TEXT UNIQUE NOT NULL,
  customer_id INTEGER,
  customer_name TEXT NOT NULL,
  phone TEXT NOT NULL,
  customer_type TEXT DEFAULT 'Builder',
  delivery_mode TEXT NOT NULL,
  delivery_zone TEXT,
  site_landmark TEXT,
  items_json TEXT NOT NULL,
  subtotal_ghs REAL NOT NULL,
  delivery_fee_ghs REAL DEFAULT 0.0,
  total_ghs REAL NOT NULL,
  deposit_due_ghs REAL DEFAULT 0.0,
  payment_method TEXT DEFAULT 'WhatsApp / On Delivery',
  payment_status TEXT DEFAULT 'Unpaid',
  order_status TEXT DEFAULT 'Pending',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS price_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL,
  old_unit_price REAL NOT NULL,
  new_unit_price REAL NOT NULL,
  changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        for sku, name, cat, spec, size, up, bp, bq, stock, badge in SEED_PRODUCTS:
            db.execute(
                "INSERT INTO products (sku,name,category,spec,size_mm,unit_price,bulk_price,"
                "bulk_min_qty,stock_status,badge,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sku, name, cat, spec, size, up, bp, bq, stock, badge, now()),
            )
    for k, v in DEFAULT_SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)", (k, json.dumps(v)))
    db.commit()
    db.close()


def get_settings(db):
    out = {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key,value FROM settings")}
    for k, v in DEFAULT_SETTINGS.items():
        out.setdefault(k, v)
    return out


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify({"error": e.message}), e.status


# Minimal CORS (no extra dependency)
@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = FRONTEND_ORIGIN
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Pin"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, OPTIONS"
    return resp


@app.route("/api/<path:_p>", methods=["OPTIONS"])
def preflight(_p):
    return ("", 204)


# Tiny in-memory rate limiter (resets when the server restarts)
_hits = {}


def rate_limit(key, limit, window):
    t = time.time()
    arr = [x for x in _hits.get(key, []) if t - x < window]
    if len(arr) >= limit:
        raise ApiError("Too many attempts. Please wait a few minutes and try again.", 429)
    arr.append(t)
    _hits[key] = arr


def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr) or "?").split(",")[0].strip()


def require_admin():
    if not ADMIN_PIN:
        raise ApiError("Admin is disabled: set the ADMIN_PIN environment variable on the server.", 503)
    rate_limit("admin:" + client_ip(), 60, 300)
    sent = request.headers.get("X-Admin-Pin", "")
    if not hmac.compare_digest(sent.encode(), ADMIN_PIN.encode()):
        rate_limit("adminfail:" + client_ip(), 8, 600)
        raise ApiError("Wrong PIN.", 401)


def num(v, lo, hi, name, integer=False):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ApiError(f"{name} must be a number.")
    if not (lo <= x <= hi) or math.isnan(x):
        raise ApiError(f"{name} must be between {lo} and {hi}.")
    return int(x) if integer else x


def money(x):
    return round(float(x) + 1e-9, 2)


def normalise_phone(raw):
    p = re.sub(r"[\s\-()]", "", str(raw or ""))
    if re.fullmatch(r"0\d{9}", p):
        return "233" + p[1:]
    if re.fullmatch(r"\+?233\d{9}", p):
        return p.lstrip("+")
    raise ApiError("Enter a valid Ghana phone number, e.g. 0546660530.")


# ------------------------------------------------- pricing / fabrication
def kg_per_m(d_mm):
    return d_mm * d_mm / 162.0


def rod_prices(db):
    return {r["sku"]: r["unit_price"] for r in db.execute("SELECT sku,unit_price FROM products")}


def product_line(p, qty, priority):
    """Subtotal = Q x Pbulk if Q >= Qmin else Q x Punit (priority customers always get bulk)."""
    bulk = qty >= p["bulk_min_qty"] or priority
    unit = p["bulk_price"] if bulk else p["unit_price"]
    return unit, money(qty * unit), bulk


def stirrup_estimate(width, depth, bar, qty, prices, labour):
    ring_m = 2 * ((width - 2 * COVER_MM) + (depth - 2 * COVER_MM)) / 1000 + HOOK_ALLOWANCE_M
    total_m = ring_m * qty
    kg = total_m * kg_per_m(bar)
    material = total_m * prices[f"RB-{bar}"] / ROD_LENGTH_M
    fab = kg * labour
    total = money(material + fab)
    return {"ring_m": round(ring_m, 3), "total_m": round(total_m, 1), "kg": round(kg, 1),
            "material": money(material), "labour": money(fab), "total": total,
            "per_unit": money(total / qty)}


def cage_estimate(height_m, bars, main, spacing, qty, width, depth, prices, labour):
    main_len = height_m + STARTER_ALLOWANCE_M
    rings = int(height_m * 1000 // spacing) + 1
    ring = stirrup_estimate(width, depth, 8, rings, prices, labour)   # 8mm rings
    main_total = main_len * bars
    main_kg = main_total * kg_per_m(main)
    main_material = main_total * prices[f"RB-{main}"] / ROD_LENGTH_M
    main_labour = main_kg * labour
    per_cage = main_material + main_labour + ring["total"]
    kg = main_kg + ring["kg"]
    return {"rings": rings, "main_m": round(main_total, 1), "ring_m": ring["total_m"],
            "kg": round(kg, 1), "labour": money(main_labour + ring["labour"]),
            "per_unit": money(per_cage), "total": money(per_cage * qty)}


def build_line(item, db, prices, settings, priority):
    kind = item.get("type")
    if kind == "product":
        p = db.execute("SELECT * FROM products WHERE sku=?", (str(item.get("sku", "")),)).fetchone()
        if not p:
            raise ApiError("One of the products is no longer available.")
        qty = num(item.get("qty"), 1, 10000, "Quantity", True)
        unit, total, bulk = product_line(p, qty, priority)
        return {"type": "product", "sku": p["sku"], "label": f'{p["name"]} - {p["spec"]}',
                "qty": qty, "unit_ghs": unit, "total_ghs": total, "bulk": bulk, "custom": False}
    labour = float(settings["labour_per_kg"])
    if kind == "stirrup":
        w = num(item.get("width_mm"), 100, 600, "Width", True)
        d = num(item.get("depth_mm"), 100, 600, "Depth", True)
        bar = num(item.get("bar_mm"), 8, 10, "Bar size", True)
        if bar not in (8, 10):
            raise ApiError("Stirrup bar must be 8mm or 10mm.")
        qty = num(item.get("qty"), 1, 20000, "Quantity", True)
        e = stirrup_estimate(w, d, bar, qty, prices, labour)
        return {"type": "stirrup", "label": f"Custom stirrups {w}x{d}mm, {bar}mm bar",
                "qty": qty, "unit_ghs": e["per_unit"], "total_ghs": e["total"], "custom": True,
                "spec": {"width_mm": w, "depth_mm": d, "bar_mm": bar}, "detail": e}
    if kind == "cage":
        h = num(item.get("height_m"), 0.5, 12, "Column height")
        bars = num(item.get("bars"), 4, 6, "Main bars", True)
        main = num(item.get("main_mm"), 12, 16, "Main bar gauge", True)
        sp = num(item.get("spacing_mm"), 100, 300, "Ring spacing", True)
        qty = num(item.get("qty"), 1, 500, "Pillar count", True)
        w = num(item.get("width_mm", 225), 100, 600, "Width", True)
        d = num(item.get("depth_mm", 225), 100, 600, "Depth", True)
        if bars not in (4, 6) or main not in (12, 16):
            raise ApiError("Main bars must be 4 or 6 and gauge 12mm or 16mm.")
        e = cage_estimate(h, bars, main, sp, qty, w, d, prices, labour)
        return {"type": "cage", "label": f"Pillar cage {bars}x{main}mm, {h:g}m high, rings @ {sp}mm, {w}x{d}mm",
                "qty": qty, "unit_ghs": e["per_unit"], "total_ghs": e["total"], "custom": True,
                "spec": {"height_m": h, "bars": bars, "main_mm": main, "spacing_mm": sp,
                         "width_mm": w, "depth_mm": d}, "detail": e}
    raise ApiError("Unknown item type.")


# ------------------------------------------------------------ public API
@app.get("/api/config")
def api_config():
    db = get_db()
    s = get_settings(db)
    return jsonify({
        "shop": SHOP, "labour_per_kg": s["labour_per_kg"], "deposit_percent": s["deposit_percent"],
        "delivery_zones": s["delivery_zones"], "paystack_enabled": bool(PAYSTACK_SECRET),
        "rod_length_m": ROD_LENGTH_M, "starter_allowance_m": STARTER_ALLOWANCE_M,
        "cover_mm": COVER_MM, "hook_allowance_m": HOOK_ALLOWANCE_M,
    })


@app.get("/api/products")
def api_products():
    db = get_db()
    sql, args = "SELECT * FROM products WHERE 1=1", []
    a = request.args
    if a.get("category"):
        sql += " AND category=?"; args.append(a["category"])
    if a.get("size"):
        sql += " AND size_mm=?"; args.append(int(a["size"]) if a["size"].isdigit() else -1)
    if a.get("stock"):
        sql += " AND stock_status=?"; args.append(a["stock"])
    if a.get("q"):
        sql += " AND (name LIKE ? OR spec LIKE ? OR sku LIKE ?)"
        args += [f"%{a['q']}%"] * 3
    sql += " ORDER BY category, COALESCE(size_mm, 999), name"
    return jsonify(rows(db.execute(sql, args)))


@app.post("/api/orders")
def api_create_order():
    rate_limit("order:" + client_ip(), 12, 3600)
    db = get_db()
    data = request.get_json(silent=True) or {}
    name = str(data.get("customer_name", "")).strip()
    if len(name) < 2 or len(name) > 80:
        raise ApiError("Please enter your name.")
    phone = normalise_phone(data.get("phone"))
    ctype = data.get("customer_type") if data.get("customer_type") in ("Contractor", "Homeowner", "Mason", "Builder") else "Builder"
    mode = data.get("delivery_mode")
    if mode not in ("Yard Pickup", "Site Delivery"):
        raise ApiError("Choose yard pickup or site delivery.")
    settings = get_settings(db)
    zone = str(data.get("delivery_zone") or "")
    fee = 0.0
    if mode == "Site Delivery":
        if zone not in settings["delivery_zones"]:
            raise ApiError("Choose a delivery zone.")
        fee = float(settings["delivery_zones"][zone])
    landmark = str(data.get("site_landmark", "")).strip()[:200]
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 40:
        raise ApiError("Your quote cart is empty.")

    cust = db.execute("SELECT * FROM customers WHERE phone=?", (phone,)).fetchone()
    priority = bool(cust and cust["tier"] == "Priority")
    prices = rod_prices(db)
    lines = [build_line(i, db, prices, settings, priority) for i in items]
    subtotal = money(sum(l["total_ghs"] for l in lines))
    custom_total = sum(l["total_ghs"] for l in lines if l["custom"])
    deposit = money(custom_total * float(settings["deposit_percent"]) / 100)
    total = money(subtotal + fee)

    ts = now()
    if cust:
        cid = cust["id"]
        db.execute("UPDATE customers SET name=?, customer_type=?, last_zone=?, last_landmark=?, "
                   "order_count=order_count+1, updated_at=? WHERE id=?", (name, ctype, zone, landmark, ts, cid))
    else:
        cid = db.execute("INSERT INTO customers (phone,name,customer_type,last_zone,last_landmark,order_count,"
                         "created_at,updated_at) VALUES (?,?,?,?,?,1,?,?)",
                         (phone, name, ctype, zone, landmark, ts, ts)).lastrowid
    oid = db.execute(
        "INSERT INTO orders (order_code,customer_id,customer_name,phone,customer_type,delivery_mode,"
        "delivery_zone,site_landmark,items_json,subtotal_ghs,delivery_fee_ghs,total_ghs,deposit_due_ghs,"
        "payment_method,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("TMP-" + uuid.uuid4().hex, cid, name, phone, ctype, mode, zone, landmark, json.dumps(lines),
         subtotal, fee, total, deposit, str(data.get("payment_method") or "WhatsApp / On Delivery")[:40], ts),
    ).lastrowid
    code = f"VCE-{datetime.now().year}-{1000 + oid}"
    db.execute("UPDATE orders SET order_code=? WHERE id=?", (code, oid))
    db.commit()
    return jsonify({"order_code": code, "items": lines, "subtotal_ghs": subtotal,
                    "delivery_fee_ghs": fee, "total_ghs": total, "deposit_due_ghs": deposit,
                    "priority_pricing": priority}), 201


@app.get("/api/orders/<code>")
def api_order_status(code):
    rate_limit("track:" + client_ip(), 60, 600)
    r = get_db().execute("SELECT order_code,order_status,payment_status,total_ghs,deposit_due_ghs,created_at "
                         "FROM orders WHERE order_code=?", (code.upper(),)).fetchone()
    if not r:
        raise ApiError("No order found with that code.", 404)
    return jsonify(dict(r))


def paystack_call(path, payload=None):
    req = urllib.request.Request(
        "https://api.paystack.co" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {PAYSTACK_SECRET}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise ApiError("Payment service is not reachable. Please confirm by WhatsApp instead.", 502)


@app.post("/api/orders/<code>/pay")
def api_pay(code):
    if not PAYSTACK_SECRET:
        raise ApiError("Online payment is not switched on yet. Please confirm by WhatsApp.", 503)
    rate_limit("pay:" + client_ip(), 20, 3600)
    db = get_db()
    o = db.execute("SELECT * FROM orders WHERE order_code=?", (code.upper(),)).fetchone()
    if not o:
        raise ApiError("No order found with that code.", 404)
    if o["payment_status"] == "Paid":
        raise ApiError("This order is already paid.")
    amount = o["deposit_due_ghs"] if o["deposit_due_ghs"] > 0 else o["total_ghs"]
    payload = {
        "email": f'{o["phone"]}@{PAY_EMAIL_DOMAIN}',
        "amount": int(round(amount * 100)),
        "currency": "GHS",
        "reference": f'{o["order_code"]}-{int(time.time())}',
        "channels": ["mobile_money"],
        "metadata": {"order_code": o["order_code"]},
    }
    origin = request.headers.get("Origin") or request.host_url.rstrip("/")
    payload["callback_url"] = f'{origin}/?track={o["order_code"]}'
    res = paystack_call("/transaction/initialize", payload)
    if not res.get("status"):
        raise ApiError("Could not start payment. Please confirm by WhatsApp.", 502)
    return jsonify({"authorization_url": res["data"]["authorization_url"], "amount_ghs": amount})


@app.post("/api/paystack/webhook")
def api_paystack_webhook():
    raw = request.get_data()
    sig = request.headers.get("X-Paystack-Signature", "")
    expected = hmac.new(PAYSTACK_SECRET.encode(), raw, hashlib.sha512).hexdigest() if PAYSTACK_SECRET else ""
    if not PAYSTACK_SECRET or not hmac.compare_digest(sig, expected):
        return ("", 401)
    event = json.loads(raw.decode() or "{}")
    if event.get("event") == "charge.success":
        d = event.get("data", {})
        code = (d.get("metadata") or {}).get("order_code")
        db = get_db()
        o = db.execute("SELECT * FROM orders WHERE order_code=?", (code,)).fetchone()
        if o and d.get("currency") == "GHS":
            paid = d.get("amount", 0) / 100.0
            if paid + 0.01 >= o["total_ghs"]:
                status = "Paid"
            elif o["deposit_due_ghs"] > 0 and paid + 0.01 >= o["deposit_due_ghs"]:
                status = "Deposit Paid"
            else:
                status = None
            if status:
                db.execute("UPDATE orders SET payment_status=?, payment_method='Paystack MoMo' WHERE id=?",
                           (status, o["id"]))
                db.commit()
    return ("", 200)


# --------------------------------------------------------------- admin API
@app.get("/api/admin/ping")
def admin_ping():
    require_admin()
    return jsonify({"ok": True})


@app.get("/api/admin/products")
def admin_products():
    require_admin()
    return jsonify(rows(get_db().execute("SELECT * FROM products ORDER BY category, COALESCE(size_mm,999), name")))


@app.put("/api/admin/products/<int:pid>")
def admin_update_product(pid):
    require_admin()
    db = get_db()
    p = db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        raise ApiError("Product not found.", 404)
    d = request.get_json(silent=True) or {}
    unit = num(d.get("unit_price", p["unit_price"]), 0.01, 1e7, "Unit price")
    bulk = num(d.get("bulk_price", p["bulk_price"]), 0.01, 1e7, "Bulk price")
    bmin = num(d.get("bulk_min_qty", p["bulk_min_qty"]), 1, 100000, "Bulk minimum", True)
    stock = d.get("stock_status", p["stock_status"])
    if stock not in ("In Stock", "Low Stock", "Made to Order", "Out of Stock"):
        raise ApiError("Invalid stock status.")
    if unit != p["unit_price"]:
        db.execute("INSERT INTO price_history (product_id,old_unit_price,new_unit_price,changed_at) VALUES (?,?,?,?)",
                   (pid, p["unit_price"], unit, now()))
    db.execute("UPDATE products SET unit_price=?,bulk_price=?,bulk_min_qty=?,stock_status=?,badge=?,image_url=?,"
               "updated_at=? WHERE id=?",
               (unit, bulk, bmin, stock, d.get("badge", p["badge"]), d.get("image_url", p["image_url"]), now(), pid))
    db.commit()
    return jsonify(dict(db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()))


@app.put("/api/admin/prices")
def admin_bulk_prices():
    """Quick daily rate update: [{id, unit_price, bulk_price}, ...] - all or nothing."""
    require_admin()
    db = get_db()
    changes = request.get_json(silent=True) or []
    if not isinstance(changes, list) or not changes:
        raise ApiError("Nothing to update.")
    staged = []
    for c in changes:
        p = db.execute("SELECT * FROM products WHERE id=?", (c.get("id"),)).fetchone()
        if not p:
            raise ApiError("Product not found.", 404)
        unit = num(c.get("unit_price"), 0.01, 1e7, f'{p["name"]} price')
        bulk = num(c.get("bulk_price", p["bulk_price"]), 0.01, 1e7, f'{p["name"]} bulk price')
        staged.append((p, unit, bulk))
    for p, unit, bulk in staged:
        if unit != p["unit_price"]:
            db.execute("INSERT INTO price_history (product_id,old_unit_price,new_unit_price,changed_at) VALUES (?,?,?,?)",
                       (p["id"], p["unit_price"], unit, now()))
        db.execute("UPDATE products SET unit_price=?,bulk_price=?,updated_at=? WHERE id=?", (unit, bulk, now(), p["id"]))
    db.commit()
    return jsonify({"updated": len(staged)})


@app.get("/api/admin/price-history")
def admin_price_history():
    require_admin()
    return jsonify(rows(get_db().execute(
        "SELECT h.*, p.name FROM price_history h JOIN products p ON p.id=h.product_id "
        "ORDER BY h.id DESC LIMIT 100")))


@app.get("/api/admin/orders")
def admin_orders():
    require_admin()
    db = get_db()
    orders = rows(db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 200"))
    for o in orders:
        o["items"] = json.loads(o.pop("items_json"))
    today = datetime.now(timezone.utc).date().isoformat()
    summary = db.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(total_ghs),0) booked FROM orders "
        "WHERE substr(created_at,1,10)=? AND order_status!='Cancelled'", (today,)).fetchone()
    received = db.execute(
        "SELECT COALESCE(SUM(CASE WHEN payment_status='Paid' THEN total_ghs "
        "WHEN payment_status='Deposit Paid' THEN deposit_due_ghs ELSE 0 END),0) FROM orders "
        "WHERE substr(created_at,1,10)=?", (today,)).fetchone()[0]
    return jsonify({"orders": orders, "today": {"orders": summary["n"], "booked_ghs": money(summary["booked"]),
                                                "received_ghs": money(received)}})


@app.patch("/api/admin/orders/<code>")
def admin_update_order(code):
    require_admin()
    db = get_db()
    d = request.get_json(silent=True) or {}
    o = db.execute("SELECT * FROM orders WHERE order_code=?", (code,)).fetchone()
    if not o:
        raise ApiError("Order not found.", 404)
    status = d.get("order_status", o["order_status"])
    pay = d.get("payment_status", o["payment_status"])
    if status not in ORDER_STATUSES or pay not in PAY_STATUSES:
        raise ApiError("Invalid status.")
    if status == "Fabricating" and o["deposit_due_ghs"] > 0 and pay == "Unpaid":
        raise ApiError("Custom work needs the deposit before cutting starts. Mark the deposit as paid first.")
    db.execute("UPDATE orders SET order_status=?, payment_status=? WHERE id=?", (status, pay, o["id"]))
    db.commit()
    return jsonify({"ok": True})


@app.get("/api/admin/settings")
def admin_get_settings():
    require_admin()
    return jsonify(get_settings(get_db()))


@app.put("/api/admin/settings")
def admin_put_settings():
    require_admin()
    db = get_db()
    d = request.get_json(silent=True) or {}
    if "labour_per_kg" in d:
        v = num(d["labour_per_kg"], 0, 1000, "Labour per kg")
        db.execute("INSERT OR REPLACE INTO settings VALUES ('labour_per_kg', ?)", (json.dumps(v),))
    if "deposit_percent" in d:
        v = num(d["deposit_percent"], 0, 100, "Deposit percent")
        db.execute("INSERT OR REPLACE INTO settings VALUES ('deposit_percent', ?)", (json.dumps(v),))
    if "delivery_zones" in d:
        z = d["delivery_zones"]
        if not isinstance(z, dict) or not z:
            raise ApiError("Delivery zones are invalid.")
        z = {str(k)[:60]: num(v, 0, 100000, "Delivery fee") for k, v in z.items()}
        db.execute("INSERT OR REPLACE INTO settings VALUES ('delivery_zones', ?)", (json.dumps(z),))
    db.commit()
    return jsonify(get_settings(db))


@app.get("/api/admin/customers")
def admin_customers():
    require_admin()
    return jsonify(rows(get_db().execute("SELECT * FROM customers ORDER BY updated_at DESC LIMIT 300")))


@app.put("/api/admin/customers/<int:cid>")
def admin_customer_tier(cid):
    require_admin()
    d = request.get_json(silent=True) or {}
    if d.get("tier") not in ("Standard", "Priority"):
        raise ApiError("Tier must be Standard or Priority.")
    db = get_db()
    db.execute("UPDATE customers SET tier=?, updated_at=? WHERE id=?", (d["tier"], now(), cid))
    db.commit()
    return jsonify({"ok": True})


# ------------------------------------------ serve the frontend locally
@app.get("/")
def home():
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.get("/<path:name>")
def static_files(name):
    if name.startswith("api/"):
        raise ApiError("Not found.", 404)
    return send_from_directory(FRONTEND_DIR, name)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
