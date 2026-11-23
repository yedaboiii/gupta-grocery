import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

NAGPUR_IST = ZoneInfo("Asia/Kolkata")


def _nagpur_today_str():
    return datetime.now(NAGPUR_IST).strftime("%Y-%m-%d")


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
        except sqlite3.OperationalError:
            pass

    conn.commit()


def fetch_active_offers(cursor, conn):
    ensure_offers_table(cursor, conn)
    today_str = _nagpur_today_str()
    cursor.execute("""
        SELECT o.*,
               tp.name AS trigger_name,
               tp.pack_size AS trigger_pack,
               tp.price AS trigger_price,
               fp.name AS free_name,
               fp.pack_size AS free_pack,
               fp.gst_rate AS free_gst
        FROM offers o
        LEFT JOIN products tp ON tp.id = o.trigger_product_id
        LEFT JOIN products fp ON fp.id = o.free_product_id
        WHERE COALESCE(o.is_active, 1) = 1
          AND COALESCE(TRIM(o.valid_until), '2099-12-31') >= ?
        ORDER BY o.id DESC
    """, (today_str,))
    return [dict(r) if isinstance(r, sqlite3.Row) else r for r in cursor.fetchall()]


def apply_cart_offers(cursor, conn, cart_items):
    """
    Evaluates active offers against paid items in cart_items and appends free
    promotional lines at ₹0.00.

    Each input item dict can contain:
      - product_id (int)
      - name (str)
      - qty (float/int)
      - price (float)
      - mrp (float, optional)
      - gst_rate / gst (float, optional)
      - is_free_offer (bool, optional)
    """
    ensure_offers_table(cursor, conn)
    today_str = _nagpur_today_str()

    cursor.execute("""
        SELECT o.id,
               o.title,
               o.offer_type,
               o.trigger_product_id,
               o.buy_qty,
               o.free_product_id,
               o.free_qty,
               o.is_active,
               o.valid_until,
               fp.name AS free_name,
               fp.pack_size AS free_pack,
               fp.gst_rate AS free_gst
        FROM offers o
        JOIN products fp ON fp.id = o.free_product_id
        WHERE COALESCE(o.is_active, 1) = 1
          AND COALESCE(TRIM(o.valid_until), '2099-12-31') >= ?
        ORDER BY o.id ASC
    """, (today_str,))
    active_offers = cursor.fetchall()

    paid_items = []
    qty_by_product = {}

    for raw in (cart_items or []):
        if raw.get("is_free_offer"):
            continue
        item = dict(raw)
        try:
            pid = int(item.get("product_id"))
        except (TypeError, ValueError):
            continue
        try:
            qty = float(item.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue

        paid_items.append(item)
        qty_by_product[pid] = qty_by_product.get(pid, 0.0) + qty

    if not active_offers:
        return paid_items

    result_items = list(paid_items)

    for off in active_offers:
        try:
            trig_id = int(off["trigger_product_id"])
            free_id = int(off["free_product_id"])
            buy_req = float(off["buy_qty"] or 0)
            free_per_set = float(off["free_qty"] or 0)
        except (TypeError, ValueError):
            continue

        if buy_req <= 0 or free_per_set <= 0:
            continue

        bought_qty = qty_by_product.get(trig_id, 0.0)
        if bought_qty < buy_req:
            continue

        sets_earned = int(bought_qty // buy_req)
        total_free_qty = sets_earned * free_per_set
        if total_free_qty <= 0:
            continue

        base_free_name = (off["free_name"] or "Offer Item").strip()
        free_pack = (off["free_pack"] or "").strip()
        free_label = f"{base_free_name} ({free_pack})" if (free_pack and free_pack.lower() not in base_free_name.lower()) else base_free_name
        offer_title = (off["title"] or "Special Offer").strip()

        free_qty_formatted = int(total_free_qty) if float(total_free_qty).is_integer() else round(total_free_qty, 3)

        result_items.append({
            "product_id": free_id,
            "name": f"{free_label} [FREE: {offer_title}]",
            "qty": free_qty_formatted,
            "price": 0.0,
            "mrp": 0.0,
            "gst_rate": float(off["free_gst"] or 0.0),
            "gst": float(off["free_gst"] or 0.0),
            "total": 0.0,
            "is_free_offer": True,
            "offer_id": int(off["id"]),
            "offer_title": offer_title,
        })

    return result_items