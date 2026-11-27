import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

NAGPUR_IST = ZoneInfo("Asia/Kolkata")


def _nagpur_today_str():
    return datetime.now(NAGPUR_IST).strftime("%Y-%m-%d")


def _safe_table_columns(cursor, table_name):
    try:
        cursor.execute(f"PRAGMA table_info({table_name})")
        return {row[1] for row in cursor.fetchall()}
    except sqlite3.OperationalError:
        return set()


def _format_qty(val):
    fval = float(val or 0.0)
    if abs(fval - round(fval)) < 1e-9:
        return int(round(fval))
    return round(fval, 3)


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
    prod_cols = _safe_table_columns(cursor, "products")

    tp_pack = "tp.pack_size" if "pack_size" in prod_cols else "''"
    fp_pack = "fp.pack_size" if "pack_size" in prod_cols else "''"
    fp_gst = "fp.gst_rate" if "gst_rate" in prod_cols else "0.0"

    cursor.execute(f"""
        SELECT o.*,
               tp.name AS trigger_name,
               {tp_pack} AS trigger_pack,
               tp.price AS trigger_price,
               fp.name AS free_name,
               {fp_pack} AS free_pack,
               {fp_gst} AS free_gst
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
    Evaluates active offers against paid items in cart_items and returns the
    updated item list including promotional free lines at ₹0.00.
    """
    ensure_offers_table(cursor, conn)
    today_str = _nagpur_today_str()
    prod_cols = _safe_table_columns(cursor, "products")

    fp_pack = "fp.pack_size" if "pack_size" in prod_cols else "''"
    fp_gst = "fp.gst_rate" if "gst_rate" in prod_cols else "0.0"

    cursor.execute(f"""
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
               {fp_pack} AS free_pack,
               {fp_gst} AS free_gst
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
        if not isinstance(raw, dict) or raw.get("is_free_offer"):
            continue
        try:
            pid = int(float(raw.get("product_id")))
        except (TypeError, ValueError):
            continue
        try:
            qty = float(raw.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue

        item = dict(raw)
        item["product_id"] = pid
        item["qty"] = _format_qty(qty)
        paid_items.append(item)
        qty_by_product[pid] = qty_by_product.get(pid, 0.0) + float(item["qty"])

    if not active_offers:
        return paid_items

    result_items = [dict(x) for x in paid_items]
    seen_offer_ids = set()

    for off in active_offers:
        offer_id = int(off["id"])
        if offer_id in seen_offer_ids:
            continue
        seen_offer_ids.add(offer_id)

        try:
            trig_id = int(float(off["trigger_product_id"]))
            free_id = int(float(off["free_product_id"]))
            buy_req = float(off["buy_qty"] or 0)
            free_per_set = float(off["free_qty"] or 0)
        except (TypeError, ValueError):
            continue

        if buy_req <= 0 or free_per_set <= 0:
            continue

        bought_qty = qty_by_product.get(trig_id, 0.0)
        if bought_qty < buy_req:
            continue

        sets_earned = int((bought_qty + 1e-9) // buy_req)
        total_free_qty = sets_earned * free_per_set
        if total_free_qty <= 0:
            continue

        base_free_name = (off["free_name"] or "Offer Item").strip()
        free_pack = (off["free_pack"] or "").strip() if "free_pack" in off.keys() else ""
        free_label = (
            f"{base_free_name} ({free_pack})"
            if (free_pack and free_pack.lower() not in base_free_name.lower())
            else base_free_name
        )
        offer_title = (off["title"] or "Special Offer").strip()
        free_gst_val = float(off["free_gst"] or 0.0) if "free_gst" in off.keys() else 0.0
        free_qty_disp = _format_qty(total_free_qty)

        if trig_id == free_id:
            remaining_free = float(free_qty_disp)
            updated_list = []
            for entry in result_items:
                if (
                    not entry.get("is_free_offer")
                    and int(float(entry.get("product_id"))) == trig_id
                    and remaining_free > 0
                ):
                    e_qty = float(entry.get("qty") or 0.0)
                    e_price = float(entry.get("price") or 0.0)
                    e_gst = float(
                        entry.get("gst_rate")
                        if entry.get("gst_rate") is not None
                        else (entry.get("gst") or 0.0)
                    )
                    free_slice = min(e_qty, remaining_free)
                    paid_slice = max(0.0, e_qty - free_slice)
                    remaining_free = max(0.0, remaining_free - free_slice)

                    if paid_slice > 0:
                        paid_copy = dict(entry)
                        paid_copy["qty"] = _format_qty(paid_slice)
                        paid_copy["total"] = round(e_price * float(paid_copy["qty"]), 2)
                        updated_list.append(paid_copy)

                    if free_slice > 0:
                        free_copy = dict(entry)
                        free_copy["name"] = f"{free_label} [FREE: {offer_title}]"
                        free_copy["qty"] = _format_qty(free_slice)
                        free_copy["price"] = 0.0
                        free_copy["mrp"] = 0.0
                        free_copy["gst_rate"] = e_gst
                        free_copy["gst"] = e_gst
                        free_copy["total"] = 0.0
                        free_copy["is_free_offer"] = True
                        free_copy["offer_id"] = offer_id
                        free_copy["offer_title"] = offer_title
                        updated_list.append(free_copy)
                else:
                    updated_list.append(entry)

            result_items = updated_list
            if remaining_free > 0:
                result_items.append({
                    "product_id": free_id,
                    "name": f"{free_label} [FREE: {offer_title}]",
                    "qty": _format_qty(remaining_free),
                    "price": 0.0,
                    "mrp": 0.0,
                    "gst_rate": free_gst_val,
                    "gst": free_gst_val,
                    "total": 0.0,
                    "is_free_offer": True,
                    "offer_id": offer_id,
                    "offer_title": offer_title,
                })
        else:
            result_items.append({
                "product_id": free_id,
                "name": f"{free_label} [FREE: {offer_title}]",
                "qty": free_qty_disp,
                "price": 0.0,
                "mrp": 0.0,
                "gst_rate": free_gst_val,
                "gst": free_gst_val,
                "total": 0.0,
                "is_free_offer": True,
                "offer_id": offer_id,
                "offer_title": offer_title,
            })

    return result_items


def normalize_cart_payload(raw_cart):
    """Converts a cart dict or list of item dicts into a deduplicated list of paid items."""
    if isinstance(raw_cart, str):
        try:
            raw_cart = json.loads(raw_cart)
        except Exception:
            return []

    entries = []
    if isinstance(raw_cart, dict):
        for key, val in raw_cart.items():
            if isinstance(val, dict):
                entry = dict(val)
                if entry.get("product_id") is None:
                    entry["product_id"] = key
                entries.append(entry)
    elif isinstance(raw_cart, list):
        for val in raw_cart:
            if isinstance(val, dict):
                entries.append(dict(val))

    merged_by_pid = {}
    order_list = []

    for item in entries:
        if item.get("is_free_offer"):
            continue
        try:
            pid = int(float(item.get("product_id")))
        except (TypeError, ValueError):
            continue
        try:
            qty = float(item.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue

        unit_price = float(item.get("price") or 0.0)
        mrp_val = float(item.get("mrp") if item.get("mrp") is not None else unit_price)
        gst_val = float(
            item.get("gst_rate")
            if item.get("gst_rate") is not None
            else (item.get("gst") or 0.0)
        )

        if pid not in merged_by_pid:
            merged_by_pid[pid] = {
                "product_id": pid,
                "name": (item.get("name") or f"Item #{pid}").strip(),
                "qty": float(qty),
                "price": round(unit_price, 2),
                "mrp": round(mrp_val, 2),
                "gst_rate": gst_val,
                "gst": gst_val,
                "total": 0.0,
                "is_free_offer": False,
            }
            order_list.append(pid)
        else:
            merged_by_pid[pid]["qty"] += float(qty)

    normalized = []
    for pid in order_list:
        entry = merged_by_pid[pid]
        qty_clean = _format_qty(entry["qty"])
        entry["qty"] = qty_clean
        entry["total"] = round(float(entry["price"]) * float(qty_clean), 2)
        normalized.append(entry)

    return normalized


def calculate_checkout_items_and_totals(cursor, conn, raw_cart):
    """
    Applies active store offers to raw_cart and computes authoritative subtotal,
    included GST, grand total, and items summary string.
    """
    base_items = normalize_cart_payload(raw_cart)
    final_items = apply_cart_offers(cursor, conn, base_items)

    subtotal = 0.0
    gst_amount = 0.0
    summary_parts = []

    for it in final_items:
        is_free = bool(it.get("is_free_offer"))
        qty = float(it.get("qty") or 0)
        price = 0.0 if is_free else float(it.get("price") or 0.0)
        rate = float(
            it.get("gst_rate")
            if it.get("gst_rate") is not None
            else (it.get("gst") or 0.0)
        )

        line_total = round(price * qty, 2)
        line_gst = (
            round((line_total * rate) / (100.0 + rate), 2)
            if (rate > 0 and line_total > 0)
            else 0.0
        )
        qty_disp = _format_qty(qty)

        it["price"] = round(price, 2)
        it["qty"] = qty_disp
        it["total"] = line_total

        subtotal += line_total
        gst_amount += line_gst

        if is_free:
            summary_parts.append(f"{it['name']} (x{qty_disp} FREE)")
        else:
            summary_parts.append(f"{it['name']} (x{qty_disp})")

    subtotal = round(subtotal, 2)
    gst_amount = round(gst_amount, 2)
    grand_total = subtotal

    return {
        "items": final_items,
        "subtotal": subtotal,
        "gst_amount": gst_amount,
        "grand_total": grand_total,
        "items_summary": ", ".join(summary_parts),
    }


def apply_stock_and_tracks_for_items(
    cursor,
    conn,
    final_items,
    *,
    source="Online",
    reference_id="",
    record_track_fn=None,
):
    """
    Deducts product stock for both paid and free promotional items and records
    inventory track entries when a tracker function is provided.
    """
    prod_cols = _safe_table_columns(cursor, "products")
    select_cols = ["name", "barcode", "category", "stock"]
    select_cols.append("sku_code" if "sku_code" in prod_cols else "'' AS sku_code")
    select_cols.append("unit" if "unit" in prod_cols else "'pcs' AS unit")
    select_cols.append("pack_size" if "pack_size" in prod_cols else "'' AS pack_size")

    for it in (final_items or []):
        try:
            pid = int(float(it.get("product_id")))
        except (TypeError, ValueError):
            continue
        qty = float(it.get("qty") or 0)
        if qty <= 0:
            continue

        deduct_val = max(1, int(round(qty))) if float(qty).is_integer() else qty

        cursor.execute(f"SELECT {', '.join(select_cols)} FROM products WHERE id = ?", (pid,))
        prod = cursor.fetchone()
        if not prod:
            continue

        prev_stock = float(prod[3] or 0)
        new_stock = max(0.0, prev_stock - float(deduct_val))
        new_stock_val = _format_qty(new_stock)

        cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock_val, pid))

        if callable(record_track_fn):
            p_name = prod[0] or it.get("name") or "Product"
            p_barcode = prod[1] or ""
            p_category = prod[2] or "Essentials"
            p_code = (prod[4] or "").strip() or f"SG-{pid:04d}"
            p_unit = (prod[5] or "").strip() or "pcs"
            p_pack = (prod[6] or "").strip() if len(prod) > 6 else ""
            disp_unit = (
                f"{p_pack} ({p_unit})"
                if (p_pack and p_pack.lower() != p_unit.lower())
                else p_unit
            )
            track_source = f"{source} (Offer Promo)" if it.get("is_free_offer") else source
            record_track_fn(
                cursor,
                conn,
                product_id=pid,
                barcode=p_barcode,
                product_name=p_name,
                category=p_category,
                movement_type="SOLD",
                qty_change=-abs(float(deduct_val)),
                stock_after=new_stock_val,
                source=track_source,
                reference_id=reference_id,
                item_code=p_code,
                unit=disp_unit,
            )

    conn.commit()