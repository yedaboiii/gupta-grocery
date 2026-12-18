from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import base64
import hashlib
import hmac
import html
import json
import math
import os
import random
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from flask import (
    Blueprint,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from offers_engine import (
    apply_stock_and_tracks_for_items,
    calculate_checkout_items_and_totals,
    fetch_active_offers,
)

try:
  from database import DEFAULT_CATEGORIES, ensure_categories_table
except ImportError:
  DEFAULT_CATEGORIES = [
      ("Grains & Flour", "🌾", 1),
      ("Essentials", "🧂", 2),
      ("Oils & Ghee", "🌻", 3),
      ("Pulses & Dal", "🫘", 4),
      ("Beverages", "☕", 5),
      ("Cosmetics", "💄", 6),
  ]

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


try:
  from inventory_tracker import ensure_inventory_track_table, record_inventory_track
except ImportError:
  IST = ZoneInfo("Asia/Kolkata")

  def _ist_now():
    now = datetime.now(IST)
    return now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d %H:%M:%S IST")

  def ensure_inventory_track_table(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS inventory_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER,
            barcode TEXT DEFAULT '',
            product_name TEXT NOT NULL,
            category TEXT DEFAULT 'Essentials',
            movement_type TEXT NOT NULL,
            qty_change REAL NOT NULL,
            stock_after REAL,
            source TEXT DEFAULT 'Server',
            reference_id TEXT DEFAULT '',
            track_date TEXT NOT NULL,
            ist_timestamp TEXT NOT NULL
        )
    """)
    conn.commit()

  def record_inventory_track(
      cursor,
      conn,
      *,
      product_id=None,
      barcode="",
      product_name,
      category="Essentials",
      movement_type,
      qty_change,
      stock_after=None,
      source="Server",
      reference_id="",
  ):
    ensure_inventory_track_table(cursor, conn)
    track_date, ist_ts = _ist_now()
    movement = (movement_type or "").strip().upper()
    if movement not in ("SOLD", "PURCHASED"):
      movement = "SOLD" if float(qty_change) < 0 else "PURCHASED"

    cursor.execute(
        """
        INSERT INTO inventory_tracks (
            product_id, barcode, product_name, category,
            movement_type, qty_change, stock_after,
            source, reference_id, track_date, ist_timestamp
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product_id,
            (barcode or "").strip(),
            (product_name or "Product").strip(),
            (category or "Essentials").strip(),
            movement,
            float(qty_change),
            float(stock_after) if stock_after is not None else None,
            (source or "Server").strip(),
            str(reference_id or ""),
            track_date,
            ist_ts,
        ),
    )
    conn.commit()


def _parse_product_images(raw_val, max_count=5):
  if not raw_val:
    return []
  parts = str(raw_val).replace(",", "|").split("|")
  out = []
  for part in parts:
    u = part.strip()
    if u and u not in out:
      out.append(u)
    if len(out) >= max_count:
      break
  return out


import time

_RATE_BUCKETS = {}

def _client_ip():
  xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
  return xff or (request.remote_addr or "unknown")

def _is_rate_limited(bucket_key: str, limit: int, window_sec: int) -> bool:
  now = time.time()
  hits = [t for t in _RATE_BUCKETS.get(bucket_key, []) if (now - t) < window_sec]
  if len(hits) >= limit:
    _RATE_BUCKETS[bucket_key] = hits
    return True
  hits.append(now)
  _RATE_BUCKETS[bucket_key] = hits
  return False

def _apply_security_headers(resp):
  resp.headers.setdefault("X-Content-Type-Options", "nosniff")
  resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
  resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
  resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(self)")
  return resp
customer_bp = Blueprint("customer", __name__)

DB_PATH = "store_pos.db"
STORE_BRAND_NAME = "Nabira's Shree Super Market"
OTP_SECRET = os.environ.get("OTP_SIGNING_SECRET", "swaraj-grocery-katol-otp-secret")
IST_ZONE = ZoneInfo("Asia/Kolkata")
NABIRA_STORE_LAT = 21.270171
NABIRA_STORE_LON = 78.583342
NABIRA_MAX_DELIVERY_KM = 10.0


def _connect_db(row_factory=False):
  conn = sqlite3.connect(DB_PATH, timeout=30)
  if row_factory:
    conn.row_factory = sqlite3.Row
  cur = conn.cursor()
  try:
    cur.execute("PRAGMA journal_mode=WAL;")
    cur.execute("PRAGMA busy_timeout=30000;")
    cur.execute("PRAGMA foreign_keys=ON;")
  except sqlite3.OperationalError:
    pass
  return conn


def _now_ist_str() -> str:
  return datetime.now(IST_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def _clean_phone_10(raw_phone) -> str:
  digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
  if len(digits) > 10 and digits.startswith("91"):
    digits = digits[-10:]
  return digits[:10]


def _hash_otp(email: str, code: str) -> str:
  msg = f"{email.lower().strip()}:{code}".encode("utf-8")
  return hmac.new(OTP_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _ensure_otp_table(cursor, conn):
  cursor.execute("""
      CREATE TABLE IF NOT EXISTS customer_email_otps (
          email TEXT PRIMARY KEY,
          otp_hash TEXT NOT NULL,
          expires_at TEXT NOT NULL,
          attempts INTEGER DEFAULT 0
      )
  """)
  conn.commit()


def _build_otp_message(otp_code: str) -> tuple[str, str, str]:
  safe_code = html.escape(otp_code)
  safe_brand = html.escape(STORE_BRAND_NAME)
  subject = f"{STORE_BRAND_NAME} login code: {otp_code}"
  body_text = (
      f"Your {STORE_BRAND_NAME} login code is {otp_code}.\n"
      f"Valid for 5 minutes.\n\n"
      f"{STORE_BRAND_NAME}"
  )
  body_html = (
      f"<p>Your {safe_brand} login code is <strong>{safe_code}</strong>.</p>"
      f"<p>Valid for 5 minutes.</p>"
      f"<p>{safe_brand}</p>"
  )
  return subject, body_text, body_html


def _send_email_otp(recipient_email: str, otp_code: str) -> tuple[bool, str]:
  subject, body_text, body_html = _build_otp_message(otp_code)
  sender_name = (os.environ.get("SENDER_NAME") or STORE_BRAND_NAME).strip()
  sender_email = (
      os.environ.get("SMTP_EMAIL")
      or os.environ.get("SENDER_EMAIL")
      or ""
  ).strip()

  apps_script_url = (os.environ.get("APPS_SCRIPT_EMAIL_URL") or "").strip()
  if apps_script_url:
    try:
      payload = {
          "to": recipient_email,
          "subject": subject,
          "body": body_text,
          "htmlBody": body_html,
          "name": sender_name,
          "senderName": sender_name,
      }
      if sender_email:
        payload["replyTo"] = sender_email
      req = urllib.request.Request(
          apps_script_url,
          data=json.dumps(payload).encode("utf-8"),
          method="POST",
          headers={"Content-Type": "application/json"},
      )
      with urllib.request.urlopen(req, timeout=15) as resp:
        raw_resp = resp.read().decode("utf-8", errors="ignore").strip()
        if 200 <= resp.status < 300:
          if raw_resp.startswith("{"):
            try:
              parsed = json.loads(raw_resp)
              if parsed.get("ok") is False:
                return False, parsed.get("error") or "Apps Script rejected email send."
            except Exception:
              pass
          return True, "OTP sent"
      return False, "Email webhook returned an unexpected status."
    except urllib.error.HTTPError as exc:
      return False, f"Email webhook HTTP error: {exc.code}"
    except Exception as exc:
      return False, f"Email webhook error: {str(exc)}"

  brevo_key = (os.environ.get("BREVO_API_KEY") or "").strip()
  if brevo_key and sender_email:
    try:
      payload_obj = {
          "sender": {"name": sender_name, "email": sender_email},
          "replyTo": {"name": sender_name, "email": sender_email},
          "to": [{"email": recipient_email}],
          "subject": subject,
          "textContent": body_text,
          "htmlContent": body_html,
      }
      req = urllib.request.Request(
          "https://api.brevo.com/v3/smtp/email",
          data=json.dumps(payload_obj).encode("utf-8"),
          method="POST",
          headers={
              "api-key": brevo_key,
              "Content-Type": "application/json",
              "Accept": "application/json",
          },
      )
      with urllib.request.urlopen(req, timeout=15) as resp:
        if 200 <= resp.status < 300:
          return True, "OTP sent"
      return False, "Brevo API returned an unexpected status."
    except urllib.error.HTTPError as exc:
      detail = exc.read().decode("utf-8", errors="ignore")
      return False, f"Brevo API error ({exc.code}): {detail[:140]}"
    except Exception as exc:
      return False, f"Brevo request error: {str(exc)}"

  return False, "Set APPS_SCRIPT_EMAIL_URL or BREVO_API_KEY + SMTP_EMAIL in Render Environment."


def _ensure_storefront_columns(cursor, conn):
  for col_sql in [
      "ALTER TABLE products ADD COLUMN pack_size TEXT DEFAULT ''",
      "ALTER TABLE products ADD COLUMN mrp REAL DEFAULT 0.0",
      "ALTER TABLE products ADD COLUMN is_online INTEGER DEFAULT 1",
      "ALTER TABLE products ADD COLUMN is_active INTEGER DEFAULT 1",
      "ALTER TABLE products ADD COLUMN is_best_deal INTEGER DEFAULT 0",
      "ALTER TABLE products ADD COLUMN base_product_id INTEGER DEFAULT NULL",
      "ALTER TABLE products ADD COLUMN weight_kg REAL DEFAULT 1.0",
      "ALTER TABLE bills ADD COLUMN delivery_address TEXT DEFAULT ''",
      "ALTER TABLE bills ADD COLUMN order_status TEXT DEFAULT 'Unpacked'",
      "ALTER TABLE bills ADD COLUMN order_source TEXT DEFAULT 'POS'",
      "ALTER TABLE bills ADD COLUMN bill_no TEXT DEFAULT ''",
  ]:
    try:
      cursor.execute(col_sql)
    except sqlite3.OperationalError:
      pass

  try:
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS customers ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " name TEXT DEFAULT '',"
        " phone TEXT UNIQUE,"
        " email TEXT DEFAULT '',"
        " area TEXT DEFAULT '',"
        " house_no TEXT DEFAULT '',"
        " locality_town TEXT DEFAULT 'Katol',"
        " saved_addresses_json TEXT DEFAULT '[]',"
        " active_delivery_address TEXT DEFAULT '',"
        " source TEXT DEFAULT 'APK / Web',"
        " loyalty_points REAL DEFAULT 0.0,"
        " marketing_opt_in INTEGER DEFAULT 0,"
        " privacy_consented_at TEXT DEFAULT '',"
        " updated_at TEXT DEFAULT ''"
        ")"
    )
    for col_sql in [
        "ALTER TABLE customers ADD COLUMN email TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN area TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN house_no TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN locality_town TEXT DEFAULT 'Katol'",
        "ALTER TABLE customers ADD COLUMN saved_addresses_json TEXT DEFAULT '[]'",
        "ALTER TABLE customers ADD COLUMN active_delivery_address TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN source TEXT DEFAULT 'APK / Web'",
        "ALTER TABLE customers ADD COLUMN loyalty_points REAL DEFAULT 0.0",
        "ALTER TABLE customers ADD COLUMN marketing_opt_in INTEGER DEFAULT 0",
        "ALTER TABLE customers ADD COLUMN privacy_consented_at TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN updated_at TEXT DEFAULT ''",
    ]:
      try:
        cursor.execute(col_sql)
      except sqlite3.OperationalError:
        pass
    try:
      cursor.execute(
          "CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_phone_unique ON customers(phone)"
      )
    except sqlite3.OperationalError:
      pass
  except sqlite3.OperationalError:
    pass

  try:
    cursor.execute(
        "UPDATE products SET mrp = price WHERE mrp IS NULL OR mrp <= 0"
    )
    cursor.execute(
        "UPDATE products SET is_best_deal = CASE WHEN COALESCE(mrp, 0) > COALESCE(price, 0) THEN 1 ELSE 0 END WHERE is_best_deal IS NULL"
    )
    cursor.execute(
        "UPDATE products SET weight_kg = 1.0 WHERE weight_kg IS NULL OR weight_kg <= 0"
    )
  except sqlite3.OperationalError:
    pass
  conn.commit()


def _upsert_customer_record(
    cursor,
    *,
    name="",
    phone="",
    email="",
    area="",
    house_no="",
    locality_town="Katol",
    source="APK / Web",
    add_points=0.0,
    marketing_opt_in=None,
    privacy_consented_at="",
):
  clean_phone = _clean_phone_10(phone)
  clean_name = (name or "").strip()
  clean_email = (email or "").strip().lower()
  clean_area = (area or "").strip()
  clean_house = (house_no or "").strip()
  clean_town = (locality_town or "Katol").strip() or "Katol"
  clean_source = (source or "APK / Web").strip() or "APK / Web"
  pts = float(add_points or 0.0)
  mkt_val = 1 if marketing_opt_in else 0
  consent_ts = (privacy_consented_at or "").strip()
  now_ts = _now_ist_str()

  if not clean_phone and not clean_email:
    return

  if clean_email and len(clean_phone) == 10:
    cursor.execute(
        "SELECT id, phone, COALESCE(loyalty_points, 0.0) FROM customers WHERE LOWER(TRIM(email)) = ? AND phone != ?",
        (clean_email, clean_phone),
    )
    for dup_id, dup_phone, dup_pts in cursor.fetchall():
      if str(dup_phone or "").startswith("90") and len(str(dup_phone or "")) == 10:
        pts += float(dup_pts or 0.0)
        cursor.execute("DELETE FROM customers WHERE id = ?", (dup_id,))

  if not clean_phone and clean_email:
    cursor.execute("SELECT phone FROM customers WHERE LOWER(TRIM(email)) = ?", (clean_email,))
    existing_by_email = cursor.fetchone()
    if existing_by_email and existing_by_email[0]:
      clean_phone = str(existing_by_email[0]).strip()
    else:
      digest_num = int(hashlib.sha256(clean_email.encode("utf-8")).hexdigest()[:8], 16) % 100000000
      clean_phone = f"90{digest_num:08d}"

  active_addr_str = ", ".join(p for p in (clean_house, clean_area, clean_town) if p)

  try:
    cursor.execute(
        """
        INSERT INTO customers (
            name, phone, email, area, house_no, locality_town,
            active_delivery_address, source, loyalty_points, marketing_opt_in,
            privacy_consented_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(phone) DO UPDATE SET
            name = COALESCE(NULLIF(excluded.name, ''), customers.name),
            email = COALESCE(NULLIF(excluded.email, ''), customers.email),
            area = COALESCE(NULLIF(excluded.area, ''), customers.area),
            house_no = COALESCE(NULLIF(excluded.house_no, ''), customers.house_no),
            locality_town = COALESCE(NULLIF(excluded.locality_town, ''), customers.locality_town),
            active_delivery_address = COALESCE(NULLIF(excluded.active_delivery_address, ''), customers.active_delivery_address),
            source = COALESCE(NULLIF(excluded.source, ''), customers.source),
            loyalty_points = COALESCE(customers.loyalty_points, 0.0) + excluded.loyalty_points,
            marketing_opt_in = CASE WHEN ? IS NOT NULL THEN excluded.marketing_opt_in ELSE COALESCE(customers.marketing_opt_in, 0) END,
            privacy_consented_at = COALESCE(NULLIF(excluded.privacy_consented_at, ''), customers.privacy_consented_at),
            updated_at = excluded.updated_at
        """,
        (
            clean_name,
            clean_phone,
            clean_email,
            clean_area,
            clean_house,
            clean_town,
            active_addr_str,
            clean_source,
            pts,
            mkt_val,
            consent_ts,
            now_ts,
            marketing_opt_in,
        ),
    )
  except sqlite3.OperationalError:
    cursor.execute("SELECT id, COALESCE(loyalty_points, 0.0) FROM customers WHERE phone = ?", (clean_phone,))
    existing = cursor.fetchone()
    if existing:
      cursor.execute(
          """
          UPDATE customers
          SET name = CASE WHEN ? != '' THEN ? ELSE name END,
              email = CASE WHEN ? != '' THEN ? ELSE email END,
              area = CASE WHEN ? != '' THEN ? ELSE area END,
              house_no = CASE WHEN ? != '' THEN ? ELSE house_no END,
              locality_town = CASE WHEN ? != '' THEN ? ELSE locality_town END,
              active_delivery_address = CASE WHEN ? != '' THEN ? ELSE COALESCE(active_delivery_address, '') END,
              source = CASE WHEN ? != '' THEN ? ELSE COALESCE(source, 'APK / Web') END,
              loyalty_points = ?,
              marketing_opt_in = CASE WHEN ? IS NOT NULL THEN ? ELSE COALESCE(marketing_opt_in, 0) END,
              privacy_consented_at = CASE WHEN ? != '' THEN ? ELSE COALESCE(privacy_consented_at, '') END,
              updated_at = ?
          WHERE phone = ?
          """,
          (
              clean_name,
              clean_name,
              clean_email,
              clean_email,
              clean_area,
              clean_area,
              clean_house,
              clean_house,
              clean_town,
              clean_town,
              active_addr_str,
              active_addr_str,
              clean_source,
              clean_source,
              float(existing[1] or 0.0) + pts,
              marketing_opt_in,
              mkt_val,
              consent_ts,
              consent_ts,
              now_ts,
              clean_phone,
          ),
      )
    else:
      cursor.execute(
          """
          INSERT INTO customers (
              name, phone, email, area, house_no, locality_town,
              active_delivery_address, source, loyalty_points, marketing_opt_in,
              privacy_consented_at, updated_at
          )
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          """,
          (
              clean_name,
              clean_phone,
              clean_email,
              clean_area,
              clean_house,
              clean_town,
              active_addr_str,
              clean_source,
              pts,
              mkt_val,
              consent_ts,
              now_ts,
          ),
      )


@customer_bp.route("/customer_login")
def customer_login():
  return render_template("customer_login.html")


@customer_bp.route("/api/send_otp", methods=["POST"])
def api_send_otp():
  if _is_rate_limited(f"otp_send:{_client_ip()}", 6, 300):
    return jsonify({"ok": False, "error": "Too many OTP requests. Please try again in a few minutes."}), 429
  data = request.get_json(silent=True) or {}
  email = (data.get("email") or "").strip().lower()
  if "@" not in email or "." not in email.split("@")[-1]:
    return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_otp_table(cursor, conn)
  _ensure_storefront_columns(cursor, conn)

  cursor.execute("SELECT expires_at FROM customer_email_otps WHERE email = ?", (email,))
  prev = cursor.fetchone()
  if prev and prev["expires_at"]:
    try:
      prev_exp = datetime.strptime(str(prev["expires_at"]), "%Y-%m-%d %H:%M:%S")
      issued_at = prev_exp - timedelta(minutes=5)
      if (datetime.utcnow() - issued_at).total_seconds() < 35:
        conn.close()
        return jsonify({"ok": False, "error": "Please wait 35 seconds before requesting another OTP."}), 429
    except Exception:
      pass

  otp_code = f"{random.randint(100000, 999999)}"
  sent_ok, status_msg = _send_email_otp(email, otp_code)
  if not sent_ok:
    conn.close()
    return jsonify({"ok": False, "error": status_msg}), 502

  expires_at = (datetime.utcnow() + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
  otp_digest = _hash_otp(email, otp_code)

  cursor.execute(
      """
      INSERT INTO customer_email_otps (email, otp_hash, expires_at, attempts)
      VALUES (?, ?, ?, 0)
      ON CONFLICT(email) DO UPDATE SET
          otp_hash = excluded.otp_hash,
          expires_at = excluded.expires_at,
          attempts = 0
      """,
      (email, otp_digest, expires_at),
  )
  _upsert_customer_record(cursor, email=email, source="APK OTP")
  conn.commit()
  conn.close()

  return jsonify({"ok": True, "message": f"6-digit OTP sent to {email}. Check your inbox (and Spam folder)."})


@customer_bp.route("/api/verify_otp", methods=["POST"])
def api_verify_otp():
  if _is_rate_limited(f"otp_verify:{_client_ip()}", 12, 300):
    return jsonify({"ok": False, "error": "Too many verification attempts. Please wait a few minutes."}), 429
  data = request.get_json(silent=True) or {}
  email = (data.get("email") or "").strip().lower()
  otp_code = "".join(ch for ch in str(data.get("otp") or "") if ch.isdigit())

  if "@" not in email or len(otp_code) != 6:
    return jsonify({"ok": False, "error": "Enter your email address and the 6-digit OTP."}), 400

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_otp_table(cursor, conn)
  _ensure_storefront_columns(cursor, conn)

  cursor.execute("SELECT otp_hash, expires_at, attempts FROM customer_email_otps WHERE email = ?", (email,))
  otp_row = cursor.fetchone()
  if not otp_row:
    conn.close()
    return jsonify({"ok": False, "error": "No active OTP found. Please request a new OTP."}), 400

  if int(otp_row["attempts"] or 0) >= 5:
    conn.close()
    return jsonify({"ok": False, "error": "Too many wrong attempts. Please resend a new OTP."}), 429

  now_utc = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
  if str(otp_row["expires_at"] or "") < now_utc:
    cursor.execute("DELETE FROM customer_email_otps WHERE email = ?", (email,))
    conn.commit()
    conn.close()
    return jsonify({"ok": False, "error": "OTP expired. Please click Resend OTP."}), 400

  if not hmac.compare_digest(str(otp_row["otp_hash"] or ""), _hash_otp(email, otp_code)):
    cursor.execute("UPDATE customer_email_otps SET attempts = attempts + 1 WHERE email = ?", (email,))
    conn.commit()
    conn.close()
    return jsonify({"ok": False, "error": "Incorrect OTP. Please check your email and try again."}), 400

  cursor.execute("DELETE FROM customer_email_otps WHERE email = ?", (email,))
  cursor.execute(
      "SELECT name, phone, email, area, house_no, locality_town FROM customers WHERE LOWER(email) = ?",
      (email,),
  )
  cust_row = cursor.fetchone()
  conn.commit()
  conn.close()

  if cust_row and (cust_row["name"] or "").strip() and ((cust_row["phone"] or "").strip() or (cust_row["email"] or "").strip()):
    return jsonify({
        "ok": True,
        "exists": True,
        "customer": {
            "name": cust_row["name"] or "",
            "phone": cust_row["phone"] or "",
            "email": cust_row["email"] or email,
            "area": cust_row["area"] or "",
            "house_no": cust_row["house_no"] or "",
            "locality_town": cust_row["locality_town"] or "Katol",
        },
    })

  return jsonify({"ok": True, "exists": False})


@customer_bp.route("/api/customer_lookup", methods=["POST"])
def api_customer_lookup():
  data = request.get_json(silent=True) or {}
  phone = _clean_phone_10(data.get("phone"))
  if len(phone) != 10:
    return jsonify({"found": False, "error": "Invalid 10-digit mobile number"}), 400

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  cursor.execute(
      "SELECT name, phone, email, area, house_no, locality_town FROM customers WHERE phone = ?",
      (phone,),
  )
  row = cursor.fetchone()
  conn.close()

  if not row:
    return jsonify({"found": False})

  return jsonify({
      "found": True,
      "customer": {
          "name": row["name"] or "",
          "phone": row["phone"] or phone,
          "email": row["email"] or "",
          "area": row["area"] or "",
          "house_no": row["house_no"] or "",
          "locality_town": row["locality_town"] or "Katol",
      },
  })


@customer_bp.route("/api/customer_signup", methods=["POST"])
def api_customer_signup():
  data = request.get_json(silent=True) or {}
  phone = _clean_phone_10(data.get("phone"))
  email = (data.get("email") or "").strip().lower()
  name = (data.get("name") or "").strip()
  area = (data.get("area") or "").strip()
  house_no = (data.get("house_no") or "").strip()
  locality_town = (data.get("locality_town") or "Katol").strip() or "Katol"
  source = (data.get("source") or "APK Login").strip() or "APK Login"
  marketing_opt_in = 1 if data.get("marketing_opt_in") else 0
  consented_at = (
      datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
      if data.get("privacy_accepted")
      else ""
  )

  if not name and not email and len(phone) != 10:
    return jsonify({"ok": False, "error": "Name, email, or 10-digit mobile number is required"}), 400

  conn = _connect_db(row_factory=False)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  _upsert_customer_record(
      cursor,
      name=name,
      phone=phone,
      email=email,
      area=area,
      house_no=house_no,
      locality_town=locality_town,
      source=source,
      add_points=0.0,
      marketing_opt_in=marketing_opt_in,
      privacy_consented_at=consented_at,
  )
  conn.commit()
  conn.close()

  return jsonify({
      "ok": True,
      "customer": {
          "name": name,
          "phone": phone,
          "email": email,
          "area": area,
          "house_no": house_no,
          "locality_town": locality_town,
          "source": source,
          "marketing_opt_in": bool(marketing_opt_in),
          "privacy_consented_at": consented_at,
      },
  })


@customer_bp.route("/api/customer_delivery_address", methods=["POST"])
def api_customer_delivery_address():
  try:
    data = request.get_json(silent=True) or {}
    phone = _clean_phone_10(data.get("phone"))
    email = (data.get("email") or "").strip().lower()
    name = (data.get("name") or "").strip()
    area = (data.get("area") or "").strip()
    house_no = (data.get("house_no") or "").strip()
    locality_town = (data.get("locality_town") or "Katol").strip() or "Katol"
    saved_addresses = data.get("saved_addresses")
    if not isinstance(saved_addresses, list):
      saved_addresses = []

    if not phone and not email:
      return jsonify({"ok": False, "error": "Phone or email is required."}), 400

    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_storefront_columns(cursor, conn)

    active_addr_text = ", ".join(p for p in (house_no, area, locality_town) if p)
    addresses_json_str = json.dumps(saved_addresses[:3], ensure_ascii=False)
    now_ist = _now_ist_str()

    if phone:
      cursor.execute(
          """
          UPDATE customers
             SET name = COALESCE(NULLIF(?, ''), name),
                 email = COALESCE(NULLIF(?, ''), email),
                 area = ?,
                 house_no = ?,
                 locality_town = ?,
                 active_delivery_address = ?,
                 saved_addresses_json = ?,
                 updated_at = ?
           WHERE phone = ?
          """,
          (
              name,
              email,
              area,
              house_no,
              locality_town,
              active_addr_text,
              addresses_json_str,
              now_ist,
              phone,
          ),
      )
    elif email:
      cursor.execute(
          """
          UPDATE customers
             SET name = COALESCE(NULLIF(?, ''), name),
                 area = ?,
                 house_no = ?,
                 locality_town = ?,
                 active_delivery_address = ?,
                 saved_addresses_json = ?,
                 updated_at = ?
           WHERE LOWER(TRIM(COALESCE(email, ''))) = ?
          """,
          (
              name,
              area,
              house_no,
              locality_town,
              active_addr_text,
              addresses_json_str,
              now_ist,
              email,
          ),
      )

    conn.commit()
    conn.close()
    return jsonify({
        "ok": True,
        "active_delivery_address": active_addr_text,
        "area": area,
        "house_no": house_no,
        "locality_town": locality_town,
    })
  except Exception as exc:
    return jsonify({"ok": False, "error": str(exc)}), 500


@customer_bp.route("/api/mobile/catalog", methods=["GET"])
def api_mobile_catalog():
  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  ensure_categories_table(cursor, conn)

  cursor.execute(
      "SELECT id, name, COALESCE(emoji, '🛒') AS emoji"
      " FROM categories"
      " WHERE COALESCE(is_active, 1) = 1"
      " ORDER BY sort_order ASC, id ASC"
  )
  categories = [dict(row) for row in cursor.fetchall()]

  cursor.execute(
      "SELECT id, barcode, name, pack_size, mrp, price, stock, gst_rate,"
      " batch_no, expiry_date, rack_location, category, image_url,"
      " COALESCE(is_best_deal, 0) AS is_best_deal"
      " FROM products"
      " WHERE stock > 0"
      " AND COALESCE(is_active, 1) = 1"
      " AND COALESCE(is_online, 1) = 1"
      " ORDER BY id ASC"
  )
  products = cursor.fetchall()
  active_offers = fetch_active_offers(cursor, conn)
  conn.close()

  grouped_map = {}
  grouped_products = []

  for p in products:
    base_name = (p["name"] or "").strip()
    pack_size = (p["pack_size"] or "").strip()
    mrp_val = float(p["mrp"] or p["price"] or 0.0)
    sell_val = float(p["price"] or 0.0)
    savings_val = max(0.0, round(mrp_val - sell_val, 2))
    is_deal = bool(int(p["is_best_deal"] or 0) == 1 or savings_val > 0)
    display_name = f"{base_name} ({pack_size})" if pack_size else base_name
    img_list = _parse_product_images(p["image_url"] or "", 5)
    first_img = img_list[0] if img_list else ""

    variant_info = {
        "id": p["id"],
        "barcode": p["barcode"] or "",
        "name": base_name,
        "display_name": display_name,
        "pack_size": pack_size or "Standard",
        "has_pack": bool(pack_size),
        "mrp": mrp_val,
        "price": sell_val,
        "savings": savings_val,
        "is_best_deal": is_deal,
        "stock": float(p["stock"] or 0),
        "gst": float(p["gst_rate"] if p["gst_rate"] is not None else 5.0),
        "category": p["category"] or "Essentials",
        "image_url": first_img,
        "images": img_list,
    }

    group_key = base_name.lower()
    if group_key not in grouped_map:
      group_entry = {
          "name": base_name,
          "category": variant_info["category"],
          "image_url": variant_info["image_url"],
          "images": variant_info.get("images") or ([] if not variant_info["image_url"] else [variant_info["image_url"]]),
          "is_best_deal": is_deal,
          "variants": [variant_info],
      }
      grouped_map[group_key] = group_entry
      grouped_products.append(group_entry)
    else:
      grouped_map[group_key]["variants"].append(variant_info)
      if is_deal:
        grouped_map[group_key]["is_best_deal"] = True
      if not grouped_map[group_key]["image_url"] and variant_info["image_url"]:
        grouped_map[group_key]["image_url"] = variant_info["image_url"]
      if len(grouped_map[group_key].get("images") or []) < 5:
        merged_imgs = list(grouped_map[group_key].get("images") or [])
        for u in (variant_info.get("images") or []):
          if u not in merged_imgs and len(merged_imgs) < 5:
            merged_imgs.append(u)
        grouped_map[group_key]["images"] = merged_imgs

  return jsonify({
      "ok": True,
      "categories": categories,
      "products": grouped_products,
      "offers": active_offers,
  })


@customer_bp.route("/api/mobile/orders", methods=["GET"])
def api_mobile_orders():
  phone = _clean_phone_10(request.args.get("phone"))
  email = (request.args.get("email") or "").strip().lower()
  if len(phone) != 10 and not email:
    return jsonify({"ok": False, "error": "Provide a 10-digit phone number or email address."}), 400

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)

  resolved_phone = phone
  if not resolved_phone and email:
    cursor.execute("SELECT phone FROM customers WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1", (email,))
    c_row = cursor.fetchone()
    if c_row and c_row["phone"]:
      resolved_phone = _clean_phone_10(c_row["phone"])

  if not resolved_phone:
    conn.close()
    return jsonify({"ok": True, "orders": []})

  cursor.execute(
      """
      SELECT id, bill_no, customer_name, customer_phone, delivery_address,
             items_summary, subtotal, gst_amount, total_amount,
             payment_mode, order_status, order_source, timestamp
      FROM bills
      WHERE REPLACE(REPLACE(TRIM(COALESCE(customer_phone, '')), '+91', ''), '-', '') LIKE ?
      ORDER BY id DESC
      LIMIT 30
      """,
      (f"%{resolved_phone}",),
  )
  orders = []
  for r in cursor.fetchall():
    b_id = int(r["id"])
    b_no = (str(r["bill_no"] or "").strip()) or f"ONL-{b_id:06d}"
    orders.append({
        "id": b_id,
        "bill_no": b_no,
        "customer_name": r["customer_name"] or "Online Customer",
        "customer_phone": r["customer_phone"] or resolved_phone,
        "delivery_address": r["delivery_address"] or "Katol",
        "items_summary": r["items_summary"] or "",
        "subtotal": round(float(r["subtotal"] or 0.0), 2),
        "gst_amount": round(float(r["gst_amount"] or 0.0), 2),
        "total_amount": round(float(r["total_amount"] or 0.0), 2),
        "payment_mode": r["payment_mode"] or "Online UPI",
        "order_status": r["order_status"] or "Unpacked",
        "order_source": r["order_source"] or "APK",
        "timestamp": r["timestamp"] or "",
        "receipt_url": url_for("customer.customer_receipt", bill_id=b_id),
    })

  conn.close()
  return jsonify({"ok": True, "orders": orders})


@customer_bp.route("/api/mobile/checkout", methods=["POST"])
def api_mobile_checkout():
  if _is_rate_limited(f"mob_checkout:{_client_ip()}", 20, 300):
    return jsonify({"ok": False, "error": "Too many checkout attempts. Please wait a moment."}), 429
  data = request.get_json(silent=True) or {}
  customer_name = (data.get("customer_name") or "Online Customer").strip()
  customer_phone = _clean_phone_10(data.get("customer_phone"))
  area = (data.get("area") or "").strip()
  house_no = (data.get("house_no") or "").strip()
  locality_town = (data.get("locality_town") or "Katol").strip() or "Katol"
  payment_mode = (data.get("payment_mode") or "Online UPI").strip()
  raw_items = data.get("items") or []

  if not isinstance(raw_items, list) or len(raw_items) == 0:
    return jsonify({"ok": False, "error": "Your cart is empty."}), 400

  address_parts = [p for p in [house_no, area, locality_town] if p]
  delivery_address = ", ".join(address_parts)

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  ensure_inventory_track_table(cursor, conn)

  hydrated_cart = {}
  for entry in raw_items:
    if not isinstance(entry, dict):
      continue
    try:
      p_id = int(float(entry.get("product_id")))
    except (TypeError, ValueError):
      continue
    qty = float(entry.get("qty") or 0)
    if qty <= 0:
      continue

    cursor.execute(
        "SELECT id, name, pack_size, price, gst_rate, COALESCE(stock, 0) AS stock FROM products WHERE id = ?",
        (p_id,),
    )
    prod = cursor.fetchone()
    if not prod:
      conn.close()
      return jsonify({"ok": False, "error": "One of the items in your cart is no longer available."}), 400

    raw_name = (prod["name"] or "").strip()
    pack_str = (prod["pack_size"] or "").strip()
    disp_name = f"{raw_name} ({pack_str})" if pack_str and f"({pack_str})" not in raw_name else raw_name
    avail_stock = float(prod["stock"] or 0.0)
    if qty > avail_stock:
      conn.close()
      return jsonify({
          "ok": False,
          "error": f"Only {avail_stock:g} left in stock for {disp_name} (requested {qty:g}).",
      }), 400

    hydrated_cart[str(p_id)] = {
        "product_id": p_id,
        "name": disp_name,
        "price": float(prod["price"] or 0.0),
        "qty": qty,
        "gst_rate": float(prod["gst_rate"] if prod["gst_rate"] is not None else 5.0),
    }

  if not hydrated_cart:
    conn.close()
    return jsonify({"ok": False, "error": "Your cart is empty."}), 400

  offer_calc = calculate_checkout_items_and_totals(cursor, conn, hydrated_cart)
  final_items = offer_calc["items"]
  subtotal = offer_calc["subtotal"]
  gst_total = offer_calc["gst_amount"]
  grand_total = offer_calc["grand_total"]
  items_summary = offer_calc["items_summary"] or "General Order"
  timestamp = _now_ist_str()

  cursor.execute(
      """
      INSERT INTO bills (
          customer_name, customer_phone, delivery_address, items_summary,
          subtotal, discount, gst_amount, total_amount,
          payment_mode, cash_tendered, change_returned, khata_status, order_status, order_source, timestamp
      )
      VALUES (?, ?, ?, ?, ?, 0.0, ?, ?, ?, 0.0, 0.0, 'Paid', 'Unpacked', 'APK', ?)
      """,
      (
          customer_name,
          customer_phone,
          delivery_address,
          items_summary,
          subtotal,
          gst_total,
          grand_total,
          payment_mode,
          timestamp,
      ),
  )
  bill_id = cursor.lastrowid
  inv_no = f"APK-{bill_id:06d}"
  cursor.execute(
      "UPDATE bills SET bill_no = ? WHERE id = ? AND (bill_no IS NULL OR TRIM(bill_no) = '')",
      (inv_no, bill_id),
  )

  for item in final_items:
    cursor.execute(
        """
        INSERT INTO bill_items (bill_id, item_name, price, qty, gst_rate, total)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            bill_id,
            item["name"],
            item["price"],
            item["qty"],
            item["gst_rate"],
            item["total"],
        ),
    )

  apply_stock_and_tracks_for_items(
      cursor,
      conn,
      final_items,
      source=f"{STORE_BRAND_NAME} APK",
      reference_id=inv_no,
      record_track_fn=record_inventory_track,
  )

  if customer_phone:
    earned_points = round(grand_total / 100.0, 2)
    _upsert_customer_record(
        cursor,
        name=customer_name,
        phone=customer_phone,
        area=area,
        house_no=house_no,
        locality_town=locality_town,
        source="APK",
        add_points=earned_points,
    )

  conn.commit()
  conn.close()

  return jsonify({
      "ok": True,
      "bill_id": bill_id,
      "bill_no": inv_no,
      "subtotal": subtotal,
      "gst_amount": gst_total,
      "total_amount": grand_total,
      "receipt_url": url_for("customer.customer_receipt", bill_id=bill_id, placed=1, _external=True),
  })


@customer_bp.route("/.well-known/assetlinks.json")
def assetlinks_json():
  payload = """[
    {
      "relation": ["delegate_permission/common.handle_all_urls"],
      "target": {
        "namespace": "android_app",
        "package_name": "com.onrender.swaraj_grocery.twa",
        "sha256_cert_fingerprints": [
          "F2:F0:C4:28:B9:C1:57:26:5E:AD:39:C1:D8:C8:E2:52:DD:30:81:73:55:57:C9:11:38:AA:21:4F:F4:29:ED:19",
          "0F:3F:39:8A:A1:B5:1D:6A:FD:2F:03:7F:C5:24:C4:EC:CF:F1:B5:48:F7:84:F6:47:5E:A9:1C:14:C6:08:C9:5D"
        ]
      }
    }
  ]"""
  return Response(payload, mimetype="application/json")


@customer_bp.route("/sw.js")
def service_worker():
  response = send_from_directory("static", "sw.js", mimetype="application/javascript")
  response.headers["Service-Worker-Allowed"] = "/"
  return _apply_security_headers(response)


@customer_bp.route("/privacy")
def privacy_policy():
  html_doc = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Privacy Policy - Nabira's Shree Super Market</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-100 font-sans p-4 md:p-8 text-slate-900">
  <div class="max-w-2xl mx-auto bg-white p-6 md:p-8 rounded-3xl shadow-md border border-slate-200 space-y-4 text-xs leading-relaxed">
    <div class="flex justify-between items-center border-b border-slate-200 pb-4">
      <div>
        <span class="text-[10px] font-extrabold uppercase tracking-wider text-emerald-700 bg-emerald-50 px-2.5 py-1 rounded-full">Nabira's Shree Super Market • Katol</span>
        <h1 class="text-xl font-black text-slate-900 mt-1.5">Privacy Policy</h1>
      </div>
      <a href="/" class="bg-slate-100 hover:bg-slate-200 text-slate-800 px-3.5 py-2 rounded-xl font-bold transition">← Back to Store</a>
    </div>
    <p class="text-slate-600"><strong>Nabira's Shree Super Market</strong> respects your privacy. When you place an online grocery order, we collect only the details needed to prepare and deliver your order:</p>
    <ul class="list-disc pl-5 space-y-1.5 text-slate-700">
      <li><strong>Contact &amp; Delivery Details:</strong> Your name, email, phone/WhatsApp number, area, house number, and locality/town in Katol are used strictly for order confirmation, doorstep delivery, and invoice generation.</li>
      <li><strong>Order &amp; Payment Records:</strong> Selected grocery items, quantities, tax breakdown, and payment mode (Online UPI or Cash on Delivery) are recorded for billing and order fulfillment.</li>
      <li><strong>No Third-Party Ad Selling:</strong> We do not sell or rent your personal contact details to third-party advertisers.</li>
    </ul>
    <p class="text-slate-500 pt-2 border-t border-slate-100">For questions regarding an order or your data, contact Nabira's Shree Super Market in Katol.</p>
  </div>
</body>
</html>"""
  return html_doc


@customer_bp.route("/")
def customer_shop():
  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  ensure_categories_table(cursor, conn)

  cursor.execute(
      "SELECT id, name, COALESCE(emoji, '🛒') AS emoji"
      " FROM categories"
      " WHERE COALESCE(is_active, 1) = 1"
      " ORDER BY sort_order ASC, id ASC"
  )
  categories = [dict(row) for row in cursor.fetchall()]

  cursor.execute(
      "SELECT id, barcode, name, pack_size, mrp, price, stock, gst_rate,"
      " batch_no, expiry_date, rack_location, category, image_url,"
      " COALESCE(is_best_deal, 0) AS is_best_deal"
      " FROM products"
      " WHERE stock > 0"
      " AND COALESCE(is_active, 1) = 1"
      " AND COALESCE(is_online, 1) = 1"
      " ORDER BY id ASC"
  )
  products = cursor.fetchall()
  active_offers = fetch_active_offers(cursor, conn)
  conn.close()

  grouped_map = {}
  grouped_products = []

  for p in products:
    base_name = (p["name"] or "").strip()
    pack_size = (p["pack_size"] or "").strip()
    mrp_val = float(p["mrp"] or p["price"] or 0.0)
    sell_val = float(p["price"] or 0.0)
    savings_val = max(0.0, round(mrp_val - sell_val, 2))
    is_deal = bool(int(p["is_best_deal"] or 0) == 1 or savings_val > 0)
    display_name = f"{base_name} ({pack_size})" if pack_size else base_name
    img_list = _parse_product_images(p["image_url"] or "", 5)
    first_img = img_list[0] if img_list else ""

    variant_info = {
        "id": p["id"],
        "name": base_name,
        "display_name": display_name,
        "pack_size": pack_size or "Standard",
        "has_pack": bool(pack_size),
        "mrp": mrp_val,
        "price": sell_val,
        "savings": savings_val,
        "is_best_deal": is_deal,
        "stock": int(p["stock"] or 0),
        "gst": float(p["gst_rate"] if p["gst_rate"] is not None else 5.0),
        "category": p["category"] or "Essentials",
        "image_url": first_img,
        "images": img_list,
    }

    group_key = base_name.lower()
    if group_key not in grouped_map:
      group_entry = {
          "name": base_name,
          "category": variant_info["category"],
          "image_url": variant_info["image_url"],
          "images": variant_info.get("images") or ([] if not variant_info["image_url"] else [variant_info["image_url"]]),
          "is_best_deal": is_deal,
          "variants": [variant_info],
      }
      grouped_map[group_key] = group_entry
      grouped_products.append(group_entry)
    else:
      grouped_map[group_key]["variants"].append(variant_info)
      if is_deal:
        grouped_map[group_key]["is_best_deal"] = True
      if not grouped_map[group_key]["image_url"] and variant_info["image_url"]:
        grouped_map[group_key]["image_url"] = variant_info["image_url"]
      if len(grouped_map[group_key].get("images") or []) < 5:
        merged_imgs = list(grouped_map[group_key].get("images") or [])
        for u in (variant_info.get("images") or []):
          if u not in merged_imgs and len(merged_imgs) < 5:
            merged_imgs.append(u)
        grouped_map[group_key]["images"] = merged_imgs

  promo_banners = []
  try:
    b_conn = sqlite3.connect(DB_PATH, timeout=30)
    b_conn.row_factory = sqlite3.Row
    b_cur = b_conn.cursor()
    b_cur.execute("SELECT slot, badge, title, subtitle, cta_text, image_url, COALESCE(grad_start, '#0f766e') AS grad_start, COALESCE(grad_end, '#059669') AS grad_end FROM promo_banners ORDER BY slot ASC")
    promo_banners = [dict(r) for r in b_cur.fetchall()]
    b_conn.close()
  except Exception:
    promo_banners = []

  return render_template(
      "customer_shop.html",
      products=products,
      grouped_products=grouped_products,
      categories=categories,
      active_offers=active_offers,
      promo_banners=promo_banners,
  )


@customer_bp.route("/online_checkout", methods=["POST"])
def online_checkout():
  try:
    customer_name = (request.form.get("customer_name") or "Online Customer").strip()
    customer_phone = _clean_phone_10(request.form.get("customer_phone"))

    area = (request.form.get("area") or "").strip()
    house_no = (request.form.get("house_no") or "").strip()
    locality_town = (request.form.get("locality_town") or "Katol").strip() or "Katol"

    address_parts = [p for p in [house_no, area, locality_town] if p]
    delivery_address = ", ".join(address_parts)

    payment_mode = request.form.get("payment_mode", "Online UPI")
    cart_data_json = request.form.get("cart_data", "{}")

    try:
      raw_cart = json.loads(cart_data_json)
    except Exception:
      raw_cart = {}

    if not raw_cart:
      flash("Your online cart is empty!")
      return redirect(url_for("customer.customer_shop"))

    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_storefront_columns(cursor, conn)
    ensure_inventory_track_table(cursor, conn)

    hydrated_cart = {}
    for key, entry in (raw_cart.items() if isinstance(raw_cart, dict) else []):
      if not isinstance(entry, dict) or entry.get("is_free_offer"):
        continue
      try:
        p_id = int(float(entry.get("product_id") or key))
      except (TypeError, ValueError):
        continue
      qty = float(entry.get("qty") or 1)
      if qty <= 0:
        continue

      cursor.execute(
          "SELECT id, name, pack_size, price, gst_rate, COALESCE(stock, 0) AS stock FROM products WHERE id = ?",
          (p_id,),
      )
      prod = cursor.fetchone()
      if prod:
        raw_name = (prod["name"] or "").strip()
        pack_str = (prod["pack_size"] or "").strip()
        disp_name = f"{raw_name} ({pack_str})" if pack_str and f"({pack_str})" not in raw_name else raw_name
        price_val = float(prod["price"] or 0.0)
        gst_val = float(prod["gst_rate"] if prod["gst_rate"] is not None else 5.0)
        avail_stock = float(prod["stock"] or 0.0)
        if qty > avail_stock:
          conn.close()
          if avail_stock <= 0:
            flash(f"⚠️ {disp_name} just went out of stock!")
          else:
            flash(f"⚠️ Only {avail_stock:g} left in stock for {disp_name} (you requested {qty:g}).")
          return redirect(url_for("customer.customer_shop"))
      else:
        conn.close()
        flash("⚠️ One of the items in your cart is no longer available.")
        return redirect(url_for("customer.customer_shop"))

      hydrated_cart[str(p_id)] = {
          "product_id": p_id,
          "name": disp_name,
          "price": price_val,
          "qty": qty,
          "gst_rate": gst_val,
      }

    if not hydrated_cart:
      conn.close()
      flash("Your online cart is empty!")
      return redirect(url_for("customer.customer_shop"))

    offer_calc = calculate_checkout_items_and_totals(cursor, conn, hydrated_cart)
    final_items = offer_calc["items"]
    subtotal = offer_calc["subtotal"]
    gst_total = offer_calc["gst_amount"]
    grand_total = offer_calc["grand_total"]
    items_summary = offer_calc["items_summary"] or "General Order"
    timestamp = _now_ist_str()

    cursor.execute(
        """
            INSERT INTO bills (
                customer_name, customer_phone, delivery_address, items_summary,
                subtotal, discount, gst_amount, total_amount,
                payment_mode, cash_tendered, change_returned, khata_status, order_status, order_source, timestamp
            )
            VALUES (?, ?, ?, ?, ?, 0.0, ?, ?, ?, 0.0, 0.0, 'Paid', 'Unpacked', 'Online', ?)
        """,
        (
            customer_name,
            customer_phone,
            delivery_address,
            items_summary,
            subtotal,
            gst_total,
            grand_total,
            payment_mode,
            timestamp,
        ),
    )
    bill_id = cursor.lastrowid
    inv_no = f"ONL-{bill_id:06d}"
    cursor.execute(
        "UPDATE bills SET bill_no = ? WHERE id = ? AND (bill_no IS NULL OR TRIM(bill_no) = '')",
        (inv_no, bill_id),
    )

    for item in final_items:
      cursor.execute(
          """
                INSERT INTO bill_items (bill_id, item_name, price, qty, gst_rate, total)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
          (
              bill_id,
              item["name"],
              item["price"],
              item["qty"],
              item["gst_rate"],
              item["total"],
          ),
      )

    apply_stock_and_tracks_for_items(
        cursor,
        conn,
        final_items,
        source="Online Store",
        reference_id=inv_no,
        record_track_fn=record_inventory_track,
    )

    if customer_phone:
      earned_points = round(grand_total / 100.0, 2)
      _upsert_customer_record(
          cursor,
          name=customer_name,
          phone=customer_phone,
          area=area,
          house_no=house_no,
          locality_town=locality_town,
          source="Online",
          add_points=earned_points,
      )

    conn.commit()
    conn.close()

    return redirect(
        url_for("customer.customer_receipt", bill_id=bill_id, placed=1)
    )

  except Exception as e:
    return (
        f"<h3 style='color:red;'>Checkout Error: {str(e)}</h3><p><a"
        " href='/'>Return to Store</a></p>"
    ), 500


@customer_bp.route("/customer_receipt/<int:bill_id>")
def customer_receipt(bill_id):
  try:
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_storefront_columns(cursor, conn)

    cursor.execute("""
        SELECT
            id, bill_no, customer_name, customer_phone, items_summary,
            subtotal, discount, gst_amount, total_amount,
            payment_mode, cash_tendered, change_returned, khata_status,
            timestamp, delivery_address, order_status
        FROM bills
        WHERE id = ?
    """, (bill_id,))
    raw_bill = cursor.fetchone()

    if not raw_bill:
      conn.close()
      flash("❌ Invoice not found or order not placed yet!")
      return redirect(url_for("customer.customer_shop"))

    def _f(val):
      if val is None:
        return 0.0
      try:
        return float(val)
      except (ValueError, TypeError):
        return 0.0

    real_bill_no = (str(raw_bill["bill_no"] or "").strip()) or f"ONL-{int(raw_bill['id']):06d}"
    delivery_address = (str(raw_bill["delivery_address"] or "").strip())
    order_status = (str(raw_bill["order_status"] or "Unpacked").strip())

    bill = [
        raw_bill["id"],
        raw_bill["customer_name"] or "Online Customer",
        raw_bill["customer_phone"] or "",
        raw_bill["items_summary"] or "",
        _f(raw_bill["subtotal"]),
        _f(raw_bill["discount"]),
        _f(raw_bill["gst_amount"]),
        _f(raw_bill["total_amount"]),
        raw_bill["payment_mode"] or "Online UPI",
        _f(raw_bill["cash_tendered"]),
        _f(raw_bill["change_returned"]),
        raw_bill["khata_status"] or "Paid",
        raw_bill["timestamp"] or "",
        real_bill_no,
        order_status,
    ]

    cursor.execute(
        "SELECT item_name, price, qty, gst_rate, total FROM bill_items WHERE bill_id = ?",
        (bill_id,),
    )
    raw_items = cursor.fetchall()

    items = []
    for item in raw_items:
      items.append((
          item["item_name"],
          _f(item["price"]),
          int(_f(item["qty"]) or 1),
          _f(item["gst_rate"]) if item["gst_rate"] is not None else 5.0,
          _f(item["total"]),
      ))

    settings_dict = {
        "store_name": STORE_BRAND_NAME,
        "store_address": "Main Road, Katol, Nagpur, Maharashtra",
        "gstin": "27AAAAA0000A1Z5",
        "phone": "7350983323",
        "receipt_header": f"Thank you for shopping at {STORE_BRAND_NAME}!",
        "receipt_footer": "Goods once sold will be replaced within 3 days.",
    }

    try:
      cursor.execute("CREATE TABLE IF NOT EXISTS store_settings (key TEXT PRIMARY KEY, value TEXT)")
      cursor.execute("SELECT key, value FROM store_settings")
      rows = cursor.fetchall()
      for r in rows:
        if r["key"] and r["value"]:
          settings_dict[r["key"]] = r["value"]
    except Exception:
      pass

    conn.close()
    order_placed = request.args.get("placed") == "1"
    return render_template(
        "receipt.html",
        bill=bill,
        bill_no=real_bill_no,
        items=items,
        settings=settings_dict,
        delivery_address=delivery_address,
        order_placed=order_placed,
    )

  except Exception as exc:
    try:
      conn.close()
    except Exception:
      pass
    return (
        "<h3>Receipt Render Fallback</h3>"
        f"<p>Order #" + str(bill_id) + " was saved. Details: " + str(exc) + "</p>"
        "<p><a href='/'>Return to Store</a></p>",
        200,
    )


@customer_bp.route("/api/customer_wallet")
def api_customer_wallet():
  phone = _clean_phone_10(request.args.get("phone"))
  email = str(request.args.get("email") or "").strip().lower()
  subtotal = float(request.args.get("subtotal") or 0.0)
  min_order = 500.0

  conn = _connect_db(row_factory=False)
  cur = conn.cursor()
  balance = 0.0
  try:
    if phone:
      cur.execute("SELECT COALESCE(loyalty_points, 0.0) FROM customers WHERE phone = ? ORDER BY id DESC LIMIT 1", (phone,))
      r = cur.fetchone()
      if r:
        balance = round(float(r[0] or 0.0), 2)
    if balance <= 0 and email:
      cur.execute("SELECT COALESCE(loyalty_points, 0.0) FROM customers WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1", (email,))
      r = cur.fetchone()
      if r:
        balance = round(float(r[0] or 0.0), 2)
  except sqlite3.OperationalError:
    balance = 0.0
  finally:
    conn.close()

  eligible = balance > 0 and subtotal >= min_order
  applicable = min(balance, max(0.0, subtotal)) if eligible else 0.0
  return jsonify({
      "ok": True,
      "balance": balance,
      "min_order": min_order,
      "eligible": eligible,
      "applicable": round(applicable, 2),
      "remaining_for_min": round(max(0.0, min_order - subtotal), 2),
  })


@customer_bp.route("/api/reverse_geocode", methods=["GET"])
def api_reverse_geocode():
  lat = (request.args.get("lat") or "").strip()
  lon = (request.args.get("lon") or "").strip()
  q = (request.args.get("q") or "").strip()
  headers = {"User-Agent": "NabirasShreeSuperMarket-Katol/1.0 (oamindustriesho.in)"}

  try:
    if lat and lon:
      url = (
          "https://nominatim.openstreetmap.org/reverse?"
          + urllib.parse.urlencode({
              "format": "jsonv2",
              "lat": lat,
              "lon": lon,
              "addressdetails": 1,
              "zoom": 18,
          })
      )
      req = urllib.request.Request(url, headers=headers)
      with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
      addr = data.get("address") or {}
      house = addr.get("house_number") or addr.get("building") or addr.get("amenity") or ""
      street_parts = [
          addr.get("road"),
          addr.get("neighbourhood"),
          addr.get("suburb"),
          addr.get("quarter"),
          addr.get("residential"),
      ]
      seen = []
      for part in street_parts:
        if part and part not in seen:
          seen.append(part)
      area_str = ", ".join(seen) or data.get("name") or ""
      town = (
          addr.get("town")
          or addr.get("city")
          or addr.get("village")
          or addr.get("county")
          or "Katol"
      )
      postcode = addr.get("postcode") or ""
      return jsonify({
          "ok": True,
          "house_no": house,
          "area": area_str,
          "locality_town": town,
          "postcode": postcode,
          "display_name": data.get("display_name") or area_str,
      })

    if q:
      search_q = q if "katol" in q.lower() else f"{q}, Katol, Maharashtra"
      url = (
          "https://nominatim.openstreetmap.org/search?"
          + urllib.parse.urlencode({
              "format": "jsonv2",
              "q": search_q,
              "addressdetails": 1,
              "limit": 6,
              "countrycodes": "in",
          })
      )
      req = urllib.request.Request(url, headers=headers)
      with urllib.request.urlopen(req, timeout=8) as resp:
        items = json.loads(resp.read().decode("utf-8", errors="ignore"))
      results = []
      for item in items:
        addr = item.get("address") or {}
        parts = [
            item.get("name"),
            addr.get("road"),
            addr.get("neighbourhood"),
            addr.get("suburb"),
        ]
        dedup = []
        for p in parts:
          if p and p not in dedup:
            dedup.append(p)
        results.append({
            "area": ", ".join(dedup) or item.get("display_name", "").split(",")[0],
            "town": addr.get("town") or addr.get("city") or addr.get("village") or "Katol",
            "display_name": item.get("display_name") or "",
        })
      return jsonify({"ok": True, "results": results})

    return jsonify({"ok": False, "error": "Provide lat/lon or q"}), 400
  except Exception as exc:
    return jsonify({"ok": False, "error": f"Location lookup failed: {exc}"}), 502


def _ensure_notifications_table(cursor, conn):
  cursor.execute("""
      CREATE TABLE IF NOT EXISTS apk_notifications (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT NOT NULL,
          body TEXT NOT NULL,
          tag TEXT DEFAULT 'OFFER',
          created_at TEXT NOT NULL
      )
  """)
  conn.commit()


@customer_bp.route("/api/notifications/latest", methods=["GET"])
def api_notifications_latest():
  since_id = int(request.args.get("since_id") or 0)
  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_notifications_table(cursor, conn)
  cursor.execute(
      "SELECT id, title, body, tag, created_at FROM apk_notifications WHERE id > ? ORDER BY id ASC LIMIT 10",
      (since_id,),
  )
  rows = [dict(r) for r in cursor.fetchall()]
  conn.close()
  return jsonify({"ok": True, "notifications": rows})


@customer_bp.route("/api/notifications/send", methods=["POST"])
def api_notifications_send():
  data = request.get_json(silent=True) or {}
  title = (data.get("title") or "").strip()
  body = (data.get("body") or "").strip()
  tag = (data.get("tag") or "OFFER").strip().upper()
  if not title or not body:
    return jsonify({"ok": False, "error": "Title and message are required."}), 400
  now_str = _now_ist_str()
  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_notifications_table(cursor, conn)
  cursor.execute(
      "INSERT INTO apk_notifications (title, body, tag, created_at) VALUES (?, ?, ?, ?)",
      (title, body, tag, now_str),
  )
  new_id = cursor.lastrowid
  conn.commit()
  conn.close()
  return jsonify({"ok": True, "id": new_id, "message": "Offer notification published to APK users."})


def haversine_km(lat1, lon1, lat2, lon2):
  r = 6371.0
  p1 = math.radians(float(lat1))
  p2 = math.radians(float(lat2))
  dp = math.radians(float(lat2) - float(lat1))
  dl = math.radians(float(lon2) - float(lon1))
  a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
  return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


@customer_bp.route("/api/store_location", methods=["GET"])
def api_store_location():
  lat = request.args.get("lat")
  lon = request.args.get("lon")
  distance_km = None
  if lat and lon:
    try:
      distance_km = haversine_km(NABIRA_STORE_LAT, NABIRA_STORE_LON, lat, lon)
    except Exception:
      distance_km = None
  return jsonify({
      "ok": True,
      "store_name": STORE_BRAND_NAME,
      "town": "Katol",
      "lat": NABIRA_STORE_LAT,
      "lon": NABIRA_STORE_LON,
      "maps_url": f"https://www.google.com/maps?q={NABIRA_STORE_LAT},{NABIRA_STORE_LON}",
      "distance_km": distance_km,
  })


@customer_bp.route("/api/check_delivery_radius", methods=["POST", "GET"])
def api_check_delivery_radius():
  data = request.get_json(silent=True) or {}
  lat = data.get("lat") or request.args.get("lat")
  lon = data.get("lon") or request.args.get("lon")
  area = (data.get("area") or request.args.get("area") or "").strip()
  town = (data.get("locality_town") or request.args.get("town") or "Katol").strip()

  distance_km = None
  resolved_label = ""

  if lat is not None and lon is not None and str(lat).strip() and str(lon).strip():
    try:
      distance_km = haversine_km(NABIRA_STORE_LAT, NABIRA_STORE_LON, float(lat), float(lon))
    except Exception:
      distance_km = None

  if distance_km is None and area:
    try:
      query_str = area if "katol" in area.lower() else f"{area}, {town}, Maharashtra, India"
      url = (
          "https://nominatim.openstreetmap.org/search?"
          + urllib.parse.urlencode({
              "format": "jsonv2",
              "q": query_str,
              "limit": 1,
              "countrycodes": "in",
          })
      )
      req = urllib.request.Request(
          url,
          headers={"User-Agent": "NabirasShreeSuperMarket-Katol/1.0 (oamindustriesho.in)"},
      )
      with urllib.request.urlopen(req, timeout=7) as resp:
        hits = json.loads(resp.read().decode("utf-8", errors="ignore"))
      if hits:
        hit_lat = float(hits[0]["lat"])
        hit_lon = float(hits[0]["lon"])
        distance_km = haversine_km(NABIRA_STORE_LAT, NABIRA_STORE_LON, hit_lat, hit_lon)
        resolved_label = hits[0].get("display_name") or ""
    except Exception:
      distance_km = None

  if distance_km is None:
    is_katol = ("katol" in town.lower()) or ("katol" in area.lower())
    return jsonify({
        "ok": True,
        "deliverable": is_katol,
        "distance_km": None,
        "max_km": NABIRA_MAX_DELIVERY_KM,
        "message": (
            f"Deliverable in {town} (within {int(NABIRA_MAX_DELIVERY_KM)} km store zone)."
            if is_katol
            else f"Sorry, doorstep delivery is only available within {int(NABIRA_MAX_DELIVERY_KM)} km of {STORE_BRAND_NAME}, Katol."
        ),
    })

  deliverable = distance_km <= NABIRA_MAX_DELIVERY_KM
  return jsonify({
      "ok": True,
      "deliverable": deliverable,
      "distance_km": distance_km,
      "max_km": NABIRA_MAX_DELIVERY_KM,
      "resolved_label": resolved_label,
      "message": (
          f"Deliverable ({distance_km} km from store • within {int(NABIRA_MAX_DELIVERY_KM)} km limit)."
          if deliverable
          else f"Out of delivery range ({distance_km} km away). We deliver within {int(NABIRA_MAX_DELIVERY_KM)} km of Katol store."
      ),
  })


@customer_bp.route("/api/customer_delete", methods=["POST"])
def api_customer_delete():
  data = request.get_json(silent=True) or {}
  phone = _clean_phone_10(data.get("phone"))
  email = (data.get("email") or "").strip().lower()

  if len(phone) != 10 and ("@" not in email):
    return jsonify({"ok": False, "error": "Provide a valid phone number or email to delete account."}), 400

  conn = _connect_db(row_factory=False)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)
  _ensure_otp_table(cursor, conn)

  try:
    if len(phone) == 10 and email:
      cursor.execute(
          "DELETE FROM customers WHERE phone = ? OR LOWER(TRIM(email)) = ?",
          (phone, email),
      )
      cursor.execute("DELETE FROM customer_email_otps WHERE LOWER(TRIM(email)) = ?", (email,))
    elif len(phone) == 10:
      cursor.execute("DELETE FROM customers WHERE phone = ?", (phone,))
    else:
      cursor.execute("DELETE FROM customers WHERE LOWER(TRIM(email)) = ?", (email,))
      cursor.execute("DELETE FROM customer_email_otps WHERE LOWER(TRIM(email)) = ?", (email,))
    conn.commit()
  finally:
    conn.close()

  return jsonify({"ok": True, "message": "Account deleted permanently."})


def _decode_jwt_unverified_payload(token: str) -> dict:
  parts = str(token or "").split(".")
  if len(parts) != 3:
    return {}
  try:
    b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
    raw = base64.urlsafe_b64decode(b64.encode("ascii"))
    return json.loads(raw.decode("utf-8", errors="ignore")) or {}
  except Exception:
    return {}


def _verify_google_id_token(id_token: str) -> tuple[bool, dict, str]:
  token = (id_token or "").strip()
  if not token:
    return False, {}, "Missing Google ID token."

  expected_client_id = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
  try:
    url = "https://oauth2.googleapis.com/tokeninfo?id_token=" + urllib.parse.quote(token)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
      info = json.loads(resp.read().decode("utf-8", errors="ignore"))
  except urllib.error.HTTPError as exc:
    return False, {}, f"Google token rejected ({exc.code})."
  except Exception as exc:
    return False, {}, f"Google verification network error: {exc}"

  aud = str(info.get("aud") or "").strip()
  email = str(info.get("email") or "").strip().lower()
  email_verified = str(info.get("email_verified") or "").lower() in ("true", "1")
  if expected_client_id and aud and aud != expected_client_id:
    return False, {}, "Google Client ID mismatch."
  if not email or "@" not in email or not email_verified:
    return False, {}, "Google account email is missing or unverified."

  return True, {
      "email": email,
      "name": str(info.get("name") or "").strip(),
      "sub": str(info.get("sub") or "").strip(),
  }, ""


def _verify_apple_identity_token(id_token: str, fallback_email: str = "", fallback_name: str = "") -> tuple[bool, dict, str]:
  token = (id_token or "").strip()
  if not token:
    return False, {}, "Missing Apple identity token."

  claims = _decode_jwt_unverified_payload(token)
  if not claims:
    return False, {}, "Malformed Apple identity token."

  iss = str(claims.get("iss") or "").strip()
  if iss != "https://appleid.apple.com":
    return False, {}, "Invalid Apple token issuer."

  expected_apple_id = (os.environ.get("APPLE_CLIENT_ID") or os.environ.get("APPLE_SERVICE_ID") or "").strip()
  aud = str(claims.get("aud") or "").strip()
  if expected_apple_id and aud and aud != expected_apple_id:
    return False, {}, "Apple Service/Bundle ID mismatch."

  try:
    exp_ts = int(claims.get("exp") or 0)
    if exp_ts and exp_ts < int(datetime.utcnow().timestamp()) - 60:
      return False, {}, "Apple sign-in session expired. Please try again."
  except Exception:
    pass

  email = str(claims.get("email") or fallback_email or "").strip().lower()
  sub = str(claims.get("sub") or "").strip()
  if not email and sub:
    email = f"apple_{sub[:16]}@privaterelay.appleid.com"
  if not email:
    return False, {}, "Apple account email could not be resolved."

  return True, {
      "email": email,
      "name": (fallback_name or "").strip(),
      "sub": sub,
  }, ""


@customer_bp.route("/api/auth/config", methods=["GET"])
def api_auth_config():
  return jsonify({
      "ok": True,
      "google_client_id": (os.environ.get("GOOGLE_CLIENT_ID") or "").strip(),
      "apple_client_id": (os.environ.get("APPLE_CLIENT_ID") or os.environ.get("APPLE_SERVICE_ID") or "").strip(),
      "apple_redirect_uri": (os.environ.get("APPLE_REDIRECT_URI") or url_for("customer.customer_login", _external=True)).strip(),
  })


@customer_bp.route("/api/auth/google", methods=["POST"])
def api_auth_google():
  if _is_rate_limited(f"auth_google:{_client_ip()}", 15, 300):
    return jsonify({"ok": False, "error": "Too many sign-in attempts. Please try again shortly."}), 429
  data = request.get_json(silent=True) or {}
  id_token = str(data.get("credential") or data.get("id_token") or "").strip()
  marketing_opt_in = 1 if data.get("marketing_opt_in") else 0
  consented_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")

  ok, profile_data, err_msg = _verify_google_id_token(id_token)
  if not ok:
    return jsonify({"ok": False, "error": err_msg}), 401

  email = profile_data["email"]
  google_name = profile_data.get("name") or ""

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)

  cursor.execute(
      "SELECT name, phone, email, area, house_no, locality_town FROM customers WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1",
      (email,),
  )
  cust_row = cursor.fetchone()

  if cust_row and (cust_row["name"] or "").strip() and (len(_clean_phone_10(cust_row["phone"])) == 10 or (cust_row["email"] or "").strip()):
    _upsert_customer_record(
        cursor,
        name=cust_row["name"],
        phone=cust_row["phone"],
        email=email,
        area=cust_row["area"] or "",
        house_no=cust_row["house_no"] or "",
        locality_town=cust_row["locality_town"] or "Katol",
        source="Google One-Tap",
        marketing_opt_in=marketing_opt_in,
        privacy_consented_at=consented_at,
    )
    conn.commit()
    conn.close()
    return jsonify({
        "ok": True,
        "exists": True,
        "provider": "google",
        "customer": {
            "name": cust_row["name"] or google_name,
            "phone": _clean_phone_10(cust_row["phone"]),
            "email": email,
            "area": cust_row["area"] or "",
            "house_no": cust_row["house_no"] or "",
            "locality_town": cust_row["locality_town"] or "Katol",
        },
    })

  conn.close()
  return jsonify({
      "ok": True,
      "exists": False,
      "provider": "google",
      "prefill": {
          "email": email,
          "name": google_name,
      },
  })


@customer_bp.route("/api/auth/apple", methods=["POST"])
def api_auth_apple():
  data = request.get_json(silent=True) or {}
  id_token = str(data.get("id_token") or data.get("identityToken") or "").strip()
  fallback_email = str(data.get("email") or "").strip().lower()
  fallback_name = str(data.get("name") or "").strip()
  marketing_opt_in = 1 if data.get("marketing_opt_in") else 0
  consented_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")

  ok, profile_data, err_msg = _verify_apple_identity_token(
      id_token,
      fallback_email=fallback_email,
      fallback_name=fallback_name,
  )
  if not ok:
    return jsonify({"ok": False, "error": err_msg}), 401

  email = profile_data["email"]
  apple_name = profile_data.get("name") or fallback_name

  conn = _connect_db(row_factory=True)
  cursor = conn.cursor()
  _ensure_storefront_columns(cursor, conn)

  cursor.execute(
      "SELECT name, phone, email, area, house_no, locality_town FROM customers WHERE LOWER(TRIM(email)) = ? ORDER BY id DESC LIMIT 1",
      (email,),
  )
  cust_row = cursor.fetchone()

  if cust_row and (cust_row["name"] or "").strip() and (len(_clean_phone_10(cust_row["phone"])) == 10 or (cust_row["email"] or "").strip()):
    _upsert_customer_record(
        cursor,
        name=cust_row["name"],
        phone=cust_row["phone"],
        email=email,
        area=cust_row["area"] or "",
        house_no=cust_row["house_no"] or "",
        locality_town=cust_row["locality_town"] or "Katol",
        source="Apple Sign-In",
        marketing_opt_in=marketing_opt_in,
        privacy_consented_at=consented_at,
    )
    conn.commit()
    conn.close()
    return jsonify({
        "ok": True,
        "exists": True,
        "provider": "apple",
        "customer": {
            "name": cust_row["name"] or apple_name,
            "phone": _clean_phone_10(cust_row["phone"]),
            "email": email,
            "area": cust_row["area"] or "",
            "house_no": cust_row["house_no"] or "",
            "locality_town": cust_row["locality_town"] or "Katol",
        },
    })

  _upsert_customer_record(
      cursor,
      name=apple_name,
      email=email,
      source="Apple Sign-In",
      marketing_opt_in=marketing_opt_in,
      privacy_consented_at=consented_at,
  )
  conn.commit()
  conn.close()
  return jsonify({
      "ok": True,
      "exists": False,
      "provider": "apple",
      "prefill": {
          "email": email,
          "name": apple_name,
      },
  })


@customer_bp.route("/api/auth/google/start", methods=["GET"])
def api_auth_google_start():
  from urllib.parse import urlencode

  client_id = (
      os.environ.get("GOOGLE_CLIENT_ID")
      or os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
      or "749787197361-18i0le48vc7nmdma0u1v3qudvog2tbj8.apps.googleusercontent.com"
  ).strip()
  redirect_uri = "https://swaraj-grocery.onrender.com/api/auth/google/callback"
  params = urlencode({
      "client_id": client_id,
      "redirect_uri": redirect_uri,
      "response_type": "code",
      "scope": "openid email profile",
      "prompt": "select_account",
      "access_type": "online",
  })
  return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@customer_bp.route("/api/auth/google/callback", methods=["GET"])
def api_auth_google_callback():
  import requests as http_requests
  from urllib.parse import urlencode

  err = (request.args.get("error") or "").strip()
  code = (request.args.get("code") or "").strip()
  if err or not code:
    q = urlencode({"error": err or "Missing Google authorization code"})
    return redirect(f"nabiragrocery://auth?{q}")

  client_id = (
      os.environ.get("GOOGLE_CLIENT_ID")
      or os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
      or "749787197361-18i0le48vc7nmdma0u1v3qudvog2tbj8.apps.googleusercontent.com"
  ).strip()
  client_secret = (
      os.environ.get("GOOGLE_CLIENT_SECRET")
      or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
      or ""
  ).strip()
  if not client_secret:
    q = urlencode({"error": "GOOGLE_CLIENT_SECRET is not configured on Render"})
    return redirect(f"nabiragrocery://auth?{q}")

  token_res = http_requests.post(
      "https://oauth2.googleapis.com/token",
      data={
          "code": code,
          "client_id": client_id,
          "client_secret": client_secret,
          "redirect_uri": "https://swaraj-grocery.onrender.com/api/auth/google/callback",
          "grant_type": "authorization_code",
      },
      timeout=15,
  )
  token_json = token_res.json() if token_res.content else {}
  id_token_val = (token_json.get("id_token") or "").strip()
  if not id_token_val:
    msg = token_json.get("error_description") or token_json.get("error") or "Google did not return id_token"
    return redirect(f"nabiragrocery://auth?{urlencode({'error': msg})}")

  ok, profile_data, verify_err = _verify_google_id_token(id_token_val)
  if not ok:
    return redirect(f"nabiragrocery://auth?{urlencode({'error': verify_err or 'Token verification failed'})}")

  q = urlencode({
      "id_token": id_token_val,
      "email": profile_data.get("email", ""),
      "name": profile_data.get("name", ""),
  })
  return f"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Signing in...</title></head>
<body style="font-family:sans-serif;text-align:center;padding:40px;">
<p>Returning to Nabira's Shree Super Market...</p>
<script>window.location.replace("nabiragrocery://auth?{q}");setTimeout(function(){{if(!document.hidden){{window.location.replace("/customer_login?{q}");}}}},1200);</script>
<p><a href="nabiragrocery://auth?{q}">Tap here if the app does not open automatically</a></p>
</body></html>"""


@customer_bp.after_app_request
def inject_customer_footer_everywhere(response):
  try:
    if response.status_code != 200:
      return response
    ctype = (response.content_type or "").lower()
    if "text/html" not in ctype:
      return response
    req_path = (request.path or "/").lower()
    if req_path == "/" or req_path.startswith("/customer_login"):
      return response
    if req_path.startswith("/notifications") or req_path.startswith("/search-history") or req_path.startswith("/receipt") or req_path.startswith("/apk-users") or req_path.startswith("/banners"): return response
    if req_path.startswith("/customer_login"):
      return response
    admin_prefixes = (
        "/pos", "/admin", "/online_orders", "/pack_order", "/registered_customers",
        "/categories", "/offers", "/item_master", "/inventory", "/product_images",
        "/khata", "/settle_khata", "/low_stock", "/purchase", "/daybook",
        "/gst_report", "/return_bill", "/tally_report", "/expenses", "/profit_loss",
        "/batches", "/settings", "/gstr_export", "/banners", "/api/"
    )
    if any(req_path.startswith(p) for p in admin_prefixes):
      return response

    body = response.get_data(as_text=True)
    if 'id="nabira-global-footer-dock"' in body or "</body>" not in body:
      return response

    footer_block = '''
<div id="nabira-global-footer-dock">
  <style>
    body.is-login-page #nabira-global-footer-dock {
      display: none !important;
    }
    #nabira-global-legal-line {
      text-align: center;
      font-size: 11px;
      line-height: 1.4;
      color: #64748B;
      padding: 10px 14px 86px;
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    }
    #nabira-global-legal-line a,
    #nabira-global-legal-line button {
      color: #065F46;
      font-weight: 700;
      text-decoration: underline;
      background: none;
      border: none;
      padding: 0;
      font-size: inherit;
      font-family: inherit;
      cursor: pointer;
    }
    body.is-account-locked #nabira-global-bottom-nav {
      position: fixed !important;
      bottom: calc(10px + env(safe-area-inset-bottom, 0px)) !important;
      transform: translate3d(0, 0, 0) !important;
      transition: none !important;
      opacity: 1 !important;
      visibility: visible !important;
      display: flex !important;
    }
    body.is-account-locked #nabira-global-bottom-nav {
      transform: translate3d(0, 0, 0) !important;
      opacity: 1 !important;
      pointer-events: auto !important;
    }
    #nabira-global-bottom-nav {
      position: fixed;
      left: 12px;
      right: 12px;
      bottom: calc(10px + env(safe-area-inset-bottom, 0px));
      z-index: 45;
      display: flex;
      justify-content: space-around;
      align-items: center;
      background: rgba(255, 255, 255, 0.96);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border: 1px solid rgba(226, 232, 240, 0.95);
      border-radius: 9999px;
      padding: 6px 8px;
      box-shadow: 0 10px 28px rgba(15, 23, 42, 0.14);
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      transform: translate3d(0, 0, 0);
      transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1), opacity 0.2s ease;
      will-change: transform;
    }
    #nabira-global-bottom-nav.bb-dock-hidden {
      transform: translate3d(0, 145%, 0);
      opacity: 0;
      pointer-events: none;
    }
    @media (min-width: 768px) {
      #nabira-global-bottom-nav {
        max-width: 460px;
        margin: 0 auto;
      }
      #nabira-global-legal-line {
        padding-bottom: 84px;
      }
    }
    #nabira-global-bottom-nav a {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-decoration: none;
      color: #475569;
      padding: 2px 6px;
      transition: transform 0.14s ease, color 0.14s ease;
    }
    #nabira-global-bottom-nav a:active {
      transform: scale(0.95);
    }
    #nabira-global-bottom-nav a.is-active {
      color: #064E3B;
      font-weight: 800;
    }
    #nabira-global-bottom-nav .ng-ico {
      width: 34px;
      height: 28px;
      border-radius: 12px;
      background: #F1F5F9;
      color: #334155;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    #nabira-global-bottom-nav a.is-active .ng-ico {
      background: #D1FAE5;
      color: #065F46;
    }
    #nabira-global-bottom-nav .ng-lbl {
      font-size: 10px;
      font-weight: 700;
      margin-top: 2px;
      letter-spacing: 0.01em;
    }
  </style>

  <div id="nabira-global-legal-line">
    By continuing, you agree to our <a href="/privacy">Privacy Policy</a> &amp;
    <button type="button" onclick="if (typeof window.openPrivacySummaryModal === 'function') { window.openPrivacySummaryModal(); } else { window.location.href = '/privacy'; }">Data Rights</button>
  </div>

  <nav id="nabira-global-bottom-nav" aria-label="Store Navigation">
    <a href="/customer_login" data-nav="account">
      <span class="ng-ico">
        <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" width="16" height="16"><path stroke-linecap="round" stroke-linejoin="round" d="M16 7a4 4 0 11-8 0 4 4 0 018 0zM12 14a7 7 0 00-7 7h14a7 7 0 00-7-7z"/></svg>
      </span>
      <span class="ng-lbl">Account</span>
    </a>
    <a href="/" data-nav="shop">
      <span class="ng-ico">
        <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" width="16" height="16"><path stroke-linecap="round" stroke-linejoin="round" d="M3 12l2-2m0 0l7-7 7 7M5 10v10a1 1 0 001 1h3m10-11l2 2m-2-2v10a1 1 0 01-1 1h-3m-6 0a1 1 0 001-1v-4a1 1 0 011-1h2a1 1 0 011 1v4a1 1 0 001 1m-6 0h6"/></svg>
      </span>
      <span class="ng-lbl">Shop</span>
    </a>
    <a href="/?tab=categories" data-nav="categories">
      <span class="ng-ico">
        <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" width="16" height="16"><path stroke-linecap="round" stroke-linejoin="round" d="M4 6a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2V6zm10 0a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2V6zM4 16a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2H6a2 2 0 01-2-2v-2zm10 0a2 2 0 012-2h2a2 2 0 012 2v2a2 2 0 01-2 2h-2a2 2 0 01-2-2v-2z"/></svg>
      </span>
      <span class="ng-lbl">Categories</span>
    </a>
    <a href="/?tab=orders" data-nav="orders">
      <span class="ng-ico">
        <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" width="16" height="16"><path stroke-linecap="round" stroke-linejoin="round" d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2M9 5a2 2 0 002 2h2a2 2 0 002-2M9 5a2 2 0 012-2h2a2 2 0 012 2"/></svg>
      </span>
      <span class="ng-lbl">Orders</span>
    </a>
    <a href="/?open=cart" data-nav="basket">
      <span class="ng-ico">
        <svg viewBox="0 0 24 24" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.2" width="16" height="16"><path stroke-linecap="round" stroke-linejoin="round" d="M3 3h2l.4 2M7 13h10l4-8H5.4M7 13L5.4 5M7 13l-2.293 2.293c-.63.63-.184 1.707.707 1.707H17m0 0a2 2 0 100 4 2 2 0 000-4zm-8 2a2 2 0 11-4 0 2 2 0 014 0z"/></svg>
      </span>
      <span class="ng-lbl">Basket</span>
    </a>
  </nav>

  <script>
    (function () {
      var p = (window.location.pathname || "/").toLowerCase();
      var qs = new URLSearchParams(window.location.search || "");
      var tab = (qs.get("tab") || "").toLowerCase();
      var openCart = qs.get("open") === "cart";
      var activeKey = "shop";
      if (p.indexOf("/customer_login") === 0) activeKey = "account";
      else if (openCart) activeKey = "basket";
      else if (tab === "categories") activeKey = "categories";
      else if (tab === "orders") activeKey = "orders";
      var navEl = document.getElementById("nabira-global-bottom-nav");
      var isAccountPage = p.indexOf("/customer_login") === 0;
      if (isAccountPage) {
        document.body.classList.add("is-account-locked");
      } else {
        document.body.classList.remove("is-account-locked");
      }
      document.querySelectorAll("#nabira-global-bottom-nav a").forEach(function (a) {
        var navKey = a.getAttribute("data-nav");
        a.classList.toggle("is-active", navKey === activeKey);
        a.addEventListener("click", function (ev) {
          if (navKey === "account") return;
          if (typeof window.nabiraHandleNavTab === "function") {
            var handled = window.nabiraHandleNavTab(navKey);
            if (handled) {
              ev.preventDefault();
              var nextUrl = navKey === "basket" ? "/?open=cart" : (navKey === "shop" ? "/" : ("/?tab=" + navKey));
              try { history.replaceState(null, "", nextUrl); } catch (e) {}
              document.querySelectorAll("#nabira-global-bottom-nav a").forEach(function (item) {
                item.classList.toggle("is-active", item.getAttribute("data-nav") === navKey);
              });
            }
          }
        });
      });
      if (navEl && !isAccountPage) {
        var ticking = false;
        function syncDynamicDock() {
          ticking = false;
          var vv = window.visualViewport;
          var offset = 0;
          if (vv && typeof vv.height === "number" && typeof vv.offsetTop === "number") {
            offset = Math.max(0, Math.round(window.innerHeight - (vv.height + vv.offsetTop)));
          }
          navEl.style.opacity = "1";
          navEl.style.visibility = "visible";
          navEl.style.display = "flex";
          navEl.style.transform = "translate3d(0," + (-offset) + "px,0)";
        }
        window.addEventListener("scroll", function () {
          if (!ticking) {
            ticking = true;
            requestAnimationFrame(syncDynamicDock);
          }
        }, { passive: true });
        if (window.visualViewport) {
          window.visualViewport.addEventListener("resize", syncDynamicDock, { passive: true });
          window.visualViewport.addEventListener("scroll", syncDynamicDock, { passive: true });
        }
        syncDynamicDock();
      }
    })();
  </script>
</div>
'''

    response.set_data(body.replace("</body>", footer_block + "\n</body>", 1))
  except Exception:
    pass
  return response

@customer_bp.route("/api/store_search", methods=["GET"])
def api_store_search():
    from flask import request, jsonify, session
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"ok": True, "items": []})

    cust_email = (
        request.args.get("email")
        or request.args.get("customer_email")
        or session.get("customer_email")
        or session.get("user_email")
        or session.get("email")
        or ""
    ).strip()
    cust_name = (
        request.args.get("customer_name")
        or session.get("customer_name")
        or session.get("user_name")
        or ""
    ).strip()
    cust_phone = (
        request.args.get("phone")
        or request.args.get("customer_phone")
        or session.get("customer_phone")
        or ""
    ).strip()

    like_q = f"%{q}%"
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    rows = []
    try:
        cur.execute("""
            SELECT
                id,
                COALESCE(barcode, '') AS barcode,
                name,
                COALESCE(category, 'Essentials') AS category,
                price,
                price AS mrp,
                stock,
                COALESCE(gst_rate, 5.0) AS gst,
                COALESCE(image_url, '') AS image_url
            FROM products
            WHERE name LIKE ? OR category LIKE ? OR COALESCE(barcode, '') LIKE ?
            ORDER BY CASE WHEN stock > 0 THEN 0 ELSE 1 END, name ASC
            LIMIT 30
        """, (like_q, like_q, like_q))
        rows = [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        rows = []

    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS apk_search_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                query TEXT NOT NULL,
                result_count INTEGER DEFAULT 0,
                customer_email TEXT DEFAULT '',
                customer_name TEXT DEFAULT '',
                customer_phone TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        for col_def in (
            "ALTER TABLE apk_search_history ADD COLUMN customer_email TEXT DEFAULT ''",
            "ALTER TABLE apk_search_history ADD COLUMN customer_name TEXT DEFAULT ''",
            "ALTER TABLE apk_search_history ADD COLUMN customer_phone TEXT DEFAULT ''",
        ):
            try:
                cur.execute(col_def)
            except sqlite3.OperationalError:
                pass

        cur.execute(
            """
            SELECT id FROM apk_search_history
            WHERE lower(trim(query)) = lower(trim(?))
              AND COALESCE(customer_email, '') = ?
              AND datetime(created_at) >= datetime('now', 'localtime', '-10 seconds')
            ORDER BY id DESC LIMIT 1
            """,
            (q, cust_email),
        )
        dup = cur.fetchone()
        if dup:
            cur.execute(
                "UPDATE apk_search_history SET result_count = ?, created_at = datetime('now', 'localtime') WHERE id = ?",
                (len(rows), dup["id"] if isinstance(dup, sqlite3.Row) else dup[0]),
            )
        else:
            cur.execute(
                """
                INSERT INTO apk_search_history
                    (query, result_count, customer_email, customer_name, customer_phone, created_at)
                VALUES (?, ?, ?, ?, ?, datetime('now', 'localtime'))
                """,
                (q, len(rows), cust_email, cust_name, cust_phone),
            )
        conn.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()

    return jsonify({"ok": True, "items": rows})
