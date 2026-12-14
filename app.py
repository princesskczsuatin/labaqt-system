from flask import Flask, render_template, request, redirect, url_for, jsonify, session
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
import sqlite3
import os
import re
import math
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import requests

app = Flask(__name__)
app.secret_key = os.environ.get("LABAQT_SECRET_KEY", "change-this-in-render")
SMTP_EMAIL = os.environ.get("SMTP_EMAIL", "princesskczsuatin@gmail.com")
SMTP_APP_PASSWORD = os.environ.get("SMTP_APP_PASSWORD", "")
TEXTBEE_API_KEY = os.environ.get("TEXTBEE_API_KEY", "")
TEXTBEE_DEVICE_ID = os.environ.get("TEXTBEE_DEVICE_ID", "6b02c98f96bbd64a70ca8620")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")

SERVICE_PRICES = {
    "Wash Only": 80.0,
    "Wash and Dry": 155.0,
    "Full Package": 180.0,
    "Pick-up/Delivery": 200.0,
}

ADDON_PRICES = {
    "soap": 10.0,
    "fabcon": 10.0,
    "bleach": 7.0,
    "color_safe": 10.0,
    "plastic": 3.0,
    "extra_dry": 10.0,
}

LOAD_TYPES = {
    "Regular": {"label": "Regular Clothes (Max 7kg)", "max_units": 7.0, "unit": "kg", "default_val": 5.0},
    "Heavy Clothes / Linens": {"label": "Heavy Clothes / Linens (5-6kg)", "max_units": 6.0, "unit": "kg", "default_val": 5.0},
    "Comforter": {"label": "Comforter (1 pc)", "max_units": 1.0, "unit": "pc", "default_val": 1.0},
}

SERVICE_STATUS_MAP = {
    "Wash Only": ["Received", "Washing", "Ready"],
    "Wash and Dry": ["Received", "Washing", "Drying", "Ready"],
    "Full Package": ["Received", "Washing", "Drying", "Folding", "Ready"],
    "Pick-up/Delivery": ["Received", "Washing", "Drying", "Folding", "Out for Delivery", "Delivered"],
}

SERVICE_ALIASES = {
    "Wash Only": "Wash Only",
    "Wash": "Wash Only",
    "Wash and Dry": "Wash and Dry",
    "Wash & Dry": "Wash and Dry",
    "Full Package": "Full Package",
    "Wash, Dry and Fold": "Full Package",
    "Pick-up/Delivery": "Pick-up/Delivery",
    "Pick Up and Delivery": "Pick-up/Delivery",
    "Pick-up and Delivery": "Pick-up/Delivery",
    "Pickup and Delivery": "Pick-up/Delivery",
}


def normalize_fulfillment_mode(mode, address=""):
    raw = (mode or "").strip().lower()
    if "pick" in raw and ("delivery" in raw or "deliver" in raw or "hatid" in raw):
        return "Pick-up and Delivery"
    if raw == "delivery" or "deliver" in raw or "hatid" in raw:
        return "Delivery"
    if "walk" in raw or "walkin" in raw:
        return "Walk-in"
    if "pick" in raw or "pickup" in raw or "kuha" in raw:
        return "Walk-in"
    if (address or "").strip():
        return "Delivery"
    return "Walk-in"


def requires_delivery_address(mode):
    return normalize_fulfillment_mode(mode) in ("Delivery", "Pick-up and Delivery")


def normalize_service_type(service_type, fulfillment_mode=None):
    if fulfillment_mode is not None and requires_delivery_address(fulfillment_mode):
        return "Pick-up/Delivery"
    raw = (service_type or "").strip()
    if raw in SERVICE_PRICES:
        return raw
    if raw in SERVICE_ALIASES:
        return SERVICE_ALIASES[raw]
    low = raw.lower()
    if "pick" in low and "delivery" in low:
        return "Pick-up/Delivery"
    if "full" in low or ("wash" in low and "dry" in low and "fold" in low):
        return "Full Package"
    if "wash" in low and "dry" in low:
        return "Wash and Dry"
    if "wash" in low or "laba" in low:
        return "Wash Only"
    return "Full Package"


def apply_fulfillment_service_rule(fulfillment_mode, service_type, address=""):
    canon_mode = normalize_fulfillment_mode(fulfillment_mode, address)
    if requires_delivery_address(canon_mode):
        return canon_mode, "Pick-up/Delivery"
    canon_srv = normalize_service_type(service_type, canon_mode)
    if canon_srv == "Pick-up/Delivery":
        canon_srv = "Full Package"
    return canon_mode, canon_srv


def normalize_load_type(load_type):
    raw = (load_type or "").strip()
    if raw in LOAD_TYPES:
        return raw
    low = raw.lower()
    if "comforter" in low or "kumot" in low or "blanket" in low:
        return "Comforter"
    if "heavy" in low or "linen" in low or "makapal" in low or "towel" in low:
        return "Heavy Clothes / Linens"
    return "Regular"


def calculate_load_count(load_type, load_weight):
    lt = normalize_load_type(load_type)
    cfg = LOAD_TYPES.get(lt, LOAD_TYPES["Regular"])
    max_units = float(cfg["max_units"])
    try:
        qty = float(load_weight)
    except (ValueError, TypeError):
        qty = float(cfg["default_val"])
    if qty <= 0:
        qty = float(cfg["default_val"])
    if qty <= max_units:
        return 1
    return int(math.ceil(qty / max_units))


def format_load_display(load_type, load_weight, load_count=None):
    lt = normalize_load_type(load_type)
    cfg = LOAD_TYPES.get(lt, LOAD_TYPES["Regular"])
    unit = cfg["unit"]
    try:
        qty = float(load_weight)
    except (ValueError, TypeError):
        qty = float(cfg["default_val"])
    if qty <= 0:
        qty = float(cfg["default_val"])
    cnt = int(load_count) if load_count and int(load_count) >= 1 else calculate_load_count(lt, qty)
    qty_str = str(int(qty)) if qty.is_integer() else f"{qty:g}"
    unit_label = ("pc" if cnt == 1 else "pcs") if unit == "pc" else "kilo"
    load_label = "load" if cnt == 1 else "loads"
    return f"{qty_str}{unit_label} ({cnt} {load_label})"


def get_allowed_statuses(service_type):
    canon = normalize_service_type(service_type)
    return SERVICE_STATUS_MAP.get(canon, ["Received", "Washing", "Drying", "Folding", "Ready"])


def normalize_status_for_service(service_type, status):
    allowed = get_allowed_statuses(service_type)
    clean_status = (status or "Received").strip()
    if clean_status in allowed:
        return clean_status
    if clean_status in ("Drying", "Folding") and "Ready" in allowed:
        return "Ready"
    return allowed[0]


def parse_qty(val, default=0):
    if val is None or str(val).strip() == "":
        return default
    try:
        qty = int(float(str(val).strip()))
        return qty if qty >= 0 else 0
    except (ValueError, TypeError):
        return default


def calculate_total_price(
    service_type,
    load_type="Regular",
    load_weight=5.0,
    soap_qty=0,
    fabcon_qty=0,
    bleach_qty=0,
    color_safe_qty=0,
    plastic_qty=0,
    extra_dry_qty=0,
    fulfillment_mode=None,
):
    canon_service = normalize_service_type(service_type, fulfillment_mode)
    load_count = calculate_load_count(load_type, load_weight)
    service_total = float(SERVICE_PRICES.get(canon_service, SERVICE_PRICES["Full Package"])) * load_count
    addons_total = (
        parse_qty(soap_qty, 0) * ADDON_PRICES["soap"]
        + parse_qty(fabcon_qty, 0) * ADDON_PRICES["fabcon"]
        + parse_qty(bleach_qty, 0) * ADDON_PRICES["bleach"]
        + parse_qty(color_safe_qty, 0) * ADDON_PRICES["color_safe"]
        + parse_qty(plastic_qty, 0) * ADDON_PRICES["plastic"]
        + parse_qty(extra_dry_qty, 0) * ADDON_PRICES["extra_dry"]
    )
    return round(service_total + addons_total, 2)


def format_addons_label(soap_qty=0, fabcon_qty=0, bleach_qty=0, color_safe_qty=0, plastic_qty=0, extra_dry_qty=0):
    items = [
        ("Soap", parse_qty(soap_qty, 0)),
        ("Fabcon", parse_qty(fabcon_qty, 0)),
        ("Bleach", parse_qty(bleach_qty, 0)),
        ("Color Safe", parse_qty(color_safe_qty, 0)),
        ("Plastic", parse_qty(plastic_qty, 0)),
        ("Extra Dry", parse_qty(extra_dry_qty, 0)),
    ]
    parts = [f"{name} x{qty}" for name, qty in items if qty > 0]
    return ", ".join(parts) if parts else "None"


def get_db_connection():
    conn = sqlite3.connect("labaqt.db", timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'staff',
            phone_number TEXT DEFAULT '',
            address TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            phone_number TEXT,
            email TEXT,
            address TEXT DEFAULT ''
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            order_id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER,
            created_by_user_id INTEGER,
            load_type TEXT DEFAULT 'Regular',
            load_weight REAL,
            load_count INTEGER DEFAULT 1,
            service_type TEXT,
            fulfillment_mode TEXT DEFAULT 'Walk-in',
            delivery_address TEXT DEFAULT '',
            soap_qty INTEGER DEFAULT 0,
            fabcon_qty INTEGER DEFAULT 0,
            bleach_qty INTEGER DEFAULT 0,
            color_safe_qty INTEGER DEFAULT 0,
            plastic_qty INTEGER DEFAULT 0,
            extra_dry_qty INTEGER DEFAULT 0,
            total_price REAL,
            status TEXT DEFAULT 'Received',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (customer_id) REFERENCES customers (customer_id),
            FOREIGN KEY (created_by_user_id) REFERENCES users (user_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deleted_transactions (
            delete_log_id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER,
            created_by_user_id INTEGER,
            deleted_by_user_id INTEGER,
            full_name TEXT,
            phone_number TEXT,
            email TEXT,
            load_type TEXT DEFAULT 'Regular',
            load_weight REAL,
            load_count INTEGER DEFAULT 1,
            service_type TEXT,
            fulfillment_mode TEXT DEFAULT 'Walk-in',
            delivery_address TEXT DEFAULT '',
            soap_qty INTEGER DEFAULT 0,
            fabcon_qty INTEGER DEFAULT 0,
            bleach_qty INTEGER DEFAULT 0,
            color_safe_qty INTEGER DEFAULT 0,
            plastic_qty INTEGER DEFAULT 0,
            extra_dry_qty INTEGER DEFAULT 0,
            total_price REAL,
            status TEXT,
            deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    user_cols = [col["name"] for col in cursor.execute("PRAGMA table_info(users)").fetchall()]
    if "phone_number" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN phone_number TEXT DEFAULT ''")
    if "address" not in user_cols:
        cursor.execute("ALTER TABLE users ADD COLUMN address TEXT DEFAULT ''")

    cust_cols = [col["name"] for col in cursor.execute("PRAGMA table_info(customers)").fetchall()]
    if "address" not in cust_cols:
        cursor.execute("ALTER TABLE customers ADD COLUMN address TEXT DEFAULT ''")

    owner_exists = cursor.execute("SELECT user_id FROM users WHERE username = 'owner1'").fetchone()
    if not owner_exists:
        cursor.execute(
            "INSERT INTO users (full_name, username, password_hash, role, phone_number, address) VALUES (?, ?, ?, ?, ?, ?)",
            ("LabaQT Owner", "owner1", generate_password_hash("owner123"), "owner", "09170000001", "Dasmariñas, Cavite")
        )

    tx_cols = [col["name"] for col in cursor.execute("PRAGMA table_info(transactions)").fetchall()]
    tx_migrations = {
        "created_by_user_id": "INTEGER",
        "load_type": "TEXT DEFAULT 'Regular'",
        "load_count": "INTEGER DEFAULT 1",
        "fulfillment_mode": "TEXT DEFAULT 'Walk-in'",
        "delivery_address": "TEXT DEFAULT ''",
        "soap_qty": "INTEGER DEFAULT 0",
        "fabcon_qty": "INTEGER DEFAULT 0",
        "bleach_qty": "INTEGER DEFAULT 0",
        "color_safe_qty": "INTEGER DEFAULT 0",
        "plastic_qty": "INTEGER DEFAULT 0",
        "extra_dry_qty": "INTEGER DEFAULT 0",
    }
    for col_name, col_def in tx_migrations.items():
        if col_name not in tx_cols:
            cursor.execute(f"ALTER TABLE transactions ADD COLUMN {col_name} {col_def}")
    if "include_soap" in tx_cols:
        cursor.execute("UPDATE transactions SET soap_qty = COALESCE(include_soap, 0) WHERE soap_qty = 0")
    if "include_fabcon" in tx_cols:
        cursor.execute("UPDATE transactions SET fabcon_qty = COALESCE(include_fabcon, 0) WHERE fabcon_qty = 0")

    del_cols = [col["name"] for col in cursor.execute("PRAGMA table_info(deleted_transactions)").fetchall()]
    del_migrations = {
        "created_by_user_id": "INTEGER",
        "deleted_by_user_id": "INTEGER",
        "load_type": "TEXT DEFAULT 'Regular'",
        "load_count": "INTEGER DEFAULT 1",
        "fulfillment_mode": "TEXT DEFAULT 'Walk-in'",
        "delivery_address": "TEXT DEFAULT ''",
        "soap_qty": "INTEGER DEFAULT 0",
        "fabcon_qty": "INTEGER DEFAULT 0",
        "bleach_qty": "INTEGER DEFAULT 0",
        "color_safe_qty": "INTEGER DEFAULT 0",
        "plastic_qty": "INTEGER DEFAULT 0",
        "extra_dry_qty": "INTEGER DEFAULT 0",
    }
    for col_name, col_def in del_migrations.items():
        if col_name not in del_cols:
            cursor.execute(f"ALTER TABLE deleted_transactions ADD COLUMN {col_name} {col_def}")
    if "include_soap" in del_cols:
        cursor.execute("UPDATE deleted_transactions SET soap_qty = COALESCE(include_soap, 0) WHERE soap_qty = 0")
    if "include_fabcon" in del_cols:
        cursor.execute("UPDATE deleted_transactions SET fabcon_qty = COALESCE(include_fabcon, 0) WHERE fabcon_qty = 0")

    rows = cursor.execute("SELECT order_id, load_type, load_weight, service_type, fulfillment_mode, delivery_address, status FROM transactions").fetchall()
    for r in rows:
        canon_mode, canon_srv = apply_fulfillment_service_rule(r["fulfillment_mode"], r["service_type"], r["delivery_address"])
        canon_lt = normalize_load_type(r["load_type"])
        calc_cnt = calculate_load_count(canon_lt, r["load_weight"])
        fixed_status = normalize_status_for_service(canon_srv, r["status"])
        cursor.execute(
            "UPDATE transactions SET load_type = ?, load_count = ?, service_type = ?, fulfillment_mode = ?, status = ? WHERE order_id = ?",
            (canon_lt, calc_cnt, canon_srv, canon_mode, fixed_status, r["order_id"])
        )

    conn.commit()
    conn.close()


init_db()


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("staff_logged_in"):
            if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return jsonify({"ok": False, "error": "Unauthorized. Please log in first.", "login_url": url_for("login")}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


def is_owner():
    return (session.get("staff_role") or "").lower() == "owner"


def current_user_id():
    return session.get("staff_id")


@app.route("/login", methods=["GET", "POST"])
def login():
    error_msg = None
    success_msg = None
    active_tab = "login"
    if request.method == "POST":
        action = (request.form.get("action") or "login").strip().lower()
        username = (request.form.get("username") or "").strip().lower()
        password = request.form.get("password") or ""
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            if action == "register":
                active_tab = "register"
                full_name = (request.form.get("full_name") or "").strip().title()
                role = "staff"
                if not full_name or not username or len(password) < 4:
                    error_msg = "Please enter your full name, username, and password (at least 4 characters)."
                else:
                    exists = cursor.execute("SELECT user_id FROM users WHERE username = ?", (username,)).fetchone()
                    if exists:
                        error_msg = f"The username '{username}' is already taken."
                    else:
                        cursor.execute(
                            "INSERT INTO users (full_name, username, password_hash, role) VALUES (?, ?, ?, ?)",
                            (full_name, username, generate_password_hash(password), role)
                        )
                        conn.commit()
                        success_msg = f"{role.title()} account '{username}' created! You can now log in."
                        active_tab = "login"
            else:
                active_tab = "login"
                user = cursor.execute(
                    "SELECT user_id, full_name, username, password_hash, role, phone_number, address FROM users WHERE username = ?",
                    (username,)
                ).fetchone()
                if user and check_password_hash(user["password_hash"], password):
                    session.clear()
                    session["staff_logged_in"] = True
                    session["staff_id"] = user["user_id"]
                    session["staff_name"] = user["full_name"]
                    session["staff_username"] = user["username"]
                    session["staff_role"] = (user["role"] or "staff").lower()
                    session["staff_phone"] = user["phone_number"] or ""
                    session["staff_address"] = user["address"] or ""
                    return redirect(url_for("index"))
                else:
                    error_msg = "Invalid username or password."
        finally:
            conn.close()

    if session.get("staff_logged_in") and request.method == "GET" and not error_msg and not success_msg:
        return redirect(url_for("index"))

    return render_template(
        "login.html",
        error_msg=error_msg,
        success_msg=success_msg,
        active_tab=active_tab
    )


@app.route("/update-profile", methods=["POST"])
@login_required
def update_profile():
    uid = current_user_id()
    full_name = (request.form.get("full_name") or "").strip().title()
    phone_number = (request.form.get("phone_number") or "").strip()
    address = (request.form.get("address") or "").strip()
    if not full_name:
        full_name = session.get("staff_name", "Staff")
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE users SET full_name = ?, phone_number = ?, address = ? WHERE user_id = ?",
        (full_name, phone_number, address, uid)
    )
    conn.commit()
    conn.close()
    session["staff_name"] = full_name
    session["staff_phone"] = phone_number
    session["staff_address"] = address
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def log_deleted_order(cursor, order_id, deleted_by_id=None):
    deleter_id = deleted_by_id if deleted_by_id is not None else current_user_id()
    row = cursor.execute("""
        SELECT t.order_id, t.created_by_user_id, c.full_name, c.phone_number, c.email,
               COALESCE(t.load_type, 'Regular') AS load_type,
               t.load_weight,
               COALESCE(t.load_count, 1) AS load_count,
               t.service_type,
               COALESCE(t.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
               COALESCE(t.delivery_address, '') AS delivery_address,
               t.soap_qty, t.fabcon_qty,
               COALESCE(t.bleach_qty, 0) AS bleach_qty,
               COALESCE(t.color_safe_qty, 0) AS color_safe_qty,
               COALESCE(t.plastic_qty, 0) AS plastic_qty,
               COALESCE(t.extra_dry_qty, 0) AS extra_dry_qty,
               t.total_price, t.status
        FROM transactions t
        JOIN customers c ON t.customer_id = c.customer_id
        WHERE t.order_id = ?
    """, (order_id,)).fetchone()
    if row:
        cursor.execute("""
            INSERT INTO deleted_transactions (
                order_id, created_by_user_id, deleted_by_user_id, full_name, phone_number, email,
                load_type, load_weight, load_count, service_type, fulfillment_mode, delivery_address,
                soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
                total_price, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            row["order_id"], row["created_by_user_id"], deleter_id, row["full_name"],
            row["phone_number"], row["email"], row["load_type"], row["load_weight"],
            row["load_count"], row["service_type"], row["fulfillment_mode"], row["delivery_address"],
            row["soap_qty"], row["fabcon_qty"], row["bleach_qty"], row["color_safe_qty"],
            row["plastic_qty"], row["extra_dry_qty"], row["total_price"], row["status"]
        ))


def resequence_orders(cursor):
    remaining = cursor.execute("""
        SELECT order_id, customer_id, created_by_user_id,
               COALESCE(load_type, 'Regular') AS load_type,
               load_weight,
               COALESCE(load_count, 1) AS load_count,
               service_type,
               COALESCE(fulfillment_mode, 'Walk-in') AS fulfillment_mode,
               COALESCE(delivery_address, '') AS delivery_address,
               soap_qty, fabcon_qty,
               COALESCE(bleach_qty, 0) AS bleach_qty,
               COALESCE(color_safe_qty, 0) AS color_safe_qty,
               COALESCE(plastic_qty, 0) AS plastic_qty,
               COALESCE(extra_dry_qty, 0) AS extra_dry_qty,
               total_price, status, created_at
        FROM transactions
        ORDER BY order_id ASC
    """).fetchall()
    cursor.execute("DELETE FROM transactions")
    for new_id, r in enumerate(remaining, start=1):
        cursor.execute("""
            INSERT INTO transactions (
                order_id, customer_id, created_by_user_id, load_type, load_weight, load_count,
                service_type, fulfillment_mode, delivery_address,
                soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
                total_price, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            new_id, r["customer_id"], r["created_by_user_id"], r["load_type"],
            r["load_weight"], r["load_count"], r["service_type"], r["fulfillment_mode"],
            r["delivery_address"], r["soap_qty"], r["fabcon_qty"], r["bleach_qty"],
            r["color_safe_qty"], r["plastic_qty"], r["extra_dry_qty"], r["total_price"],
            r["status"], r["created_at"]
        ))
    next_seq = len(remaining)
    seq_exists = cursor.execute("SELECT 1 FROM sqlite_sequence WHERE name = 'transactions'").fetchone()
    if seq_exists:
        cursor.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'transactions'", (next_seq,))
    elif next_seq > 0:
        cursor.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('transactions', ?)", (next_seq,))


def send_real_email(
    customer_email, customer_name, order_id, service_type, load_type,
    load_weight, load_count, fulfillment_mode, delivery_address, soap_qty,
    fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
    total_price, status
):
    if not customer_email or customer_email.strip().lower() == "customer@email.com":
        print(f"[EMAIL SKIPPED] Default or empty email: {customer_email}")
        return False
    addons_label = format_addons_label(soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty)
    load_summary = format_load_display(load_type, load_weight, load_count)
    address_line = f"- Delivery Address: {delivery_address}\n" if requires_delivery_address(fulfillment_mode) and delivery_address else ""
    try:
        msg = MIMEMultipart()
        msg["From"] = SMTP_EMAIL
        msg["To"] = customer_email.strip()
        msg["Subject"] = f"LabaQT Update: Order #{order_id} is now {status}"
        body = (
            f"Hello {customer_name},\n\n"
            f"Your laundry order (#{order_id}):\n"
            f"- Status: {status}\n"
            f"- Service: {service_type}\n"
            f"- Handling: {fulfillment_mode}\n"
            f"{address_line}"
            f"- Load Type: {load_type}\n"
            f"- Load: {load_summary}\n"
            f"- Add-ons: {addons_label}\n"
            f"- Total Price: P{total_price:.2f}\n\n"
            f"Thank you for choosing LabaQT!"
        )
        msg.attach(MIMEText(body, "plain"))
        headers = {
            "accept": "application/json",
            "api-key": BREVO_API_KEY,
            "content-type": "application/json",
        }
        payload = {
            "sender": {"name": "LabaQT", "email": SMTP_EMAIL},
            "to": [{"email": customer_email.strip(), "name": customer_name}],
            "subject": f"LabaQT Update: Order #{order_id} is now {status}",
            "textContent": body,
        }
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            json=payload,
            headers=headers,
            timeout=15,
        )
        if resp.status_code in (200, 201, 202):
            print(f"[EMAIL SENT] To: {customer_email}")
            return True
        print(f"Email API Error ({customer_email}): {resp.status_code} {resp.text}")
        return False
    except Exception as e:
        print(f"Email Error ({customer_email}): {e}")
        return False

def send_real_sms(
    phone_number, customer_name, order_id, service_type, load_type,
    load_weight, load_count, fulfillment_mode, delivery_address, soap_qty,
    fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
    total_price, status
):
    clean_phone = re.sub(r"\D", "", phone_number or "")
    if clean_phone.startswith("09") and len(clean_phone) == 11:
        clean_phone = "+63" + clean_phone[1:]
    if not re.match(r"^\+639\d{9}$", clean_phone) or clean_phone == "+639999999999":
        print(f"[SMS SKIPPED] Invalid or default phone: {phone_number}")
        return False
    addons_label = format_addons_label(soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty)
    load_summary = format_load_display(load_type, load_weight, load_count)
    tail_msg = "for pickup/delivery!" if status == "Ready" else f"({status})."
    addr_part = f" Addr: {delivery_address}" if requires_delivery_address(fulfillment_mode) and delivery_address else ""
    message = (
        f"LabaQT Update: Hi {customer_name}, Order #{order_id}\n"
        f"Service Type: {service_type}\n"
        f"{fulfillment_mode}{addr_part}\n"
        f"Load Type: {load_type}\n"
        f"Load Summary: {load_summary}\n"
        f"Add-ons: {addons_label}\n"
        f"Total Price: P{total_price:.2f}\n"
        f"is now {status} {tail_msg}"
    )
    url = f"https://api.textbee.dev/api/v1/gateway/devices/{TEXTBEE_DEVICE_ID}/send-sms"
    headers = {"x-api-key": TEXTBEE_API_KEY}
    try:
        response = requests.post(
            url,
            json={"recipients": [clean_phone], "smsBody": message},
            headers=headers,
            timeout=15
        )
        print(f"[SMS RESPONSE] Status: {response.status_code}, Body: {response.text}")
        return response.status_code in (200, 201)
    except Exception as e:
        print(f"SMS Request Error ({clean_phone}): {e}")
        return False


def notify_customer(row):
    if not row:
        return
    fulfillment_mode = row["fulfillment_mode"] if "fulfillment_mode" in row.keys() else "Walk-in"
    delivery_address = row["delivery_address"] if "delivery_address" in row.keys() else ""
    load_type = row["load_type"] if "load_type" in row.keys() else "Regular"
    load_count = row["load_count"] if "load_count" in row.keys() else calculate_load_count(load_type, row["load_weight"])
    bleach_qty = row["bleach_qty"] if "bleach_qty" in row.keys() else 0
    color_safe_qty = row["color_safe_qty"] if "color_safe_qty" in row.keys() else 0
    plastic_qty = row["plastic_qty"] if "plastic_qty" in row.keys() else 0
    extra_dry_qty = row["extra_dry_qty"] if "extra_dry_qty" in row.keys() else 0

    send_real_email(
        row["email"], row["full_name"], row["order_id"],
        row["service_type"], load_type, row["load_weight"], load_count,
        fulfillment_mode, delivery_address, row["soap_qty"], row["fabcon_qty"],
        bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
        row["total_price"], row["status"]
    )
    send_real_sms(
        row["phone_number"], row["full_name"], row["order_id"],
        row["service_type"], load_type, row["load_weight"], load_count,
        fulfillment_mode, delivery_address, row["soap_qty"], row["fabcon_qty"],
        bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
        row["total_price"], row["status"]
    )


def get_next_order_number(cursor):
    row = cursor.execute("SELECT COALESCE(MAX(order_id), 0) + 1 AS next_id FROM transactions").fetchone()
    return row["next_id"] if row else 1


@app.route("/")
@login_required
def index():
    conn = get_db_connection()
    owner_mode = is_owner()
    uid = current_user_id()
    selected_staff_id = request.args.get("staff_id", "").strip()

    current_user = conn.execute(
        "SELECT user_id, full_name, username, role, phone_number, address FROM users WHERE user_id = ?",
        (uid,)
    ).fetchone()

    staff_list = conn.execute("""
        SELECT user_id, full_name, username, LOWER(COALESCE(role, 'staff')) AS role, phone_number, address
        FROM users
        WHERE LOWER(COALESCE(role, 'staff')) != 'owner'
        ORDER BY full_name ASC
    """).fetchall()

    base_query = """
        SELECT t.order_id, c.full_name, c.phone_number, c.email,
               COALESCE(t.load_type, 'Regular') AS load_type,
               t.load_weight,
               COALESCE(t.load_count, 1) AS load_count,
               t.service_type,
               COALESCE(t.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
               COALESCE(t.delivery_address, '') AS delivery_address,
               t.soap_qty, t.fabcon_qty,
               COALESCE(t.bleach_qty, 0) AS bleach_qty,
               COALESCE(t.color_safe_qty, 0) AS color_safe_qty,
               COALESCE(t.plastic_qty, 0) AS plastic_qty,
               COALESCE(t.extra_dry_qty, 0) AS extra_dry_qty,
               t.total_price, t.status, t.created_at,
               t.created_by_user_id,
               COALESCE(u.full_name, 'Staff') AS staff_full_name,
               LOWER(COALESCE(u.role, 'staff')) AS staff_role
        FROM transactions t
        JOIN customers c ON t.customer_id = c.customer_id
        LEFT JOIN users u ON t.created_by_user_id = u.user_id
    """

    if owner_mode:
        if selected_staff_id.isdigit():
            orders = conn.execute(
                base_query + " WHERE t.created_by_user_id = ? ORDER BY t.order_id ASC",
                (int(selected_staff_id),)
            ).fetchall()
        else:
            orders = conn.execute(base_query + " ORDER BY t.order_id ASC").fetchall()
    else:
        orders = conn.execute(
            base_query + " WHERE t.created_by_user_id = ? ORDER BY t.order_id ASC",
            (uid,)
        ).fetchall()

    enriched_orders = []
    for o in orders:
        d = dict(o)
        d["load_display"] = format_load_display(d["load_type"], d["load_weight"], d["load_count"])
        enriched_orders.append(d)

    next_order_id = get_next_order_number(conn.cursor())
    conn.close()

    return render_template(
        "index.html",
        orders=enriched_orders,
        staff_list=staff_list,
        selected_staff_id=selected_staff_id,
        is_owner=owner_mode,
        next_order_id=next_order_id,
        service_status_map=SERVICE_STATUS_MAP,
        service_prices=SERVICE_PRICES,
        addon_prices=ADDON_PRICES,
        load_types=LOAD_TYPES,
        staff_name=current_user["full_name"] if current_user else session.get("staff_name", "Staff"),
        staff_username=current_user["username"] if current_user else session.get("staff_username", ""),
        staff_role=(current_user["role"] if current_user else session.get("staff_role", "staff")).lower(),
        staff_phone=(current_user["phone_number"] if current_user else session.get("staff_phone", "")) or "",
        staff_address=(current_user["address"] if current_user else session.get("staff_address", "")) or ""
    )


@app.route("/next-order-id")
@login_required
def next_order_id_route():
    conn = get_db_connection()
    next_id = get_next_order_number(conn.cursor())
    conn.close()
    return jsonify({"next_order_id": next_id})


@app.route("/deleted-transactions")
@login_required
def deleted_transactions():
    conn = get_db_connection()
    if is_owner():
        deleted_orders = conn.execute("""
            SELECT d.delete_log_id, d.order_id, d.full_name, d.phone_number, d.email,
                   COALESCE(d.load_type, 'Regular') AS load_type,
                   d.load_weight,
                   COALESCE(d.load_count, 1) AS load_count,
                   d.service_type,
                   COALESCE(d.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
                   COALESCE(d.delivery_address, '') AS delivery_address,
                   d.soap_qty, d.fabcon_qty,
                   COALESCE(d.bleach_qty, 0) AS bleach_qty,
                   COALESCE(d.color_safe_qty, 0) AS color_safe_qty,
                   COALESCE(d.plastic_qty, 0) AS plastic_qty,
                   COALESCE(d.extra_dry_qty, 0) AS extra_dry_qty,
                   d.total_price, d.status, d.deleted_at,
                   COALESCE(creator.full_name, 'Staff') AS creator_full_name,
                   LOWER(COALESCE(creator.role, 'staff')) AS creator_role,
                   COALESCE(deleter.full_name, creator.full_name, 'Staff') AS deleter_full_name,
                   LOWER(COALESCE(deleter.role, creator.role, 'staff')) AS deleter_role
            FROM deleted_transactions d
            LEFT JOIN users creator ON d.created_by_user_id = creator.user_id
            LEFT JOIN users deleter ON d.deleted_by_user_id = deleter.user_id
            ORDER BY d.deleted_at DESC, d.delete_log_id DESC
        """).fetchall()
    else:
        uid = current_user_id()
        deleted_orders = conn.execute("""
            SELECT d.delete_log_id, d.order_id, d.full_name, d.phone_number, d.email,
                   COALESCE(d.load_type, 'Regular') AS load_type,
                   d.load_weight,
                   COALESCE(d.load_count, 1) AS load_count,
                   d.service_type,
                   COALESCE(d.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
                   COALESCE(d.delivery_address, '') AS delivery_address,
                   d.soap_qty, d.fabcon_qty,
                   COALESCE(d.bleach_qty, 0) AS bleach_qty,
                   COALESCE(d.color_safe_qty, 0) AS color_safe_qty,
                   COALESCE(d.plastic_qty, 0) AS plastic_qty,
                   COALESCE(d.extra_dry_qty, 0) AS extra_dry_qty,
                   d.total_price, d.status, d.deleted_at,
                   COALESCE(creator.full_name, 'Staff') AS creator_full_name,
                   LOWER(COALESCE(creator.role, 'staff')) AS creator_role,
                   COALESCE(deleter.full_name, creator.full_name, 'Staff') AS deleter_full_name,
                   LOWER(COALESCE(deleter.role, creator.role, 'staff')) AS deleter_role
            FROM deleted_transactions d
            LEFT JOIN users creator ON d.created_by_user_id = creator.user_id
            LEFT JOIN users deleter ON d.deleted_by_user_id = deleter.user_id
            WHERE d.deleted_by_user_id = ?
            ORDER BY d.deleted_at DESC, d.delete_log_id DESC
        """, (uid,)).fetchall()
    conn.close()

    enriched_deleted = []
    for item in deleted_orders:
        d = dict(item)
        d["load_display"] = format_load_display(d["load_type"], d["load_weight"], d["load_count"])
        enriched_deleted.append(d)

    return render_template("deleted_transactions.html", deleted_orders=enriched_deleted, is_owner=is_owner())


@app.route("/create-guided-order", methods=["POST"])
@login_required
def create_guided_order():
    data = request.get_json(silent=True) or request.form
    customer_name = (data.get("full_name") or "").strip().title()
    if not customer_name or len(customer_name) < 2:
        customer_name = "Walk-in Customer"

    raw_phone = re.sub(r"\D", "", str(data.get("phone_number") or ""))
    if raw_phone.startswith("639") and len(raw_phone) == 12:
        raw_phone = "0" + raw_phone[2:]
    phone_number = raw_phone if re.match(r"^09\d{9}$", raw_phone) else "09999999999"

    email = (data.get("email") or "").strip()
    if not email or "@" not in email:
        email = "customer@email.com"

    load_type = normalize_load_type(data.get("load_type"))
    default_w = 1.0 if load_type == "Comforter" else 5.0
    try:
        load_weight = float(data.get("load_weight") or default_w)
        if load_weight <= 0:
            load_weight = default_w
    except (ValueError, TypeError):
        load_weight = default_w
    load_count = calculate_load_count(load_type, load_weight)

    raw_address = (data.get("delivery_address") or "").strip()
    fulfillment_mode, service_type = apply_fulfillment_service_rule(
        data.get("fulfillment_mode"),
        data.get("service_type") or "Full Package",
        raw_address,
    )
    delivery_address = raw_address if requires_delivery_address(fulfillment_mode) else ""

    soap_qty = parse_qty(data.get("soap_qty"), 0)
    fabcon_qty = parse_qty(data.get("fabcon_qty"), 0)
    bleach_qty = parse_qty(data.get("bleach_qty"), 0)
    color_safe_qty = parse_qty(data.get("color_safe_qty"), 0)
    plastic_qty = parse_qty(data.get("plastic_qty"), 0)
    extra_dry_qty = parse_qty(data.get("extra_dry_qty"), 0)

    total_price = calculate_total_price(
        service_type, load_type, load_weight,
        soap_qty, fabcon_qty, bleach_qty,
        color_safe_qty, plastic_qty, extra_dry_qty,
        fulfillment_mode,
    )
    initial_status = normalize_status_for_service(service_type, "Received")
    creator_id = current_user_id()

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT customer_id FROM customers WHERE full_name = ?", (customer_name,))
        cust_row = cursor.fetchone()
        if cust_row:
            customer_id = cust_row["customer_id"]
            cursor.execute(
                "UPDATE customers SET phone_number = ?, email = ?, address = ? WHERE customer_id = ?",
                (phone_number, email, delivery_address, customer_id)
            )
        else:
            cursor.execute(
                "INSERT INTO customers (full_name, phone_number, email, address) VALUES (?, ?, ?, ?)",
                (customer_name, phone_number, email, delivery_address)
            )
            customer_id = cursor.lastrowid

        cursor.execute("""
            INSERT INTO transactions (
                customer_id, created_by_user_id, load_type, load_weight, load_count,
                service_type, fulfillment_mode, delivery_address,
                soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
                total_price, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            customer_id, creator_id, load_type, load_weight, load_count,
            service_type, fulfillment_mode, delivery_address,
            soap_qty, fabcon_qty, bleach_qty, color_safe_qty, plastic_qty, extra_dry_qty,
            total_price, initial_status
        ))
        order_id = cursor.lastrowid
        conn.commit()

        row = cursor.execute("""
            SELECT t.order_id, c.full_name, c.phone_number, c.email,
                   t.load_type, t.load_weight, t.load_count, t.service_type,
                   t.fulfillment_mode, t.delivery_address,
                   t.soap_qty, t.fabcon_qty, t.bleach_qty, t.color_safe_qty,
                   t.plastic_qty, t.extra_dry_qty, t.total_price, t.status
            FROM transactions t
            JOIN customers c ON t.customer_id = c.customer_id
            WHERE t.order_id = ?
        """, (order_id,)).fetchone()
        notify_customer(row)

        if request.is_json:
            return jsonify({"ok": True, "order_id": order_id, "redirect_url": url_for("index")})
        return redirect(url_for("index"))
    except Exception as e:
        print(f"Guided Order Error: {e}")
        conn.rollback()
        if request.is_json:
            return jsonify({"ok": False, "error": str(e)}), 500
        return redirect(url_for("index"))
    finally:
        conn.close()


@app.route("/voice-input", methods=["POST"])
@login_required
def voice_input():
    raw_speech = request.form.get("raw_speech", "").strip()
    speech_lower = raw_speech.lower()
    if not raw_speech:
        return redirect(url_for("index"))

    num_words = {
        "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
        "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10", "zero": "0",
        "eleven": "11", "twelve": "12", "thirteen": "13", "fourteen": "14", "fifteen": "15",
        "sixteen": "16", "seventeen": "17", "eighteen": "18", "nineteen": "19", "twenty": "20",
        "isa": "1", "dalawa": "2", "tatlo": "3", "apat": "4", "lima": "5",
        "anim": "6", "pito": "7", "walo": "8", "siyam": "9", "sampu": "10",
        "dalawampu": "20", "wala": "0", "half": "0.5", "kalahati": "0.5"
    }
    speech_processed = speech_lower
    for word, digit in num_words.items():
        speech_processed = re.sub(r"\b" + word + r"\b", digit, speech_processed)

    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        if any(kw in speech_processed for kw in ["delete", "remove", "cancel", "burahin", "tanggalin", "alisin"]):
            match = re.search(r"\d+", speech_processed)
            if match:
                order_id = int(match.group())
                log_deleted_order(cursor, order_id, current_user_id())
                cursor.execute("DELETE FROM transactions WHERE order_id = ?", (order_id,))
                resequence_orders(cursor)
                conn.commit()
                conn.close()
                return redirect(url_for("index"))

        if any(kw in speech_processed for kw in ["update", "change", "set", "gawing", "palitan", "ilagay", "status"]):
            match = re.search(r"\d+", speech_processed)
            if match:
                order_id = int(match.group())
                existing = cursor.execute("SELECT service_type FROM transactions WHERE order_id = ?", (order_id,)).fetchone()
                if existing:
                    requested_status = "Received"
                    if "out for delivery" in speech_processed:
                        requested_status = "Out for Delivery"
                    elif any(w in speech_processed for w in ["delivered", "naihatid", "naideliver"]):
                        requested_status = "Delivered"
                    elif any(w in speech_processed for w in ["ready", "tapos", "pwede na", "handa na", "done"]):
                        requested_status = "Ready"
                    elif any(w in speech_processed for w in ["folding", "fold", "tupi", "tiklop", "tinutupi"]):
                        requested_status = "Folding"
                    elif any(w in speech_processed for w in ["drying", "dry", "patuyo", "pinapatuyo"]):
                        requested_status = "Drying"
                    elif any(w in speech_processed for w in ["washing", "wash", "laba", "nilalabhan"]):
                        requested_status = "Washing"

                    new_status = normalize_status_for_service(existing["service_type"], requested_status)
                    cursor.execute("UPDATE transactions SET status = ? WHERE order_id = ?", (new_status, order_id))
                    conn.commit()
                    row = cursor.execute("""
                        SELECT t.order_id, c.full_name, c.phone_number, c.email,
                               COALESCE(t.load_type, 'Regular') AS load_type,
                               t.load_weight,
                               COALESCE(t.load_count, 1) AS load_count,
                               t.service_type,
                               COALESCE(t.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
                               COALESCE(t.delivery_address, '') AS delivery_address,
                               t.soap_qty, t.fabcon_qty,
                               COALESCE(t.bleach_qty, 0) AS bleach_qty,
                               COALESCE(t.color_safe_qty, 0) AS color_safe_qty,
                               COALESCE(t.plastic_qty, 0) AS plastic_qty,
                               COALESCE(t.extra_dry_qty, 0) AS extra_dry_qty,
                               t.total_price, t.status
                        FROM transactions t
                        JOIN customers c ON t.customer_id = c.customer_id
                        WHERE t.order_id = ?
                    """, (order_id,)).fetchone()
                    if row:
                        notify_customer(row)
                    conn.close()
                    return redirect(url_for("index"))
    except Exception as e:
        print(f"Voice Command Error: {e}")
        conn.rollback()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return redirect(url_for("index"))


@app.route("/edit-order/<int:order_id>", methods=["POST"])
@login_required
def edit_order(order_id):
    full_name = (request.form.get("full_name") or "").strip().title()
    phone_number = (request.form.get("phone_number") or "").strip()
    email = (request.form.get("email") or "").strip()
    load_type = normalize_load_type(request.form.get("load_type"))
    default_w = 1.0 if load_type == "Comforter" else 5.0
    try:
        load_weight = float(request.form.get("load_weight", default_w))
        if load_weight <= 0:
            load_weight = default_w
    except (ValueError, TypeError):
        load_weight = default_w
    load_count = calculate_load_count(load_type, load_weight)

    raw_address = (request.form.get("delivery_address") or "").strip()
    conn = get_db_connection()
    cursor = conn.cursor()
    row = cursor.execute(
        "SELECT customer_id, service_type, fulfillment_mode, delivery_address, status FROM transactions WHERE order_id = ?",
        (order_id,)
    ).fetchone()
    if row:
        customer_id = row["customer_id"]
        fulfillment_mode, canon_service = apply_fulfillment_service_rule(
            request.form.get("fulfillment_mode") or row["fulfillment_mode"],
            row["service_type"],
            raw_address or (row["delivery_address"] or ""),
        )
        delivery_address = (raw_address or (row["delivery_address"] or "").strip()) if requires_delivery_address(fulfillment_mode) else ""

        soap_qty = parse_qty(request.form.get("soap_qty"), 0)
        fabcon_qty = parse_qty(request.form.get("fabcon_qty"), 0)
        bleach_qty = parse_qty(request.form.get("bleach_qty"), 0)
        color_safe_qty = parse_qty(request.form.get("color_safe_qty"), 0)
        plastic_qty = parse_qty(request.form.get("plastic_qty"), 0)
        extra_dry_qty = parse_qty(request.form.get("extra_dry_qty"), 0)

        total_price = calculate_total_price(
            canon_service, load_type, load_weight,
            soap_qty, fabcon_qty, bleach_qty,
            color_safe_qty, plastic_qty, extra_dry_qty,
            fulfillment_mode,
        )
        fixed_status = normalize_status_for_service(canon_service, row["status"])

        cursor.execute(
            "UPDATE customers SET full_name = ?, phone_number = ?, email = ?, address = ? WHERE customer_id = ?",
            (full_name, phone_number, email, delivery_address, customer_id)
        )
        cursor.execute("""
            UPDATE transactions
            SET load_type = ?, load_weight = ?, load_count = ?, service_type = ?,
                fulfillment_mode = ?, delivery_address = ?,
                soap_qty = ?, fabcon_qty = ?, bleach_qty = ?,
                color_safe_qty = ?, plastic_qty = ?, extra_dry_qty = ?,
                total_price = ?, status = ?
            WHERE order_id = ?
        """, (
            load_type, load_weight, load_count, canon_service,
            fulfillment_mode, delivery_address,
            soap_qty, fabcon_qty, bleach_qty,
            color_safe_qty, plastic_qty, extra_dry_qty,
            total_price, fixed_status, order_id
        ))
        conn.commit()
    conn.close()
    return redirect(url_for("index"))


@app.route("/edit-order-voice/<int:order_id>", methods=["POST"])
@login_required
def edit_order_voice(order_id):
    data = request.get_json(silent=True) or {}
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        row = cursor.execute("""
            SELECT t.order_id, t.customer_id,
                   COALESCE(t.load_type, 'Regular') AS load_type,
                   t.load_weight,
                   COALESCE(t.load_count, 1) AS load_count,
                   t.service_type,
                   COALESCE(t.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
                   COALESCE(t.delivery_address, '') AS delivery_address,
                   t.soap_qty, t.fabcon_qty,
                   COALESCE(t.bleach_qty, 0) AS bleach_qty,
                   COALESCE(t.color_safe_qty, 0) AS color_safe_qty,
                   COALESCE(t.plastic_qty, 0) AS plastic_qty,
                   COALESCE(t.extra_dry_qty, 0) AS extra_dry_qty,
                   t.total_price, t.status,
                   c.full_name, c.phone_number, c.email
            FROM transactions t
            JOIN customers c ON t.customer_id = c.customer_id
            WHERE t.order_id = ?
        """, (order_id,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Order not found"}), 404

        full_name = (data.get("full_name") or row["full_name"]).strip().title()
        raw_phone = data.get("phone_number")
        if raw_phone is not None:
            digits = re.sub(r"\D", "", str(raw_phone))
            if digits.startswith("639") and len(digits) == 12:
                digits = "0" + digits[2:]
            phone_number = digits if re.match(r"^09\d{9}$", digits) else row["phone_number"]
        else:
            phone_number = row["phone_number"]

        raw_email = data.get("email")
        if raw_email is not None and "@" in str(raw_email):
            email = str(raw_email).strip()
        else:
            email = row["email"]

        load_type = normalize_load_type(data.get("load_type") or row["load_type"])
        if data.get("load_weight") is not None:
            try:
                lw = float(data["load_weight"])
                load_weight = lw if lw > 0 else row["load_weight"]
            except (ValueError, TypeError):
                load_weight = row["load_weight"]
        else:
            load_weight = row["load_weight"]
        load_count = calculate_load_count(load_type, load_weight)

        raw_addr = data.get("delivery_address") if data.get("delivery_address") is not None else row["delivery_address"]
        raw_addr = (raw_addr or "").strip()
        raw_mode = data.get("fulfillment_mode") if "fulfillment_mode" in data else row["fulfillment_mode"]
        raw_service = data.get("service_type") if "service_type" in data else row["service_type"]
        fulfillment_mode, service_type = apply_fulfillment_service_rule(raw_mode, raw_service, raw_addr)
        delivery_address = raw_addr if requires_delivery_address(fulfillment_mode) else ""

        soap_qty = parse_qty(data.get("soap_qty"), row["soap_qty"])
        fabcon_qty = parse_qty(data.get("fabcon_qty"), row["fabcon_qty"])
        bleach_qty = parse_qty(data.get("bleach_qty"), row["bleach_qty"])
        color_safe_qty = parse_qty(data.get("color_safe_qty"), row["color_safe_qty"])
        plastic_qty = parse_qty(data.get("plastic_qty"), row["plastic_qty"])
        extra_dry_qty = parse_qty(data.get("extra_dry_qty"), row["extra_dry_qty"])

        fixed_status = normalize_status_for_service(service_type, row["status"])
        total_price = calculate_total_price(
            service_type, load_type, load_weight,
            soap_qty, fabcon_qty, bleach_qty,
            color_safe_qty, plastic_qty, extra_dry_qty,
            fulfillment_mode,
        )

        cursor.execute(
            "UPDATE customers SET full_name = ?, phone_number = ?, email = ?, address = ? WHERE customer_id = ?",
            (full_name, phone_number, email, delivery_address, row["customer_id"])
        )
        cursor.execute("""
            UPDATE transactions
            SET load_type = ?, load_weight = ?, load_count = ?, service_type = ?,
                fulfillment_mode = ?, delivery_address = ?,
                soap_qty = ?, fabcon_qty = ?, bleach_qty = ?,
                color_safe_qty = ?, plastic_qty = ?, extra_dry_qty = ?,
                total_price = ?, status = ?
            WHERE order_id = ?
        """, (
            load_type, load_weight, load_count, service_type,
            fulfillment_mode, delivery_address,
            soap_qty, fabcon_qty, bleach_qty,
            color_safe_qty, plastic_qty, extra_dry_qty,
            total_price, fixed_status, order_id
        ))
        conn.commit()
        return jsonify({"ok": True, "order_id": order_id, "total_price": total_price, "status": fixed_status})
    except Exception as e:
        conn.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        conn.close()


@app.route("/update-status/<int:order_id>", methods=["POST"])
@login_required
def update_status(order_id):
    requested_status = request.form.get("status")
    conn = get_db_connection()
    cursor = conn.cursor()
    existing = cursor.execute("SELECT service_type FROM transactions WHERE order_id = ?", (order_id,)).fetchone()
    canon_service = normalize_service_type(existing["service_type"]) if existing else "Full Package"
    new_status = normalize_status_for_service(canon_service, requested_status)
    cursor.execute("UPDATE transactions SET status = ? WHERE order_id = ?", (new_status, order_id))
    conn.commit()
    row = cursor.execute("""
        SELECT t.order_id, c.full_name, c.phone_number, c.email,
               COALESCE(t.load_type, 'Regular') AS load_type,
               t.load_weight,
               COALESCE(t.load_count, 1) AS load_count,
               t.service_type,
               COALESCE(t.fulfillment_mode, 'Walk-in') AS fulfillment_mode,
               COALESCE(t.delivery_address, '') AS delivery_address,
               t.soap_qty, t.fabcon_qty,
               COALESCE(t.bleach_qty, 0) AS bleach_qty,
               COALESCE(t.color_safe_qty, 0) AS color_safe_qty,
               COALESCE(t.plastic_qty, 0) AS plastic_qty,
               COALESCE(t.extra_dry_qty, 0) AS extra_dry_qty,
               t.total_price, t.status
        FROM transactions t
        JOIN customers c ON t.customer_id = c.customer_id
        WHERE t.order_id = ?
    """, (order_id,)).fetchone()
    conn.close()
    if row:
        notify_customer(row)
    return redirect(url_for("index"))


@app.route("/delete-order/<int:order_id>", methods=["POST"])
@login_required
def delete_order(order_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    log_deleted_order(cursor, order_id, current_user_id())
    cursor.execute("DELETE FROM transactions WHERE order_id = ?", (order_id,))
    resequence_orders(cursor)
    conn.commit()
    conn.close()
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(debug=True)