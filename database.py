import hashlib
import os
import sqlite3
import firebase_admin
from firebase_admin import credentials, firestore

# --- INITIALIZE FIREBASE (NON-BLOCKING) ---
cred_path = "serviceAccountKey.json"
if os.path.exists(cred_path) and not firebase_admin._apps:
  try:
    cred = credentials.Certificate(cred_path)
    firebase_admin.initialize_app(cred)
  except Exception as e:
    print(f"Firebase Init Notice: {e}")

db = firestore.client() if firebase_admin._apps else None

DB_PATH = "store_pos.db"
STORE_BRAND_NAME = "Nabira's Shree Super Market"

DEFAULT_CATEGORIES = [
    ("Grains & Flour", "🌾", 1),
    ("Essentials", "🧂", 2),
    ("Oils & Ghee", "🌻", 3),
    ("Pulses & Dal", "🫘", 4),
    ("Beverages", "☕", 5),
    ("Cosmetics", "💄", 6),
]


def _connect_db(row_factory=False):
  conn = sqlite3.connect(DB_PATH, timeout=30)
  if row_factory:
    conn.row_factory = sqlite3.Row
  cur = conn.cursor()
  try:
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("PRAGMA synchronous=NORMAL;")
    cur.execute("PRAGMA busy_timeout=30000;")
    cur.execute("PRAGMA foreign_keys=ON;")
  except sqlite3.OperationalError:
    pass
  return conn


def clean_phone_10(raw_phone):
  digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
  if len(digits) > 10 and digits.startswith("91"):
    digits = digits[-10:]
  return digits[:10]


def normalize_credit_name(raw_name):
  return " ".join(str(raw_name or "").strip().lower().split())


def generate_credit_id(customer_name, customer_phone):
  clean_phone = clean_phone_10(customer_phone)
  norm_name = normalize_credit_name(customer_name)
  if len(clean_phone) != 10 or not norm_name or norm_name == "walking customer":
    return ""
  digest = hashlib.sha256(f"{clean_phone}|{norm_name}".encode("utf-8")).hexdigest()[:8].upper()
  return f"SGCR-{clean_phone[-4:]}-{digest}"


def ensure_categories_table(cursor, conn):
  cursor.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            emoji TEXT DEFAULT '🛒',
            sort_order INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1
        )
    """)

  for col, def_sql in [
      ("emoji", "TEXT DEFAULT '🛒'"),
      ("sort_order", "INTEGER DEFAULT 0"),
      ("is_active", "INTEGER DEFAULT 1"),
  ]:
    try:
      cursor.execute(f"ALTER TABLE categories ADD COLUMN {col} {def_sql}")
    except Exception:
      pass

  cursor.execute("SELECT COUNT(*) FROM categories")
  if cursor.fetchone()[0] == 0:
    cursor.executemany(
        """
            INSERT OR IGNORE INTO categories (name, emoji, sort_order, is_active)
            VALUES (?, ?, ?, 1)
            """,
        DEFAULT_CATEGORIES,
    )

  conn.commit()


def ensure_offers_table(cursor, conn):
  cursor.execute("""
        CREATE TABLE IF NOT EXISTS offers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            offer_type TEXT NOT NULL DEFAULT 'BOGO_SAME',
            trigger_product_id INTEGER NOT NULL,
            buy_qty REAL NOT NULL DEFAULT 1,
            free_product_id INTEGER NOT NULL,
            free_qty REAL NOT NULL DEFAULT 1,
            is_active INTEGER NOT NULL DEFAULT 1,
            valid_until TEXT DEFAULT '2099-12-31'
        )
    """)

  for col, def_sql in [
      ("offer_type", "TEXT NOT NULL DEFAULT 'BOGO_SAME'"),
      ("buy_qty", "REAL NOT NULL DEFAULT 1"),
      ("free_qty", "REAL NOT NULL DEFAULT 1"),
      ("is_active", "INTEGER NOT NULL DEFAULT 1"),
      ("valid_until", "TEXT DEFAULT '2099-12-31'"),
  ]:
    try:
      cursor.execute(f"ALTER TABLE offers ADD COLUMN {col} {def_sql}")
    except Exception:
      pass

  conn.commit()


def sync_category_name(cursor, conn, *, old_name, new_name, new_emoji=None):
  clean_old = (old_name or "").strip()
  clean_new = (new_name or "").strip()
  if not clean_old or not clean_new:
    return

  if new_emoji is not None:
    cursor.execute(
        "UPDATE categories SET name = ?, emoji = ? WHERE name = ?",
        (clean_new, (new_emoji or "🛒").strip() or "🛒", clean_old),
    )
  else:
    cursor.execute(
        "UPDATE categories SET name = ? WHERE name = ?",
        (clean_new, clean_old),
    )

  if clean_old != clean_new:
    cursor.execute(
        "UPDATE products SET category = ? WHERE category = ?",
        (clean_new, clean_old),
    )

  conn.commit()


# Initialize Local SQLite Database for Marg ERP Suite
def init_db():
  conn = _connect_db(row_factory=False)
  cursor = conn.cursor()

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            barcode TEXT UNIQUE,
            name TEXT NOT NULL,
            price REAL NOT NULL,
            stock INTEGER NOT NULL,
            gst_rate REAL DEFAULT 5.0,
            batch_no TEXT DEFAULT 'GENERAL',
            expiry_date TEXT DEFAULT '2027-12-31',
            rack_location TEXT DEFAULT 'Rack-1 A',
            category TEXT DEFAULT 'Essentials',
            image_url TEXT DEFAULT ''
        )
    """)

  for col, def_val in [
      ("batch_no", "'GENERAL'"),
      ("expiry_date", "'2027-12-31'"),
      ("rack_location", "'Rack-1 A'"),
      ("category", "'Essentials'"),
      ("image_url", "''"),
  ]:
    try:
      cursor.execute(f"ALTER TABLE products ADD COLUMN {col} TEXT DEFAULT {def_val}")
    except Exception:
      pass

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            credit_id TEXT DEFAULT '',
            name TEXT NOT NULL,
            phone TEXT UNIQUE NOT NULL,
            email TEXT DEFAULT '',
            area TEXT DEFAULT '',
            house_no TEXT DEFAULT '',
            locality_town TEXT DEFAULT 'Katol',
            source TEXT DEFAULT 'APK / Web',
            credit_limit REAL DEFAULT 2000.0,
            loyalty_points REAL DEFAULT 0.0,
            marketing_opt_in INTEGER DEFAULT 0,
            privacy_consented_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
    """)

  for col, def_type, def_val in [
      ("credit_id", "TEXT", "''"),
      ("email", "TEXT", "''"),
      ("area", "TEXT", "''"),
      ("house_no", "TEXT", "''"),
      ("locality_town", "TEXT", "'Katol'"),
      ("source", "TEXT", "'APK / Web'"),
      ("loyalty_points", "REAL", "0.0"),
      ("marketing_opt_in", "INTEGER", "0"),
      ("privacy_consented_at", "TEXT", "''"),
      ("updated_at", "TEXT", "''"),
  ]:
    try:
      cursor.execute(f"ALTER TABLE customers ADD COLUMN {col} {def_type} DEFAULT {def_val}")
    except Exception:
      pass

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_name TEXT,
            customer_phone TEXT,
            delivery_address TEXT DEFAULT '',
            items_summary TEXT,
            subtotal REAL,
            discount REAL DEFAULT 0.0,
            gst_amount REAL,
            total_amount REAL,
            payment_mode TEXT,
            cash_tendered REAL,
            change_returned REAL,
            khata_status TEXT DEFAULT 'Unpaid',
            order_status TEXT DEFAULT 'Unpacked',
            timestamp TEXT
        )
    """)

  for col, def_type, def_val in [
      ("delivery_address", "TEXT", "''"),
      ("discount", "REAL", "0.0"),
      ("gst_amount", "REAL", "0.0"),
      ("cash_tendered", "REAL", "0.0"),
      ("change_returned", "REAL", "0.0"),
      ("khata_status", "TEXT", "'Unpaid'"),
      ("order_status", "TEXT", "'Unpacked'"),
  ]:
    try:
      cursor.execute(f"ALTER TABLE bills ADD COLUMN {col} {def_type} DEFAULT {def_val}")
    except Exception:
      pass

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS bill_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id INTEGER,
            item_name TEXT,
            price REAL,
            qty INTEGER,
            gst_rate REAL,
            total REAL,
            FOREIGN KEY(bill_id) REFERENCES bills(id)
        )
    """)

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            supplier_name TEXT,
            invoice_no TEXT,
            items_summary TEXT,
            total_amount REAL,
            timestamp TEXT
        )
    """)

  cursor.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            amount REAL,
            category TEXT,
            timestamp TEXT
        )
    """)

  # --- BILL SETTINGS TABLE (HEADER & FOOTER CUSTOMIZATION) ---
  cursor.execute("""
        CREATE TABLE IF NOT EXISTS store_settings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_name TEXT,
            address TEXT,
            gstin TEXT,
            phone TEXT,
            footer_note TEXT,
            return_policy TEXT
        )
    """)

  cursor.execute("SELECT COUNT(*) FROM store_settings")
  if cursor.fetchone()[0] == 0:
    cursor.execute("""
        INSERT INTO store_settings (store_name, address, gstin, phone, footer_note, return_policy)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (
        STORE_BRAND_NAME,
        "Main Road, Katol, Nagpur, Maharashtra",
        "27AAAAA0000A1Z5",
        "9876543210",
        f"Thank you for shopping at {STORE_BRAND_NAME}!",
        "Goods once sold will be replaced within 3 days.",
    ))
  else:
    cursor.execute(
        """
        UPDATE store_settings
        SET store_name = ?,
            footer_note = CASE
                WHEN LOWER(TRIM(COALESCE(footer_note, ''))) LIKE '%swaraj grocery%'
                THEN ?
                ELSE footer_note
            END
        WHERE LOWER(TRIM(COALESCE(store_name, ''))) IN ('swaraj grocery', 'shree super mart')
        """,
        (STORE_BRAND_NAME, f"Thank you for shopping at {STORE_BRAND_NAME}!"),
    )

  conn.commit()

  # Ensure categories and offers tables exist
  ensure_categories_table(cursor, conn)
  ensure_offers_table(cursor, conn)

  # Always ensure default sample products exist
  default_products = [
      ("890101", "Aashirvaad Atta 5kg", 240.0, 50, 5.0, "BATCH-A1", "2027-06-30", "Rack-1 Shelf A", "Grains & Flour"),
      ("890102", "Tata Salt 1kg", 28.0, 100, 0.0, "BATCH-S2", "2028-01-15", "Rack-2 Shelf B", "Essentials"),
      ("890103", "Fortune Sunflower Oil 1L", 145.0, 40, 5.0, "BATCH-O3", "2027-03-20", "Rack-3 Shelf C", "Oils & Ghee"),
      ("890104", "Sugar 1kg", 44.0, 60, 0.0, "BATCH-SU4", "2028-10-10", "Rack-1 Shelf B", "Essentials"),
      ("890105", "Toor Dal 1kg", 130.0, 30, 0.0, "BATCH-D5", "2027-08-15", "Rack-4 Shelf A", "Pulses & Dal"),
  ]
  cursor.executemany(
      """
          INSERT OR IGNORE INTO products (barcode, name, price, stock, gst_rate, batch_no, expiry_date, rack_location, category)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
      """,
      default_products,
  )
  conn.commit()
  conn.close()


# Auto-execute database initialization on module startup
init_db()