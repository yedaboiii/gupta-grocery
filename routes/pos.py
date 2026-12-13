from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
import random
import sqlite3
from zoneinfo import ZoneInfo
from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for
from offers_engine import (
    apply_cart_offers,
    apply_stock_and_tracks_for_items,
    fetch_active_offers,
)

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


pos_bp = Blueprint("pos", __name__)
pos_cart = []
DB_PATH = "store_pos.db"
STORE_BRAND_NAME = "Nabira's Shree Super Market"
STORE_COUNTER_CODE = "01"
IST = ZoneInfo("Asia/Kolkata")

_SCHEMA_VERIFIED = False
_PRODUCTS_HAS_SKU = None
_PRODUCTS_HAS_PACK = None


def get_db_connection(row_factory=False):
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


def _current_timestamp():
  return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")


def _clean_phone_10(raw_phone):
  digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
  if len(digits) > 10 and digits.startswith("91"):
    digits = digits[-10:]
  return digits[:10]


def round_nearest_rupee(amount):
  val = max(0.0, float(amount or 0.0))
  rounded = float(
      Decimal(str(round(val, 4))).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
  )
  diff = round(rounded - val, 2)
  return rounded, diff


def get_indian_financial_year(dt=None):
  now = dt or datetime.now(IST)
  if now.month >= 4:
    start_yy = now.year % 100
    end_yy = (now.year + 1) % 100
  else:
    start_yy = (now.year - 1) % 100
    end_yy = now.year % 100
  return f"{start_yy:02d}{end_yy:02d}"


def _parse_bill_datetime(ts_value):
  if not ts_value:
    return None
  raw = str(ts_value).strip()
  for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S IST", "%Y-%m-%d"):
    try:
      return datetime.strptime(raw, fmt).replace(tzinfo=IST)
    except ValueError:
      continue
  return None


def ensure_billing_schema(cursor, conn, force=False):
  global _SCHEMA_VERIFIED
  if _SCHEMA_VERIFIED and not force:
    return

  cursor.execute("""
      CREATE TABLE IF NOT EXISTS invoice_sequences (
          fy_code TEXT NOT NULL,
          store_code TEXT NOT NULL,
          last_seq INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY (fy_code, store_code)
      )
  """)

  cursor.execute("""
      CREATE TABLE IF NOT EXISTS bill_returns (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          bill_id INTEGER NOT NULL,
          bill_no TEXT NOT NULL,
          item_name TEXT NOT NULL,
          qty_returned REAL NOT NULL,
          refund_subtotal REAL NOT NULL DEFAULT 0.0,
          refund_gst REAL NOT NULL DEFAULT 0.0,
          refund_total REAL NOT NULL DEFAULT 0.0,
          reason TEXT DEFAULT 'Customer Return',
          returned_at TEXT NOT NULL
      )
  """)

  cursor.execute("PRAGMA table_info(bills)")
  columns = [row[1] for row in cursor.fetchall()]
  if "bill_no" not in columns:
    cursor.execute("ALTER TABLE bills ADD COLUMN bill_no TEXT")
  if "round_off" not in columns:
    cursor.execute("ALTER TABLE bills ADD COLUMN round_off REAL DEFAULT 0.0")
  if "order_status" not in columns:
    cursor.execute("ALTER TABLE bills ADD COLUMN order_status TEXT DEFAULT 'Unpacked'")

  clean_store = (
      f"{int(str(STORE_COUNTER_CODE).strip()):02d}"
      if str(STORE_COUNTER_CODE).strip().isdigit()
      else "01"
  )

  cursor.execute("""
      SELECT id, timestamp FROM bills
      WHERE bill_no IS NULL OR TRIM(bill_no) = '' OR LENGTH(TRIM(bill_no)) != 16
      ORDER BY id ASC
  """)
  missing_bills = cursor.fetchall()

  for b_id, ts in missing_bills:
    parsed_dt = _parse_bill_datetime(ts)
    fy_for_row = get_indian_financial_year(parsed_dt)
    seq_part = f"{int(b_id):06d}"

    for attempt in range(25):
      suffix_part = f"{((int(b_id) * 7919 + attempt * 104729) % 10000):04d}"
      candidate = f"{fy_for_row}{clean_store}{seq_part}{suffix_part}"
      cursor.execute(
          "SELECT 1 FROM bills WHERE bill_no = ? AND id != ?",
          (candidate, b_id),
      )
      if not cursor.fetchone():
        cursor.execute(
            "UPDATE bills SET bill_no = ? WHERE id = ?",
            (candidate, b_id),
        )
        break

  cursor.execute(
      "CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_bill_no ON bills(bill_no)"
  )
  cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_barcode ON products(barcode)")
  cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_name ON products(name)")
  conn.commit()
  _SCHEMA_VERIFIED = True


def _products_has_sku_column(cursor):
  global _PRODUCTS_HAS_SKU, _PRODUCTS_HAS_PACK
  if _PRODUCTS_HAS_SKU is None or _PRODUCTS_HAS_PACK is None:
    cursor.execute("PRAGMA table_info(products)")
    prod_cols = {r[1] for r in cursor.fetchall()}
    _PRODUCTS_HAS_SKU = "sku_code" in prod_cols
    _PRODUCTS_HAS_PACK = "pack_size" in prod_cols
  return _PRODUCTS_HAS_SKU


def _products_has_pack_column(cursor):
  _products_has_sku_column(cursor)
  return bool(_PRODUCTS_HAS_PACK)


def generate_16_digit_bill_no(conn, store_code=STORE_COUNTER_CODE):
  fy_code = get_indian_financial_year()
  clean_store = (
      f"{int(str(store_code).strip()):02d}"
      if str(store_code).strip().isdigit()
      else "01"
  )

  cursor = conn.cursor()
  cursor.execute("BEGIN IMMEDIATE")
  try:
    ensure_billing_schema(cursor, conn)

    cursor.execute(
        "SELECT last_seq FROM invoice_sequences WHERE fy_code = ? AND store_code = ?",
        (fy_code, clean_store),
    )
    row = cursor.fetchone()
    next_seq = (int(row[0]) + 1) if row else 1

    if next_seq > 999999:
      raise ValueError(f"Sequential bill limit (999999) reached for FY {fy_code}")

    cursor.execute(
        """
        INSERT INTO invoice_sequences (fy_code, store_code, last_seq)
        VALUES (?, ?, ?)
        ON CONFLICT(fy_code, store_code) DO UPDATE SET last_seq = excluded.last_seq
        """,
        (fy_code, clean_store, next_seq),
    )

    seq_part = f"{next_seq:06d}"

    for _ in range(20):
      suffix_part = f"{random.randint(0, 9999):04d}"
      candidate = f"{fy_code}{clean_store}{seq_part}{suffix_part}"
      cursor.execute("SELECT 1 FROM bills WHERE bill_no = ?", (candidate,))
      if not cursor.fetchone():
        return candidate

    raise RuntimeError("Could not generate a unique 16-digit bill number")
  except Exception:
    conn.rollback()
    raise


def _deduplicate_paid_cart(items):
  merged = {}
  order = []
  for raw in (items or []):
    if not isinstance(raw, dict) or raw.get("is_free_offer"):
      continue
    pid = raw.get("id") or raw.get("product_id")
    if pid is None:
      continue
    try:
      pid_int = int(float(pid))
      qty_val = float(raw.get("qty") or 0)
    except (TypeError, ValueError):
      continue
    if qty_val <= 0:
      continue

    if pid_int not in merged:
      merged[pid_int] = {
          "id": pid_int,
          "name": raw.get("name") or f"Item #{pid_int}",
          "pack_size": str(raw.get("pack_size") or "").strip(),
          "price": float(raw.get("price") or 0.0),
          "qty": qty_val,
          "gst": float(raw.get("gst") if raw.get("gst") is not None else (raw.get("gst_rate") or 0.0)),
      }
      order.append(pid_int)
    else:
      merged[pid_int]["qty"] += qty_val
      if not merged[pid_int].get("pack_size") and raw.get("pack_size"):
        merged[pid_int]["pack_size"] = str(raw.get("pack_size") or "").strip()

  return [merged[k] for k in order]


def _build_effective_pos_cart(cursor, conn, items):
  deduped_paid = _deduplicate_paid_cart(items)
  if not deduped_paid:
    return []

  pack_by_pid = {item["id"]: str(item.get("pack_size") or "").strip() for item in deduped_paid}
  normalized = [
      {
          "product_id": item["id"],
          "name": item["name"],
          "pack_size": item.get("pack_size") or "",
          "price": float(item["price"] or 0.0),
          "qty": float(item["qty"] or 0),
          "gst_rate": float(item["gst"] or 0.0),
          "is_free_offer": False,
      }
      for item in deduped_paid
  ]

  evaluated = apply_cart_offers(cursor, conn, normalized)
  effective_cart = []
  for row in evaluated:
    pid_val = row.get("product_id")
    try:
      pid_key = int(float(pid_val)) if pid_val is not None else None
    except (TypeError, ValueError):
      pid_key = None
    pack_val = str(row.get("pack_size") or (pack_by_pid.get(pid_key, "") if pid_key is not None else "") or "").strip()
    effective_cart.append({
        "id": pid_val,
        "product_id": pid_val,
        "name": row.get("name"),
        "pack_size": pack_val,
        "price": 0.0 if row.get("is_free_offer") else float(row.get("price") or 0.0),
        "qty": row.get("qty"),
        "gst": float(row.get("gst_rate") if row.get("gst_rate") is not None else (row.get("gst") or 0.0)),
        "is_free_offer": bool(row.get("is_free_offer")),
    })
  return effective_cart


def _compute_cart_summary(cursor, conn, source_items=None):
  base_items = _deduplicate_paid_cart(source_items if source_items is not None else pos_cart)
  effective_cart = _build_effective_pos_cart(cursor, conn, base_items)

  subtotal = sum(float(item["price"]) * float(item["qty"]) for item in effective_cart)
  gst_total = 0.0
  for item in effective_cart:
    item_gross = float(item["price"]) * float(item["qty"])
    gst_rate = float(item["gst"])
    if item_gross > 0 and gst_rate > 0:
      taxable_base = item_gross / (1.0 + (gst_rate / 100.0))
      gst_total += item_gross - taxable_base

  cgst_total = round(gst_total / 2.0, 2)
  sgst_total = round(gst_total / 2.0, 2)
  grand_total = round(subtotal, 2)
  rounded_total, round_off = round_nearest_rupee(grand_total)
  total_qty = sum(int(float(it.get("qty") or 0)) for it in effective_cart)

  return {
      "cart": effective_cart,
      "subtotal": round(subtotal, 2),
      "cgst_total": cgst_total,
      "sgst_total": sgst_total,
      "gst_total": round(gst_total, 2),
      "grand_total": grand_total,
      "rounded_total": rounded_total,
      "round_off": round_off,
      "line_count": len(effective_cart),
      "total_qty": total_qty,
  }


def _is_ajax_request():
  if request.path.startswith("/api/"):
    return True
  if request.headers.get("X-Requested-With") == "XMLHttpRequest":
    return True
  accept = (request.headers.get("Accept") or "").lower()
  return "application/json" in accept and "text/html" not in accept


def _validate_cart_against_stock(cursor, items):
  required_by_pid = {}
  names_by_pid = {}
  stock_by_pid = {}

  for raw in (items or []):
    if not isinstance(raw, dict):
      continue
    qty = float(raw.get("qty") or 0.0)
    if qty <= 0:
      continue

    pid_raw = raw.get("id") or raw.get("product_id")
    name = str(raw.get("name") or raw.get("item_name") or "").strip()

    row = None
    if str(pid_raw or "").strip().isdigit():
      cursor.execute("SELECT id, name, COALESCE(stock, 0) FROM products WHERE id = ?", (int(pid_raw),))
      row = cursor.fetchone()
    if not row and name:
      cursor.execute(
          "SELECT id, name, COALESCE(stock, 0) FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?))",
          (name,),
      )
      row = cursor.fetchone()

    if not row:
      raise ValueError(f"Product '{name or pid_raw}' not found in stock.")

    pid = int(row[0])
    pname = str(row[1] or name or f"Item #{pid}").strip()
    avail = float(row[2] or 0.0)

    required_by_pid[pid] = round(required_by_pid.get(pid, 0.0) + qty, 4)
    names_by_pid[pid] = pname
    stock_by_pid[pid] = avail

  for pid, req_qty in required_by_pid.items():
    avail = stock_by_pid[pid]
    pname = names_by_pid[pid]
    if req_qty > avail + 1e-9:
      raise ValueError(
          f"Cannot generate bill: {pname} has only {avail:g} in stock, but {req_qty:g} was added."
      )


def _sync_linked_variants_after_return(cursor, base_id):
  if not base_id:
    return
  try:
    cursor.execute(
        "SELECT price, mrp, cost_price, stock, gst_rate, hsn_code, supplier_name, image_url, COALESCE(is_best_deal, 0) FROM products WHERE id = ?",
        (base_id,),
    )
    base = cursor.fetchone()
    if not base:
      return
    b_price = float(base[0] or 0.0)
    b_mrp = float(base[1] or b_price)
    b_cost = float(base[2] or 0.0)
    b_stock = float(base[3] or 0.0)
    b_gst, b_hsn, b_sup, b_img, b_deal = base[4], base[5], base[6], base[7], base[8]
    b_deal_flag = 1 if (int(b_deal or 0) == 1 or b_mrp > b_price) else 0

    cursor.execute("SELECT id, COALESCE(weight_kg, 1.0) FROM products WHERE base_product_id = ?", (base_id,))
    for v_id, w_kg in cursor.fetchall():
      mult = float(w_kg or 1.0)
      if mult <= 0:
        mult = 1.0
      v_price = round(b_price * mult, 2)
      v_mrp = round(b_mrp * mult, 2)
      v_cost = round(b_cost * mult, 2)
      v_stock = int(b_stock // mult)
      v_deal = 1 if (b_deal_flag == 1 or v_mrp > v_price) else 0
      cursor.execute(
          """
          UPDATE products
          SET price = ?, mrp = ?, cost_price = ?, stock = ?, gst_rate = ?,
              hsn_code = ?, supplier_name = ?, is_best_deal = ?,
              image_url = COALESCE(NULLIF(?, ''), image_url)
          WHERE id = ?
          """,
          (v_price, v_mrp, v_cost, v_stock, b_gst, b_hsn, b_sup, v_deal, b_img or "", v_id),
      )
  except sqlite3.OperationalError:
    pass


def _process_post_bill_return(cursor, conn, *, bill_id, return_qty_by_item, reason="Customer Return"):
  ensure_billing_schema(cursor, conn)
  ensure_inventory_track_table(cursor, conn)

  cursor.execute("SELECT * FROM bills WHERE id = ?", (int(bill_id),))
  bill_row = cursor.fetchone()
  if not bill_row:
    raise ValueError("Bill not found.")

  bill_no = str(bill_row["bill_no"] or bill_row["id"])
  payment_mode = str(bill_row["payment_mode"] or "Cash").strip()
  now_str = _current_timestamp()

  cursor.execute(
      "SELECT id, item_name, price, qty, gst_rate, total FROM bill_items WHERE bill_id = ? ORDER BY id ASC",
      (int(bill_id),),
  )
  b_items = [dict(r) for r in cursor.fetchall()]

  total_refund_sub = 0.0
  total_refund_gst = 0.0
  total_refund_amt = 0.0
  returned_parts = []

  if b_items:
    for bi in b_items:
      bi_id = int(bi["id"])
      iname = str(bi["item_name"] or "").strip()
      orig_qty = float(bi["qty"] or 0.0)
      unit_price = float(bi["price"] or 0.0)
      gst_rate = float(bi["gst_rate"] or 0.0)

      cursor.execute(
          "SELECT COALESCE(SUM(qty_returned), 0.0) FROM bill_returns WHERE bill_id = ? AND LOWER(TRIM(item_name)) = LOWER(TRIM(?))",
          (int(bill_id), iname),
      )
      already_ret = float(cursor.fetchone()[0] or 0.0)
      max_returnable = max(0.0, round(orig_qty - already_ret, 3))

      req_ret = float(return_qty_by_item.get(str(bi_id), return_qty_by_item.get(iname, 0.0)) or 0.0)
      if req_ret <= 0:
        continue
      if req_ret > max_returnable + 1e-9:
        raise ValueError(f"Cannot return {req_ret:g} of {iname}; only {max_returnable:g} remaining.")

      line_gross = round(unit_price * req_ret, 2)
      if line_gross > 0 and gst_rate > 0:
        line_sub = round(line_gross / (1.0 + (gst_rate / 100.0)), 2)
        line_gst = round(line_gross - line_sub, 2)
      else:
        line_sub = line_gross
        line_gst = 0.0

      cursor.execute(
          "SELECT id, barcode, category, COALESCE(stock, 0) FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
          (iname,),
      )
      prod = cursor.fetchone()
      if prod:
        pid = int(prod[0])
        prev_stk = float(prod[3] or 0.0)
        new_stk = round(prev_stk + req_ret, 3)
        if abs(new_stk - round(new_stk)) < 1e-9:
          new_stk = int(round(new_stk))
        cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stk, pid))
        _sync_linked_variants_after_return(cursor, pid)
        record_inventory_track(
            cursor,
            conn,
            product_id=pid,
            barcode=prod[1] or "",
            product_name=iname,
            category=prod[2] or "Essentials",
            movement_type="PURCHASED",
            qty_change=abs(req_ret),
            stock_after=new_stk,
            source=f"Bill Return ({reason})",
            reference_id=bill_no,
        )

      cursor.execute(
          """
          INSERT INTO bill_returns (
              bill_id, bill_no, item_name, qty_returned,
              refund_subtotal, refund_gst, refund_total, reason, returned_at
          )
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
          """,
          (int(bill_id), bill_no, iname, req_ret, line_sub, line_gst, line_gross, reason, now_str),
      )

      total_refund_sub = round(total_refund_sub + line_sub, 2)
      total_refund_gst = round(total_refund_gst + line_gst, 2)
      total_refund_amt = round(total_refund_amt + line_gross, 2)
      returned_parts.append(f"{iname} (-{req_ret:g})")

    if not returned_parts:
      raise ValueError("Enter a return quantity (> 0) for at least one billed item.")

    cursor.execute("SELECT COALESCE(SUM(qty), 0.0) FROM bill_items WHERE bill_id = ?", (int(bill_id),))
    total_orig_qty = float(cursor.fetchone()[0] or 0.0)
    cursor.execute("SELECT COALESCE(SUM(qty_returned), 0.0) FROM bill_returns WHERE bill_id = ?", (int(bill_id),))
    total_ret_qty = float(cursor.fetchone()[0] or 0.0)
    new_status = "Returned" if total_ret_qty + 1e-9 >= total_orig_qty else "Partially Returned"
  else:
    cursor.execute("SELECT COALESCE(SUM(refund_total), 0.0) FROM bill_returns WHERE bill_id = ?", (int(bill_id),))
    already_refunded = float(cursor.fetchone()[0] or 0.0)
    orig_tot = round(float(bill_row["total_amount"] or 0.0) + already_refunded, 2)
    rem_refund = round(max(0.0, orig_tot - already_refunded), 2)
    if rem_refund <= 0:
      raise ValueError("This bill has already been fully returned.")

    orig_sub = float(bill_row["subtotal"] or 0.0)
    orig_gst = float(bill_row["gst_amount"] or 0.0)
    ratio = rem_refund / orig_tot if orig_tot > 0 else 1.0
    total_refund_sub = round(orig_sub * ratio, 2)
    total_refund_gst = round(orig_gst * ratio, 2)
    total_refund_amt = rem_refund
    summary_txt = str(bill_row["items_summary"] or f"Bill {bill_no}").strip()

    for part in [p.strip() for p in summary_txt.split(",") if p.strip()]:
      pname_clean = part.split(" (x")[0].strip()
      if not pname_clean:
        continue
      cursor.execute(
          "SELECT id, barcode, category, COALESCE(stock, 0) FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
          (pname_clean,),
      )
      prod = cursor.fetchone()
      if prod:
        pid = int(prod[0])
        prev_stk = float(prod[3] or 0.0)
        new_stk = int(round(prev_stk + 1)) if abs((prev_stk + 1) - round(prev_stk + 1)) < 1e-9 else round(prev_stk + 1, 3)
        cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stk, pid))
        _sync_linked_variants_after_return(cursor, pid)
        record_inventory_track(
            cursor,
            conn,
            product_id=pid,
            barcode=prod[1] or "",
            product_name=pname_clean,
            category=prod[2] or "Essentials",
            movement_type="PURCHASED",
            qty_change=1.0,
            stock_after=new_stk,
            source=f"Bill Return ({reason})",
            reference_id=bill_no,
        )

    cursor.execute(
        """
        INSERT INTO bill_returns (
            bill_id, bill_no, item_name, qty_returned,
            refund_subtotal, refund_gst, refund_total, reason, returned_at
        )
        VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
        """,
        (int(bill_id), bill_no, summary_txt, total_refund_sub, total_refund_gst, total_refund_amt, reason, now_str),
    )
    returned_parts.append(summary_txt)
    new_status = "Returned"

  if payment_mode.lower() == "credit":
    new_due = max(0.0, round(float(bill_row["total_amount"] or 0.0) - total_refund_amt, 2))
    khata_st = "Paid" if new_due <= 0.009 else "Unpaid"
    cursor.execute(
        "UPDATE bills SET total_amount = ?, khata_status = ?, order_status = ? WHERE id = ?",
        (new_due, khata_st, new_status, int(bill_id)),
    )
  else:
    cursor.execute("UPDATE bills SET order_status = ? WHERE id = ?", (new_status, int(bill_id)))

  conn.commit()
  return {
      "bill_no": bill_no,
      "status": new_status,
      "refund_subtotal": total_refund_sub,
      "refund_gst": total_refund_gst,
      "refund_total": total_refund_amt,
      "summary": ", ".join(returned_parts),
  }


def _fetch_credit_customers(cursor):
  credit_customers = []
  try:
    cursor.execute("""
        SELECT COALESCE(credit_id, '') AS credit_id,
               COALESCE(name, '') AS name,
               COALESCE(phone, '') AS phone,
               COALESCE(credit_limit, 2000.0) AS credit_limit
        FROM customers
        WHERE TRIM(COALESCE(name, '')) != ''
          AND LOWER(TRIM(COALESCE(name, ''))) != 'walking customer'
        ORDER BY name ASC
    """)
    cc_rows = cursor.fetchall()

    billed_by_phone = {}
    billed_by_name = {}
    cursor.execute("""
        SELECT LOWER(TRIM(COALESCE(customer_name, ''))) AS cname,
               TRIM(COALESCE(customer_phone, '')) AS cphone,
               COALESCE(SUM(total_amount), 0.0) AS due_sum
        FROM bills
        WHERE LOWER(TRIM(COALESCE(payment_mode, ''))) = 'credit'
          AND LOWER(TRIM(COALESCE(khata_status, 'Unpaid'))) != 'paid'
        GROUP BY cname, cphone
    """)
    for cname, cphone, due_sum in cursor.fetchall():
      amt = float(due_sum or 0.0)
      p10 = _clean_phone_10(cphone)
      if p10:
        billed_by_phone[p10] = billed_by_phone.get(p10, 0.0) + amt
      if cname:
        billed_by_name[cname] = billed_by_name.get(cname, 0.0) + amt

    repaid_by_phone = {}
    repaid_by_name = {}
    try:
      cursor.execute("""
          SELECT LOWER(TRIM(COALESCE(customer_name, ''))) AS cname,
                 TRIM(COALESCE(customer_phone, '')) AS cphone,
                 COALESCE(SUM(amount), 0.0) AS paid_sum
          FROM khata_repayments
          GROUP BY cname, cphone
      """)
      for cname, cphone, paid_sum in cursor.fetchall():
        amt = float(paid_sum or 0.0)
        p10 = _clean_phone_10(cphone)
        if p10:
          repaid_by_phone[p10] = repaid_by_phone.get(p10, 0.0) + amt
        if cname:
          repaid_by_name[cname] = repaid_by_name.get(cname, 0.0) + amt
    except sqlite3.OperationalError:
      pass

    for r in cc_rows:
      c_name = str(r[1] or "").strip()
      c_phone = _clean_phone_10(r[2])
      c_lim = round(float(r[3] or 2000.0), 2)
      key_name = c_name.lower()

      open_billed = billed_by_phone.get(c_phone, 0.0) if c_phone else billed_by_name.get(key_name, 0.0)
      repaid_amt = repaid_by_phone.get(c_phone, 0.0) if c_phone else repaid_by_name.get(key_name, 0.0)
      khata_used = round(max(0.0, open_billed - repaid_amt), 2)
      avail_credit = round(max(0.0, c_lim - khata_used), 2)

      credit_customers.append({
          "credit_id": str(r[0] or "").strip(),
          "name": c_name,
          "phone": c_phone,
          "credit_limit": c_lim,
          "khata_used": khata_used,
          "available_credit": avail_credit,
      })
  except sqlite3.OperationalError:
    credit_customers = []
  return credit_customers


def admin_required(f):
  @wraps(f)
  def decorated_function(*args, **kwargs):
    if not session.get("is_admin"):
      if _is_ajax_request():
        return jsonify({"ok": False, "error": "Session expired. Please log in again."}), 401
      next_target = request.path
      if request.query_string:
        next_target = f"{request.path}?{request.query_string.decode('utf-8', errors='ignore')}"
      return redirect(url_for("admin.admin_login", next=next_target))
    return f(*args, **kwargs)

  return decorated_function


@pos_bp.route("/pos")
@admin_required
def pos_terminal():
  pos_cart[:] = _deduplicate_paid_cart(pos_cart)
  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()
  ensure_billing_schema(cursor, conn)
  has_pack = _products_has_pack_column(cursor)
  if has_pack:
    cursor.execute("""
        SELECT *, COALESCE(pack_size, '') AS pack_size
        FROM products
        ORDER BY id ASC
    """)
  else:
    cursor.execute("""
        SELECT *, '' AS pack_size
        FROM products
        ORDER BY id ASC
    """)
  products = [dict(r) for r in cursor.fetchall()]
  active_offers = fetch_active_offers(cursor, conn)
  summary = _compute_cart_summary(cursor, conn, pos_cart)
  credit_customers = _fetch_credit_customers(cursor)
  current_fy = get_indian_financial_year()
  conn.close()

  return render_template(
      "pos.html",
      products=products,
      cart=summary["cart"],
      active_offers=active_offers,
      credit_customers=credit_customers,
      subtotal=summary["subtotal"],
      cgst_total=summary["cgst_total"],
      sgst_total=summary["sgst_total"],
      gst_total=summary["gst_total"],
      grand_total=summary["grand_total"],
      rounded_total=summary["rounded_total"],
      round_off=summary["round_off"],
      current_fy=current_fy,
  )


@pos_bp.route("/add_to_cart", methods=["POST"])
@admin_required
def add_to_cart():
  pos_cart[:] = _deduplicate_paid_cart(pos_cart)
  is_ajax = _is_ajax_request()

  product_id = (request.form.get("product_id") or "").strip()
  barcode_scan = (
      request.form.get("barcode_scan") or request.form.get("search_query") or ""
  ).strip()
  raw_qty = (request.form.get("qty") or request.form.get("quantity") or "1").strip()
  try:
    add_qty = float(raw_qty) if raw_qty else 1.0
  except ValueError:
    add_qty = 1.0

  if add_qty <= 0:
    msg = "Quantity must be greater than 0."
    if is_ajax:
      return jsonify({"ok": False, "error": msg}), 400
    flash(f"❌ {msg}")
    return redirect(url_for("pos.pos_terminal"))

  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()
  has_sku = _products_has_sku_column(cursor)
  has_pack = _products_has_pack_column(cursor)
  pack_expr = "COALESCE(pack_size, '') AS pack_size" if has_pack else "'' AS pack_size"

  prod = None
  if product_id:
    cursor.execute(
        f"SELECT id, name, {pack_expr}, price, stock, gst_rate FROM products WHERE id = ?",
        (product_id,),
    )
    prod = cursor.fetchone()
  elif barcode_scan:
    q_clean = barcode_scan.strip()
    q_lower = q_clean.lower()

    cursor.execute(
        f"SELECT id, name, {pack_expr}, price, stock, gst_rate FROM products WHERE TRIM(COALESCE(barcode, '')) = ?",
        (q_clean,),
    )
    prod = cursor.fetchone()

    if not prod and has_sku:
      cursor.execute(
          f"SELECT id, name, {pack_expr}, price, stock, gst_rate FROM products WHERE LOWER(TRIM(COALESCE(sku_code, ''))) = ?",
          (q_lower,),
      )
      prod = cursor.fetchone()

    if not prod and q_clean.isdigit():
      cursor.execute(
          f"SELECT id, name, {pack_expr}, price, stock, gst_rate FROM products WHERE id = ?",
          (int(q_clean),),
      )
      prod = cursor.fetchone()

    if not prod:
      if has_sku:
        cursor.execute(
            f"""
            SELECT id, name, {pack_expr}, price, stock, gst_rate
            FROM products
            WHERE LOWER(name) = ?
               OR LOWER(COALESCE(sku_code, '')) LIKE ?
               OR LOWER(name) LIKE ?
            ORDER BY CASE WHEN LOWER(name) = ? THEN 0 ELSE 1 END, id ASC
            LIMIT 1
            """,
            (q_lower, f"{q_lower}%", f"%{q_lower}%", q_lower),
        )
      else:
        cursor.execute(
            f"""
            SELECT id, name, {pack_expr}, price, stock, gst_rate
            FROM products
            WHERE LOWER(name) = ? OR LOWER(name) LIKE ?
            ORDER BY CASE WHEN LOWER(name) = ? THEN 0 ELSE 1 END, id ASC
            LIMIT 1
            """,
            (q_lower, f"%{q_lower}%", q_lower),
        )
      prod = cursor.fetchone()

  error_msg = None
  if prod:
    p_id = prod["id"]
    name = prod["name"]
    pack_size = str(prod["pack_size"] or "").strip()
    price = float(prod["price"] or 0.0)
    stock = float(prod["stock"] or 0.0)
    gst = float(prod["gst_rate"] if prod["gst_rate"] is not None else 5.0)
    disp_label = f"{name} ({pack_size})" if pack_size else name

    if stock <= 0:
      error_msg = f"{disp_label} is out of stock (0 available)!"
    else:
      found = False
      for item in pos_cart:
        if item["id"] == p_id:
          next_qty = float(item["qty"]) + add_qty
          if next_qty > stock + 1e-9:
            error_msg = f"Only {stock:g} in stock for {disp_label} (requested {next_qty:g}). Cannot add more!"
          else:
            item["qty"] = next_qty
            if pack_size and not item.get("pack_size"):
              item["pack_size"] = pack_size
          found = True
          break
      if not found:
        if add_qty > stock + 1e-9:
          error_msg = f"Only {stock:g} in stock for {disp_label} (requested {add_qty:g}). Cannot add to bill!"
        else:
          pos_cart.append(
              {"id": p_id, "name": name, "pack_size": pack_size, "price": price, "qty": add_qty, "gst": gst}
          )
  elif barcode_scan:
    error_msg = f"No product found for '{barcode_scan}' (barcode, code, or name)!"

  if is_ajax:
    summary = _compute_cart_summary(cursor, conn, pos_cart)
    conn.close()
    if error_msg:
      return jsonify({"ok": False, "error": error_msg, **summary}), 400
    return jsonify({"ok": True, **summary})

  conn.close()
  if error_msg:
    flash(f"❌ {error_msg}")
  return redirect(url_for("pos.pos_terminal"))


@pos_bp.route("/update_cart/<int:index>/<action>", methods=["GET", "POST"])
@admin_required
def update_cart(index, action):
  pos_cart[:] = _deduplicate_paid_cart(pos_cart)
  is_ajax = _is_ajax_request()
  error_msg = None

  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()

  if 0 <= index < len(pos_cart):
    target_item = pos_cart[index]
    if action == "increase":
      cursor.execute("SELECT name, COALESCE(stock, 0) FROM products WHERE id = ?", (target_item["id"],))
      row = cursor.fetchone()
      avail = float(row[1] or 0.0) if row else 0.0
      pname = str(row[0] or target_item["name"]) if row else target_item["name"]
      if float(target_item["qty"]) + 1.0 > avail + 1e-9:
        error_msg = f"Only {avail:g} in stock for {pname}. Cannot exceed available stock!"
      else:
        target_item["qty"] += 1
    elif action == "decrease":
      target_item["qty"] -= 1
      if target_item["qty"] <= 0:
        pos_cart.remove(target_item)
    elif action == "remove":
      pos_cart.remove(target_item)

  if is_ajax:
    summary = _compute_cart_summary(cursor, conn, pos_cart)
    conn.close()
    if error_msg:
      return jsonify({"ok": False, "error": error_msg, **summary}), 400
    return jsonify({"ok": True, **summary})

  conn.close()
  if error_msg:
    flash(f"❌ {error_msg}")
  return redirect(url_for("pos.pos_terminal"))


@pos_bp.route("/checkout", methods=["POST"])
@admin_required
def checkout():
  pos_cart[:] = _deduplicate_paid_cart(pos_cart)
  if not pos_cart:
    flash("Cart is empty!")
    return redirect(url_for("pos.pos_terminal"))

  customer_name = request.form.get("customer_name", "Walking Customer")
  customer_phone = request.form.get("customer_phone", "")
  payment_mode = request.form.get("payment_mode", "Cash")

  disc_raw = request.form.get("discount", "").strip()
  disc_pct_raw = request.form.get("discount_percent", "").strip()
  cash_raw = request.form.get("cash_tendered", "").strip()

  discount_fixed = float(disc_raw) if disc_raw else 0.0
  discount_percent = float(disc_pct_raw) if disc_pct_raw else 0.0
  cash_tendered = float(cash_raw) if cash_raw else 0.0

  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()
  ensure_inventory_track_table(cursor, conn)

  try:
    _validate_cart_against_stock(cursor, pos_cart)
  except ValueError as exc:
    conn.close()
    flash(f"❌ {str(exc)}")
    return redirect(url_for("pos.pos_terminal"))

  effective_cart = _build_effective_pos_cart(cursor, conn, pos_cart)

  try:
    _validate_cart_against_stock(cursor, effective_cart)
  except ValueError as exc:
    conn.close()
    flash(f"❌ {str(exc)}")
    return redirect(url_for("pos.pos_terminal"))

  gross_subtotal = sum(float(item["price"]) * float(item["qty"]) for item in effective_cart)

  if discount_percent > 0:
    calculated_discount = round((gross_subtotal * discount_percent) / 100.0, 2)
  else:
    calculated_discount = round(discount_fixed, 2)

  raw_payable = max(0.0, gross_subtotal - calculated_discount)
  grand_total, round_off = round_nearest_rupee(raw_payable)

  total_taxable_amount = 0.0
  total_gst_amount = 0.0
  item_breakdowns = []

  for item in effective_cart:
    is_free = bool(item.get("is_free_offer"))
    unit_price = 0.0 if is_free else float(item["price"])
    qty_val = float(item["qty"])
    item_gross = round(unit_price * qty_val, 2)
    item_net_gross = (
        item_gross * (raw_payable / gross_subtotal)
        if (gross_subtotal > 0 and item_gross > 0)
        else 0.0
    )

    gst_rate = float(item["gst"])
    if item_net_gross > 0 and gst_rate > 0:
      taxable_base = item_net_gross / (1.0 + (gst_rate / 100.0))
      gst_amt = item_net_gross - taxable_base
    else:
      taxable_base = item_net_gross
      gst_amt = 0.0

    total_taxable_amount += taxable_base
    total_gst_amount += gst_amt

    item_breakdowns.append({
        "id": item["id"],
        "product_id": item["id"],
        "name": item["name"],
        "pack_size": item.get("pack_size") or "",
        "price": unit_price,
        "qty": item["qty"],
        "gst": gst_rate,
        "gst_rate": gst_rate,
        "total": item_gross,
        "is_free_offer": is_free,
    })

  if payment_mode == "Credit" and customer_phone:
    cursor.execute(
        "SELECT credit_limit FROM customers WHERE phone = ?", (customer_phone,)
    )
    c_limit_row = cursor.fetchone()
    credit_limit = c_limit_row[0] if c_limit_row else 2000.0

    cursor.execute(
        "SELECT SUM(total_amount) FROM bills WHERE customer_phone = ? AND"
        " payment_mode = 'Credit' AND khata_status = 'Unpaid'",
        (customer_phone,),
    )
    current_due = cursor.fetchone()[0] or 0.0

    if (current_due + grand_total) > credit_limit:
      conn.close()
      flash(
          f"⚠️ Credit Limit Exceeded! Limit is ₹{credit_limit}, Current Dues:"
          f" ₹{current_due}, This Bill: ₹{grand_total:.2f}."
      )
      return redirect(url_for("pos.pos_terminal"))

  change_returned = (
      max(0.0, round(cash_tendered - grand_total, 2))
      if payment_mode == "Cash" and cash_tendered > 0
      else 0.0
  )
  khata_status = "Unpaid" if payment_mode == "Credit" else "Paid"

  items_summary = ", ".join(
      f"{i['name']}{' (' + i['pack_size'] + ')' if i.get('pack_size') else ''} (x{i['qty']}{' FREE' if i.get('is_free_offer') else ''})"
      for i in item_breakdowns
  )
  timestamp = _current_timestamp()

  bill_no = generate_16_digit_bill_no(conn, STORE_COUNTER_CODE)

  try:
    _validate_cart_against_stock(cursor, item_breakdowns)

    cursor.execute(
        """
          INSERT INTO bills (
              bill_no, customer_name, customer_phone, items_summary,
              subtotal, discount, gst_amount, round_off, total_amount,
              payment_mode, cash_tendered, change_returned, khata_status, timestamp
          )
          VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      """,
        (
            bill_no,
            customer_name,
            customer_phone,
            items_summary,
            gross_subtotal,
            calculated_discount,
            total_gst_amount,
            round_off,
            grand_total,
            payment_mode,
            cash_tendered,
            change_returned,
            khata_status,
            timestamp,
        ),
    )
    bill_id = cursor.lastrowid

    for item in item_breakdowns:
      billed_name = (
          f"{item['name']} ({item['pack_size']})"
          if item.get("pack_size") and item["pack_size"].lower() not in item["name"].lower()
          else item["name"]
      )
      cursor.execute(
          """
              INSERT INTO bill_items (bill_id, item_name, price, qty, gst_rate, total)
              VALUES (?, ?, ?, ?, ?, ?)
          """,
          (
              bill_id,
              billed_name,
              item["price"],
              item["qty"],
              item["gst"],
              item["total"],
          ),
      )

    apply_stock_and_tracks_for_items(
        cursor,
        conn,
        item_breakdowns,
        source="POS Billing",
        reference_id=bill_no,
        record_track_fn=record_inventory_track,
    )

    if customer_phone:
      earned_points = round(grand_total / 100.0, 2)
      cursor.execute(
          """
          INSERT INTO customers (name, phone, loyalty_points) VALUES (?, ?, ?)
          ON CONFLICT(phone) DO UPDATE SET loyalty_points = loyalty_points + ?
      """,
          (customer_name, customer_phone, earned_points, earned_points),
      )

    conn.commit()
  except ValueError as exc:
    conn.rollback()
    conn.close()
    flash(f"❌ {str(exc)}")
    return redirect(url_for("pos.pos_terminal"))
  except Exception:
    conn.rollback()
    conn.close()
    raise

  conn.close()

  pos_cart.clear()
  return redirect(url_for("pos.view_receipt", bill_ref=bill_no))


@pos_bp.route("/pos/return_bill/<int:bill_id>", methods=["POST"])
@admin_required
def pos_return_bill(bill_id):
  reason = (request.form.get("reason") or "Post-Bill Return / Cancel").strip()
  return_map = {}

  if request.form.get("full_return") == "1":
    conn_q = get_db_connection(row_factory=True)
    cur_q = conn_q.cursor()
    cur_q.execute("SELECT id, qty FROM bill_items WHERE bill_id = ?", (bill_id,))
    for r in cur_q.fetchall():
      return_map[str(r["id"])] = float(r["qty"] or 0.0)
    conn_q.close()
  else:
    for key, val in request.form.items():
      if key.startswith("ret_qty_"):
        item_key = key.replace("ret_qty_", "", 1)
        try:
          q_val = float(val or 0.0)
          if q_val > 0:
            return_map[item_key] = q_val
        except ValueError:
          continue

  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()
  try:
    res = _process_post_bill_return(
        cursor, conn, bill_id=bill_id, return_qty_by_item=return_map, reason=reason
    )
    flash(
        f"✅ {res['status']} on Bill {res['bill_no']} ({res['summary']}) — "
        f"Stock restored to inventory & Refund ₹{res['refund_total']:.2f} updated in GST/Tally."
    )
  except Exception as exc:
    conn.rollback()
    flash(f"❌ Return Error: {str(exc)}")
  finally:
    conn.close()

  next_target = (request.form.get("next") or "").strip()
  if next_target.startswith("/") and not next_target.startswith("//"):
    return redirect(next_target)
  return redirect(url_for("admin.daybook"))


@pos_bp.route("/receipt/")
@pos_bp.route("/receipt/<bill_ref>")
@admin_required
def view_receipt(bill_ref=None):
  try:
    conn = get_db_connection(row_factory=True)
    cursor = conn.cursor()
    ensure_billing_schema(cursor, conn)

    if bill_ref:
      if str(bill_ref).isdigit() and len(str(bill_ref)) == 16:
        cursor.execute("SELECT * FROM bills WHERE bill_no = ?", (str(bill_ref),))
      elif str(bill_ref).isdigit():
        cursor.execute(
            "SELECT * FROM bills WHERE id = ? OR bill_no = ?",
            (int(bill_ref), str(bill_ref)),
        )
      else:
        cursor.execute("SELECT * FROM bills WHERE bill_no = ?", (str(bill_ref),))
      raw_bill = cursor.fetchone()
    else:
      cursor.execute("SELECT * FROM bills ORDER BY id DESC LIMIT 1")
      raw_bill = cursor.fetchone()

    if raw_bill:
      cursor.execute(
          "SELECT item_name, price, qty, gst_rate, total FROM bill_items WHERE bill_id = ?",
          (raw_bill["id"],),
      )
      raw_items = cursor.fetchall()
    else:
      raw_items = []

    cursor.execute("SELECT * FROM store_settings WHERE id = 1")
    s_row = cursor.fetchone()

    settings = {
        "store_name": STORE_BRAND_NAME,
        "store_address": "Main Road, Katol, Nagpur, Maharashtra",
        "gstin": "27AAAAA0000A1Z5",
        "phone": "7350983323",
        "receipt_header": f"Thank you for shopping at {STORE_BRAND_NAME}!",
        "receipt_footer": "Goods once sold will be replaced within 3 days.",
    }
    if s_row:
      try:
        settings["store_name"] = s_row["store_name"] or settings["store_name"]
      except Exception:
        pass
      try:
        settings["store_address"] = s_row["address"] or settings["store_address"]
      except Exception:
        pass
      try:
        settings["gstin"] = s_row["gstin"] or settings["gstin"]
      except Exception:
        pass
      try:
        settings["phone"] = s_row["phone"] or settings["phone"]
      except Exception:
        pass
      try:
        settings["receipt_header"] = s_row["footer_note"] or settings["receipt_header"]
      except Exception:
        pass
      try:
        settings["receipt_footer"] = s_row["return_policy"] or settings["receipt_footer"]
      except Exception:
        pass

    conn.close()

    if not raw_bill:
      return "<h3>No bills found yet. <a href='/pos'>Return to POS</a></h3>", 404

    def safe_float(val):
      if val is None:
        return 0.0
      if isinstance(val, (int, float)):
        return float(val)
      cleaned = str(val).replace("₹", "").replace(",", "").strip()
      try:
        return float(cleaned)
      except ValueError:
        return 0.0

    try:
      stored_bill_no = raw_bill["bill_no"]
    except Exception:
      stored_bill_no = None

    try:
      stored_round_off = safe_float(raw_bill["round_off"])
    except Exception:
      stored_round_off = 0.0

    fy_code = get_indian_financial_year()
    display_bill_no = (
        stored_bill_no
        or f"{fy_code}{STORE_COUNTER_CODE}{int(raw_bill['id']):06d}0000"
    )

    pay_mode_str = raw_bill["payment_mode"] or "Cash"
    khata_str = raw_bill["khata_status"] or "Paid"
    is_online_bill = (
        bool(request.args.get("placed") or request.args.get("online"))
        or ("online" in pay_mode_str.lower())
        or ("online" in khata_str.lower())
    )

    bill = [
        raw_bill["id"],
        raw_bill["customer_name"] or "Walking Customer",
        raw_bill["customer_phone"] or "",
        raw_bill["items_summary"] or "",
        safe_float(raw_bill["subtotal"]),
        safe_float(raw_bill["discount"]),
        safe_float(raw_bill["gst_amount"]),
        safe_float(raw_bill["total_amount"]),
        pay_mode_str,
        safe_float(raw_bill["cash_tendered"]),
        safe_float(raw_bill["change_returned"]),
        khata_str,
        raw_bill["timestamp"] or _current_timestamp(),
        display_bill_no,
        fy_code,
        stored_round_off,
    ]

    items = []
    for r_item in raw_items:
      items.append([
          r_item["item_name"],
          safe_float(r_item["price"]),
          int(r_item["qty"] or 1),
          safe_float(r_item["gst_rate"]),
          safe_float(r_item["total"]),
      ])

    safe_next = (request.args.get("next") or "").strip()
    if not safe_next.startswith("/") or safe_next.startswith("//"):
      safe_next = "/" if is_online_bill else url_for("pos.pos_terminal")

    return render_template(
        "receipt.html",
        bill=bill,
        bill_no=display_bill_no,
        fy_code=fy_code,
        round_off=stored_round_off,
        back_url=safe_next,
        order_placed=bool(request.args.get("placed")),
        items=items,
        settings=settings,
    )
  except Exception as e:
    return (
        f"<h3 style='color: red;'>Receipt Error: {str(e)}</h3><p><a"
        " href='/pos'>Return to POS Terminal</a></p>"
    ), 500


@pos_bp.route("/settings", methods=["GET", "POST"])
@admin_required
def bill_settings():
  conn = get_db_connection(row_factory=True)
  cursor = conn.cursor()

  if request.method == "POST":
    store_name = request.form.get("store_name") or STORE_BRAND_NAME
    address = request.form.get("store_address") or request.form.get("address")
    gstin = request.form.get("gstin")
    phone = request.form.get("phone")
    footer_note = request.form.get("receipt_header") or request.form.get("footer_note")
    return_policy = request.form.get("receipt_footer") or request.form.get("return_policy")

    cursor.execute("SELECT id FROM store_settings WHERE id = 1")
    if cursor.fetchone():
      cursor.execute(
          """
          UPDATE store_settings
          SET store_name = ?, address = ?, gstin = ?, phone = ?, footer_note = ?, return_policy = ?
          WHERE id = 1
          """,
          (store_name, address, gstin, phone, footer_note, return_policy),
      )
    else:
      cursor.execute(
          """
          INSERT INTO store_settings
              (id, store_name, address, gstin, phone, footer_note, return_policy)
          VALUES (1, ?, ?, ?, ?, ?, ?)
          """,
          (store_name, address, gstin, phone, footer_note, return_policy),
      )
    conn.commit()
    flash("✅ Bill header & footer settings updated successfully!")

  cursor.execute("SELECT * FROM store_settings WHERE id = 1")
  settings = cursor.fetchone()
  conn.close()

  return render_template("settings.html", settings=settings)