from datetime import datetime
import sqlite3
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _today_ist():
  return datetime.now(IST).strftime("%Y-%m-%d")


def _now_ist_ts():
  return datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _clean_qty(val):
  fval = float(val or 0.0)
  if abs(fval - round(fval)) < 1e-9:
    return int(round(fval))
  return round(fval, 3)


def ensure_purchase_order_tables(cursor, conn):
  cursor.execute("""
      CREATE TABLE IF NOT EXISTS purchase_orders (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          po_number TEXT NOT NULL UNIQUE,
          supplier_name TEXT DEFAULT '',
          order_date TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'Open',
          created_at TEXT NOT NULL
      )
  """)

  cursor.execute("""
      CREATE TABLE IF NOT EXISTS purchase_order_items (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          po_id INTEGER NOT NULL,
          product_id INTEGER NOT NULL,
          product_name TEXT NOT NULL,
          ordered_qty REAL NOT NULL,
          received_qty REAL NOT NULL DEFAULT 0,
          unit_cost REAL NOT NULL DEFAULT 0,
          FOREIGN KEY (po_id) REFERENCES purchase_orders(id)
      )
  """)

  cursor.execute("""
      CREATE TABLE IF NOT EXISTS purchase_receipt_logs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          po_id INTEGER NOT NULL,
          po_item_id INTEGER NOT NULL,
          product_id INTEGER NOT NULL,
          product_name TEXT NOT NULL,
          received_qty REAL NOT NULL,
          received_date TEXT NOT NULL,
          created_at TEXT NOT NULL
      )
  """)
  conn.commit()


def create_purchase_order(cursor, conn, *, supplier_name="", order_date=None, lines):
  """
    lines: list of dicts with keys:
      product_id (int), product_name (str), ordered_qty (float), unit_cost (float)
    """
  ensure_purchase_order_tables(cursor, conn)
  po_date = (order_date or _today_ist()).strip()
  ts = _now_ist_ts()

  cursor.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM purchase_orders")
  next_num = int(cursor.fetchone()[0] or 1)
  po_number = f"PO-{next_num:05d}"

  valid_lines = []
  for ln in (lines or []):
    try:
      pid = int(ln["product_id"])
      o_qty = float(ln["ordered_qty"])
      u_cost = float(ln.get("unit_cost") or 0.0)
    except (KeyError, TypeError, ValueError):
      continue
    if o_qty > 0:
      valid_lines.append({
          "product_id": pid,
          "product_name": (ln.get("product_name") or f"Product #{pid}").strip(),
          "ordered_qty": _clean_qty(o_qty),
          "unit_cost": round(u_cost, 2),
      })

  if not valid_lines:
    raise ValueError("Purchase order must contain at least one item with quantity > 0.")

  cursor.execute(
      """
      INSERT INTO purchase_orders (po_number, supplier_name, order_date, status, created_at)
      VALUES (?, ?, ?, 'Open', ?)
      """,
      (po_number, (supplier_name or "").strip(), po_date, ts),
  )
  po_id = cursor.lastrowid

  for ln in valid_lines:
    cursor.execute(
        """
        INSERT INTO purchase_order_items (
            po_id, product_id, product_name, ordered_qty, received_qty, unit_cost
        )
        VALUES (?, ?, ?, ?, 0, ?)
        """,
        (po_id, ln["product_id"], ln["product_name"], ln["ordered_qty"], ln["unit_cost"]),
    )

  conn.commit()
  return po_id, po_number


def receive_purchase_order_items(
    cursor,
    conn,
    *,
    po_id,
    receive_map,
    received_date=None,
    record_track_fn=None,
):
  """
    receive_map: dict mapping {po_item_id (int/str): qty_received_now (float)}
    Only adds qty_received_now to products.stock and logs it in inventory_tracks.
    """
  ensure_purchase_order_tables(cursor, conn)
  rec_date = (received_date or _today_ist()).strip()
  ts = _now_ist_ts()

  cursor.execute("SELECT id, po_number FROM purchase_orders WHERE id = ?", (int(po_id),))
  po_row = cursor.fetchone()
  if not po_row:
    raise ValueError("Purchase order not found.")
  po_number = po_row[1]

  cursor.execute(
      """
      SELECT id, product_id, product_name, ordered_qty, received_qty, unit_cost
      FROM purchase_order_items
      WHERE po_id = ?
      ORDER BY id ASC
      """,
      (int(po_id),),
  )
  po_items = cursor.fetchall()

  normalized_map = {}
  for k, v in (receive_map or {}).items():
    try:
      normalized_map[int(k)] = float(v or 0.0)
    except (TypeError, ValueError):
      continue

  total_received_this_batch = 0.0

  for item_id, pid, pname, ordered_qty, already_rec, unit_cost in po_items:
    ordered_f = float(ordered_qty or 0.0)
    already_f = float(already_rec or 0.0)
    pending_f = max(0.0, ordered_f - already_f)

    req_now = max(0.0, normalized_map.get(int(item_id), 0.0))
    if req_now <= 0 or pending_f <= 0:
      continue

    # Never over-receive beyond ordered_qty
    actual_rec = min(req_now, pending_f)
    actual_rec_clean = _clean_qty(actual_rec)
    new_rec_total = _clean_qty(already_f + actual_rec_clean)

    cursor.execute(
        "UPDATE purchase_order_items SET received_qty = ? WHERE id = ?",
        (new_rec_total, int(item_id)),
    )

    cursor.execute(
        """
        INSERT INTO purchase_receipt_logs (
            po_id, po_item_id, product_id, product_name, received_qty, received_date, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (int(po_id), int(item_id), int(pid), pname, actual_rec_clean, rec_date, ts),
    )

    # Add ONLY the quantity received now to inventory stock
    cursor.execute("SELECT stock, barcode, category FROM products WHERE id = ?", (int(pid),))
    prod_row = cursor.fetchone()
    if prod_row:
      prev_stock = float(prod_row[0] or 0.0)
      barcode = prod_row[1] or ""
      category = prod_row[2] or "Essentials"
      new_stock = _clean_qty(prev_stock + float(actual_rec_clean))

      if unit_cost and float(unit_cost) > 0:
        try:
          cursor.execute(
              "UPDATE products SET stock = ?, cost_price = ? WHERE id = ?",
              (new_stock, float(unit_cost), int(pid)),
          )
        except sqlite3.OperationalError:
          cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock, int(pid)))
      else:
        cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock, int(pid)))

      if callable(record_track_fn):
        record_track_fn(
            cursor,
            conn,
            product_id=int(pid),
            barcode=barcode,
            product_name=pname,
            category=category,
            movement_type="PURCHASED",
            qty_change=abs(float(actual_rec_clean)),
            stock_after=new_stock,
            source="Purchase Receipt",
            reference_id=f"{po_number} ({rec_date})",
        )

    total_received_this_batch += float(actual_rec_clean)

  # Recompute PO header status: Completed only when every item's received_qty >= ordered_qty
  cursor.execute(
      """
      SELECT ordered_qty, received_qty
      FROM purchase_order_items
      WHERE po_id = ?
      """,
      (int(po_id),),
  )
  all_lines = cursor.fetchall()
  all_done = bool(all_lines) and all(
      float(r[1] or 0.0) + 1e-9 >= float(r[0] or 0.0) for r in all_lines
  )
  any_rec = any(float(r[1] or 0.0) > 0 for r in all_lines)

  new_status = "Completed" if all_done else ("Partial" if any_rec else "Open")
  cursor.execute(
      "UPDATE purchase_orders SET status = ? WHERE id = ?",
      (new_status, int(po_id)),
  )

  conn.commit()
  return total_received_this_batch, new_status


def list_purchase_orders_with_items(cursor, conn):
  ensure_purchase_order_tables(cursor, conn)
  cursor.execute(
      """
      SELECT id, po_number, supplier_name, order_date, status, created_at
      FROM purchase_orders
      ORDER BY id DESC
      """
  )
  orders = []
  for po_id, po_no, sup, o_date, status, created_at in cursor.fetchall():
    cursor.execute(
        """
        SELECT id, product_id, product_name, ordered_qty, received_qty, unit_cost
        FROM purchase_order_items
        WHERE po_id = ?
        ORDER BY id ASC
        """,
        (po_id,),
    )
    items = []
    for item_id, pid, pname, o_qty, r_qty, u_cost in cursor.fetchall():
      o_f = float(o_qty or 0.0)
      r_f = float(r_qty or 0.0)
      p_f = max(0.0, o_f - r_f)
      items.append({
          "id": item_id,
          "product_id": pid,
          "product_name": pname,
          "ordered_qty": _clean_qty(o_f),
          "received_qty": _clean_qty(r_f),
          "pending_qty": _clean_qty(p_f),
          "unit_cost": float(u_cost or 0.0),
      })
    orders.append({
        "id": po_id,
        "po_number": po_no,
        "supplier_name": sup,
        "order_date": o_date,
        "status": status,
        "created_at": created_at,
        "items": items,
    })
  return orders