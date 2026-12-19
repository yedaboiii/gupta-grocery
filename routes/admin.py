import hmac
from flask import Blueprint, render_template, request, redirect, url_for, flash, Response, send_file, session
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import base64
import hashlib
import json
import csv
import io
import os
import random
import re
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlparse
from database import db, DEFAULT_CATEGORIES, ensure_categories_table, sync_category_name
from offers_engine import ensure_offers_table, fetch_active_offers
from firebase_admin import firestore

try:
    NAGPUR_IST = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:
    NAGPUR_IST = timezone(timedelta(hours=5, minutes=30), name="IST")

STORE_COUNTER_CODE = "01"
ADMIN_PASSCODE = (os.environ.get("ADMIN_PASSCODE") or "teddewar").strip()
ITEM_MASTER_PASSCODE = (os.environ.get("ITEM_MASTER_PASSCODE") or "swaraj").strip()
DB_PATH = "store_pos.db"
PRODUCT_UPLOAD_DIR = os.path.join("static", "images", "products")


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


def _safe_float(val, default=0.0):
    if val is None:
        return float(default)
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^\d.\-]", "", str(val).strip())
    if not cleaned or cleaned in (".", "-"):
        return float(default)
    try:
        return float(cleaned)
    except ValueError:
        return float(default)


def _safe_int(val, default=0):
    return int(round(_safe_float(val, default)))


def _save_captured_product_photo(image_data, label="item"):
    raw = str(image_data or "").strip()
    if not raw:
        raise ValueError("No photo data received.")

    ext = "jpg"
    b64_part = raw
    if raw.startswith("data:image/"):
        header, _, b64_part = raw.partition(",")
        mime_match = re.search(r"data:image/([a-zA-Z0-9+.-]+);base64", header)
        if mime_match:
            ext_raw = mime_match.group(1).lower()
            ext = "jpg" if ext_raw in ("jpeg", "jpg", "pjpeg") else re.sub(r"[^a-z0-9]", "", ext_raw) or "jpg"

    img_bytes = base64.b64decode(b64_part, validate=False)
    if not img_bytes or len(img_bytes) < 32:
        raise ValueError("Captured photo is empty or invalid.")

    os.makedirs(PRODUCT_UPLOAD_DIR, exist_ok=True)
    safe_slug = re.sub(r"[^a-z0-9]+", "-", (label or "item").lower()).strip("-")[:28] or "item"
    stamp = datetime.now(NAGPUR_IST).strftime("%Y%m%d_%H%M%S")
    filename = f"{safe_slug}_{stamp}_{random.randint(1000, 9999)}.{ext}"
    disk_path = os.path.join(PRODUCT_UPLOAD_DIR, filename)

    with open(disk_path, "wb") as f:
        f.write(img_bytes)

    return f"/static/images/products/{filename}"


def _generate_unique_barcode(cursor, seed_id, existing_barcodes=None):
    used = existing_barcodes if existing_barcodes is not None else set()
    base_num = 890100000000 + (int(seed_id) * 97) % 89999999
    for offset in range(500):
        candidate = str(base_num + offset)
        if candidate in used:
            continue
        cursor.execute("SELECT 1 FROM products WHERE TRIM(COALESCE(barcode, '')) = ?", (candidate,))
        if not cursor.fetchone():
            used.add(candidate)
            return candidate
    fallback = f"SG{int(seed_id):06d}{random.randint(100, 999)}"
    used.add(fallback)
    return fallback


def _generate_unique_sku(cursor, seed_id, prefix="SG", existing_skus=None):
    used = existing_skus if existing_skus is not None else set()
    clean_prefix = re.sub(r"[^A-Za-z0-9\-]", "", (prefix or "SG").strip().upper()) or "SG"
    for offset in range(500):
        num = int(seed_id) + offset
        candidate = f"{clean_prefix}-{num:04d}"
        if candidate in used:
            continue
        cursor.execute("SELECT 1 FROM products WHERE UPPER(TRIM(COALESCE(sku_code, ''))) = ?", (candidate.upper(),))
        if not cursor.fetchone():
            used.add(candidate)
            return candidate
    fallback = f"{clean_prefix}-{int(seed_id):04d}-{random.randint(10, 99)}"
    used.add(fallback)
    return fallback


def _insert_single_product_record(cursor, payload):
    barcode = str(payload.get("barcode") or "").strip()
    sku_code = str(payload.get("sku_code") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Product name is required.")

    brand = str(payload.get("brand") or "").strip()
    pack_size = str(payload.get("pack_size") or "").strip()
    supplier_name = str(payload.get("supplier_name") or "").strip()
    category = str(payload.get("category") or "Essentials").strip() or "Essentials"
    unit = str(payload.get("unit") or "pcs").strip() or "pcs"
    weight_kg = _safe_float(payload.get("weight_kg"), 1.0)
    if weight_kg <= 0:
        weight_kg = 1.0

    price = round(max(0.0, _safe_float(payload.get("price"), 0.0)), 2)
    mrp_raw = _safe_float(payload.get("mrp"), 0.0)
    mrp = round(mrp_raw if mrp_raw > 0 else price, 2)
    cost_price = round(max(0.0, _safe_float(payload.get("cost_price"), 0.0)), 2)
    gst_rate = round(max(0.0, _safe_float(payload.get("gst_rate"), 5.0)), 2)
    hsn_code = str(payload.get("hsn_code") or "").strip()
    stock = _safe_int(payload.get("stock"), 0)
    reorder_level = _safe_int(payload.get("reorder_level"), 15)
    batch_no = str(payload.get("batch_no") or "GENERAL").strip() or "GENERAL"
    expiry_date = str(payload.get("expiry_date") or "2027-12-31").strip() or "2027-12-31"
    rack_location = str(payload.get("rack_location") or "Rack-1 Shelf A").strip() or "Rack-1 Shelf A"
    image_url = str(payload.get("image_url") or "").strip()

    is_online = 1 if payload.get("is_online") in (1, True, "1", "on", "true", "True") else (
        0 if payload.get("is_online") in (0, False, "0", "false", "False") else 1
    )
    is_active = 1 if payload.get("is_active") in (1, True, "1", "on", "true", "True") else (
        0 if payload.get("is_active") in (0, False, "0", "false", "False") else 1
    )
    deal_req = payload.get("is_best_deal") in (1, True, "1", "on", "true", "True")
    is_best_deal = 1 if (deal_req or mrp > price) else 0

    raw_base_id = payload.get("base_product_id")
    base_product_id = int(raw_base_id) if str(raw_base_id or "").strip().isdigit() else None

    if barcode:
        cursor.execute("SELECT id, name FROM products WHERE TRIM(barcode) = ?", (barcode,))
        dup_bc = cursor.fetchone()
        if dup_bc:
            dup_name = dup_bc["name"] if hasattr(dup_bc, "keys") else dup_bc[1]
            dup_id = dup_bc["id"] if hasattr(dup_bc, "keys") else dup_bc[0]
            raise ValueError(f"Barcode '{barcode}' is already used by '{dup_name}' (ID #{dup_id}).")

    if sku_code:
        cursor.execute("SELECT id, name FROM products WHERE UPPER(TRIM(sku_code)) = ?", (sku_code.upper(),))
        dup_sku = cursor.fetchone()
        if dup_sku:
            dup_name = dup_sku["name"] if hasattr(dup_sku, "keys") else dup_sku[1]
            dup_id = dup_sku["id"] if hasattr(dup_sku, "keys") else dup_sku[0]
            raise ValueError(f"SKU '{sku_code}' is already used by '{dup_name}' (ID #{dup_id}).")

    cursor.execute("""
        INSERT INTO products (
            barcode, sku_code, name, brand, pack_size, supplier_name,
            category, unit, mrp, price, cost_price, gst_rate, hsn_code,
            stock, reorder_level, batch_no, expiry_date, rack_location,
            image_url, is_online, is_active, is_best_deal, base_product_id, weight_kg
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        barcode, sku_code, name, brand, pack_size, supplier_name,
        category, unit, mrp, price, cost_price, gst_rate, hsn_code,
        stock, reorder_level, batch_no, expiry_date, rack_location,
        image_url, is_online, is_active, is_best_deal, base_product_id, weight_kg
    ))
    new_id = cursor.lastrowid

    final_sku = sku_code or _generate_unique_sku(cursor, new_id)
    final_barcode = barcode
    if payload.get("auto_barcode"):
        final_barcode = barcode or _generate_unique_barcode(cursor, new_id)

    cursor.execute(
        "UPDATE products SET sku_code = ?, barcode = ? WHERE id = ?",
        (final_sku, final_barcode, new_id),
    )
    return new_id, name, final_sku, final_barcode


def _generate_products_batch(cursor, conn, *,
                           base_name="Generated Product",
                           count=5,
                           start_index=1,
                           sku_prefix="SG",
                           category="Essentials",
                           brand="",
                           pack_size="1 pc",
                           unit="pcs",
                           price=100.0,
                           mrp=0.0,
                           cost_price=0.0,
                           price_step=0.0,
                           gst_rate=5.0,
                           hsn_code="",
                           stock=20,
                           reorder_level=10,
                           supplier_name="",
                           batch_no="AUTO-GEN",
                           expiry_date="2027-12-31",
                           rack_location="Rack-1 Shelf A",
                           is_online=1,
                           is_active=1,
                           auto_barcode=True):
    _ensure_item_master_columns(cursor, conn)
    qty_to_gen = max(1, min(250, _safe_int(count, 5)))
    idx_start = max(1, _safe_int(start_index, 1))
    clean_base = (base_name or "Generated Product").strip() or "Generated Product"

    created = []
    seen_skus = set()
    seen_barcodes = set()

    for i in range(qty_to_gen):
        seq_no = idx_start + i
        item_name = clean_base if qty_to_gen == 1 and "{n}" not in clean_base else (
            clean_base.replace("{n}", str(seq_no)) if "{n}" in clean_base else f"{clean_base} #{seq_no}"
        )
        unit_price = round(max(0.0, _safe_float(price, 100.0) + (_safe_float(price_step, 0.0) * i)), 2)
        raw_mrp = _safe_float(mrp, 0.0)
        item_mrp = round(max(unit_price, raw_mrp + (_safe_float(price_step, 0.0) * i) if raw_mrp > 0 else unit_price), 2)
        item_cost = round(max(0.0, _safe_float(cost_price, 0.0)), 2)

        cursor.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM products")
        next_seed = int(cursor.fetchone()[0] or 1) + i
        cand_sku = _generate_unique_sku(cursor, next_seed, prefix=sku_prefix, existing_skus=seen_skus)
        cand_barcode = _generate_unique_barcode(cursor, next_seed, existing_barcodes=seen_barcodes) if auto_barcode else ""

        new_id, saved_name, saved_sku, saved_bc = _insert_single_product_record(cursor, {
            "name": item_name,
            "sku_code": cand_sku,
            "barcode": cand_barcode,
            "auto_barcode": auto_barcode,
            "brand": brand,
            "pack_size": pack_size,
            "unit": unit,
            "category": category,
            "price": unit_price,
            "mrp": item_mrp,
            "cost_price": item_cost,
            "gst_rate": gst_rate,
            "hsn_code": hsn_code,
            "stock": stock,
            "reorder_level": reorder_level,
            "supplier_name": supplier_name,
            "batch_no": batch_no,
            "expiry_date": expiry_date,
            "rack_location": rack_location,
            "is_online": is_online,
            "is_active": is_active,
        })
        created.append({
            "id": new_id,
            "name": saved_name,
            "sku_code": saved_sku,
            "barcode": saved_bc,
            "price": unit_price,
            "stock": _safe_int(stock, 0),
        })

    conn.commit()
    return created


def _build_mart_fmcg_catalog():
    catalog_families = [
        ("Aashirvaad Shudh Chakki Atta", "Aashirvaad", "Food & Staples", "kg", 0.0, "1101", "Rack-1A", [
            ("1 kg", 1.0, 56.0, 52.0, 45.0, 120, False),
            ("2 kg", 2.0, 112.0, 104.0, 90.0, 60, True),
            ("5 kg", 5.0, 265.0, 240.0, 212.0, 24, True),
            ("10 kg", 10.0, 510.0, 470.0, 418.0, 12, True),
        ]),
        ("Aashirvaad Select Sharbati Atta", "Aashirvaad", "Food & Staples", "kg", 0.0, "1101", "Rack-1A", [
            ("1 kg", 1.0, 65.0, 60.0, 52.0, 80, False),
            ("5 kg", 5.0, 310.0, 285.0, 248.0, 16, True),
        ]),
        ("Fortune Chakki Fresh Atta", "Fortune", "Food & Staples", "kg", 0.0, "1101", "Rack-1A", [
            ("1 kg", 1.0, 54.0, 50.0, 43.0, 100, False),
            ("5 kg", 5.0, 255.0, 232.0, 205.0, 20, True),
            ("10 kg", 10.0, 495.0, 455.0, 402.0, 10, True),
        ]),
        ("Pillsbury Chakki Fresh Atta", "Pillsbury", "Food & Staples", "kg", 0.0, "1101", "Rack-1A", [
            ("1 kg", 1.0, 55.0, 51.0, 44.0, 75, False),
            ("5 kg", 5.0, 260.0, 238.0, 210.0, 15, True),
        ]),
        ("Jowar Flour / Bhakri Peeth", "Swaraj Select", "Food & Staples", "kg", 0.0, "1102", "Rack-1B", [
            ("1 kg", 1.0, 72.0, 64.0, 54.0, 50, False),
            ("500 g", 0.5, 38.0, 34.0, 28.0, 100, True),
            ("2 kg", 2.0, 140.0, 125.0, 106.0, 25, True),
        ]),
        ("Bajra Flour", "Swaraj Select", "Food & Staples", "kg", 0.0, "1102", "Rack-1B", [
            ("1 kg", 1.0, 68.0, 60.0, 50.0, 40, False),
            ("500 g", 0.5, 36.0, 32.0, 26.0, 80, True),
        ]),
        ("Besan (Gram Flour)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1106", "Rack-1B", [
            ("1 kg", 1.0, 115.0, 102.0, 86.0, 60, False),
            ("250 g", 0.25, 32.0, 28.0, 23.0, 240, True),
            ("500 g", 0.5, 60.0, 54.0, 45.0, 120, True),
            ("2 kg", 2.0, 225.0, 200.0, 170.0, 30, True),
        ]),
        ("Sooji / Rava", "Swaraj Select", "Food & Staples", "kg", 0.0, "1103", "Rack-1B", [
            ("1 kg", 1.0, 68.0, 60.0, 50.0, 60, False),
            ("250 g", 0.25, 20.0, 18.0, 14.0, 240, True),
            ("500 g", 0.5, 36.0, 32.0, 27.0, 120, True),
        ]),
        ("Maida (Refined Wheat Flour)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1101", "Rack-1B", [
            ("1 kg", 1.0, 55.0, 48.0, 40.0, 50, False),
            ("500 g", 0.5, 30.0, 26.0, 21.0, 100, True),
        ]),
        ("India Gate Feast Rozzana Basmati Rice", "India Gate", "Food & Staples", "kg", 5.0, "1006", "Rack-1C", [
            ("1 kg", 1.0, 105.0, 94.0, 80.0, 90, False),
            ("5 kg", 5.0, 460.0, 415.0, 360.0, 18, True),
            ("10 kg", 10.0, 900.0, 815.0, 710.0, 9, True),
        ]),
        ("Kolam / Daily Rice", "Swaraj Select", "Food & Staples", "kg", 0.0, "1006", "Rack-1C", [
            ("1 kg", 1.0, 60.0, 54.0, 46.0, 150, False),
            ("2 kg", 2.0, 118.0, 106.0, 91.0, 75, True),
            ("5 kg", 5.0, 270.0, 245.0, 212.0, 30, True),
            ("10 kg", 10.0, 530.0, 480.0, 418.0, 15, True),
        ]),
        ("Indrayani / Ambemohar Rice", "Swaraj Select", "Food & Staples", "kg", 0.0, "1006", "Rack-1C", [
            ("1 kg", 1.0, 85.0, 76.0, 65.0, 60, False),
            ("5 kg", 5.0, 410.0, 370.0, 318.0, 12, True),
        ]),
        ("Poha (Thin / Kandapoha)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1104", "Rack-1D", [
            ("1 kg", 1.0, 70.0, 62.0, 52.0, 80, False),
            ("500 g", 0.5, 38.0, 34.0, 28.0, 160, True),
            ("2 kg", 2.0, 136.0, 120.0, 102.0, 40, True),
        ]),
        ("Poha (Thick)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1104", "Rack-1D", [
            ("1 kg", 1.0, 68.0, 60.0, 50.0, 60, False),
            ("500 g", 0.5, 36.0, 32.0, 26.0, 120, True),
        ]),
        ("Sabudana (Sago)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1903", "Rack-1D", [
            ("1 kg", 1.0, 125.0, 112.0, 94.0, 50, False),
            ("250 g", 0.25, 35.0, 31.0, 25.0, 200, True),
            ("500 g", 0.5, 65.0, 58.0, 48.0, 100, True),
        ]),
        ("Tata Sampann Unpolished Toor Dal", "Tata Sampann", "Food & Staples", "kg", 0.0, "0713", "Rack-2A", [
            ("1 kg", 1.0, 175.0, 158.0, 138.0, 60, False),
            ("500 g", 0.5, 92.0, 84.0, 72.0, 120, True),
            ("2 kg", 2.0, 345.0, 312.0, 274.0, 30, True),
            ("5 kg", 5.0, 850.0, 770.0, 680.0, 12, True),
        ]),
        ("Toor Dal (Standard)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2A", [
            ("1 kg", 1.0, 160.0, 144.0, 126.0, 80, False),
            ("250 g", 0.25, 44.0, 39.0, 33.0, 320, True),
            ("500 g", 0.5, 84.0, 75.0, 65.0, 160, True),
            ("2 kg", 2.0, 315.0, 284.0, 250.0, 40, True),
            ("5 kg", 5.0, 780.0, 705.0, 620.0, 16, True),
        ]),
        ("Moong Dal Split Yellow", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2A", [
            ("1 kg", 1.0, 145.0, 130.0, 112.0, 60, False),
            ("250 g", 0.25, 40.0, 35.0, 30.0, 240, True),
            ("500 g", 0.5, 76.0, 68.0, 58.0, 120, True),
            ("2 kg", 2.0, 285.0, 256.0, 222.0, 30, True),
        ]),
        ("Moong Dal Chilka (Green Split)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2A", [
            ("1 kg", 1.0, 155.0, 140.0, 120.0, 40, False),
            ("500 g", 0.5, 82.0, 74.0, 62.0, 80, True),
        ]),
        ("Moong Whole (Sabut Moong)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2B", [
            ("1 kg", 1.0, 140.0, 126.0, 108.0, 40, False),
            ("500 g", 0.5, 74.0, 66.0, 56.0, 80, True),
        ]),
        ("Chana Dal", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2B", [
            ("1 kg", 1.0, 110.0, 98.0, 84.0, 60, False),
            ("250 g", 0.25, 30.0, 27.0, 22.0, 240, True),
            ("500 g", 0.5, 58.0, 52.0, 44.0, 120, True),
            ("2 kg", 2.0, 215.0, 192.0, 166.0, 30, True),
        ]),
        ("Urad Dal Split / Whole", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2B", [
            ("1 kg", 1.0, 155.0, 140.0, 122.0, 50, False),
            ("250 g", 0.25, 42.0, 38.0, 32.0, 200, True),
            ("500 g", 0.5, 80.0, 72.0, 62.0, 100, True),
        ]),
        ("Masoor Dal", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2B", [
            ("1 kg", 1.0, 115.0, 102.0, 88.0, 50, False),
            ("500 g", 0.5, 60.0, 54.0, 46.0, 100, True),
        ]),
        ("Kabuli Chana (White)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2C", [
            ("1 kg", 1.0, 165.0, 148.0, 128.0, 40, False),
            ("250 g", 0.25, 45.0, 40.0, 34.0, 160, True),
            ("500 g", 0.5, 85.0, 76.0, 65.0, 80, True),
        ]),
        ("Desi Chana (Black Chickpeas)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2C", [
            ("1 kg", 1.0, 105.0, 94.0, 80.0, 40, False),
            ("500 g", 0.5, 55.0, 49.0, 41.0, 80, True),
        ]),
        ("Rajma (Kidney Beans)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2C", [
            ("1 kg", 1.0, 170.0, 152.0, 130.0, 35, False),
            ("500 g", 0.5, 90.0, 80.0, 68.0, 70, True),
        ]),
        ("Matki (Moth Beans)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2C", [
            ("1 kg", 1.0, 140.0, 125.0, 106.0, 35, False),
            ("500 g", 0.5, 75.0, 66.0, 56.0, 70, True),
        ]),
        ("Vatana (Green / White Peas)", "Swaraj Select", "Food & Staples", "kg", 0.0, "0713", "Rack-2C", [
            ("1 kg", 1.0, 125.0, 112.0, 94.0, 35, False),
            ("500 g", 0.5, 65.0, 58.0, 48.0, 70, True),
        ]),
        ("Singdana (Raw Peanuts)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1202", "Rack-2D", [
            ("1 kg", 1.0, 150.0, 134.0, 115.0, 50, False),
            ("250 g", 0.25, 42.0, 37.0, 31.0, 200, True),
            ("500 g", 0.5, 78.0, 70.0, 59.0, 100, True),
        ]),
        ("Fortune Sunlite Refined Sunflower Oil", "Fortune", "Food & Staples", "L", 5.0, "1512", "Rack-3A", [
            ("1 L Pouch", 1.0, 155.0, 142.0, 125.0, 60, False),
            ("500 ml", 0.5, 82.0, 75.0, 65.0, 30, False),
            ("2 L Jar", 2.0, 315.0, 288.0, 254.0, 20, False),
            ("5 L Jar", 5.0, 780.0, 715.0, 635.0, 15, False),
        ]),
        ("Fortune Soyabean Refined Oil", "Fortune", "Food & Staples", "L", 5.0, "1507", "Rack-3A", [
            ("1 L Pouch", 1.0, 142.0, 130.0, 114.0, 50, False),
            ("500 ml", 0.5, 75.0, 69.0, 60.0, 25, False),
            ("5 L Jar", 5.0, 710.0, 655.0, 580.0, 15, False),
        ]),
        ("Saffola Gold Blended Oil", "Saffola", "Food & Staples", "L", 5.0, "1517", "Rack-3A", [
            ("1 L Pouch", 1.0, 195.0, 178.0, 152.0, 30, False),
            ("5 L Jar", 5.0, 960.0, 880.0, 760.0, 10, False),
        ]),
        ("Groundnut / Singdana Oil", "Swaraj Select", "Food & Staples", "L", 5.0, "1508", "Rack-3A", [
            ("1 L", 1.0, 195.0, 178.0, 156.0, 35, False),
            ("500 ml", 0.5, 102.0, 92.0, 80.0, 20, False),
            ("5 L Jar", 5.0, 950.0, 870.0, 765.0, 10, False),
        ]),
        ("Mustard Oil (Kachi Ghani)", "Fortune / Engine", "Food & Staples", "L", 5.0, "1514", "Rack-3A", [
            ("1 L", 1.0, 175.0, 160.0, 140.0, 30, False),
            ("500 ml", 0.5, 92.0, 84.0, 73.0, 20, False),
        ]),
        ("Amul Pure Cow Ghee", "Amul", "Dairy & Ghee", "L", 5.0, "0405", "Rack-3B", [
            ("1 L Tin/Jar", 1.0, 700.0, 665.0, 590.0, 20, False),
            ("200 ml", 0.2, 155.0, 146.0, 128.0, 25, False),
            ("500 ml", 0.5, 360.0, 342.0, 302.0, 20, False),
        ]),
        ("Gowardhan Pure Cow Ghee", "Gowardhan", "Dairy & Ghee", "L", 5.0, "0405", "Rack-3B", [
            ("1 L Jar", 1.0, 685.0, 650.0, 575.0, 15, False),
            ("500 ml", 0.5, 350.0, 332.0, 292.0, 15, False),
        ]),
        ("Tata Salt Vacuum Evaporated Iodised", "Tata Salt", "Food & Staples", "kg", 0.0, "2501", "Rack-3B", [
            ("1 kg", 1.0, 28.0, 28.0, 23.5, 60, False),
            ("500 g", 0.5, 16.0, 15.0, 12.5, 40, False),
        ]),
        ("Aashirvaad Salt", "Aashirvaad", "Food & Staples", "kg", 0.0, "2501", "Rack-3B", [
            ("1 kg", 1.0, 25.0, 24.0, 20.0, 35, False),
        ]),
        ("Sendha Namak (Rock Salt)", "Swaraj Select", "Food & Staples", "g", 0.0, "2501", "Rack-3B", [
            ("500 g", 0.5, 45.0, 40.0, 32.0, 25, False),
        ]),
        ("Refined Sugar", "Swaraj Select", "Food & Staples", "kg", 5.0, "1701", "Rack-3C", [
            ("1 kg", 1.0, 48.0, 44.0, 39.0, 120, False),
            ("500 g", 0.5, 26.0, 24.0, 20.5, 240, True),
            ("2 kg", 2.0, 95.0, 87.0, 77.0, 60, True),
            ("5 kg", 5.0, 230.0, 212.0, 190.0, 24, True),
        ]),
        ("Organic / Natural Jaggery (Gud)", "Swaraj Select", "Food & Staples", "kg", 0.0, "1701", "Rack-3C", [
            ("1 kg", 1.0, 75.0, 66.0, 56.0, 50, False),
            ("500 g", 0.5, 40.0, 35.0, 29.0, 100, True),
        ]),
        ("Turmeric Powder (Haldi)", "Everest / Swaraj", "Spices & Masalas", "g", 5.0, "0910", "Rack-4A", [
            ("100 g", 0.1, 34.0, 30.0, 24.0, 35, False),
            ("200 g", 0.2, 62.0, 56.0, 46.0, 30, False),
            ("500 g", 0.5, 148.0, 134.0, 110.0, 15, False),
        ]),
        ("Red Chilli Powder (Lal Mirch)", "Everest / Swaraj", "Spices & Masalas", "g", 5.0, "0904", "Rack-4A", [
            ("100 g", 0.1, 45.0, 40.0, 32.0, 35, False),
            ("200 g", 0.2, 85.0, 76.0, 62.0, 30, False),
            ("500 g", 0.5, 205.0, 185.0, 152.0, 15, False),
        ]),
        ("Coriander Powder (Dhaniya)", "Everest / Swaraj", "Spices & Masalas", "g", 5.0, "0909", "Rack-4A", [
            ("100 g", 0.1, 30.0, 26.0, 21.0, 30, False),
            ("200 g", 0.2, 55.0, 49.0, 40.0, 30, False),
            ("500 g", 0.5, 130.0, 116.0, 95.0, 15, False),
        ]),
        ("Cumin Seeds (Jeera)", "Swaraj Select", "Spices & Masalas", "g", 5.0, "0909", "Rack-4A", [
            ("100 g", 0.1, 65.0, 58.0, 47.0, 30, False),
            ("200 g", 0.2, 125.0, 112.0, 92.0, 20, False),
            ("500 g", 0.5, 300.0, 270.0, 224.0, 10, False),
        ]),
        ("Mustard Seeds (Mohri / Rai)", "Swaraj Select", "Spices & Masalas", "g", 5.0, "1207", "Rack-4A", [
            ("100 g", 0.1, 25.0, 22.0, 17.0, 30, False),
            ("200 g", 0.2, 46.0, 41.0, 32.0, 20, False),
        ]),
        ("Garam Masala Powder", "Everest / MDH", "Spices & Masalas", "g", 5.0, "0910", "Rack-4B", [
            ("50 g", 0.05, 42.0, 38.0, 30.0, 30, False),
            ("100 g", 0.1, 75.0, 68.0, 55.0, 25, False),
        ]),
        ("Kitchen King Masala", "Everest / MDH", "Spices & Masalas", "g", 5.0, "0910", "Rack-4B", [
            ("50 g", 0.05, 40.0, 36.0, 28.0, 25, False),
            ("100 g", 0.1, 72.0, 65.0, 52.0, 20, False),
        ]),
        ("Pav Bhaji Masala", "Everest / Badshah", "Spices & Masalas", "g", 5.0, "0910", "Rack-4B", [
            ("100 g", 0.1, 68.0, 62.0, 50.0, 20, False),
        ]),
        ("Chhole / Sabji Masala", "Everest / Suhana", "Spices & Masalas", "g", 5.0, "0910", "Rack-4B", [
            ("100 g", 0.1, 65.0, 58.0, 47.0, 20, False),
        ]),
        ("Kala Masala / Goda Masala", "Suhana / Swaraj", "Spices & Masalas", "g", 5.0, "0910", "Rack-4B", [
            ("100 g", 0.1, 70.0, 62.0, 50.0, 20, False),
            ("200 g", 0.2, 132.0, 118.0, 96.0, 15, False),
        ]),
        ("Hing (Asafoetida)", "LG / Everest", "Spices & Masalas", "g", 5.0, "1301", "Rack-4B", [
            ("50 g", 0.05, 85.0, 78.0, 64.0, 20, False),
        ]),
        ("Tata Tea Gold Leaf Blend", "Tata Tea", "Beverages", "g", 5.0, "0902", "Rack-4C", [
            ("100 g", 0.1, 58.0, 54.0, 45.0, 30, False),
            ("250 g", 0.25, 135.0, 125.0, 106.0, 25, False),
            ("500 g", 0.5, 260.0, 245.0, 210.0, 20, False),
            ("1 kg", 1.0, 510.0, 480.0, 410.0, 12, False),
        ]),
        ("Red Label Tea", "Brooke Bond", "Beverages", "g", 5.0, "0902", "Rack-4C", [
            ("250 g", 0.25, 115.0, 106.0, 90.0, 25, False),
            ("500 g", 0.5, 225.0, 210.0, 180.0, 20, False),
            ("1 kg", 1.0, 440.0, 410.0, 352.0, 12, False),
        ]),
        ("Wagh Bakri Leaf Tea", "Wagh Bakri", "Beverages", "g", 5.0, "0902", "Rack-4C", [
            ("250 g", 0.25, 125.0, 116.0, 98.0, 20, False),
            ("500 g", 0.5, 240.0, 225.0, 192.0, 15, False),
        ]),
        ("Nescafe Classic Instant Coffee", "Nescafe", "Beverages", "g", 5.0, "2101", "Rack-4C", [
            ("24 g Pouch", 0.024, 75.0, 70.0, 58.0, 25, False),
            ("45 g Pouch", 0.045, 140.0, 128.0, 106.0, 20, False),
            ("90 g Pouch", 0.09, 270.0, 248.0, 205.0, 15, False),
        ]),
        ("Bru Instant Coffee", "Bru", "Beverages", "g", 5.0, "2101", "Rack-4C", [
            ("50 g Pouch", 0.05, 138.0, 126.0, 104.0, 20, False),
            ("100 g Pouch", 0.1, 265.0, 245.0, 202.0, 15, False),
        ]),
        ("Bournvita Health Drink", "Cadbury Bournvita", "Beverages", "g", 5.0, "1901", "Rack-4D", [
            ("200 g", 0.2, 115.0, 106.0, 88.0, 20, False),
            ("500 g", 0.5, 245.0, 228.0, 192.0, 18, False),
            ("1 kg", 1.0, 465.0, 435.0, 368.0, 10, False),
        ]),
        ("Horlicks Classic Malt", "Horlicks", "Beverages", "g", 5.0, "1901", "Rack-4D", [
            ("500 g", 0.5, 265.0, 246.0, 208.0, 15, False),
            ("1 kg", 1.0, 495.0, 462.0, 392.0, 10, False),
        ]),
        ("Glucon-D Tangy Orange", "Glucon-D", "Beverages", "g", 5.0, "1702", "Rack-4D", [
            ("200 g", 0.2, 82.0, 75.0, 62.0, 20, False),
            ("400 g", 0.4, 145.0, 132.0, 110.0, 15, False),
        ]),
        ("Real Fruit Juice Mixed Fruit", "Real", "Beverages", "L", 5.0, "2009", "Rack-4D", [
            ("1 L", 1.0, 130.0, 118.0, 96.0, 20, False),
            ("200 ml Pack", 0.2, 25.0, 23.0, 18.5, 40, False),
        ]),
        ("Parle-G Original Gluco Biscuits", "Parle", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("100 g", 0.1, 12.0, 11.0, 9.0, 60, False),
            ("250 g", 0.25, 30.0, 28.0, 23.0, 40, False),
            ("800 g", 0.8, 100.0, 92.0, 76.0, 30, False),
            ("1 kg", 1.0, 120.0, 110.0, 90.0, 20, False),
        ]),
        ("Britannia Good Day Cashew Cookies", "Britannia", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("75 g", 0.075, 20.0, 18.0, 14.5, 40, False),
            ("150 g", 0.15, 35.0, 32.0, 26.0, 30, False),
            ("300 g", 0.3, 65.0, 60.0, 49.0, 25, False),
            ("600 g", 0.6, 125.0, 115.0, 94.0, 15, False),
        ]),
        ("Britannia Marie Gold Biscuits", "Britannia", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("120 g", 0.12, 20.0, 18.0, 14.5, 35, False),
            ("250 g", 0.25, 35.0, 32.0, 26.0, 30, False),
        ]),
        ("Britannia NutriChoice Digestive", "Britannia", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("100 g", 0.1, 25.0, 23.0, 18.5, 30, False),
            ("250 g", 0.25, 50.0, 46.0, 38.0, 25, False),
        ]),
        ("Sunfeast Dark Fantasy Choco Fills", "Sunfeast", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("75 g", 0.075, 35.0, 32.0, 26.0, 35, False),
            ("275 g", 0.275, 110.0, 99.0, 80.0, 25, False),
        ]),
        ("Oreo Chocolate Creme Biscuits", "Cadbury Oreo", "Snacks & Biscuits", "pack", 5.0, "1905", "Rack-5A", [
            ("46.25 g", 0.046, 10.0, 10.0, 8.0, 50, False),
            ("120 g", 0.12, 35.0, 32.0, 26.0, 30, False),
            ("288.75 g Family", 0.289, 85.0, 78.0, 64.0, 20, False),
        ]),
        ("Maggi 2-Minute Masala Noodles", "Maggi", "Packaged Foods", "pack", 5.0, "1902", "Rack-5B", [
            ("70 g Single", 0.07, 15.0, 14.0, 11.5, 60, False),
            ("140 g (2-Pack)", 0.14, 30.0, 28.0, 23.5, 40, False),
            ("280 g (4-Pack)", 0.28, 60.0, 56.0, 47.0, 35, False),
            ("560 g (8-Pack)", 0.56, 118.0, 110.0, 92.0, 20, False),
        ]),
        ("Yippee Mood Masala Noodles", "Sunfeast YiPPee!", "Packaged Foods", "pack", 5.0, "1902", "Rack-5B", [
            ("65 g Single", 0.065, 15.0, 14.0, 11.5, 45, False),
            ("260 g (4-Pack)", 0.26, 56.0, 52.0, 43.0, 25, False),
        ]),
        ("Haldiram's Nagpur Aloo Bhujia", "Haldiram's", "Snacks & Biscuits", "pack", 5.0, "2106", "Rack-5C", [
            ("42 g", 0.042, 10.0, 10.0, 8.0, 50, False),
            ("150 g", 0.15, 45.0, 42.0, 34.0, 30, False),
            ("400 g", 0.4, 110.0, 102.0, 82.0, 25, False),
            ("1 kg", 1.0, 260.0, 240.0, 195.0, 15, False),
        ]),
        ("Haldiram's Bhujia Sev", "Haldiram's", "Snacks & Biscuits", "pack", 5.0, "2106", "Rack-5C", [
            ("150 g", 0.15, 45.0, 42.0, 34.0, 25, False),
            ("400 g", 0.4, 110.0, 102.0, 82.0, 20, False),
            ("1 kg", 1.0, 260.0, 240.0, 195.0, 12, False),
        ]),
        ("Haldiram's Khatta Meetha Mixture", "Haldiram's", "Snacks & Biscuits", "pack", 5.0, "2106", "Rack-5C", [
            ("200 g", 0.2, 55.0, 50.0, 40.0, 25, False),
            ("400 g", 0.4, 105.0, 96.0, 78.0, 20, False),
        ]),
        ("Lay's India's Magic Masala Chips", "Lay's", "Snacks & Biscuits", "pack", 5.0, "2005", "Rack-5C", [
            ("48 g", 0.048, 20.0, 19.0, 15.0, 40, False),
            ("90 g", 0.09, 35.0, 32.0, 26.0, 30, False),
        ]),
        ("Kurkure Masala Munch", "Kurkure", "Snacks & Biscuits", "pack", 5.0, "2106", "Rack-5C", [
            ("45 g", 0.045, 10.0, 10.0, 8.0, 50, False),
            ("85 g", 0.085, 25.0, 23.0, 18.5, 30, False),
        ]),
        ("Kissan Mixed Fruit Jam", "Kissan", "Packaged Foods", "pcs", 5.0, "2007", "Rack-5D", [
            ("200 g Jar", 0.2, 85.0, 78.0, 64.0, 20, False),
            ("500 g Jar", 0.5, 185.0, 170.0, 140.0, 12, False),
        ]),
        ("Tomato Ketchup", "Kissan / Maggi", "Packaged Foods", "pcs", 5.0, "2103", "Rack-5D", [
            ("500 g Pouch", 0.5, 95.0, 86.0, 70.0, 20, False),
            ("950 g Bottle", 0.95, 165.0, 150.0, 122.0, 15, False),
        ]),
        ("Colgate Strong Teeth Anticavity Paste", "Colgate", "Personal Care", "pcs", 5.0, "3306", "Rack-6A", [
            ("100 g", 0.1, 65.0, 59.0, 47.0, 25, False),
            ("200 g", 0.2, 115.0, 105.0, 84.0, 20, False),
            ("300 g Saver", 0.3, 165.0, 150.0, 120.0, 15, False),
        ]),
        ("Closeup Everfresh Red Hot Gel Toothpaste", "Closeup", "Personal Care", "pcs", 5.0, "3306", "Rack-6A", [
            ("80 g", 0.08, 62.0, 56.0, 44.0, 25, False),
            ("150 g", 0.15, 110.0, 98.0, 78.0, 18, False),
        ]),
        ("Patanjali Dant Kanti Toothpaste", "Patanjali", "Personal Care", "pcs", 5.0, "3306", "Rack-6A", [
            ("100 g", 0.1, 58.0, 53.0, 43.0, 25, False),
            ("200 g", 0.2, 105.0, 96.0, 78.0, 18, False),
        ]),
        ("Lifebuoy Total Bathing Soap", "Lifebuoy", "Personal Care", "pcs", 5.0, "3401", "Rack-6B", [
            ("125 g Single", 0.125, 36.0, 34.0, 27.0, 40, False),
            ("4 x 125 g Pack", 0.5, 140.0, 128.0, 104.0, 20, False),
        ]),
        ("Dove Cream Beauty Bathing Bar", "Dove", "Personal Care", "pcs", 5.0, "3401", "Rack-6B", [
            ("100 g Single", 0.1, 68.0, 62.0, 50.0, 25, False),
            ("3 x 100 g Pack", 0.3, 195.0, 178.0, 144.0, 15, False),
        ]),
        ("Lux Velvet Touch Soap", "Lux", "Personal Care", "pcs", 5.0, "3401", "Rack-6B", [
            ("100 g Single", 0.1, 42.0, 38.0, 30.0, 30, False),
            ("4 x 100 g Pack", 0.4, 160.0, 145.0, 116.0, 15, False),
        ]),
        ("Santoor Sandalwood & Turmeric Soap", "Santoor", "Personal Care", "pcs", 5.0, "3401", "Rack-6B", [
            ("100 g Single", 0.1, 38.0, 35.0, 28.0, 30, False),
            ("4 x 100 g Pack", 0.4, 145.0, 132.0, 106.0, 18, False),
        ]),
        ("Dettol Original Handwash", "Dettol", "Personal Care", "ml", 5.0, "3401", "Rack-6B", [
            ("200 ml Pump", 0.2, 99.0, 90.0, 72.0, 15, False),
            ("675 ml Refill", 0.675, 125.0, 112.0, 90.0, 20, False),
        ]),
        ("Clinic Plus Strong & Long Health Shampoo", "Clinic Plus", "Personal Care", "ml", 5.0, "3305", "Rack-6C", [
            ("175 ml", 0.175, 115.0, 104.0, 84.0, 18, False),
            ("340 ml", 0.34, 210.0, 190.0, 154.0, 15, False),
            ("650 ml Pump", 0.65, 375.0, 340.0, 276.0, 10, False),
        ]),
        ("Head & Shoulders Smooth & Silky Shampoo", "Head & Shoulders", "Personal Care", "ml", 5.0, "3305", "Rack-6C", [
            ("180 ml", 0.18, 195.0, 176.0, 142.0, 15, False),
            ("340 ml", 0.34, 345.0, 312.0, 254.0, 10, False),
        ]),
        ("Parachute Advansed Coconut Hair Oil", "Parachute", "Personal Care", "ml", 5.0, "3305", "Rack-6C", [
            ("100 ml", 0.1, 52.0, 48.0, 39.0, 25, False),
            ("175 ml", 0.175, 88.0, 80.0, 65.0, 20, False),
            ("300 ml", 0.3, 145.0, 132.0, 108.0, 20, False),
            ("600 ml", 0.6, 275.0, 250.0, 205.0, 12, False),
        ]),
        ("Vaseline Intensive Care Deep Moisture Lotion", "Vaseline", "Personal Care", "ml", 5.0, "3304", "Rack-6D", [
            ("100 ml", 0.1, 95.0, 86.0, 69.0, 18, False),
            ("200 ml", 0.2, 175.0, 158.0, 128.0, 15, False),
            ("400 ml", 0.4, 295.0, 265.0, 215.0, 12, False),
        ]),
        ("Whisper Ultra Clean Sanitary Pads", "Whisper", "Personal Care", "pack", 5.0, "9619", "Rack-6D", [
            ("7 Pads", 0.12, 72.0, 66.0, 54.0, 20, False),
            ("15 Pads", 0.25, 145.0, 132.0, 108.0, 18, False),
            ("30 Pads XL+", 0.5, 295.0, 268.0, 218.0, 12, False),
        ]),
        ("Surf Excel Easy Wash Detergent Powder", "Surf Excel", "Home Care", "kg", 18.0, "3402", "Rack-7A", [
            ("500 g", 0.5, 75.0, 68.0, 55.0, 25, False),
            ("1 kg", 1.0, 140.0, 128.0, 104.0, 25, False),
            ("2 kg", 2.0, 275.0, 252.0, 205.0, 15, False),
            ("4 kg", 4.0, 540.0, 495.0, 405.0, 12, False),
        ]),
        ("Surf Excel Matic Front / Top Liquid", "Surf Excel", "Home Care", "L", 18.0, "3402", "Rack-7A", [
            ("500 ml Pouch", 0.5, 120.0, 108.0, 87.0, 20, False),
            ("1 L Bottle", 1.0, 230.0, 208.0, 168.0, 15, False),
            ("2 L Refill", 2.0, 430.0, 390.0, 316.0, 10, False),
        ]),
        ("Rin Advanced Detergent Powder", "Rin", "Home Care", "kg", 18.0, "3402", "Rack-7A", [
            ("500 g", 0.5, 50.0, 45.0, 36.0, 25, False),
            ("1 kg", 1.0, 95.0, 86.0, 70.0, 25, False),
            ("2 kg", 2.0, 185.0, 168.0, 136.0, 15, False),
        ]),
        ("Wheel Active 2-in-1 Detergent Powder", "Wheel", "Home Care", "kg", 18.0, "3402", "Rack-7A", [
            ("500 g", 0.5, 38.0, 35.0, 28.0, 30, False),
            ("1 kg", 1.0, 72.0, 66.0, 54.0, 30, False),
            ("2 kg", 2.0, 140.0, 128.0, 104.0, 18, False),
        ]),
        ("Ghadi Detergent Powder", "Ghadi", "Home Care", "kg", 18.0, "3402", "Rack-7A", [
            ("500 g", 0.5, 36.0, 33.0, 27.0, 30, False),
            ("1 kg", 1.0, 68.0, 62.0, 51.0, 30, False),
            ("3 kg", 3.0, 198.0, 180.0, 148.0, 15, False),
        ]),
        ("Vim Dishwash Gel Lemon", "Vim", "Home Care", "ml", 18.0, "3402", "Rack-7B", [
            ("250 ml", 0.25, 62.0, 56.0, 45.0, 25, False),
            ("500 ml", 0.5, 115.0, 104.0, 82.0, 20, False),
            ("750 ml Pouch", 0.75, 165.0, 148.0, 118.0, 15, False),
        ]),
        ("Vim Dishwash Bar", "Vim", "Home Care", "pcs", 18.0, "3402", "Rack-7B", [
            ("200 g Single", 0.2, 25.0, 23.0, 18.0, 40, False),
            ("3 x 200 g Pack", 0.6, 72.0, 66.0, 52.0, 20, False),
        ]),
        ("Harpic Power Plus Disinfectant Toilet Cleaner", "Harpic", "Home Care", "ml", 18.0, "3808", "Rack-7C", [
            ("200 ml", 0.2, 46.0, 42.0, 33.0, 25, False),
            ("500 ml", 0.5, 108.0, 98.0, 78.0, 20, False),
            ("1 L", 1.0, 205.0, 186.0, 150.0, 12, False),
        ]),
        ("Lizol Disinfectant Surface Cleaner Citrus", "Lizol", "Home Care", "ml", 18.0, "3808", "Rack-7C", [
            ("200 ml", 0.2, 52.0, 47.0, 37.0, 20, False),
            ("500 ml", 0.5, 115.0, 104.0, 82.0, 20, False),
            ("1 L", 1.0, 215.0, 195.0, 156.0, 12, False),
        ]),
        ("Good Knight Gold Flash Liquid Refill", "Good Knight", "Home Care", "pcs", 18.0, "3808", "Rack-7C", [
            ("45 ml Single", 0.05, 85.0, 78.0, 62.0, 25, False),
            ("2 x 45 ml Twin Pack", 0.1, 160.0, 146.0, 116.0, 15, False),
        ]),
    ]

    items = []
    for name, brand, cat, unit, gst, hsn, rack, variants in catalog_families:
        for pack_size, wkg, mrp, price, cost, stock, link_to_root in variants:
            items.append({
                "name": name,
                "brand": brand,
                "pack_size": pack_size,
                "unit": unit,
                "weight_kg": float(wkg),
                "category": cat,
                "mrp": float(mrp),
                "price": float(price),
                "cost_price": float(cost),
                "gst_rate": float(gst),
                "hsn_code": str(hsn),
                "stock": int(stock),
                "reorder_level": max(4, int(stock // 3)),
                "batch_no": "FMCG-2026",
                "rack_location": rack,
                "link_to_root": bool(link_to_root),
            })
    return items


FMCG_ALL_PRODUCTS = _build_mart_fmcg_catalog()


FMCG_IMAGE_MAP = {
    "atta": "https://images.unsplash.com/photo-1586201375761-83865001e31c?auto=format&fit=crop&w=600&q=80",
    "rice": "https://images.unsplash.com/photo-1586201375761-83865001e31c?auto=format&fit=crop&w=600&q=80",
    "basmati": "https://images.unsplash.com/photo-1586201375761-83865001e31c?auto=format&fit=crop&w=600&q=80",
    "poha": "https://images.unsplash.com/photo-1596040033229-a9821ebd058d?auto=format&fit=crop&w=600&q=80",
    "sooji": "https://images.unsplash.com/photo-1596040033229-a9821ebd058d?auto=format&fit=crop&w=600&q=80",
    "rava": "https://images.unsplash.com/photo-1596040033229-a9821ebd058d?auto=format&fit=crop&w=600&q=80",
    "besan": "https://images.unsplash.com/photo-1596040033229-a9821ebd058d?auto=format&fit=crop&w=600&q=80",
    "dal": "https://images.unsplash.com/photo-1515543237350-b3eea1ec8082?auto=format&fit=crop&w=600&q=80",
    "chana": "https://images.unsplash.com/photo-1515543237350-b3eea1ec8082?auto=format&fit=crop&w=600&q=80",
    "oil": "https://images.unsplash.com/photo-1474979266404-7eaacbcd87c5?auto=format&fit=crop&w=600&q=80",
    "ghee": "https://images.unsplash.com/photo-1474979266404-7eaacbcd87c5?auto=format&fit=crop&w=600&q=80",
    "salt": "https://images.unsplash.com/photo-1626197031507-c17099753214?auto=format&fit=crop&w=600&q=80",
    "sugar": "https://images.unsplash.com/photo-1626197031507-c17099753214?auto=format&fit=crop&w=600&q=80",
    "jaggery": "https://images.unsplash.com/photo-1626197031507-c17099753214?auto=format&fit=crop&w=600&q=80",
    "tea": "https://images.unsplash.com/photo-1564890369478-c89ca6d9cde9?auto=format&fit=crop&w=600&q=80",
    "coffee": "https://images.unsplash.com/photo-1559056199-641a0ac8b55e?auto=format&fit=crop&w=600&q=80",
    "bournvita": "https://images.unsplash.com/photo-1559056199-641a0ac8b55e?auto=format&fit=crop&w=600&q=80",
    "biscuit": "https://images.unsplash.com/photo-1558961363-fa8fdf82db35?auto=format&fit=crop&w=600&q=80",
    "cookies": "https://images.unsplash.com/photo-1558961363-fa8fdf82db35?auto=format&fit=crop&w=600&q=80",
    "noodles": "https://images.unsplash.com/photo-1612929633738-8fe44f7ec841?auto=format&fit=crop&w=600&q=80",
    "bhujia": "https://images.unsplash.com/photo-1599490659213-e2b9527bd087?auto=format&fit=crop&w=600&q=80",
    "sev": "https://images.unsplash.com/photo-1599490659213-e2b9527bd087?auto=format&fit=crop&w=600&q=80",
    "chips": "https://images.unsplash.com/photo-1566478989037-eec170784d0b?auto=format&fit=crop&w=600&q=80",
    "paste": "https://images.unsplash.com/photo-1556228578-0d85b1a4d571?auto=format&fit=crop&w=600&q=80",
    "soap": "https://images.unsplash.com/photo-1600857062241-98e5dba7f214?auto=format&fit=crop&w=600&q=80",
    "shampoo": "https://images.unsplash.com/photo-1526947425960-945c6e72858f?auto=format&fit=crop&w=600&q=80",
    "lotion": "https://images.unsplash.com/photo-1556228720-195a672e8a03?auto=format&fit=crop&w=600&q=80",
    "detergent": "https://images.unsplash.com/photo-1582735689369-4fe89db7114c?auto=format&fit=crop&w=600&q=80",
    "dishwash": "https://images.unsplash.com/photo-1582735689369-4fe89db7114c?auto=format&fit=crop&w=600&q=80",
    "cleaner": "https://images.unsplash.com/photo-1585421514738-01798e348b17?auto=format&fit=crop&w=600&q=80",
}


def _resolve_auto_product_image(name="", brand="", category="", pack_size=""):
    slug = re.sub(r"[^a-z0-9]+", "-", f"{name} {pack_size}".strip().lower()).strip("-")
    for ext in ("png", "jpg", "jpeg", "webp"):
        rel_path = os.path.join(PRODUCT_UPLOAD_DIR, f"{slug}.{ext}")
        if os.path.exists(rel_path):
            return f"/{rel_path.replace(os.sep, '/')}"

    haystack = f"{name} {brand} {category}".lower()
    for keyword, url in FMCG_IMAGE_MAP.items():
        if keyword in haystack:
            return url

    if "personal" in haystack or "cosmetic" in haystack:
        return "https://images.unsplash.com/photo-1556228578-0d85b1a4d571?auto=format&fit=crop&w=600&q=80"
    if "home" in haystack or "cleaner" in haystack or "detergent" in haystack:
        return "https://images.unsplash.com/photo-1582735689369-4fe89db7114c?auto=format&fit=crop&w=600&q=80"
    return "https://images.unsplash.com/photo-1542838132-92c53300491e?auto=format&fit=crop&w=600&q=80"


def _nagpur_now():
    return datetime.now(NAGPUR_IST)


def _get_indian_financial_year(dt=None):
    now = dt or _nagpur_now()
    if now.month >= 4:
        start_yy = now.year % 100
        end_yy = (now.year + 1) % 100
    else:
        start_yy = (now.year - 1) % 100
        end_yy = now.year % 100
    return f"{start_yy:02d}{end_yy:02d}"


def _parse_bill_dt(ts_value):
    if not ts_value:
        return None
    raw = str(ts_value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S IST", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=NAGPUR_IST)
        except ValueError:
            continue
    return None


def _format_tally_date(iso_date_str):
    raw = (iso_date_str or "").strip()
    if not raw or raw == "—":
        return "—"
    try:
        dt = datetime.strptime(raw[:10], "%Y-%m-%d")
        return dt.strftime("%d-%m-%Y")
    except ValueError:
        return raw


def _reconcile_bill_amounts(subtotal_raw, gst_raw, total_raw):
    tot_val = round(float(total_raw or 0.0), 2)
    gst_val = round(float(gst_raw or 0.0), 2)
    raw_sub = round(float(subtotal_raw or 0.0), 2)

    if raw_sub <= 0 or (gst_val > 0 and abs(raw_sub - tot_val) < 1e-6):
        sub_val = round(max(0.0, tot_val - gst_val), 2)
        if tot_val <= 0 and (sub_val > 0 or gst_val > 0):
            tot_val = round(sub_val + gst_val, 2)
    else:
        sub_val = raw_sub
        if tot_val <= 0 or (gst_val > 0 and abs((sub_val + gst_val) - tot_val) > 0.02):
            tot_val = round(sub_val + gst_val, 2)

    cgst_val = round(gst_val / 2.0, 2)
    sgst_val = round(gst_val - cgst_val, 2)
    return sub_val, cgst_val, sgst_val, gst_val, tot_val


def _ensure_bill_returns_table(cursor, conn):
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
    conn.commit()


def _fetch_bill_returns_map(cursor, conn):
    _ensure_bill_returns_table(cursor, conn)
    cursor.execute("""
        SELECT bill_id,
               COALESCE(SUM(refund_subtotal), 0.0) AS ret_sub,
               COALESCE(SUM(refund_gst), 0.0) AS ret_gst,
               COALESCE(SUM(refund_total), 0.0) AS ret_tot,
               MAX(returned_at) AS last_ret_at
        FROM bill_returns
        GROUP BY bill_id
    """)
    ret_map = {}
    for rr in cursor.fetchall():
        ret_map[int(rr[0])] = {
            "ret_sub": round(float(rr[1] or 0.0), 2),
            "ret_gst": round(float(rr[2] or 0.0), 2),
            "ret_tot": round(float(rr[3] or 0.0), 2),
            "last_ret_at": str(rr[4] or ""),
        }
    return ret_map


def _process_bill_return(cursor, conn, *, bill_id, return_qty_by_item, reason="Customer Return"):
    _ensure_bill_returns_table(cursor, conn)
    ensure_inventory_track_table(cursor, conn)

    cursor.execute("SELECT * FROM bills WHERE id = ?", (int(bill_id),))
    bill_row = cursor.fetchone()
    if not bill_row:
        raise ValueError("Bill not found.")

    bill_no = str(bill_row["bill_no"] or bill_row["id"])
    payment_mode = str(bill_row["payment_mode"] or "Cash").strip()
    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")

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
                raise ValueError(f"Cannot return {req_ret:g} of {iname}; only {max_returnable:g} remaining to return.")

            line_gross = round(unit_price * req_ret, 2)
            if line_gross > 0 and gst_rate > 0:
                line_sub = round(line_gross / (1.0 + (gst_rate / 100.0)), 2)
                line_gst = round(line_gross - line_sub, 2)
            else:
                line_sub = line_gross
                line_gst = 0.0

            rem_item_qty = round(max(0.0, orig_qty - req_ret), 3)
            if rem_item_qty <= 1e-9:
                cursor.execute("DELETE FROM bill_items WHERE id = ?", (bi_id,))
            else:
                cursor.execute(
                    "UPDATE bill_items SET qty = ?, total = ? WHERE id = ?",
                    (rem_item_qty, round(unit_price * rem_item_qty, 2), bi_id),
                )

            cursor.execute(
                "SELECT id, barcode, category, COALESCE(stock, 0), COALESCE(sku_code, ''), COALESCE(unit, 'pcs'), COALESCE(pack_size, '') "
                "FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
                (iname,),
            )
            prod = cursor.fetchone()
            if prod:
                pid = int(prod[0])
                p_barcode = prod[1] or ""
                p_cat = prod[2] or "Essentials"
                prev_stk = float(prod[3] or 0.0)
                new_stk = _clean_qty_val(prev_stk + req_ret)
                cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stk, pid))
                _sync_linked_weight_variants(cursor, pid)

                disp_unit = f"{prod[6]} ({prod[5]})" if (prod[6] and str(prod[6]).lower() != str(prod[5]).lower()) else (prod[5] or "pcs")
                record_inventory_track(
                    cursor,
                    conn,
                    product_id=pid,
                    barcode=p_barcode,
                    product_name=iname,
                    category=p_cat,
                    movement_type="PURCHASED",
                    qty_change=abs(req_ret),
                    stock_after=new_stk,
                    source=f"Bill Return ({reason})",
                    reference_id=bill_no,
                    item_code=prod[4] or f"SG-{pid:04d}",
                    unit=disp_unit,
                )

            cursor.execute("""
                INSERT INTO bill_returns (
                    bill_id, bill_no, item_name, qty_returned,
                    refund_subtotal, refund_gst, refund_total, reason, returned_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (int(bill_id), bill_no, iname, req_ret, line_sub, line_gst, line_gross, reason, now_str))

            total_refund_sub = round(total_refund_sub + line_sub, 2)
            total_refund_gst = round(total_refund_gst + line_gst, 2)
            total_refund_amt = round(total_refund_amt + line_gross, 2)
            returned_parts.append(f"{iname} (-{req_ret:g})")

        if not returned_parts:
            raise ValueError("Enter a return quantity (> 0) for at least one billed item.")

        cursor.execute("SELECT COALESCE(SUM(qty), 0.0) FROM bill_items WHERE bill_id = ?", (int(bill_id),))
        rem_orig_qty = float(cursor.fetchone()[0] or 0.0)
        new_status = "Returned" if rem_orig_qty <= 1e-9 else "Partially Returned"
    else:
        cursor.execute("SELECT COALESCE(SUM(refund_total), 0.0) FROM bill_returns WHERE bill_id = ?", (int(bill_id),))
        already_refunded = float(cursor.fetchone()[0] or 0.0)
        orig_tot = round(float(bill_row["total_amount"] or 0.0) + already_refunded, 2)
        rem_refund = round(max(0.0, orig_tot - already_refunded), 2)
        if rem_refund <= 0:
            raise ValueError("This bill has already been fully returned.")

        sub_val, _, _, gst_val, _ = _reconcile_bill_amounts(
            bill_row["subtotal"], bill_row["gst_amount"], orig_tot
        )
        ratio = rem_refund / orig_tot if orig_tot > 0 else 1.0
        total_refund_sub = round(sub_val * ratio, 2)
        total_refund_gst = round(gst_val * ratio, 2)
        total_refund_amt = rem_refund
        summary_txt = str(bill_row["items_summary"] or f"Bill {bill_no}").strip()

        for part in [p.strip() for p in summary_txt.split(",") if p.strip()]:
            pname_clean = part.split(" (x")[0].strip()
            if not pname_clean:
                continue
            cursor.execute(
                "SELECT id, barcode, category, COALESCE(stock, 0), COALESCE(sku_code, ''), COALESCE(unit, 'pcs'), COALESCE(pack_size, '') "
                "FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
                (pname_clean,),
            )
            prod = cursor.fetchone()
            if prod:
                pid = int(prod[0])
                p_barcode = prod[1] or ""
                p_cat = prod[2] or "Essentials"
                prev_stk = float(prod[3] or 0.0)
                new_stk = _clean_qty_val(prev_stk + 1.0)
                cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stk, pid))
                _sync_linked_weight_variants(cursor, pid)
                disp_unit = f"{prod[6]} ({prod[5]})" if (prod[6] and str(prod[6]).lower() != str(prod[5]).lower()) else (prod[5] or "pcs")
                record_inventory_track(
                    cursor,
                    conn,
                    product_id=pid,
                    barcode=p_barcode,
                    product_name=pname_clean,
                    category=p_cat,
                    movement_type="PURCHASED",
                    qty_change=1.0,
                    stock_after=new_stk,
                    source=f"Bill Return ({reason})",
                    reference_id=bill_no,
                    item_code=prod[4] or f"SG-{pid:04d}",
                    unit=disp_unit,
                )

        cursor.execute("""
            INSERT INTO bill_returns (
                bill_id, bill_no, item_name, qty_returned,
                refund_subtotal, refund_gst, refund_total, reason, returned_at
            )
            VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
        """, (int(bill_id), bill_no, summary_txt, total_refund_sub, total_refund_gst, total_refund_amt, reason, now_str))
        returned_parts.append(summary_txt)
        new_status = "Returned"

    new_sub = max(0.0, round(float(bill_row["subtotal"] or 0.0) - total_refund_sub, 2))
    new_gst = max(0.0, round(float(bill_row["gst_amount"] or 0.0) - total_refund_gst, 2))
    new_tot = max(0.0, round(float(bill_row["total_amount"] or 0.0) - total_refund_amt, 2))

    if payment_mode.lower() == "credit":
        khata_st = "Paid" if new_tot <= 0.009 else "Unpaid"
        cursor.execute(
            "UPDATE bills SET subtotal = ?, gst_amount = ?, total_amount = ?, khata_status = ?, order_status = ? WHERE id = ?",
            (new_sub, new_gst, new_tot, khata_st, new_status, int(bill_id)),
        )
    else:
        cursor.execute(
            "UPDATE bills SET subtotal = ?, gst_amount = ?, total_amount = ?, order_status = ? WHERE id = ?",
            (new_sub, new_gst, new_tot, new_status, int(bill_id)),
        )

    conn.commit()
    return {
        "bill_no": bill_no,
        "status": new_status,
        "refund_subtotal": total_refund_sub,
        "refund_gst": total_refund_gst,
        "refund_total": total_refund_amt,
        "summary": ", ".join(returned_parts),
    }


def _ensure_bill_numbers(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS invoice_sequences (
            fy_code TEXT NOT NULL,
            store_code TEXT NOT NULL,
            last_seq INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (fy_code, store_code)
        )
    """)

    cursor.execute("PRAGMA table_info(bills)")
    columns = [row[1] for row in cursor.fetchall()]
    if "bill_no" not in columns:
        cursor.execute("ALTER TABLE bills ADD COLUMN bill_no TEXT")

    clean_store = (
        f"{int(str(STORE_COUNTER_CODE).strip()):02d}"
        if str(STORE_COUNTER_CODE).strip().isdigit()
        else "01"
    )

    cursor.execute("""
        SELECT bill_no, GROUP_CONCAT(id) AS ids
        FROM bills
        WHERE bill_no IS NOT NULL AND TRIM(bill_no) != ''
        GROUP BY bill_no
        HAVING COUNT(*) > 1
    """)
    for _, ids_str in cursor.fetchall():
        id_list = [int(x) for x in str(ids_str).split(",") if x.strip().isdigit()]
        for dup_id in id_list[1:]:
            cursor.execute("UPDATE bills SET bill_no = NULL WHERE id = ?", (dup_id,))

    cursor.execute("""
        SELECT id, timestamp FROM bills
        WHERE bill_no IS NULL OR TRIM(bill_no) = '' OR LENGTH(TRIM(bill_no)) != 16
        ORDER BY id ASC
    """)
    missing_rows = cursor.fetchall()

    for b_id, ts in missing_rows:
        parsed_dt = _parse_bill_dt(ts)
        fy_code = _get_indian_financial_year(parsed_dt)
        seq_part = f"{int(b_id):06d}"

        for attempt in range(50):
            suffix_part = f"{((int(b_id) * 7919 + attempt * 104729 + random.randint(0, 999)) % 10000):04d}"
            candidate = f"{fy_code}{clean_store}{seq_part}{suffix_part}"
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

    try:
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_bill_no ON bills(bill_no)"
        )
    except sqlite3.OperationalError:
        pass
    conn.commit()


def _is_safe_next_url(target):
    if not target:
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == "" and target.startswith("/")


try:
    from inventory_tracker import ensure_inventory_track_table, record_inventory_track
except ImportError:
    def _ist_now():
        now = _nagpur_now()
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
                ist_timestamp TEXT NOT NULL,
                item_code TEXT DEFAULT '',
                unit TEXT DEFAULT 'pcs'
            )
        """)
        for col_sql in [
            "ALTER TABLE inventory_tracks ADD COLUMN item_code TEXT DEFAULT ''",
            "ALTER TABLE inventory_tracks ADD COLUMN unit TEXT DEFAULT 'pcs'",
        ]:
            try:
                cursor.execute(col_sql)
            except sqlite3.OperationalError:
                pass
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
        item_code="",
        unit="",
    ):
        ensure_inventory_track_table(cursor, conn)
        track_date, ist_ts = _ist_now()
        movement = (movement_type or "").strip().upper()
        if movement not in ("SOLD", "PURCHASED"):
            movement = "SOLD" if float(qty_change) < 0 else "PURCHASED"

        resolved_code = (item_code or "").strip()
        resolved_unit = (unit or "").strip()
        if product_id and (not resolved_code or not resolved_unit):
            try:
                cursor.execute("SELECT sku_code, unit, pack_size FROM products WHERE id = ?", (product_id,))
                p_info = cursor.fetchone()
                if p_info:
                    if not resolved_code:
                        resolved_code = (p_info[0] or f"SG-{int(product_id):04d}").strip()
                    if not resolved_unit:
                        u_str = (p_info[1] or "pcs").strip()
                        p_str = (p_info[2] or "").strip()
                        resolved_unit = f"{p_str} ({u_str})" if (p_str and p_str.lower() != u_str.lower()) else u_str
            except sqlite3.OperationalError:
                if not resolved_code and product_id:
                    resolved_code = f"SG-{int(product_id):04d}"

        if not resolved_unit:
            resolved_unit = "pcs"

        cursor.execute("""
            INSERT INTO inventory_tracks (
                product_id, barcode, product_name, category,
                movement_type, qty_change, stock_after,
                source, reference_id, track_date, ist_timestamp,
                item_code, unit
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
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
            resolved_code,
            resolved_unit,
        ))
        conn.commit()


import time as _time
_ADMIN_BUCKETS = {}

def _admin_ip():
  xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
  return xff or (request.remote_addr or "unknown")

def _admin_rate_limited(key: str, limit: int, window_sec: int) -> bool:
  now = _time.time()
  hits = [t for t in _ADMIN_BUCKETS.get(key, []) if (now - t) < window_sec]
  if len(hits) >= limit:
    _ADMIN_BUCKETS[key] = hits
    return True
  hits.append(now)
  _ADMIN_BUCKETS[key] = hits
  return False
admin_bp = Blueprint("admin", __name__)


def _wants_json_response():
    if request.path.startswith("/api/"):
        return True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    accept = (request.headers.get("Accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("is_admin"):
            if _wants_json_response():
                return {"ok": False, "error": "Admin session expired or not logged in. Please log in to Admin again."}, 401
            next_target = request.path
            if request.query_string:
                next_target = f"{request.path}?{request.query_string.decode('utf-8', errors='ignore')}"
            return redirect(url_for("admin.admin_login", next=next_target))
        return f(*args, **kwargs)
    return decorated_function


def _item_master_unlocked():
    return bool(session.get("item_master_unlocked"))


def item_master_lock_required(f):
    from functools import wraps
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not _item_master_unlocked():
            if _wants_json_response():
                return {"ok": False, "error": "Item Master is locked in this session."}, 403
            return redirect(url_for("admin.unlock_item_master"))
        return f(*args, **kwargs)
    return decorated_function
def _ensure_order_columns(cursor, conn):
    for col_sql in [
        "ALTER TABLE bills ADD COLUMN order_status TEXT DEFAULT 'Unpacked'",
        "ALTER TABLE bills ADD COLUMN delivery_address TEXT DEFAULT ''",
        "ALTER TABLE bills ADD COLUMN order_source TEXT DEFAULT 'POS'"
    ]:
        try:
            cursor.execute(col_sql)
            conn.commit()
        except sqlite3.OperationalError:
            pass


def _clean_phone_10(raw_phone):
    digits = "".join(ch for ch in str(raw_phone or "") if ch.isdigit())
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits[:10]


def _normalize_credit_name(raw_name):
    return " ".join(str(raw_name or "").strip().lower().split())


def _generate_credit_id(customer_name, customer_phone):
    clean_phone = _clean_phone_10(customer_phone)
    norm_name = _normalize_credit_name(customer_name)
    if len(clean_phone) != 10 or not norm_name or norm_name == "walking customer":
        return ""
    digest = hashlib.sha256(f"{clean_phone}|{norm_name}".encode("utf-8")).hexdigest()[:8].upper()
    return f"SGCR-{clean_phone[-4:]}-{digest}"



def _ensure_vendor_master_table(conn):
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS vendor_master (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor_name TEXT UNIQUE NOT NULL,
            ref_prefix TEXT DEFAULT 'INV',
            skus_json TEXT DEFAULT '[]',
            updated_at TEXT DEFAULT ''
        )
    ''')
    cur.execute("SELECT COUNT(*) FROM vendor_master")
    cnt = cur.fetchone()[0] or 0
    if cnt == 0:
        import json
        from datetime import datetime
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("SELECT sku FROM items ORDER BY id ASC LIMIT 6")
        skus = [r[0] for r in cur.fetchall() if r and r[0]]
        if skus:
            cur.execute(
                "INSERT OR IGNORE INTO vendor_master (vendor_name, ref_prefix, skus_json, updated_at) VALUES (?, ?, ?, ?)",
                ("Katol Agro Traders", "KAT", json.dumps(skus[:6]), now_s),
            )
    conn.commit()

def _ensure_customer_registry_table(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            credit_id TEXT DEFAULT '',
            name TEXT DEFAULT '',
            phone TEXT UNIQUE,
            email TEXT DEFAULT '',
            area TEXT DEFAULT '',
            house_no TEXT DEFAULT '',
            locality_town TEXT DEFAULT 'Katol',
            source TEXT DEFAULT 'APK / Web',
            credit_limit REAL DEFAULT 2000.0,
            loyalty_points REAL DEFAULT 0.0,
            marketing_opt_in INTEGER DEFAULT 0,
            updated_at TEXT DEFAULT ''
        )
    """)
    for col_sql in [
        "ALTER TABLE customers ADD COLUMN credit_id TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN email TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN area TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN house_no TEXT DEFAULT ''",
        "ALTER TABLE customers ADD COLUMN locality_town TEXT DEFAULT 'Katol'",
        "ALTER TABLE customers ADD COLUMN source TEXT DEFAULT 'APK / Web'",
        "ALTER TABLE customers ADD COLUMN credit_limit REAL DEFAULT 2000.0",
        "ALTER TABLE customers ADD COLUMN loyalty_points REAL DEFAULT 0.0",
        "ALTER TABLE customers ADD COLUMN marketing_opt_in INTEGER DEFAULT 0",
        "ALTER TABLE customers ADD COLUMN updated_at TEXT DEFAULT ''",
    ]:
        try:
            cursor.execute(col_sql)
        except sqlite3.OperationalError:
            pass
    conn.commit()


def _ensure_credit_management_tables(cursor, conn):
    _ensure_customer_registry_table(cursor, conn)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS khata_repayments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            credit_id TEXT DEFAULT '',
            customer_name TEXT DEFAULT '',
            customer_phone TEXT DEFAULT '',
            amount REAL NOT NULL,
            payment_mode TEXT DEFAULT 'UPI',
            note TEXT DEFAULT '',
            paid_at TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS credit_limit_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            credit_id TEXT DEFAULT '',
            customer_name TEXT DEFAULT '',
            customer_phone TEXT DEFAULT '',
            current_limit REAL DEFAULT 2000.0,
            requested_limit REAL NOT NULL,
            reason TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'PENDING',
            admin_note TEXT DEFAULT '',
            requested_at TEXT NOT NULL,
            reviewed_at TEXT DEFAULT ''
        )
    """)
    for col_sql in [
        "ALTER TABLE khata_repayments ADD COLUMN credit_id TEXT DEFAULT ''",
        "ALTER TABLE credit_limit_requests ADD COLUMN credit_id TEXT DEFAULT ''",
    ]:
        try:
            cursor.execute(col_sql)
        except sqlite3.OperationalError:
            pass
    conn.commit()


def _verify_credit_identity(cursor, *, customer_name="", customer_phone="", credit_id=""):
    clean_phone = _clean_phone_10(customer_phone)
    raw_name = " ".join(str(customer_name or "").strip().split())
    norm_name = _normalize_credit_name(raw_name)
    cid_in = str(credit_id or "").strip().upper()

    if cid_in and (len(clean_phone) != 10 or not norm_name or norm_name == "walking customer"):
        cursor.execute(
            "SELECT id, name, phone, credit_id, credit_limit FROM customers WHERE UPPER(TRIM(COALESCE(credit_id, ''))) = ?",
            (cid_in,),
        )
        by_cid = cursor.fetchone()
        if by_cid:
            db_name = " ".join(str(by_cid["name"] if hasattr(by_cid, "keys") else by_cid[1] or "").strip().split())
            db_phone = _clean_phone_10(by_cid["phone"] if hasattr(by_cid, "keys") else by_cid[2] or "")
            if not raw_name and db_name:
                raw_name = db_name
                norm_name = _normalize_credit_name(raw_name)
            if len(clean_phone) != 10 and len(db_phone) == 10:
                clean_phone = db_phone

    if len(clean_phone) != 10:
        raise ValueError("Valid 10-digit mobile number is required for Credit operations.")
    if not norm_name or norm_name == "walking customer":
        raise ValueError("Customer full name is required to verify and generate Credit ID.")

    expected_cid = _generate_credit_id(raw_name, clean_phone)
    if cid_in and cid_in != expected_cid:
        raise ValueError(f"Credit ID mismatch for {raw_name} ({clean_phone}). Expected {expected_cid}.")

    cursor.execute("SELECT id, name, phone, credit_id, credit_limit FROM customers WHERE phone = ?", (clean_phone,))
    existing = cursor.fetchone()
    if existing:
        db_name = " ".join(str(existing["name"] if hasattr(existing, "keys") else existing[1] or "").strip().split())
        db_cid = str(existing["credit_id"] if hasattr(existing, "keys") else existing[3] or "").strip().upper()
        if db_name and _normalize_credit_name(db_name) != norm_name:
            raise ValueError(
                f"Name and mobile number do not match registered record for {clean_phone} (registered as '{db_name}')."
            )
        if db_cid and db_cid != expected_cid:
            raise ValueError(f"Stored Credit ID mismatch for {raw_name} ({clean_phone}).")

    return raw_name, clean_phone, expected_cid, dict(existing) if existing else None


def _compute_credit_summary_map(cursor, conn):
    _ensure_credit_management_tables(cursor, conn)
    current_month = _nagpur_now().strftime("%Y-%m")
    credit_billed_by_cid = {}
    month_billed_by_cid = {}
    repaid_by_cid = {}

    cursor.execute("""
        SELECT TRIM(COALESCE(customer_phone, '')) AS p_raw,
               TRIM(COALESCE(customer_name, '')) AS n_raw,
               COALESCE(total_amount, 0.0) AS amt,
               COALESCE(timestamp, '') AS ts
        FROM bills
        WHERE LOWER(TRIM(COALESCE(payment_mode, ''))) = 'credit'
          AND LOWER(TRIM(COALESCE(khata_status, 'Unpaid'))) != 'paid'
    """)
    for p_raw, n_raw, amt, ts in cursor.fetchall():
        p_key = _clean_phone_10(p_raw)
        cid = _generate_credit_id(n_raw, p_key)
        val = round(float(amt or 0.0), 2)
        if not cid or val <= 0:
            continue
        credit_billed_by_cid[cid] = round(credit_billed_by_cid.get(cid, 0.0) + val, 2)
        if str(ts or "").startswith(current_month):
            month_billed_by_cid[cid] = round(month_billed_by_cid.get(cid, 0.0) + val, 2)

    cursor.execute("""
        SELECT TRIM(COALESCE(credit_id, '')) AS cid_raw,
               TRIM(COALESCE(customer_phone, '')) AS p_raw,
               TRIM(COALESCE(customer_name, '')) AS n_raw,
               COALESCE(SUM(amount), 0.0) AS paid_sum
        FROM khata_repayments
        GROUP BY cid_raw, p_raw, n_raw
    """)
    for cid_raw, p_raw, n_raw, paid_sum in cursor.fetchall():
        p_key = _clean_phone_10(p_raw)
        cid = str(cid_raw or "").strip().upper() or _generate_credit_id(n_raw, p_key)
        pval = round(float(paid_sum or 0.0), 2)
        if cid and pval > 0:
            repaid_by_cid[cid] = round(repaid_by_cid.get(cid, 0.0) + pval, 2)

    return {
        "current_month": current_month,
        "credit_billed_by_cid": credit_billed_by_cid,
        "month_billed_by_cid": month_billed_by_cid,
        "repaid_by_cid": repaid_by_cid,
    }


def _calculate_customer_credit_metrics(credit_limit, phone, name, stats_bundle, credit_id=""):
    lim = round(float(credit_limit if credit_limit is not None else 2000.0), 2)
    cid = str(credit_id or "").strip().upper() or _generate_credit_id(name, phone)
    verified = bool(cid)

    billed_open = stats_bundle["credit_billed_by_cid"].get(cid, 0.0) if verified else 0.0
    month_billed = stats_bundle["month_billed_by_cid"].get(cid, 0.0) if verified else 0.0
    repaid_total = stats_bundle["repaid_by_cid"].get(cid, 0.0) if verified else 0.0

    khata_used = round(max(0.0, billed_open - repaid_total), 2) if verified else 0.0
    month_credit_used = round(max(0.0, month_billed - repaid_total), 2) if verified else 0.0
    available_credit = round(max(0.0, lim - khata_used), 2) if verified else 0.0

    return {
        "credit_id": cid,
        "credit_verified": verified,
        "credit_limit": lim,
        "khata_used": khata_used,
        "month_credit_used": month_credit_used,
        "repaid_total": round(repaid_total, 2),
        "available_credit": available_credit,
    }


def _apply_khata_repayment(cursor, conn, *, customer_name="", customer_phone="", credit_id="", amount, payment_mode="UPI", note=""):
    _ensure_credit_management_tables(cursor, conn)
    final_name, clean_phone, cid, _ = _verify_credit_identity(
        cursor,
        customer_name=customer_name,
        customer_phone=customer_phone,
        credit_id=credit_id,
    )
    amt = round(float(amount or 0.0), 2)
    if amt <= 0:
        raise ValueError("Repayment amount must be greater than 0.")

    paid_at = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("""
        INSERT INTO khata_repayments (credit_id, customer_name, customer_phone, amount, payment_mode, note, paid_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (cid, final_name, clean_phone, amt, (payment_mode or "UPI").strip(), (note or "").strip(), paid_at))

    cursor.execute("""
        SELECT id, customer_name, total_amount
        FROM bills
        WHERE LOWER(TRIM(COALESCE(payment_mode, ''))) = 'credit'
          AND LOWER(TRIM(COALESCE(khata_status, 'Unpaid'))) != 'paid'
          AND REPLACE(REPLACE(TRIM(COALESCE(customer_phone, '')), '+91', ''), '-', '') LIKE ?
        ORDER BY id ASC
    """, (f"%{clean_phone}",))
    open_bills = cursor.fetchall()
    rem = amt
    for b_id, b_name, b_tot in open_bills:
        if _normalize_credit_name(b_name) != _normalize_credit_name(final_name):
            continue
        b_amt = round(float(b_tot or 0.0), 2)
        if rem + 1e-6 >= b_amt:
            cursor.execute("UPDATE bills SET khata_status = 'Paid' WHERE id = ?", (b_id,))
            rem = round(max(0.0, rem - b_amt), 2)

    conn.commit()
    return amt, paid_at, cid, final_name, clean_phone


def _submit_credit_limit_request(
    cursor,
    conn,
    *,
    customer_name="",
    customer_phone="",
    credit_id="",
    requested_limit=0.0,
    add_limit=0.0,
    reason="",
):
    _ensure_credit_management_tables(cursor, conn)
    final_name, clean_phone, cid, c_row = _verify_credit_identity(
        cursor,
        customer_name=customer_name,
        customer_phone=customer_phone,
        credit_id=credit_id,
    )
    curr_lim = round(float((c_row or {}).get("credit_limit") or 2000.0), 2)
    inc_amt = round(float(add_limit or 0.0), 2)
    req_raw = round(float(requested_limit or 0.0), 2)

    if inc_amt > 0:
        final_req = round(curr_lim + inc_amt, 2)
    else:
        final_req = req_raw

    if final_req <= 0:
        raise ValueError("Requested credit limit or added amount must be greater than 0.")

    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("""
        INSERT INTO credit_limit_requests (
            credit_id, customer_name, customer_phone, current_limit, requested_limit, reason, status, requested_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
    """, (cid, final_name, clean_phone, curr_lim, final_req, (reason or "").strip(), now_str))
    req_id = cursor.lastrowid
    conn.commit()
    return req_id, curr_lim, final_req, cid, final_name, clean_phone


def _review_credit_limit_request(cursor, conn, *, request_id, decision, approved_limit=None, add_limit=0.0, admin_note=""):
    _ensure_credit_management_tables(cursor, conn)
    dec = str(decision or "").strip().upper()
    if dec not in ("APPROVED", "REJECTED"):
        raise ValueError("Decision must be APPROVED or REJECTED.")

    cursor.execute("""
        SELECT id, credit_id, customer_name, customer_phone, current_limit, requested_limit
        FROM credit_limit_requests
        WHERE id = ?
    """, (int(request_id),))
    req_row = cursor.fetchone()
    if not req_row:
        raise ValueError("Credit limit request not found.")

    c_name = " ".join(str(req_row["customer_name"] or "").strip().split())
    c_phone = _clean_phone_10(req_row["customer_phone"])
    final_name, clean_phone, cid, c_row = _verify_credit_identity(
        cursor,
        customer_name=c_name,
        customer_phone=c_phone,
        credit_id=req_row["credit_id"],
    )
    prev_lim = round(float((c_row or {}).get("credit_limit") or req_row["current_limit"] or 2000.0), 2)
    inc_amt = round(float(add_limit or 0.0), 2)
    if inc_amt > 0:
        final_lim = round(prev_lim + inc_amt, 2)
    elif approved_limit is not None:
        final_lim = round(float(approved_limit), 2)
    else:
        final_lim = round(float(req_row["requested_limit"]), 2)

    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")

    if dec == "APPROVED":
        cursor.execute("""
            INSERT INTO customers (credit_id, name, phone, credit_limit, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                credit_id = ?,
                name = COALESCE(NULLIF(?, ''), name),
                credit_limit = ?,
                updated_at = ?
        """, (cid, final_name, clean_phone, final_lim, now_str, cid, final_name, final_lim, now_str))

    cursor.execute("""
        UPDATE credit_limit_requests
        SET credit_id = ?, status = ?, current_limit = ?, requested_limit = ?, admin_note = ?, reviewed_at = ?
        WHERE id = ?
    """, (cid, dec, prev_lim, final_lim, (admin_note or "").strip(), now_str, int(request_id)))
    conn.commit()
    return dec, final_lim, cid


def _ensure_customer_offer_table(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS customer_offer_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_name TEXT DEFAULT '',
            customer_phone TEXT DEFAULT '',
            customer_email TEXT DEFAULT '',
            offer_type TEXT DEFAULT 'WALLET_CREDIT',
            offer_title TEXT DEFAULT '',
            offer_value TEXT DEFAULT '',
            min_order_amt REAL DEFAULT 0.0,
            valid_days INTEGER DEFAULT 7,
            channel TEXT DEFAULT 'BOTH',
            message_text TEXT DEFAULT '',
            sent_at TEXT NOT NULL
        )
    """)
    conn.commit()


def _format_customer_offer_message(
    *,
    customer_name,
    offer_type,
    offer_value,
    offer_title,
    min_order_amt=0.0,
    valid_days=7,
    custom_note="",
):
    first_name = (customer_name or "Customer").strip().split()[0] if (customer_name or "").strip() else "Customer"
    clean_val = (offer_value or "₹30").strip()
    if offer_type == "WALLET_CREDIT":
        amt_str = clean_val if clean_val.startswith("₹") else f"₹{clean_val}"
        headline = f"{amt_str}/- added to account"
        detail = f"{amt_str}/- has been credited to your Shree Super Mart Katol account."
    elif offer_type == "FLAT_DISCOUNT":
        amt_str = clean_val if clean_val.startswith("₹") else f"₹{clean_val}"
        headline = f"{amt_str} OFF on your next order"
        detail = f"Use special offer {offer_title or 'Swaraj Saver'} to save {amt_str} at Shree Super Mart, Katol."
    elif offer_type == "PERCENT_DISCOUNT":
        pct_str = clean_val if clean_val.endswith("%") else f"{clean_val}%"
        headline = f"{pct_str} OFF special reward"
        detail = f"Enjoy {pct_str} discount under {offer_title or 'Katol Customer Offer'} at Shree Super Mart."
    elif offer_type == "FREE_ITEM":
        headline = f"FREE {clean_val} reward unlocked"
        detail = f"Get {clean_val} free under {offer_title or 'Shree Super Mart Offer'}."
    else:
        headline = offer_title or "Special Offer from Shree Super Mart"
        detail = custom_note or f"Special reward {clean_val} from Shree Super Mart, Katol."

    cond_parts = []
    if float(min_order_amt or 0.0) > 0:
        cond_parts.append(f"Min. order ₹{float(min_order_amt):.0f}")
    if int(valid_days or 0) > 0:
        cond_parts.append(f"Valid for {int(valid_days)} days")
    cond_line = f" ({' • '.join(cond_parts)})" if cond_parts else ""

    extra_line = f"\n{custom_note.strip()}" if (custom_note or "").strip() else ""
    wa_text = (
        f"*{headline}*\n"
        f"Hi {first_name},\n\n"
        f"{detail}{cond_line}{extra_line}\n"
        f"Reply STOP if you don't want to receive such messages.\n"
        f"Order here: https://swaraj-grocery.onrender.com/"
    )
    email_text = (
        f"{headline}\n"
        f"Hi {first_name},\n\n"
        f"{detail}{cond_line}{extra_line}\n\n"
        f"Shop at Shree Super Mart (Katol): https://swaraj-grocery.onrender.com/\n"
        f"Reply STOP if you don't want to receive such messages."
    )
    email_html = (
        f"<div style='font-family:sans-serif;max-width:480px;padding:16px;border:1px solid #e2e8f0;border-radius:12px;'>"
        f"<p style='font-size:16px;font-weight:800;color:#0f766e;margin:0 0 8px;'>{headline}</p>"
        f"<p style='margin:0 0 8px;'>Hi {first_name},</p>"
        f"<p style='margin:0 0 8px;'>{detail}{cond_line}</p>"
        + (f"<p style='margin:0 0 10px;color:#334155;'>{custom_note.strip()}</p>" if (custom_note or "").strip() else "")
        + f"<p style='margin:12px 0;'><a href='https://swaraj-grocery.onrender.com/' style='display:inline-block;background:#059669;color:#ffffff;padding:8px 14px;border-radius:8px;text-decoration:none;font-weight:700;'>Check Now</a></p>"
        f"<p style='font-size:12px;color:#64748b;margin:0;'>Reply STOP if you don't want to receive such messages.</p>"
        f"</div>"
    )
    return headline, wa_text, email_text, email_html


def _dispatch_offer_email(recipient_email: str, subject: str, body_text: str, body_html: str) -> tuple[bool, str]:
    clean_email = (recipient_email or "").strip().lower()
    if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
        return False, "Invalid email"

    sender_name = (os.environ.get("SENDER_NAME") or "Shree Super Mart").strip()
    sender_email = (os.environ.get("SMTP_EMAIL") or os.environ.get("SENDER_EMAIL") or "").strip()

    apps_script_url = (os.environ.get("APPS_SCRIPT_EMAIL_URL") or "").strip()
    if apps_script_url:
        try:
            payload = {
                "to": clean_email,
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
                                return False, parsed.get("error") or "Apps Script email error"
                        except Exception:
                            pass
                    return True, "Sent"
            return False, "Email webhook status error"
        except Exception as exc:
            return False, str(exc)

    brevo_key = (os.environ.get("BREVO_API_KEY") or "").strip()
    if brevo_key and sender_email:
        try:
            payload_obj = {
                "sender": {"name": sender_name, "email": sender_email},
                "replyTo": {"name": sender_name, "email": sender_email},
                "to": [{"email": clean_email}],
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
                    return True, "Sent"
            return False, "Brevo status error"
        except Exception as exc:
            return False, str(exc)

    return False, "Email env not configured"


def _dispatch_offer_whatsapp_webhook(phone: str, message_text: str) -> tuple[bool, str]:
    wa_webhook = (os.environ.get("WHATSAPP_WEBHOOK_URL") or "").strip()
    digits = _clean_phone_10(phone)
    if len(digits) == 10:
        digits = f"91{digits}"
    if not digits:
        return False, "Missing phone"

    if not wa_webhook:
        return False, "Manual wa.me ready"

    try:
        payload = {"phone": digits, "to": digits, "message": message_text, "text": message_text}
        req = urllib.request.Request(
            wa_webhook,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return True, "Sent"
        return False, "WhatsApp webhook status error"
    except Exception as exc:
        return False, str(exc)


@admin_bp.route("/api/send_customer_offer", methods=["POST"])
@admin_required
def api_send_customer_offer():
    data = request.get_json(silent=True) or {}
    recipients = data.get("recipients") or []
    offer_type = str(data.get("offer_type") or "WALLET_CREDIT").strip()
    offer_value = str(data.get("offer_value") or "₹30").strip()
    offer_title = str(data.get("offer_title") or "Shree Super Mart Offer").strip()
    min_order_amt = float(data.get("min_order_amt") or 0.0)
    valid_days = int(float(data.get("valid_days") or 7))
    custom_note = str(data.get("custom_note") or "").strip()
    channel = str(data.get("channel") or "BOTH").strip().upper()
    credit_wallet_pts = bool(data.get("credit_wallet_pts"))
    only_new_customers = bool(data.get("only_new_customers"))

    if not isinstance(recipients, list) or not recipients:
        return {"ok": False, "error": "Select at least one customer."}, 400

    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_customer_registry_table(cursor, conn)
    _ensure_customer_offer_table(cursor, conn)

    if only_new_customers:
        conn_ro = _connect_db(row_factory=True)
        cur_ro = conn_ro.cursor()
        registry_rows = _fetch_registered_customers(cur_ro, conn_ro)
        conn_ro.close()
        allowed_phones = {
            _clean_phone_10(c.get("phone"))
            for c in registry_rows
            if c.get("is_new_customer") and _clean_phone_10(c.get("phone"))
        }
        allowed_emails = {
            str(c.get("email") or "").strip().lower()
            for c in registry_rows
            if c.get("is_new_customer") and str(c.get("email") or "").strip().lower() not in ("", "—")
        }
    else:
        allowed_phones = None
        allowed_emails = None

    seen_dispatch_contacts = set()
    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")
    results = []
    email_sent_count = 0
    wa_webhook_sent_count = 0

    numeric_bonus = 0.0
    if credit_wallet_pts:
        cleaned_num = "".join(ch for ch in offer_value if ch.isdigit() or ch == ".")
        try:
            numeric_bonus = float(cleaned_num) if cleaned_num else 0.0
        except ValueError:
            numeric_bonus = 0.0

    for rec in recipients:
        if not isinstance(rec, dict):
            continue
        c_name = str(rec.get("name") or "Customer").strip()
        c_phone = _clean_phone_10(rec.get("phone"))
        c_email = str(rec.get("email") or "").strip().lower()

        if only_new_customers:
            phone_ok = bool(c_phone and c_phone in allowed_phones)
            email_ok = bool(c_email and c_email != "—" and c_email in allowed_emails)
            if not (phone_ok or email_ok):
                continue

        contact_key = f"p:{c_phone}" if c_phone else (f"e:{c_email}" if c_email and c_email != "—" else f"n:{c_name.lower()}")
        if contact_key in seen_dispatch_contacts:
            continue
        seen_dispatch_contacts.add(contact_key)

        headline, wa_msg, email_msg, email_html = _format_customer_offer_message(
            customer_name=c_name,
            offer_type=offer_type,
            offer_value=offer_value,
            offer_title=offer_title,
            min_order_amt=min_order_amt,
            valid_days=valid_days,
            custom_note=custom_note,
        )

        if numeric_bonus > 0 and c_phone:
            try:
                cursor.execute(
                    "UPDATE customers SET loyalty_points = COALESCE(loyalty_points, 0.0) + ? WHERE phone = ?",
                    (numeric_bonus, c_phone),
                )
            except sqlite3.OperationalError:
                pass

        cursor.execute(
            """
            INSERT INTO customer_offer_logs (
                customer_name, customer_phone, customer_email, offer_type,
                offer_title, offer_value, min_order_amt, valid_days,
                channel, message_text, sent_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c_name, c_phone, c_email, offer_type,
                offer_title, offer_value, min_order_amt, valid_days,
                channel, wa_msg, now_str,
            ),
        )

        email_status = "Skipped"
        if channel in ("EMAIL", "BOTH") and c_email and c_email != "—":
            ok_em, st_em = _dispatch_offer_email(c_email, f"{headline} — Shree Super Mart", email_msg, email_html)
            email_status = "Sent" if ok_em else st_em
            if ok_em:
                email_sent_count += 1

        wa_status = "Skipped"
        wa_link = ""
        if c_phone:
            wa_digits = f"91{c_phone}" if len(c_phone) == 10 else c_phone
            wa_link = f"https://wa.me/{wa_digits}?text={urllib.parse.quote(wa_msg)}"
            if channel in ("WHATSAPP", "BOTH"):
                ok_wa, st_wa = _dispatch_offer_whatsapp_webhook(c_phone, wa_msg)
                wa_status = "Sent" if ok_wa else st_wa
                if ok_wa:
                    wa_webhook_sent_count += 1

        results.append({
            "name": c_name,
            "phone": c_phone,
            "email": c_email,
            "headline": headline,
            "wa_msg": wa_msg,
            "wa_link": wa_link,
            "email_status": email_status,
            "wa_status": wa_status,
        })

    conn.commit()
    conn.close()

    return {
        "ok": True,
        "processed": len(results),
        "email_sent": email_sent_count,
        "wa_webhook_sent": wa_webhook_sent_count,
        "results": results,
    }


def _fetch_registered_customers(cursor, conn):
    _ensure_customer_registry_table(cursor, conn)
    _ensure_order_columns(cursor, conn)
    credit_stats = _compute_credit_summary_map(cursor, conn)
    try:
        cursor.execute("""
            DELETE FROM customers
             WHERE phone LIKE '90%'
               AND length(phone) = 10
               AND LOWER(TRIM(COALESCE(email, ''))) != ''
               AND EXISTS (
                   SELECT 1 FROM customers c2
                    WHERE LOWER(TRIM(COALESCE(c2.email, ''))) = LOWER(TRIM(customers.email))
                      AND c2.id != customers.id
                      AND NOT (c2.phone LIKE '90%' AND length(c2.phone) = 10)
               )
        """)
        conn.commit()
    except sqlite3.OperationalError:
        pass
    cursor.execute("""
        SELECT id, COALESCE(credit_id, '') AS credit_id,
               COALESCE(name, '') AS name, COALESCE(phone, '') AS phone,
               COALESCE(email, '') AS email, COALESCE(area, '') AS area,
               COALESCE(house_no, '') AS house_no,
               COALESCE(locality_town, 'Katol') AS locality_town,
               COALESCE(source, 'APK / Web') AS source,
               COALESCE(credit_limit, 2000.0) AS credit_limit,
               COALESCE(marketing_opt_in, 0) AS marketing_opt_in,
               COALESCE(updated_at, '') AS updated_at
          FROM customers
         ORDER BY id DESC
    """)
    raw_rows = [dict(r) for r in cursor.fetchall()]

    named_emails = {
        str(r.get("email") or "").strip().lower()
        for r in raw_rows
        if str(r.get("name") or "").strip() and str(r.get("email") or "").strip()
    }

    rows = []
    for r in raw_rows:
        c_name = str(r.get("name") or "").strip()
        c_email = str(r.get("email") or "").strip().lower()
        c_src = str(r.get("source") or "").strip().upper()
        if not c_name and c_email and c_email in named_emails and ("OTP" in c_src or not str(r.get("area") or "").strip()):
            continue
        rows.append(r)

    phone_to_email = {}
    seen_keys = set()
    for r in rows:
        p_clean = _clean_phone_10(r.get("phone"))
        n_clean = str(r.get("name") or "").strip().lower()
        e_clean = str(r.get("email") or "").strip().lower()
        if p_clean:
            seen_keys.add(f"p:{p_clean}")
            if e_clean and e_clean != "—":
                phone_to_email[p_clean] = e_clean
        if n_clean and n_clean != "walking customer":
            seen_keys.add(f"n:{n_clean}")

    cursor.execute("""
        SELECT customer_name, customer_phone, delivery_address, order_source, MAX(timestamp) AS last_ts
        FROM bills
        WHERE (customer_phone IS NOT NULL AND TRIM(customer_phone) != '' AND customer_phone != 'N/A')
           OR (LOWER(TRIM(COALESCE(order_source, ''))) IN ('online', 'apk', 'web', 'customer')
               AND customer_name IS NOT NULL AND TRIM(customer_name) != '' AND customer_name != 'Walking Customer')
        GROUP BY customer_phone, customer_name, delivery_address, order_source
        ORDER BY MAX(id) DESC
    """)
    for br in cursor.fetchall():
        b_phone_raw = str(br["customer_phone"] or "").strip()
        b_digits = _clean_phone_10(b_phone_raw)
        b_name = str(br["customer_name"] or "").strip()
        b_addr = str(br["delivery_address"] or "").strip()
        b_src = str(br["order_source"] or "Store").strip()
        b_ts = str(br["last_ts"] or "").strip()

        n_key = f"n:{b_name.lower()}" if (b_name and b_name.lower() != "walking customer") else ""
        p_key = f"p:{b_digits}" if b_digits else ""

        if (n_key and n_key in seen_keys) or (not n_key and p_key and p_key in seen_keys):
            continue
        if not b_digits and not b_name:
            continue

        if n_key:
            seen_keys.add(n_key)
        elif p_key:
            seen_keys.add(p_key)

        rows.append({
            "id": None,
            "credit_id": _generate_credit_id(b_name, b_digits),
            "name": b_name or "Online Customer",
            "phone": b_digits or b_phone_raw or "—",
            "email": phone_to_email.get(b_digits, "—"),
            "area": b_addr,
            "house_no": "",
            "locality_town": "Katol",
            "source": b_src,
            "credit_limit": 2000.0,
            "marketing_opt_in": 0,
            "updated_at": b_ts,
        })

    by_name_stats = {}
    by_phone_stats = {}
    cursor.execute("""
        SELECT TRIM(COALESCE(customer_phone, '')) AS p_key,
               LOWER(TRIM(COALESCE(customer_name, ''))) AS n_key,
               COUNT(*) AS ord_cnt,
               COALESCE(SUM(total_amount), 0) AS ord_sum,
               MAX(timestamp) AS max_ts
        FROM bills
        GROUP BY p_key, n_key
    """)
    for sr in cursor.fetchall():
        p_digits = _clean_phone_10(sr["p_key"])
        n_val = str(sr["n_key"] or "").strip()
        cnt_val = int(sr["ord_cnt"] or 0)
        sum_val = round(float(sr["ord_sum"] or 0.0), 2)
        ts_val = str(sr["max_ts"] or "").strip()

        if n_val and n_val != "walking customer":
            prev = by_name_stats.get(n_val) or {"count": 0, "spent": 0.0, "last_ts": ""}
            by_name_stats[n_val] = {
                "count": prev["count"] + cnt_val,
                "spent": round(prev["spent"] + sum_val, 2),
                "last_ts": max(prev["last_ts"], ts_val),
            }
        if p_digits:
            prev_p = by_phone_stats.get(p_digits) or {"count": 0, "spent": 0.0, "last_ts": ""}
            by_phone_stats[p_digits] = {
                "count": prev_p["count"] + cnt_val,
                "spent": round(prev_p["spent"] + sum_val, 2),
                "last_ts": max(prev_p["last_ts"], ts_val),
            }

    for item in rows:
        n_k = str(item.get("name") or "").strip().lower()
        p_k = _clean_phone_10(item.get("phone"))
        if n_k and n_k in by_name_stats:
            st = by_name_stats[n_k]
        elif p_k and p_k in by_phone_stats:
            st = by_phone_stats[p_k]
        else:
            st = {"count": 0, "spent": 0.0, "last_ts": ""}

        if (not item.get("email") or item.get("email") == "—") and p_k and p_k in phone_to_email:
            item["email"] = phone_to_email[p_k]

        item["order_count"] = st["count"]
        item["total_spent"] = st["spent"]
        if not item.get("updated_at") and st.get("last_ts"):
            item["updated_at"] = st["last_ts"]

        addr_parts = [
            str(x).strip()
            for x in [item.get("house_no", ""), item.get("area", "")]
            if str(x).strip()
        ]
        joined_addr = ", ".join(addr_parts)
        town = str(item.get("locality_town") or "Katol").strip()
        if town and town.lower() not in joined_addr.lower():
            joined_addr = f"{joined_addr}, {town}" if joined_addr else town
        item["full_address"] = joined_addr or "Katol"

        c_metrics = _calculate_customer_credit_metrics(
            item.get("credit_limit"),
            item.get("phone"),
            item.get("name"),
            credit_stats,
            credit_id=item.get("credit_id"),
        )
        item.update(c_metrics)

    existing_ordered_phones = set()
    existing_ordered_emails = set()
    for item in rows:
        p_k = _clean_phone_10(item.get("phone"))
        e_k = str(item.get("email") or "").strip().lower()
        if int(item.get("order_count") or 0) > 0:
            if p_k:
                existing_ordered_phones.add(p_k)
            if e_k and e_k != "—":
                existing_ordered_emails.add(e_k)

    for item in rows:
        p_k = _clean_phone_10(item.get("phone"))
        e_k = str(item.get("email") or "").strip().lower()
        has_prior_order = (
            int(item.get("order_count") or 0) > 0
            or (bool(p_k) and p_k in existing_ordered_phones)
            or (bool(e_k and e_k != "—") and e_k in existing_ordered_emails)
        )
        item["is_new_customer"] = not has_prior_order

    return rows


@admin_bp.route("/api/sync_customer", methods=["POST"])
def api_sync_customer():
    data = request.get_json(silent=True) or request.form or {}
    name = str(data.get("name") or "").strip()
    phone = _clean_phone_10(data.get("phone"))
    email = str(data.get("email") or "").strip().lower()
    area = str(data.get("area") or "").strip()
    house_no = str(data.get("house_no") or "").strip()
    locality_town = str(data.get("locality_town") or "Katol").strip() or "Katol"
    source = str(data.get("source") or "APK").strip() or "APK"
    marketing_opt_in = 1 if data.get("marketing_opt_in") in (True, 1, "1", "true", "True") else 0
    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")

    if not email and not phone:
        return {"ok": False, "error": "Email or phone required"}, 400

    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_customer_registry_table(cursor, conn)

    existing_id = None
    existing_name = ""
    existing_phone = ""
    if phone:
        cursor.execute("SELECT id, name, phone FROM customers WHERE phone = ?", (phone,))
        r = cursor.fetchone()
        if r:
            existing_id, existing_name, existing_phone = r[0], r[1] or "", r[2] or ""
    if not existing_id and email:
        cursor.execute("SELECT id, name, phone FROM customers WHERE LOWER(TRIM(email)) = ?", (email,))
        r = cursor.fetchone()
        if r:
            existing_id, existing_name, existing_phone = r[0], r[1] or "", r[2] or ""

    if existing_id:
        eff_name = name or existing_name
        eff_phone = phone or existing_phone
        cid = _generate_credit_id(eff_name, eff_phone)
        cursor.execute("""
            UPDATE customers
            SET credit_id = COALESCE(NULLIF(?, ''), credit_id),
                name = COALESCE(NULLIF(?, ''), name),
                phone = COALESCE(NULLIF(?, ''), phone),
                email = COALESCE(NULLIF(?, ''), email),
                area = COALESCE(NULLIF(?, ''), area),
                house_no = COALESCE(NULLIF(?, ''), house_no),
                locality_town = COALESCE(NULLIF(?, ''), locality_town),
                source = ?,
                marketing_opt_in = ?,
                updated_at = ?
            WHERE id = ?
        """, (cid, name, phone, email, area, house_no, locality_town, source, marketing_opt_in, now_str, existing_id))
    else:
        db_phone = phone if phone else f"EM-{int(hashlib.sha256(email.encode('utf-8')).hexdigest()[:8], 16) % 100000000:08d}"
        eff_name = name or "APK Customer"
        cid = _generate_credit_id(eff_name, db_phone)
        cursor.execute("""
            INSERT INTO customers (
                credit_id, name, phone, email, area, house_no, locality_town, source, marketing_opt_in, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (cid, eff_name, db_phone, email, area, house_no, locality_town, source, marketing_opt_in, now_str))

    conn.commit()
    conn.close()
    return {"ok": True}


@admin_bp.route("/api/registered_customers")
@admin_required
def api_registered_customers():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    customers = _fetch_registered_customers(cursor, conn)
    conn.close()
    return {
        "ok": True,
        "count": len(customers),
        "synced_at": _nagpur_now().strftime("%Y-%m-%d %H:%M:%S IST"),
        "customers": customers,
    }


@admin_bp.route("/registered_customers/export_csv")
@admin_required
def export_registered_customers_csv():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    customers = _fetch_registered_customers(cursor, conn)
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Credit ID", "Name", "Phone", "Email", "Area", "House No",
        "Locality / Town", "Full Address", "Source",
        "Orders Count", "Total Spent", "Credit Limit", "Khata Used",
        "Available Credit", "Updated At"
    ])
    for c in customers:
        writer.writerow([
            c.get("credit_id", ""),
            c.get("name", ""),
            c.get("phone", ""),
            c.get("email", ""),
            c.get("area", ""),
            c.get("house_no", ""),
            c.get("locality_town", "Katol"),
            c.get("full_address", "Katol"),
            c.get("source", "APK"),
            c.get("order_count", 0),
            c.get("total_spent", 0.0),
            c.get("credit_limit", 2000.0),
            c.get("khata_used", 0.0),
            c.get("available_credit", 2000.0),
            c.get("updated_at", ""),
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=Swaraj_Grocery_APK_Users.csv"},
    )


@admin_bp.route("/registered_customers")
@admin_required
def registered_customers():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    customers = _fetch_registered_customers(cursor, conn)
    conn.close()

    areas = sorted({
        str(c.get("area") or "").strip()
        for c in customers
        if str(c.get("area") or "").strip()
    })

    return render_template(
        "registered_customers.html",
        customers=customers,
        areas=areas,
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


def _ensure_item_master_columns(cursor, conn):
    migrations = [
        "ALTER TABLE products ADD COLUMN sku_code TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN brand TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN pack_size TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN supplier_name TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN unit TEXT DEFAULT 'pcs'",
        "ALTER TABLE products ADD COLUMN mrp REAL DEFAULT 0.0",
        "ALTER TABLE products ADD COLUMN cost_price REAL DEFAULT 0.0",
        "ALTER TABLE products ADD COLUMN hsn_code TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN reorder_level INTEGER DEFAULT 15",
        "ALTER TABLE products ADD COLUMN is_online INTEGER DEFAULT 1",
        "ALTER TABLE products ADD COLUMN is_active INTEGER DEFAULT 1",
        "ALTER TABLE products ADD COLUMN is_best_deal INTEGER DEFAULT 0",
        "ALTER TABLE products ADD COLUMN image_url TEXT DEFAULT ''",
        "ALTER TABLE products ADD COLUMN base_product_id INTEGER DEFAULT NULL",
        "ALTER TABLE products ADD COLUMN weight_kg REAL DEFAULT 1.0"
    ]
    for col_sql in migrations:
        try:
            cursor.execute(col_sql)
            conn.commit()
        except sqlite3.OperationalError:
            pass

    try:
        cursor.execute("UPDATE products SET mrp = price WHERE mrp IS NULL OR mrp <= 0")
        cursor.execute("UPDATE products SET cost_price = 0.0 WHERE cost_price IS NULL OR cost_price < 0")
        cursor.execute("UPDATE products SET unit = 'pcs' WHERE unit IS NULL OR TRIM(unit) = ''")
        cursor.execute("UPDATE products SET reorder_level = 15 WHERE reorder_level IS NULL")
        cursor.execute("UPDATE products SET is_online = 1 WHERE is_online IS NULL")
        cursor.execute("UPDATE products SET is_active = 1 WHERE is_active IS NULL")
        cursor.execute("UPDATE products SET is_best_deal = CASE WHEN COALESCE(mrp, 0) > COALESCE(price, 0) THEN 1 ELSE 0 END WHERE is_best_deal IS NULL")
        cursor.execute("UPDATE products SET weight_kg = 1.0 WHERE weight_kg IS NULL OR weight_kg <= 0")
        cursor.execute("UPDATE products SET sku_code = 'SG-' || PRINTF('%04d', id) WHERE sku_code IS NULL OR TRIM(sku_code) = ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass


def _clean_qty_val(val):
    fval = float(val or 0.0)
    if abs(fval - round(fval)) < 1e-9:
        return int(round(fval))
    return round(fval, 3)


def _ensure_purchase_order_tables(cursor, conn):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS purchase_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            po_number TEXT NOT NULL UNIQUE,
            supplier_name TEXT DEFAULT '',
            invoice_no TEXT DEFAULT '',
            order_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            created_at TEXT NOT NULL
        )
    """)
    try:
        cursor.execute("ALTER TABLE purchase_orders ADD COLUMN invoice_no TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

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
            grn_number TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )
    """)
    try:
        cursor.execute("ALTER TABLE purchase_receipt_logs ADD COLUMN grn_number TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    try:
        cursor.execute("UPDATE purchase_orders SET status = 'OPEN' WHERE LOWER(TRIM(status)) = 'open'")
        cursor.execute("UPDATE purchase_orders SET status = 'Partially GRN' WHERE LOWER(TRIM(status)) IN ('partial', 'partially grn')")
        cursor.execute("UPDATE purchase_orders SET status = 'Complete' WHERE LOWER(TRIM(status)) IN ('completed', 'complete')")
    except sqlite3.OperationalError:
        pass

    conn.commit()


def _create_purchase_order(cursor, conn, *, supplier_name="", invoice_no="", order_date=None, lines):
    _ensure_purchase_order_tables(cursor, conn)
    po_date = (order_date or _nagpur_now().strftime("%Y-%m-%d")).strip()
    ts = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")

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
                "ordered_qty": _clean_qty_val(o_qty),
                "unit_cost": round(u_cost, 2),
            })

    if not valid_lines:
        raise ValueError("Purchase Order must include at least one item with quantity > 0.")

    cursor.execute("""
        INSERT INTO purchase_orders (po_number, supplier_name, invoice_no, order_date, status, created_at)
        VALUES (?, ?, ?, ?, 'OPEN', ?)
    """, (po_number, (supplier_name or "").strip(), (invoice_no or "").strip(), po_date, ts))
    po_id = cursor.lastrowid

    for ln in valid_lines:
        cursor.execute("""
            INSERT INTO purchase_order_items (
                po_id, product_id, product_name, ordered_qty, received_qty, unit_cost
            )
            VALUES (?, ?, ?, ?, 0, ?)
        """, (po_id, ln["product_id"], ln["product_name"], ln["ordered_qty"], ln["unit_cost"]))

    conn.commit()
    return po_id, po_number


def _receive_purchase_order_items(cursor, conn, *, po_id, receive_map, received_date=None):
    _ensure_purchase_order_tables(cursor, conn)
    _ensure_item_master_columns(cursor, conn)
    ensure_inventory_track_table(cursor, conn)

    rec_date = (received_date or _nagpur_now().strftime("%Y-%m-%d")).strip()
    now_time = _nagpur_now().strftime("%H:%M:%S")
    rec_ts = f"{rec_date} {now_time}"

    cursor.execute("SELECT id, po_number, supplier_name, invoice_no FROM purchase_orders WHERE id = ?", (int(po_id),))
    po_row = cursor.fetchone()
    if not po_row:
        raise ValueError("Purchase order not found.")
    po_number = po_row[1]
    supplier_name = (po_row[2] or "").strip()

    cursor.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM purchase_receipt_logs")
    next_grn_seq = int(cursor.fetchone()[0] or 1)
    grn_number = f"GRN-{next_grn_seq:05d}"

    cursor.execute("""
        SELECT id, product_id, product_name, ordered_qty, received_qty, unit_cost
        FROM purchase_order_items
        WHERE po_id = ?
        ORDER BY id ASC
    """, (int(po_id),))
    po_items = cursor.fetchall()

    normalized_map = {}
    for k, v in (receive_map or {}).items():
        try:
            normalized_map[int(k)] = float(v or 0.0)
        except (TypeError, ValueError):
            continue

    total_received_now = 0.0
    received_summary_parts = []
    received_amount_total = 0.0

    for item_id, pid, pname, ordered_qty, already_rec, unit_cost in po_items:
        ordered_f = float(ordered_qty or 0.0)
        already_f = float(already_rec or 0.0)
        pending_f = max(0.0, ordered_f - already_f)

        req_now = max(0.0, normalized_map.get(int(item_id), 0.0))
        if req_now <= 0 or pending_f <= 0:
            continue

        actual_rec = min(req_now, pending_f)
        actual_rec_clean = _clean_qty_val(actual_rec)
        new_rec_total = _clean_qty_val(already_f + actual_rec_clean)

        cursor.execute(
            "UPDATE purchase_order_items SET received_qty = ? WHERE id = ?",
            (new_rec_total, int(item_id)),
        )

        cursor.execute("""
            INSERT INTO purchase_receipt_logs (
                po_id, po_item_id, product_id, product_name, received_qty, received_date, grn_number, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (int(po_id), int(item_id), int(pid), pname, actual_rec_clean, rec_date, grn_number, rec_ts))

        cursor.execute(
            "SELECT name, barcode, category, stock, sku_code, unit, pack_size FROM products WHERE id = ?",
            (int(pid),),
        )
        prod_row = cursor.fetchone()
        if prod_row:
            p_name = prod_row[0] or pname
            p_barcode = prod_row[1] or ""
            p_category = prod_row[2] or "Essentials"
            prev_stock = float(prod_row[3] or 0.0)
            p_code = prod_row[4] or f"SG-{int(pid):04d}"
            p_unit = prod_row[5] or "pcs"
            p_pack = prod_row[6] or ""
            disp_unit = f"{p_pack} ({p_unit})" if (p_pack and p_pack.lower() != p_unit.lower()) else p_unit
            new_stock = _clean_qty_val(prev_stock + float(actual_rec_clean))

            if unit_cost and float(unit_cost) > 0:
                cursor.execute(
                    """
                    UPDATE products
                    SET stock = ?, cost_price = ?, supplier_name = COALESCE(NULLIF(?, ''), supplier_name)
                    WHERE id = ?
                    """,
                    (new_stock, float(unit_cost), supplier_name, int(pid)),
                )
            else:
                cursor.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock, int(pid)))

            _sync_linked_weight_variants(cursor, int(pid))

            record_inventory_track(
                cursor,
                conn,
                product_id=int(pid),
                barcode=p_barcode,
                product_name=p_name,
                category=p_category,
                movement_type="PURCHASED",
                qty_change=abs(float(actual_rec_clean)),
                stock_after=new_stock,
                source=f"{grn_number} ({supplier_name or po_number})",
                reference_id=f"{po_number} • {rec_date}",
                item_code=p_code,
                unit=disp_unit,
            )

        total_received_now += float(actual_rec_clean)
        received_amount_total += round(float(actual_rec_clean) * float(unit_cost or 0.0), 2)
        received_summary_parts.append(f"{pname} (x{actual_rec_clean})")

    if total_received_now > 0:
        cursor.execute("""
            INSERT INTO purchases (supplier_name, invoice_no, items_summary, total_amount, timestamp)
            VALUES (?, ?, ?, ?, ?)
        """, (
            supplier_name or "PO Supplier",
            f"{grn_number} / {po_number}",
            ", ".join(received_summary_parts),
            round(received_amount_total, 2),
            rec_ts,
        ))

    cursor.execute("SELECT ordered_qty, received_qty FROM purchase_order_items WHERE po_id = ?", (int(po_id),))
    all_lines = cursor.fetchall()
    all_done = bool(all_lines) and all(float(r[1] or 0.0) + 1e-9 >= float(r[0] or 0.0) for r in all_lines)
    any_rec = any(float(r[1] or 0.0) > 0 for r in all_lines)
    new_status = "Complete" if all_done else ("Partially GRN" if any_rec else "OPEN")

    cursor.execute("UPDATE purchase_orders SET status = ? WHERE id = ?", (new_status, int(po_id)))
    conn.commit()
    return _clean_qty_val(total_received_now), new_status, po_number, grn_number


def _list_purchase_orders(cursor, conn):
    _ensure_purchase_order_tables(cursor, conn)
    cursor.execute("""
        SELECT id, po_number, supplier_name, invoice_no, order_date, status, created_at
        FROM purchase_orders
        ORDER BY id DESC
    """)
    orders = []
    for po_id, po_no, sup, inv_no, o_date, status, created_at in cursor.fetchall():
        cursor.execute("""
            SELECT id, product_id, product_name, ordered_qty, received_qty, unit_cost
            FROM purchase_order_items
            WHERE po_id = ?
            ORDER BY id ASC
        """, (po_id,))
        po_line_items = []
        total_ordered = 0.0
        total_received = 0.0
        for item_id, pid, pname, o_qty, r_qty, u_cost in cursor.fetchall():
            o_f = float(o_qty or 0.0)
            r_f = float(r_qty or 0.0)
            p_f = max(0.0, o_f - r_f)
            total_ordered += o_f
            total_received += r_f
            po_line_items.append({
                "id": item_id,
                "product_id": pid,
                "product_name": pname,
                "ordered_qty": _clean_qty_val(o_f),
                "received_qty": _clean_qty_val(r_f),
                "pending_qty": _clean_qty_val(p_f),
                "unit_cost": float(u_cost or 0.0),
            })

        cursor.execute("""
            SELECT product_name, received_qty, received_date, COALESCE(grn_number, '')
            FROM purchase_receipt_logs
            WHERE po_id = ?
            ORDER BY id DESC
        """, (po_id,))
        grn_logs = [
            {
                "product_name": lr[0],
                "received_qty": _clean_qty_val(lr[1]),
                "received_date": lr[2],
                "grn_number": lr[3],
            }
            for lr in cursor.fetchall()
        ]

        orders.append({
            "id": po_id,
            "po_number": po_no,
            "supplier_name": sup or "",
            "invoice_no": inv_no or "",
            "order_date": o_date,
            "status": status,
            "created_at": created_at,
            "total_ordered": _clean_qty_val(total_ordered),
            "total_received": _clean_qty_val(total_received),
            "total_pending": _clean_qty_val(max(0.0, total_ordered - total_received)),
            "items": list(po_line_items),
            "logs": list(grn_logs),
        })
    return orders


def _sync_linked_weight_variants(cursor, base_id):
    if not base_id:
        return
    cursor.execute(
        "SELECT price, mrp, cost_price, stock, gst_rate, hsn_code, supplier_name, image_url, COALESCE(is_best_deal, 0) FROM products WHERE id = ?",
        (base_id,)
    )
    base = cursor.fetchone()
    if not base:
        return
    b_price, b_mrp, b_cost, b_stock, b_gst, b_hsn, b_sup, b_img, b_deal = base
    b_price = float(b_price or 0.0)
    b_mrp = float(b_mrp or b_price)
    b_cost = float(b_cost or 0.0)
    b_stock = float(b_stock or 0.0)
    b_deal_flag = 1 if (int(b_deal or 0) == 1 or b_mrp > b_price) else 0

    cursor.execute("SELECT id, COALESCE(weight_kg, 1.0) FROM products WHERE base_product_id = ?", (base_id,))
    variants = cursor.fetchall()
    for v_id, w_kg in variants:
        mult = float(w_kg or 1.0)
        if mult <= 0:
            mult = 1.0
        v_price = round(b_price * mult, 2)
        v_mrp = round(b_mrp * mult, 2)
        v_cost = round(b_cost * mult, 2)
        v_stock = int(b_stock // mult)
        v_deal = 1 if (b_deal_flag == 1 or v_mrp > v_price) else 0
        cursor.execute("""
            UPDATE products
            SET price = ?, mrp = ?, cost_price = ?, stock = ?, gst_rate = ?,
                hsn_code = ?, supplier_name = ?, is_best_deal = ?,
                image_url = COALESCE(NULLIF(?, ''), image_url)
            WHERE id = ?
        """, (v_price, v_mrp, v_cost, v_stock, b_gst, b_hsn, b_sup, v_deal, b_img or "", v_id))


def _fetch_filtered_gst_bills(cursor, conn):
    _ensure_bill_numbers(cursor, conn)
    returns_map = _fetch_bill_returns_map(cursor, conn)

    fy_filter = (request.args.get("fy") or "ALL").strip()
    start_date = (request.args.get("start_date") or "").strip()
    end_date = (request.args.get("end_date") or "").strip()
    search_q = (request.args.get("q") or "").strip().lower()

    cursor.execute("""
        SELECT id, bill_no, customer_name, items_summary, subtotal, gst_amount, total_amount, timestamp
        FROM bills
        ORDER BY id DESC
    """)
    raw_rows = cursor.fetchall()

    all_fys = set()
    filtered_bills = []
    taxable_total = 0.0
    gst_total = 0.0
    grand_total = 0.0

    for r in raw_rows:
        b_no = str(r["bill_no"] or r["id"])
        raw_ts = str(r["timestamp"] or "").strip()
        ts_parts = raw_ts.split(" ")
        b_date = ts_parts[0] if ts_parts and ts_parts[0] else ""
        b_time = ts_parts[1].replace("IST", "") if len(ts_parts) > 1 and ts_parts[1] else ""

        if len(b_no) == 16 and b_no.isdigit():
            fy_code = b_no[:4]
        else:
            fy_code = _get_indian_financial_year(_parse_bill_dt(raw_ts))
        fy_label = f"FY {fy_code[:2]}-{fy_code[2:4]}"
        all_fys.add(fy_label)

        if fy_filter and fy_filter != "ALL" and fy_label != fy_filter:
            continue
        if start_date and b_date and b_date < start_date:
            continue
        if end_date and b_date and b_date > end_date:
            continue
        if search_q:
            haystack = f"{b_no} {r['items_summary'] or ''} {r['customer_name'] or ''}".lower()
            if search_q not in haystack:
                continue

        ret_info = returns_map.get(int(r["id"]), {"ret_sub": 0.0, "ret_gst": 0.0, "ret_tot": 0.0})
        sub_val, _, _, gst_val, tot_val = _reconcile_bill_amounts(
            float(r["subtotal"] or 0.0) + ret_info["ret_sub"],
            float(r["gst_amount"] or 0.0) + ret_info["ret_gst"],
            float(r["total_amount"] or 0.0) + ret_info["ret_tot"],
        )
        net_sub = round(max(0.0, sub_val - ret_info["ret_sub"]), 2)
        net_gst = round(max(0.0, gst_val - ret_info["ret_gst"]), 2)
        net_tot = round(max(0.0, tot_val - ret_info["ret_tot"]), 2)

        taxable_total += net_sub
        gst_total += net_gst
        grand_total += net_tot

        filtered_bills.append({
            "id": r["id"],
            "bill_no": b_no,
            "fy_label": fy_label,
            "customer_name": r["customer_name"] or "Walking Customer",
            "items_summary": r["items_summary"] or "",
            "subtotal": net_sub,
            "gst_amount": net_gst,
            "total_amount": net_tot,
            "returned_amount": ret_info["ret_tot"],
            "date": b_date or "—",
            "time": b_time or "—",
            "timestamp": raw_ts,
        })

    sorted_fys = sorted(all_fys, reverse=True)
    return (
        filtered_bills,
        round(taxable_total, 2),
        round(gst_total, 2),
        round(grand_total, 2),
        sorted_fys,
        {
            "fy": fy_filter,
            "start_date": start_date,
            "end_date": end_date,
            "q": request.args.get("q", "").strip(),
        },
    )


@admin_bp.route("/admin_login", methods=["GET", "POST"])
def admin_login():
    next_url = request.args.get("next") or request.form.get("next") or ""

    if request.method == "DELETE":
        from flask import jsonify
        if not session.get("is_admin"):
            return jsonify({"ok": False, "error": "Admin session required."}), 401
        payload = request.get_json(silent=True) or request.form or {}
        v_name = str(payload.get("vendor_name") or request.args.get("vendor_name") or "").strip()
        if not v_name:
            return jsonify({"ok": False, "error": "Vendor name required"}), 400
        conn_del = _connect_db(row_factory=False)
        try:
            cur_del = conn_del.cursor()
            cur_del.execute("CREATE TABLE IF NOT EXISTS deleted_default_vendors (vendor_name TEXT PRIMARY KEY)")
            cur_del.execute("INSERT OR IGNORE INTO deleted_default_vendors (vendor_name) VALUES (?)", (v_name.lower(),))
            cur_del.execute("DELETE FROM vendor_master WHERE LOWER(TRIM(vendor_name)) = LOWER(TRIM(?))", (v_name,))
            deleted_count = cur_del.rowcount or 0
            conn_del.commit()
        finally:
            conn_del.close()
        return jsonify({"ok": True, "deleted": deleted_count, "vendor_name": v_name})

    if request.method == "POST":
        passcode = request.form.get("passcode")
        if passcode and ADMIN_PASSCODE and hmac.compare_digest(str(passcode), ADMIN_PASSCODE):
            session["is_admin"] = True
            if _is_safe_next_url(next_url):
                return redirect(next_url)
            return redirect(url_for("pos.pos_terminal"))
        else:
            flash("❌ Incorrect Admin Passcode!")
    return render_template("admin_login.html", next_url=next_url)


@admin_bp.route("/admin_logout")
def admin_logout():
    session.pop("is_admin", None)
    session.pop("item_master_unlocked", None)
    flash("Logged out of Admin ERP successfully.")
    return redirect(url_for("customer.customer_shop"))


@admin_bp.route("/api/unread_orders_count")
@admin_required
def unread_orders_count():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_order_columns(cursor, conn)
    cursor.execute("""
        SELECT COUNT(*) FROM bills
        WHERE LOWER(TRIM(COALESCE(order_status, 'Unpacked'))) != 'packed'
          AND (
              LOWER(TRIM(COALESCE(order_source, ''))) IN ('online', 'apk', 'web', 'customer')
              OR (
                  TRIM(COALESCE(delivery_address, '')) != ''
                  AND LOWER(TRIM(COALESCE(customer_name, ''))) != 'walking customer'
              )
          )
    """)
    count = cursor.fetchone()[0] or 0
    conn.close()
    return {"count": int(count)}


@admin_bp.route("/api/low_stock_count")
@admin_required
def low_stock_count():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)
    cursor.execute("""
        SELECT COUNT(*)
        FROM products
        WHERE COALESCE(is_active, 1) = 1
          AND stock <= COALESCE(reorder_level, 15)
    """)
    count = cursor.fetchone()[0] or 0
    conn.close()
    return {"count": int(count)}


@admin_bp.route("/api/expiring_batches_count")
@admin_required
def expiring_batches_count():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    cutoff_date = (_nagpur_now() + timedelta(days=30)).strftime("%Y-%m-%d")
    cursor.execute("""
        SELECT COUNT(*)
        FROM products
        WHERE COALESCE(is_active, 1) = 1
          AND COALESCE(stock, 0) > 0
          AND expiry_date IS NOT NULL
          AND TRIM(expiry_date) != ''
          AND TRIM(expiry_date) <= ?
    """, (cutoff_date,))
    count = cursor.fetchone()[0] or 0
    conn.close()
    return {"count": int(count)}


@admin_bp.route("/api/latest_inventory_tracks")
@admin_required
def latest_inventory_tracks():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    ensure_inventory_track_table(cursor, conn)

    cursor.execute("SELECT MAX(id) AS max_id, COUNT(*) AS total_count FROM inventory_tracks")
    row = cursor.fetchone()
    max_id = int(row["max_id"] or 0) if row else 0
    total_count = int(row["total_count"] or 0) if row else 0

    conn.close()
    return {"max_id": max_id, "total_count": total_count}


@admin_bp.route("/categories", methods=["GET", "POST"])
@admin_required
def manage_categories():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    ensure_categories_table(cursor, conn)

    if request.method == "POST":
        action = (request.form.get("action") or "add").strip().lower()
        name = (request.form.get("name") or "").strip()
        emoji = (request.form.get("emoji") or "🛒").strip() or "🛒"
        sort_order = int(float(request.form.get("sort_order") or 0))

        if action == "add":
            if not name:
                flash("❌ Category name is required.")
            else:
                try:
                    next_order = sort_order if sort_order > 0 else (
                        cursor.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 FROM categories").fetchone()[0] or 1
                    )
                    cursor.execute("""
                        INSERT INTO categories (name, emoji, sort_order, is_active)
                        VALUES (?, ?, ?, 1)
                        ON CONFLICT(name) DO UPDATE SET
                            emoji = excluded.emoji,
                            sort_order = excluded.sort_order,
                            is_active = 1
                    """, (name, emoji, next_order))
                    conn.commit()
                    flash(f"✅ Category '{name}' saved and synced to storefront & APK!")
                except Exception as e:
                    flash(f"❌ Category Error: {str(e)}")

        elif action == "edit":
            cat_id = int(request.form.get("cat_id") or 0)
            if not name:
                flash("❌ Category name cannot be empty.")
            elif cat_id > 0:
                try:
                    cursor.execute("SELECT name FROM categories WHERE id = ?", (cat_id,))
                    existing = cursor.fetchone()
                    if existing:
                        old_name = existing["name"]
                        cursor.execute("""
                            UPDATE categories
                            SET name = ?, emoji = ?, sort_order = ?, is_active = 1
                            WHERE id = ?
                        """, (name, emoji, sort_order, cat_id))
                        if old_name != name:
                            sync_category_name(cursor, conn, old_name=old_name, new_name=name, new_emoji=emoji)
                        else:
                            conn.commit()
                        flash(f"✅ Category updated to '{name}' and synced to storefront & APK!")
                except sqlite3.IntegrityError:
                    flash(f"❌ Another category already uses the name '{name}'.")
                except Exception as e:
                    flash(f"❌ Update Error: {str(e)}")

        elif action == "delete":
            cat_id = int(request.form.get("cat_id") or 0)
            if cat_id > 0:
                try:
                    cursor.execute("SELECT name FROM categories WHERE id = ?", (cat_id,))
                    existing = cursor.fetchone()
                    if existing:
                        cat_name = existing["name"]
                        cursor.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
                        if cat_name != "Essentials":
                            cursor.execute("UPDATE products SET category = 'Essentials' WHERE category = ?", (cat_name,))
                        conn.commit()
                        flash(f"🗑️ Category '{cat_name}' removed and linked products moved to Essentials.")
                except Exception as e:
                    flash(f"❌ Delete Error: {str(e)}")

        conn.close()
        return redirect(url_for("admin.manage_categories"))

    cursor.execute("""
        SELECT c.id, c.name, COALESCE(c.emoji, '🛒') AS emoji, COALESCE(c.sort_order, 0) AS sort_order,
               COUNT(p.id) AS item_count
        FROM categories c
        LEFT JOIN products p ON LOWER(TRIM(p.category)) = LOWER(TRIM(c.name))
        WHERE COALESCE(c.is_active, 1) = 1
        GROUP BY c.id, c.name, c.emoji, c.sort_order
        ORDER BY c.sort_order ASC, c.id ASC
    """)
    categories = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return render_template("admin_categories.html", categories=categories, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/categories/edit/<int:cat_id>", methods=["POST"])
@admin_required
def edit_category_route(cat_id):
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    ensure_categories_table(cursor, conn)

    name = (request.form.get("name") or "").strip()
    emoji = (request.form.get("emoji") or "🛒").strip() or "🛒"
    sort_order = int(float(request.form.get("sort_order") or 0))

    if not name:
        flash("❌ Category name cannot be empty.")
        conn.close()
        return redirect(url_for("admin.manage_categories"))

    try:
        cursor.execute("SELECT name FROM categories WHERE id = ?", (cat_id,))
        existing = cursor.fetchone()
        if existing:
            old_name = existing["name"]
            cursor.execute("""
                UPDATE categories
                SET name = ?, emoji = ?, sort_order = CASE WHEN ? > 0 THEN ? ELSE sort_order END, is_active = 1
                WHERE id = ?
            """, (name, emoji, sort_order, sort_order, cat_id))
            if old_name != name:
                sync_category_name(cursor, conn, old_name=old_name, new_name=name, new_emoji=emoji)
            else:
                conn.commit()
            flash(f"✅ Category '{name}' updated and synced to storefront & APK!")
    except sqlite3.IntegrityError:
        flash(f"❌ Category '{name}' already exists.")
    except Exception as e:
        flash(f"❌ Category Edit Error: {str(e)}")
    finally:
        conn.close()

    return redirect(url_for("admin.manage_categories"))


@admin_bp.route("/categories/delete/<int:cat_id>", methods=["POST"])
@admin_required
def delete_category_route(cat_id):
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    ensure_categories_table(cursor, conn)

    try:
        cursor.execute("SELECT name FROM categories WHERE id = ?", (cat_id,))
        existing = cursor.fetchone()
        if existing:
            cat_name = existing["name"]
            cursor.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
            if cat_name != "Essentials":
                cursor.execute("UPDATE products SET category = 'Essentials' WHERE category = ?", (cat_name,))
            conn.commit()
            flash(f"🗑️ Category '{cat_name}' deleted and synced to storefront & APK!")
    except Exception as e:
        flash(f"❌ Category Delete Error: {str(e)}")
    finally:
        conn.close()

    return redirect(url_for("admin.manage_categories"))


@admin_bp.route("/offers", methods=["GET", "POST"])
@admin_required
def manage_offers():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)
    ensure_offers_table(cursor, conn)

    if request.method == "POST":
        try:
            title = (request.form.get("title") or "").strip()
            offer_type = (request.form.get("offer_type") or "BOGO_SAME").strip()
            trigger_product_id = int(request.form.get("trigger_product_id") or 0)
            buy_qty = float(request.form.get("buy_qty") or 1)
            raw_free_id = (request.form.get("free_product_id") or "").strip()
            free_product_id = int(raw_free_id) if raw_free_id.isdigit() else 0
            free_qty = float(request.form.get("free_qty") or 1)
            valid_until = (request.form.get("valid_until") or "2099-12-31").strip() or "2099-12-31"
            is_active = 1 if request.form.get("is_active") == "1" else 0

            if offer_type == "BOGO_SAME" or free_product_id <= 0:
                free_product_id = trigger_product_id

            if not title or trigger_product_id <= 0 or free_product_id <= 0:
                flash("❌ Please enter an offer title and select valid products.")
            elif buy_qty <= 0 or free_qty <= 0:
                flash("❌ Buy quantity and Free quantity must be greater than 0.")
            else:
                cursor.execute("""
                    INSERT INTO offers (
                        title, offer_type, trigger_product_id, buy_qty,
                        free_product_id, free_qty, is_active, valid_until
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    title, offer_type, trigger_product_id, buy_qty,
                    free_product_id, free_qty, is_active, valid_until
                ))
                conn.commit()
                flash(f"✅ Offer '{title}' created successfully!")
        except Exception as e:
            flash(f"❌ Offer Error: {str(e)}")

        conn.close()
        return redirect(url_for("admin.manage_offers"))

    cursor.execute("""
        SELECT id, name, pack_size, price, stock
        FROM products
        ORDER BY name ASC, id ASC
    """)
    products = [dict(r) for r in cursor.fetchall()]

    cursor.execute("""
        SELECT o.*,
               tp.name AS trigger_name, tp.pack_size AS trigger_pack,
               fp.name AS free_name, fp.pack_size AS free_pack
        FROM offers o
        LEFT JOIN products tp ON tp.id = o.trigger_product_id
        LEFT JOIN products fp ON fp.id = o.free_product_id
        ORDER BY o.id DESC
    """)
    offers = [dict(r) for r in cursor.fetchall()]
    conn.close()

    return render_template(
        "offers.html",
        products=products,
        offers=offers,
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/offers/toggle/<int:offer_id>")
@admin_required
def toggle_offer(offer_id):
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    ensure_offers_table(cursor, conn)
    cursor.execute("""
        UPDATE offers
        SET is_active = CASE WHEN COALESCE(is_active, 1) = 1 THEN 0 ELSE 1 END
        WHERE id = ?
    """, (offer_id,))
    conn.commit()
    conn.close()
    flash("✅ Offer status updated!")
    return redirect(url_for("admin.manage_offers"))


@admin_bp.route("/offers/delete/<int:offer_id>", methods=["POST"])
@admin_required
def delete_offer(offer_id):
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    ensure_offers_table(cursor, conn)
    cursor.execute("DELETE FROM offers WHERE id = ?", (offer_id,))
    conn.commit()
    conn.close()
    flash("🗑️ Offer removed.")
    return redirect(url_for("admin.manage_offers"))


@admin_bp.route("/online_orders")
@admin_required
def online_orders():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()

    _ensure_order_columns(cursor, conn)
    _ensure_bill_numbers(cursor, conn)

    cursor.execute("""
        SELECT * FROM bills
        WHERE LOWER(TRIM(COALESCE(order_source, ''))) IN ('online', 'apk', 'web', 'customer')
           OR (
               TRIM(COALESCE(delivery_address, '')) != ''
               AND LOWER(TRIM(COALESCE(customer_name, ''))) != 'walking customer'
           )
        ORDER BY id DESC
    """)
    raw_orders = cursor.fetchall()
    conn.close()

    unpacked_orders = []
    packed_orders = []

    for r in raw_orders:
        try:
            tot = float(r["total_amount"]) if r["total_amount"] is not None else 0.0
        except (ValueError, TypeError):
            tot = 0.0

        addr = ""
        if "delivery_address" in r.keys() and r["delivery_address"]:
            addr = str(r["delivery_address"]).strip()

        bill_no = r["bill_no"] if "bill_no" in r.keys() and r["bill_no"] else str(r["id"])
        raw_status = (r["order_status"] if "order_status" in r.keys() and r["order_status"] else "Unpacked").strip()
        status_val = "Packed" if raw_status.lower() == "packed" else "Unpacked"

        order = {
            "id": r["id"],
            "bill_no": bill_no,
            "display_id": bill_no,
            "customer_name": r["customer_name"] or "Online Customer",
            "customer_phone": r["customer_phone"] or "N/A",
            "delivery_address": addr or "Not Specified",
            "items_summary": r["items_summary"] or "",
            "total_amount": tot,
            "payment_mode": r["payment_mode"] or "Cash",
            "timestamp": r["timestamp"] or "",
            "order_status": status_val
        }

        if status_val == "Packed":
            packed_orders.append(order)
        else:
            unpacked_orders.append(order)

    return render_template(
        "online_orders.html",
        unpacked_orders=unpacked_orders,
        packed_orders=packed_orders,
        admin_navbar=ADMIN_NAVBAR_SNIPPET
    )


@admin_bp.route("/pack_order/<int:order_id>")
@admin_required
def pack_order(order_id):
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)
    cursor.execute("SELECT bill_no FROM bills WHERE id = ?", (order_id,))
    row = cursor.fetchone()
    label = row[0] if row and row[0] else str(order_id)
    cursor.execute("UPDATE bills SET order_status = 'Packed' WHERE id = ?", (order_id,))
    conn.commit()
    conn.close()
    flash(f"Order {label} marked as Packed successfully!")
    return redirect(url_for("admin.online_orders"))


@admin_bp.route("/item_master/unlock", methods=["GET", "POST"])
@admin_required
def unlock_item_master():
    if request.method == "POST":
        entered = (request.form.get("password") or "").strip()
        if entered == ITEM_MASTER_PASSCODE:
            session["item_master_unlocked"] = True
            flash("🔓 Item Master unlocked!")
            return redirect(url_for("admin.item_master"))
        flash("❌ Incorrect Item Master password!")

    return render_template(
        "item_master_lock.html",
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/item_master/lock")
@admin_required
def lock_item_master():
    session.pop("item_master_unlocked", None)
    flash("🔒 Item Master locked.")
    return redirect(url_for("admin.item_master"))


@admin_bp.route("/api/item_master/upload_photo", methods=["POST"])
@admin_bp.route("/api/product_images/upload_photo", methods=["POST"])
@admin_required
def api_upload_item_photo():
    data = request.get_json(silent=True) or request.form or {}
    try:
        img_url = _save_captured_product_photo(
            data.get("image_data") or data.get("photo") or "",
            label=data.get("name") or data.get("sku_code") or "item",
        )
        return {"ok": True, "image_url": img_url}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}, 400
@admin_bp.route("/item_master/add_all_fmcg", methods=["POST"])
@admin_required
@item_master_lock_required
def add_all_fmcg_products():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    added_count = 0
    skipped_count = 0
    root_id_by_name = {}

    try:
        for item in FMCG_ALL_PRODUCTS:
            clean_name = str(item.get("name") or "").strip()
            clean_pack = str(item.get("pack_size") or "").strip()
            name_key = clean_name.lower()

            cursor.execute(
                "SELECT id FROM products WHERE LOWER(TRIM(name)) = LOWER(TRIM(?)) AND LOWER(TRIM(COALESCE(pack_size, ''))) = LOWER(TRIM(?))",
                (clean_name, clean_pack),
            )
            existing = cursor.fetchone()
            if existing:
                if clean_pack == "1 kg":
                    root_id_by_name[name_key] = int(existing["id"])
                skipped_count += 1
                continue

            base_pid = root_id_by_name.get(name_key) if item.get("link_to_root") else None
            resolved_img = str(item.get("image_url") or "").strip() or _resolve_auto_product_image(
                name=clean_name,
                brand=item.get("brand") or "",
                category=item.get("category") or "",
                pack_size=clean_pack,
            )

            new_id, _, _, _ = _insert_single_product_record(cursor, {
                **item,
                "base_product_id": base_pid,
                "image_url": resolved_img,
                "auto_barcode": True,
                "is_online": 1,
                "is_active": 1,
            })
            if clean_pack == "1 kg" and name_key not in root_id_by_name:
                root_id_by_name[name_key] = int(new_id)
            added_count += 1

        conn.commit()
        flash(f"✅ Added {added_count} mart FMCG products & variants ({skipped_count} already existed). Edit any details in Item Master!")
    except Exception as exc:
        conn.rollback()
        flash(f"❌ Add All FMCG Error: {str(exc)}")
    finally:
        conn.close()

    return redirect(url_for("admin.item_master"))


@admin_bp.route("/item_master/auto_fetch_images", methods=["POST"])
@admin_required
@item_master_lock_required
def auto_fetch_item_master_images():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    overwrite_existing = request.form.get("overwrite") == "1"
    updated_count = 0

    try:
        cursor.execute("SELECT id, name, brand, category, pack_size, image_url FROM products ORDER BY id ASC")
        rows = cursor.fetchall()
        for r in rows:
            cur_img = str(r["image_url"] or "").strip()
            if cur_img and not overwrite_existing:
                continue
            resolved_url = _resolve_auto_product_image(
                name=r["name"] or "",
                brand=r["brand"] or "",
                category=r["category"] or "",
                pack_size=r["pack_size"] or "",
            )
            if resolved_url and resolved_url != cur_img:
                cursor.execute("UPDATE products SET image_url = ? WHERE id = ?", (resolved_url, int(r["id"])))
                _sync_linked_weight_variants(cursor, int(r["id"]))
                updated_count += 1

        conn.commit()
        flash(f"✅ Auto-fetched images for {updated_count} product(s) in Item Master!")
    except Exception as exc:
        conn.rollback()
        flash(f"❌ Auto-Fetch Images Error: {str(exc)}")
    finally:
        conn.close()

    return redirect(url_for("admin.item_master"))


@admin_bp.route("/api/item_master/resolve_image", methods=["POST"])
@admin_required
@item_master_lock_required
def api_resolve_item_image():
    data = request.get_json(silent=True) or request.form or {}
    url = _resolve_auto_product_image(
        name=data.get("name") or "",
        brand=data.get("brand") or "",
        category=data.get("category") or "",
        pack_size=data.get("pack_size") or "",
    )
    return {"ok": True, "image_url": url}


@admin_bp.route("/api/item_master/generate", methods=["POST"])
@admin_required
@item_master_lock_required
def api_generate_item_master_products():
    data = request.get_json(silent=True) or request.form or {}
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    try:
        created = _generate_products_batch(
            cursor,
            conn,
            base_name=data.get("base_name") or data.get("name") or "Generated Product",
            count=data.get("count") or data.get("qty") or 5,
            start_index=data.get("start_index") or 1,
            sku_prefix=data.get("sku_prefix") or "SG",
            category=data.get("category") or "Essentials",
            brand=data.get("brand") or "",
            pack_size=data.get("pack_size") or "1 pc",
            unit=data.get("unit") or "pcs",
            price=data.get("price") or 100.0,
            mrp=data.get("mrp") or 0.0,
            cost_price=data.get("cost_price") or 0.0,
            price_step=data.get("price_step") or 0.0,
            gst_rate=data.get("gst_rate") or 5.0,
            hsn_code=data.get("hsn_code") or "",
            stock=data.get("stock") or 20,
            reorder_level=data.get("reorder_level") or 10,
            supplier_name=data.get("supplier_name") or "",
            batch_no=data.get("batch_no") or "AUTO-GEN",
            expiry_date=data.get("expiry_date") or "2027-12-31",
            rack_location=data.get("rack_location") or "Rack-1 Shelf A",
            is_online=data.get("is_online", 1),
            is_active=data.get("is_active", 1),
            auto_barcode=data.get("auto_barcode", True) in (True, 1, "1", "on", "true", "True"),
        )
        conn.close()
        return {"ok": True, "created_count": len(created), "products": created}
    except Exception as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": str(exc)}, 400


@admin_bp.route("/item_master", methods=["GET", "POST"])
@admin_required
@item_master_lock_required
def item_master():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    if request.method == "POST":
        action = (request.form.get("action") or "create").strip().lower()
        try:
            if action == "generate_bulk":
                created = _generate_products_batch(
                    cursor,
                    conn,
                    base_name=request.form.get("gen_base_name") or request.form.get("name") or "Item Master Product",
                    count=request.form.get("gen_count") or 5,
                    start_index=request.form.get("gen_start_index") or 1,
                    sku_prefix=request.form.get("gen_sku_prefix") or "SG",
                    category=request.form.get("category") or "Essentials",
                    brand=request.form.get("brand") or "",
                    pack_size=request.form.get("pack_size") or "1 pc",
                    unit=request.form.get("unit") or "pcs",
                    price=request.form.get("price") or 100.0,
                    mrp=request.form.get("mrp") or 0.0,
                    cost_price=request.form.get("cost_price") or 0.0,
                    price_step=request.form.get("gen_price_step") or 0.0,
                    gst_rate=request.form.get("gst_rate") or 5.0,
                    hsn_code=request.form.get("hsn_code") or "",
                    stock=request.form.get("stock") or 20,
                    reorder_level=request.form.get("reorder_level") or 15,
                    supplier_name=request.form.get("supplier_name") or "",
                    batch_no=request.form.get("batch_no") or "AUTO-GEN",
                    expiry_date=request.form.get("expiry_date") or "2027-12-31",
                    rack_location=request.form.get("rack_location") or "Rack-1 Shelf A",
                    is_online=request.form.get("is_online", "1"),
                    is_active=request.form.get("is_active", "1"),
                    auto_barcode=request.form.get("auto_barcode", "1") in ("1", "on", "true", "True"),
                )
                flash(f"✅ Generated {len(created)} new product(s) with unique SKUs & barcodes in Item Master!")
                conn.close()
                return redirect(url_for("admin.item_master"))

            elif action == "create":
                raw_base_id = (request.form.get("base_product_id") or "").strip()
                base_product_id = int(raw_base_id) if raw_base_id.isdigit() else None

                root_row = None
                if base_product_id:
                    cursor.execute("SELECT * FROM products WHERE id = ?", (base_product_id,))
                    root_row = cursor.fetchone()

                if root_row:
                    root = dict(root_row)
                    entered_price_raw = (request.form.get("price") or "").strip()
                    price = _safe_float(entered_price_raw, _safe_float(root.get("price"), 0.0)) if entered_price_raw != "" else _safe_float(root.get("price"), 0.0)

                    barcode = (request.form.get("barcode") or "").strip()
                    sku_code = (request.form.get("sku_code") or "").strip()
                    name = (request.form.get("name") or root.get("name") or "").strip()
                    pack_size = (request.form.get("pack_size") or root.get("pack_size") or "").strip()
                    brand = (request.form.get("brand") or root.get("brand") or "").strip()
                    supplier_name = (request.form.get("supplier_name") or root.get("supplier_name") or "").strip()
                    category = (request.form.get("category") or root.get("category") or "Essentials").strip()
                    unit = (request.form.get("unit") or root.get("unit") or "pcs").strip()

                    weight_kg = _safe_float(request.form.get("weight_kg"), _safe_float(root.get("weight_kg"), 1.0))
                    if weight_kg <= 0:
                        weight_kg = 1.0

                    mrp = _safe_float(root.get("mrp") or root.get("price"), price)
                    cost_price = _safe_float(root.get("cost_price"), 0.0)
                    gst_rate = _safe_float(root.get("gst_rate"), 5.0)
                    hsn_code = (root.get("hsn_code") or "").strip()
                    stock = _safe_int(root.get("stock"), 0)
                    reorder_level = _safe_int(root.get("reorder_level"), 15)
                    batch_no = (root.get("batch_no") or "GENERAL").strip()
                    expiry_date = (root.get("expiry_date") or "2027-12-31").strip()
                    rack_location = (root.get("rack_location") or "Rack-1 Shelf A").strip()
                    image_url = (request.form.get("image_url") or "").strip()
                    is_online = _safe_int(root.get("is_online"), 1)
                    is_active = _safe_int(root.get("is_active"), 1)
                    is_best_deal = 1 if (_safe_int(root.get("is_best_deal"), 0) == 1 or mrp > price) else 0
                else:
                    barcode = (request.form.get("barcode") or "").strip()
                    sku_code = (request.form.get("sku_code") or "").strip()
                    name = (request.form.get("name") or "").strip()
                    brand = (request.form.get("brand") or "").strip()
                    pack_size = (request.form.get("pack_size") or "").strip()
                    supplier_name = (request.form.get("supplier_name") or "").strip()
                    category = (request.form.get("category") or "Essentials").strip()
                    unit = (request.form.get("unit") or "pcs").strip()
                    weight_kg = _safe_float(request.form.get("weight_kg"), 1.0)
                    if weight_kg <= 0:
                        weight_kg = 1.0

                    mrp = _safe_float(request.form.get("mrp"), 0.0)
                    price = _safe_float(request.form.get("price"), 0.0)
                    cost_price = _safe_float(request.form.get("cost_price"), 0.0)
                    gst_rate = _safe_float(request.form.get("gst_rate"), 5.0)
                    hsn_code = (request.form.get("hsn_code") or "").strip()
                    stock = _safe_int(request.form.get("stock"), 0)
                    reorder_level = _safe_int(request.form.get("reorder_level"), 15)
                    batch_no = (request.form.get("batch_no") or "GENERAL").strip()
                    expiry_date = (request.form.get("expiry_date") or "2027-12-31").strip()
                    rack_location = (request.form.get("rack_location") or "Rack-1 Shelf A").strip()
                    image_url = (request.form.get("image_url") or "").strip()
                    is_online = 1 if request.form.get("is_online") in ("1", "on", "true", "True") else 0
                    is_active = 1 if request.form.get("is_active") in ("1", "on", "true", "True") else 0
                    deal_requested = request.form.get("is_best_deal") in ("1", "on", "true", "True")

                    if mrp <= 0:
                        mrp = price

                    is_best_deal = 1 if (deal_requested or mrp > price) else 0

                auto_bc = request.form.get("auto_barcode") in ("1", "on", "true", "True")
                new_id, saved_name, saved_sku, saved_bc = _insert_single_product_record(cursor, {
                    "barcode": barcode,
                    "sku_code": sku_code,
                    "auto_barcode": auto_bc,
                    "name": name,
                    "brand": brand,
                    "pack_size": pack_size,
                    "supplier_name": supplier_name,
                    "category": category,
                    "unit": unit,
                    "mrp": mrp,
                    "price": price,
                    "cost_price": cost_price,
                    "gst_rate": gst_rate,
                    "hsn_code": hsn_code,
                    "stock": stock,
                    "reorder_level": reorder_level,
                    "batch_no": batch_no,
                    "expiry_date": expiry_date,
                    "rack_location": rack_location,
                    "image_url": image_url,
                    "is_online": is_online,
                    "is_active": is_active,
                    "is_best_deal": is_best_deal,
                    "base_product_id": base_product_id,
                    "weight_kg": weight_kg,
                })
                conn.commit()
                flash(f"✅ Item '{saved_name}' [{saved_sku}] added to Item Master (ID #{new_id})!")

            elif action == "update":
                prod_id = _safe_int(request.form.get("prod_id"), 0)
                if prod_id <= 0:
                    raise ValueError("Invalid product ID for update.")
                barcode = (request.form.get("barcode") or "").strip()
                sku_code = (request.form.get("sku_code") or "").strip() or f"SG-{prod_id:04d}"
                name = (request.form.get("name") or "").strip()
                if not name:
                    raise ValueError("Product name cannot be empty.")
                brand = (request.form.get("brand") or "").strip()
                pack_size = (request.form.get("pack_size") or "").strip()
                supplier_name = (request.form.get("supplier_name") or "").strip()
                category = (request.form.get("category") or "Essentials").strip()
                unit = (request.form.get("unit") or "pcs").strip()
                raw_base_id = (request.form.get("base_product_id") or "").strip()
                base_product_id = int(raw_base_id) if raw_base_id.isdigit() else None
                weight_kg = _safe_float(request.form.get("weight_kg"), 1.0)
                if weight_kg <= 0:
                    weight_kg = 1.0

                mrp = _safe_float(request.form.get("mrp"), 0.0)
                price = _safe_float(request.form.get("price"), 0.0)
                cost_price = _safe_float(request.form.get("cost_price"), 0.0)
                gst_rate = _safe_float(request.form.get("gst_rate"), 5.0)
                hsn_code = (request.form.get("hsn_code") or "").strip()
                stock = _safe_int(request.form.get("stock"), 0)
                reorder_level = _safe_int(request.form.get("reorder_level"), 15)
                batch_no = (request.form.get("batch_no") or "GENERAL").strip()
                expiry_date = (request.form.get("expiry_date") or "2027-12-31").strip()
                rack_location = (request.form.get("rack_location") or "Rack-1 Shelf A").strip()
                image_url = (request.form.get("image_url") or "").strip()
                is_online = 1 if request.form.get("is_online") == "1" else 0
                is_active = 1 if request.form.get("is_active") == "1" else 0
                deal_requested = request.form.get("is_best_deal") in ("1", "on", "true", "True")

                if base_product_id:
                    cursor.execute(
                        "SELECT price, mrp, cost_price, stock FROM products WHERE id = ?",
                        (base_product_id,)
                    )
                    b_row = cursor.fetchone()
                    if b_row:
                        b_price = _safe_float(b_row["price"], 0.0)
                        b_mrp = _safe_float(b_row["mrp"], b_price)
                        b_cost = _safe_float(b_row["cost_price"], 0.0)
                        b_stock = _safe_float(b_row["stock"], 0.0)
                        price = round(b_price * weight_kg, 2)
                        mrp = round(b_mrp * weight_kg, 2)
                        cost_price = round(b_cost * weight_kg, 2)
                        stock = int(b_stock // weight_kg)

                if mrp <= 0:
                    mrp = price

                is_best_deal = 1 if (deal_requested or mrp > price) else 0

                cursor.execute("""
                    UPDATE products
                    SET barcode = ?, sku_code = ?, name = ?, brand = ?, pack_size = ?, supplier_name = ?,
                        category = ?, unit = ?, mrp = ?, price = ?, cost_price = ?, gst_rate = ?, hsn_code = ?,
                        stock = ?, reorder_level = ?, batch_no = ?, expiry_date = ?, rack_location = ?,
                        image_url = ?, is_online = ?, is_active = ?, is_best_deal = ?, base_product_id = ?, weight_kg = ?
                    WHERE id = ?
                """, (
                    barcode, sku_code, name, brand, pack_size, supplier_name,
                    category, unit, mrp, price, cost_price, gst_rate, hsn_code,
                    stock, reorder_level, batch_no, expiry_date, rack_location,
                    image_url, is_online, is_active, is_best_deal, base_product_id, weight_kg, prod_id
                ))

                _sync_linked_weight_variants(cursor, prod_id)
                conn.commit()
                flash(f"✅ Item Master updated for '{name}'!")

            elif action == "delete":
                prod_id = _safe_int(request.form.get("prod_id"), 0)
                if prod_id > 0:
                    cursor.execute("UPDATE products SET base_product_id = NULL WHERE base_product_id = ?", (prod_id,))
                    cursor.execute("DELETE FROM products WHERE id = ?", (prod_id,))
                    conn.commit()
                    flash("🗑️ Item deleted from Item Master.")

        except Exception as e:
            conn.rollback()
            flash(f"❌ Item Master Error: {str(e)}")

        conn.close()
        return redirect(url_for("admin.item_master"))

    sold_map = {}
    try:
        cursor.execute("SELECT LOWER(TRIM(item_name)) AS key_name, SUM(qty) AS sold_qty, SUM(COALESCE(total, qty * price)) AS sold_rev FROM bill_items GROUP BY LOWER(TRIM(item_name))")
        for sr in cursor.fetchall():
            if sr["key_name"]:
                sold_map[sr["key_name"]] = {
                    "qty": int(sr["sold_qty"] or 0),
                    "rev": round(float(sr["sold_rev"] or 0.0), 2)
                }
    except sqlite3.OperationalError:
        pass

    cursor.execute("SELECT * FROM products ORDER BY id DESC")
    raw_products = cursor.fetchall()
    conn.close()

    items = []
    total_realized_profit = 0.0
    for p in raw_products:
        d = dict(p)
        price = float(d.get("price") or 0.0)
        mrp = float(d.get("mrp") or price)
        cost = float(d.get("cost_price") or 0.0)
        gst_rate = float(d.get("gst_rate") or 0.0)

        unit_profit = round(price - cost, 2) if cost > 0 else 0.0
        included_gst = round((price * gst_rate) / (100.0 + gst_rate), 2) if gst_rate > 0 else 0.0
        net_unit_profit = round((price - included_gst) - cost, 2) if cost > 0 else 0.0
        margin_pct = round(((price - cost) / price) * 100.0, 1) if price > 0 and cost > 0 else 0.0

        sold_info = sold_map.get((d.get("name") or "").strip().lower(), {"qty": 0, "rev": 0.0})
        units_sold = sold_info["qty"]
        earned_revenue = round(sold_info["rev"] if sold_info["rev"] > 0 else (units_sold * price), 2)
        earned_profit = round(units_sold * unit_profit, 2) if cost > 0 else earned_revenue
        total_realized_profit += earned_profit

        d["price"] = price
        d["mrp"] = mrp
        d["cost_price"] = cost
        d["unit_profit"] = unit_profit
        d["net_unit_profit"] = net_unit_profit
        d["margin_pct"] = margin_pct
        d["units_sold"] = units_sold
        d["earned_revenue"] = earned_revenue
        d["earned_profit"] = earned_profit
        d["can_delete"] = units_sold <= 0
        d["sku_code"] = d.get("sku_code") or f"SG-{d['id']:04d}"
        d["brand"] = d.get("brand") or ""
        d["pack_size"] = d.get("pack_size") or ""
        d["supplier_name"] = d.get("supplier_name") or ""
        d["unit"] = d.get("unit") or "pcs"
        d["hsn_code"] = d.get("hsn_code") or ""
        d["reorder_level"] = int(d.get("reorder_level") if d.get("reorder_level") is not None else 15)
        d["is_online"] = int(d.get("is_online") if d.get("is_online") is not None else 1)
        d["is_active"] = int(d.get("is_active") if d.get("is_active") is not None else 1)
        d["is_best_deal"] = int(d.get("is_best_deal") if d.get("is_best_deal") is not None else (1 if mrp > price else 0))
        d["image_url"] = d.get("image_url") or ""
        d["base_product_id"] = d.get("base_product_id")
        d["weight_kg"] = float(d.get("weight_kg") or 1.0)
        items.append(d)

    return render_template(
        "item_master.html",
        items=items,
        total_realized_profit=round(total_realized_profit, 2),
        admin_navbar=ADMIN_NAVBAR_SNIPPET
    )


@admin_bp.route("/item_master/print_barcode/<int:prod_id>")
@admin_required
@item_master_lock_required
def print_item_barcode(prod_id):
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    cursor.execute("SELECT * FROM products WHERE id = ?", (prod_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        flash("❌ Product not found.")
        return redirect(url_for("admin.item_master"))

    item = dict(row)

    barcode_val = (item.get("barcode") or "").strip()
    if not barcode_val:
        barcode_val = _generate_unique_barcode(cursor, prod_id)
        cursor.execute("UPDATE products SET barcode = ? WHERE id = ?", (barcode_val, prod_id))
        conn.commit()

    store_title = "Shree Super Mart"
    try:
        cursor.execute("SELECT value FROM store_settings WHERE key = 'store_name'")
        s_row = cursor.fetchone()
        if s_row and s_row[0]:
            store_title = s_row[0].strip().title()
    except sqlite3.OperationalError:
        pass

    conn.close()

    copies = max(1, min(200, _safe_int(request.args.get("copies"), 1)))
    pack_display = (item.get("pack_size") or item.get("unit") or "1 pcs").strip()
    expiry_display = (item.get("expiry_date") or "--").strip() or "--"

    label_data = {
        "id": item["id"],
        "store_name": store_title,
        "name": (item.get("name") or "Product").strip(),
        "nwt": pack_display,
        "mrp": float(item.get("mrp") or item.get("price") or 0.0),
        "sp": float(item.get("price") or 0.0),
        "exp": expiry_display,
        "barcode": barcode_val,
        "sku_code": (item.get("sku_code") or f"SG-{prod_id:04d}").strip(),
    }

    return render_template(
        "print_barcode.html",
        item=label_data,
        copies=copies,
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/item_master/toggle/<int:prod_id>/<string:field>")
@admin_required
@item_master_lock_required
def toggle_item_master_flag(prod_id, field):
    if field not in ("is_online", "is_active", "is_best_deal"):
        return redirect(url_for("admin.item_master"))
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)
    cursor.execute(f"UPDATE products SET {field} = CASE WHEN COALESCE({field}, 0) = 1 THEN 0 ELSE 1 END WHERE id = ?", (prod_id,))
    conn.commit()
    conn.close()
    flash("Updated item visibility/deal status!")
    return redirect(url_for("admin.item_master"))


@admin_bp.route("/item_master/export_csv")
@admin_required
@item_master_lock_required
def export_item_master_csv():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)
    cursor.execute("SELECT * FROM products ORDER BY id ASC")
    rows = cursor.fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    headers = [
        "id", "sku_code", "barcode", "name", "brand", "pack_size", "supplier_name",
        "category", "unit", "mrp", "price", "cost_price", "gst_rate", "hsn_code",
        "stock", "reorder_level", "batch_no", "expiry_date", "rack_location",
        "is_online", "is_active", "is_best_deal", "image_url", "base_product_id", "weight_kg"
    ]
    writer.writerow(headers)
    for r in rows:
        d = dict(r)
        writer.writerow([d.get(h, "") for h in headers])

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=Swaraj_Grocery_Item_Master.csv"}
    )


@admin_bp.route("/item_master/import_csv", methods=["POST"])
@admin_required
@item_master_lock_required
def import_item_master_csv():
    file = request.files.get("csv_file")
    if not file or not file.filename:
        flash("❌ Please choose a CSV file to upload.")
        return redirect(url_for("admin.item_master"))

    try:
        stream = io.StringIO(file.stream.read().decode("utf-8-sig"), newline=None)
        reader = csv.DictReader(stream)
        conn = _connect_db(row_factory=False)
        cursor = conn.cursor()
        _ensure_item_master_columns(cursor, conn)

        updated_count = 0
        inserted_count = 0

        for row in reader:
            name = (row.get("name") or "").strip()
            if not name:
                continue
            barcode = (row.get("barcode") or "").strip()
            sku_code = (row.get("sku_code") or "").strip()
            brand = (row.get("brand") or "").strip()
            pack_size = (row.get("pack_size") or "").strip()
            supplier_name = (row.get("supplier_name") or "").strip()
            category = (row.get("category") or "Essentials").strip()
            unit = (row.get("unit") or "pcs").strip()
            price = _safe_float(row.get("price"), 0.0)
            mrp = _safe_float(row.get("mrp"), price)
            cost_price = _safe_float(row.get("cost_price"), 0.0)
            gst_rate = _safe_float(row.get("gst_rate"), 5.0)
            hsn_code = (row.get("hsn_code") or "").strip()
            stock = _safe_int(row.get("stock"), 0)
            reorder_level = _safe_int(row.get("reorder_level"), 15)
            batch_no = (row.get("batch_no") or "GENERAL").strip()
            expiry_date = (row.get("expiry_date") or "2027-12-31").strip()
            rack_location = (row.get("rack_location") or "Rack-1 Shelf A").strip()
            is_online = _safe_int(row.get("is_online") if row.get("is_online") not in (None, "") else 1, 1)
            is_active = _safe_int(row.get("is_active") if row.get("is_active") not in (None, "") else 1, 1)
            raw_deal = (row.get("is_best_deal") or "").strip()
            is_best_deal = _safe_int(raw_deal, 1 if mrp > price else 0) if raw_deal != "" else (1 if mrp > price else 0)
            image_url = (row.get("image_url") or "").strip()
            raw_base = (row.get("base_product_id") or "").strip()
            base_product_id = int(float(raw_base)) if raw_base else None
            weight_kg = _safe_float(row.get("weight_kg"), 1.0)
            if weight_kg <= 0:
                weight_kg = 1.0

            existing = None
            if barcode:
                cursor.execute("SELECT id FROM products WHERE TRIM(barcode) = ?", (barcode,))
                existing = cursor.fetchone()
            if not existing and sku_code:
                cursor.execute("SELECT id FROM products WHERE UPPER(TRIM(sku_code)) = ?", (sku_code.upper(),))
                existing = cursor.fetchone()

            if existing:
                cursor.execute("""
                    UPDATE products
                    SET name = ?, brand = ?, pack_size = ?, supplier_name = ?,
                        category = ?, unit = ?, mrp = ?, price = ?, cost_price = ?,
                        gst_rate = ?, hsn_code = ?, stock = ?, reorder_level = ?,
                        batch_no = ?, expiry_date = ?, rack_location = ?,
                        is_online = ?, is_active = ?, is_best_deal = ?,
                        image_url = COALESCE(NULLIF(?, ''), image_url),
                        base_product_id = ?, weight_kg = ?
                    WHERE id = ?
                """, (
                    name, brand, pack_size, supplier_name,
                    category, unit, mrp, price, cost_price,
                    gst_rate, hsn_code, stock, reorder_level,
                    batch_no, expiry_date, rack_location,
                    is_online, is_active, is_best_deal, image_url, base_product_id, weight_kg, existing[0]
                ))
                updated_count += 1
            else:
                _insert_single_product_record(cursor, {
                    "barcode": barcode,
                    "sku_code": sku_code,
                    "auto_barcode": False,
                    "name": name,
                    "brand": brand,
                    "pack_size": pack_size,
                    "supplier_name": supplier_name,
                    "category": category,
                    "unit": unit,
                    "mrp": mrp,
                    "price": price,
                    "cost_price": cost_price,
                    "gst_rate": gst_rate,
                    "hsn_code": hsn_code,
                    "stock": stock,
                    "reorder_level": reorder_level,
                    "batch_no": batch_no,
                    "expiry_date": expiry_date,
                    "rack_location": rack_location,
                    "is_online": is_online,
                    "is_active": is_active,
                    "is_best_deal": is_best_deal,
                    "image_url": image_url,
                    "base_product_id": base_product_id,
                    "weight_kg": weight_kg,
                })
                inserted_count += 1

        conn.commit()
        conn.close()
        flash(f"✅ CSV Import complete: {inserted_count} added, {updated_count} updated.")
    except Exception as e:
        flash(f"❌ CSV Import Error: {str(e)}")

    return redirect(url_for("admin.item_master"))


@admin_bp.route("/inventory", methods=["GET"])
@admin_required
def inventory():
    try:
        conn = _connect_db(row_factory=True)
        cursor = conn.cursor()
        _ensure_item_master_columns(cursor, conn)
        ensure_inventory_track_table(cursor, conn)

        cursor.execute("SELECT * FROM products ORDER BY id DESC")
        products = cursor.fetchall()

        cursor.execute("SELECT * FROM inventory_tracks ORDER BY id DESC LIMIT 500")
        tracks = cursor.fetchall()

        conn.close()
        return render_template(
            "inventory.html",
            products=products,
            tracks=tracks,
            admin_navbar=ADMIN_NAVBAR_SNIPPET
        )
    except Exception as e:
        return f"<h3 style='color:red; padding: 20px;'>Inventory Error: {str(e)}</h3><p style='padding: 0 20px;'><a href='/inventory'>&larr; Return to Inventory</a></p>", 500


@admin_bp.route("/product_images", methods=["GET", "POST"])
@admin_required
def product_images():
    try:
        conn = _connect_db(row_factory=True)
        cursor = conn.cursor()
        _ensure_item_master_columns(cursor, conn)

        if request.method == "POST":
            prod_id = request.form.get("prod_id")
            image_url = request.form.get("image_url", "").strip()

            cursor.execute("UPDATE products SET image_url = ? WHERE id = ?", (image_url, prod_id))
            _sync_linked_weight_variants(cursor, prod_id)
            conn.commit()
            flash("Product image updated successfully for online store!")
            conn.close()
            return redirect(url_for("admin.product_images"))

        cursor.execute("SELECT id, barcode, name, category, image_url FROM products ORDER BY id DESC")
        products = cursor.fetchall()
        conn.close()

        return render_template("product_images.html", products=products, admin_navbar=ADMIN_NAVBAR_SNIPPET)

    except Exception as e:
        return f"<h3 style='color:red;'>Error: {str(e)}</h3><p><a href='/inventory'>Return</a></p>", 500
@admin_bp.route("/khata_limits", methods=["GET", "POST"])
@admin_required
def khata_limits():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_credit_management_tables(cursor, conn)

    if request.method == "POST":
        action = (request.form.get("action") or "set_limit").strip().lower()
        try:
            if action == "repay":
                name = str(request.form.get("name") or "").strip()
                phone = _clean_phone_10(request.form.get("phone"))
                cid_in = str(request.form.get("credit_id") or "").strip().upper()
                amt = float(request.form.get("repay_amount") or 0.0)
                pmode = str(request.form.get("payment_mode") or "UPI").strip()
                note = str(request.form.get("note") or "").strip()
                paid_amt, _, cid, final_name, _ = _apply_khata_repayment(
                    cursor,
                    conn,
                    customer_name=name,
                    customer_phone=phone,
                    credit_id=cid_in,
                    amount=amt,
                    payment_mode=pmode,
                    note=note,
                )
                flash(f"✅ Recorded ₹{paid_amt:.2f} repayment for {final_name} [{cid}]. Available credit limit updated!")

            elif action == "request_increase":
                name = str(request.form.get("name") or "").strip()
                phone = _clean_phone_10(request.form.get("phone"))
                cid_in = str(request.form.get("credit_id") or "").strip().upper()
                add_lim = float(request.form.get("add_limit") or 0.0)
                req_lim = float(request.form.get("requested_limit") or 0.0)
                reason = str(request.form.get("reason") or "").strip()
                req_id, prev_lim, final_req, cid, final_name, _ = _submit_credit_limit_request(
                    cursor,
                    conn,
                    customer_name=name,
                    customer_phone=phone,
                    credit_id=cid_in,
                    requested_limit=req_lim,
                    add_limit=add_lim,
                    reason=reason,
                )
                added_diff = round(max(0.0, final_req - prev_lim), 2)
                flash(
                    f"✅ Limit increase request #{req_id} logged for {final_name} [{cid}]: "
                    f"₹{prev_lim:.2f} + ₹{added_diff:.2f} = ₹{final_req:.2f}."
                )

            elif action == "review_request":
                req_id = int(request.form.get("request_id") or 0)
                decision = str(request.form.get("decision") or "APPROVED").strip()
                add_lim_raw = str(request.form.get("add_limit") or "").strip()
                add_lim = float(add_lim_raw) if add_lim_raw else 0.0
                app_lim_raw = str(request.form.get("approved_limit") or "").strip()
                app_lim = float(app_lim_raw) if app_lim_raw else None
                note = str(request.form.get("admin_note") or "").strip()
                dec_st, fin_lim, cid = _review_credit_limit_request(
                    cursor,
                    conn,
                    request_id=req_id,
                    decision=decision,
                    approved_limit=app_lim,
                    add_limit=add_lim,
                    admin_note=note,
                )
                flash(f"✅ Credit request #{req_id} [{cid}] marked {dec_st} (Limit: ₹{fin_lim:.2f}).")

            else:
                raw_name = str(request.form.get("name") or "").strip()
                raw_phone = str(request.form.get("phone") or "").strip()
                cid_in = str(request.form.get("credit_id") or "").strip().upper()
                add_lim_raw = str(request.form.get("add_limit") or "").strip()
                final_name, clean_phone, cid, existing_c = _verify_credit_identity(
                    cursor,
                    customer_name=raw_name,
                    customer_phone=raw_phone,
                    credit_id=cid_in,
                )
                prev_lim = round(float((existing_c or {}).get("credit_limit") or 2000.0), 2)
                if add_lim_raw:
                    limit = round(prev_lim + float(add_lim_raw or 0.0), 2)
                else:
                    limit = round(float(request.form.get("credit_limit") or 2000.0), 2)
                now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")
                cursor.execute("""
                    INSERT INTO customers (credit_id, name, phone, credit_limit, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        credit_id = ?,
                        name = COALESCE(NULLIF(?, ''), name),
                        credit_limit = ?,
                        updated_at = ?
                """, (cid, final_name, clean_phone, limit, now_str, cid, final_name, limit, now_str))
                conn.commit()
                flash(f"✅ Credit limit set for {final_name} [{cid}] (₹{limit:.2f})!")

        except Exception as exc:
            conn.rollback()
            flash(f"❌ Credit Limit Error: {str(exc)}")

        conn.close()
        return redirect(url_for("admin.khata_limits"))

    credit_stats = _compute_credit_summary_map(cursor, conn)
    cursor.execute("SELECT * FROM customers ORDER BY id DESC")
    customer_rows = []
    for r in cursor.fetchall():
        d = dict(r)
        metrics = _calculate_customer_credit_metrics(
            d.get("credit_limit"),
            d.get("phone"),
            d.get("name"),
            credit_stats,
            credit_id=d.get("credit_id"),
        )
        d.update(metrics)
        if d.get("credit_id") and d.get("id") and str(r["credit_id"] or "").strip().upper() != d["credit_id"]:
            try:
                cursor.execute("UPDATE customers SET credit_id = ? WHERE id = ?", (d["credit_id"], d["id"]))
            except sqlite3.OperationalError:
                pass
        customer_rows.append(d)
    conn.commit()

    cursor.execute("SELECT * FROM credit_limit_requests ORDER BY id DESC")
    limit_requests = [dict(r) for r in cursor.fetchall()]
    cursor.execute("SELECT * FROM khata_repayments ORDER BY id DESC LIMIT 50")
    repayment_logs = [dict(r) for r in cursor.fetchall()]
    conn.close()

    return render_template(
        "limits.html",
        customers=customer_rows,
        limit_requests=limit_requests,
        repayment_logs=repayment_logs,
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/api/record_khata_payment", methods=["POST"])
@admin_required
def api_record_khata_payment():
    data = request.get_json(silent=True) or request.form or {}
    name = str(data.get("name") or data.get("customer_name") or "").strip()
    phone = _clean_phone_10(data.get("phone") or data.get("customer_phone"))
    cid_in = str(data.get("credit_id") or "").strip().upper()
    amt = float(data.get("amount") or data.get("repay_amount") or 0.0)
    pmode = str(data.get("payment_mode") or "UPI").strip()
    note = str(data.get("note") or "").strip()

    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    try:
        paid_amt, paid_at, cid, final_name, clean_phone = _apply_khata_repayment(
            cursor,
            conn,
            customer_name=name,
            customer_phone=phone,
            credit_id=cid_in,
            amount=amt,
            payment_mode=pmode,
            note=note,
        )
        credit_stats = _compute_credit_summary_map(cursor, conn)
        lim = 2000.0
        cursor.execute("SELECT credit_limit, name FROM customers WHERE phone = ?", (clean_phone,))
        c_row = cursor.fetchone()
        if c_row:
            lim = float(c_row["credit_limit"] or 2000.0)
            if not final_name:
                final_name = str(c_row["name"] or "").strip()
        metrics = _calculate_customer_credit_metrics(lim, clean_phone, final_name, credit_stats, credit_id=cid)
        conn.close()
        return {"ok": True, "credit_id": cid, "paid_amount": paid_amt, "paid_at": paid_at, "credit": metrics}
    except Exception as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": str(exc)}, 400


@admin_bp.route("/api/request_credit_limit", methods=["POST"])
def api_request_credit_limit():
    data = request.get_json(silent=True) or request.form or {}
    name = str(data.get("name") or data.get("customer_name") or "").strip()
    phone = _clean_phone_10(data.get("phone") or data.get("customer_phone"))
    cid_in = str(data.get("credit_id") or "").strip().upper()
    add_lim = float(data.get("add_limit") or 0.0)
    req_lim = float(data.get("requested_limit") or data.get("credit_limit") or 0.0)
    reason = str(data.get("reason") or "").strip()

    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    try:
        req_id, curr_lim, final_req, cid, _, _ = _submit_credit_limit_request(
            cursor,
            conn,
            customer_name=name,
            customer_phone=phone,
            credit_id=cid_in,
            requested_limit=req_lim,
            add_limit=add_lim,
            reason=reason,
        )
        conn.close()
        return {
            "ok": True,
            "request_id": req_id,
            "credit_id": cid,
            "current_limit": curr_lim,
            "added_limit": round(max(0.0, final_req - curr_lim), 2),
            "requested_limit": final_req,
            "status": "PENDING",
        }
    except Exception as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": str(exc)}, 400


@admin_bp.route("/api/review_credit_request", methods=["POST"])
@admin_required
def api_review_credit_request():
    data = request.get_json(silent=True) or request.form or {}
    req_id = int(data.get("request_id") or 0)
    decision = str(data.get("decision") or "APPROVED").strip()
    add_lim_raw = str(data.get("add_limit") or "").strip()
    add_lim = float(add_lim_raw) if add_lim_raw else 0.0
    app_lim_raw = str(data.get("approved_limit") or "").strip()
    app_lim = float(app_lim_raw) if app_lim_raw else None
    note = str(data.get("admin_note") or "").strip()

    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    try:
        dec_st, fin_lim, cid = _review_credit_limit_request(
            cursor,
            conn,
            request_id=req_id,
            decision=decision,
            approved_limit=app_lim,
            add_limit=add_lim,
            admin_note=note,
        )
        conn.close()
        return {"ok": True, "request_id": req_id, "credit_id": cid, "status": dec_st, "credit_limit": fin_lim}
    except Exception as exc:
        conn.rollback()
        conn.close()
        return {"ok": False, "error": str(exc)}, 400


@admin_bp.route("/khata")
@admin_required
def khata_ledger():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)

    cursor.execute("""
        SELECT id, bill_no, customer_name, customer_phone, total_amount, timestamp
        FROM bills
        WHERE payment_mode = 'Credit' AND khata_status = 'Unpaid'
        ORDER BY id DESC
    """)
    unpaid_bills = [
        {
            "id": r["id"],
            "bill_no": r["bill_no"] or str(r["id"]),
            "credit_id": _generate_credit_id(r["customer_name"], r["customer_phone"]),
            "customer_name": r["customer_name"],
            "customer_phone": r["customer_phone"],
            "total_amount": r["total_amount"],
            "timestamp": r["timestamp"],
        }
        for r in cursor.fetchall()
    ]

    cursor.execute("SELECT SUM(total_amount) FROM bills WHERE payment_mode = 'Credit' AND khata_status = 'Unpaid'")
    total_khata_due = cursor.fetchone()[0] or 0.0
    conn.close()
    return render_template("khata.html", unpaid_bills=unpaid_bills, total_khata_due=total_khata_due, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/settle_khata/<int:bill_id>")
@admin_required
def settle_khata(bill_id):
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)
    cursor.execute("SELECT bill_no FROM bills WHERE id = ?", (bill_id,))
    row = cursor.fetchone()
    label = row[0] if row and row[0] else str(bill_id)
    cursor.execute("UPDATE bills SET khata_status = 'Paid' WHERE id = ?", (bill_id,))
    conn.commit()
    conn.close()
    flash(f"Khata Bill {label} marked as Paid/Settled!")
    return redirect(url_for("admin.khata_ledger"))


@admin_bp.route("/low_stock")
@admin_required
def low_stock_alert():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)
    cursor.execute("SELECT id, barcode, name, price, stock, batch_no FROM products WHERE COALESCE(is_active, 1) = 1 AND stock <= COALESCE(reorder_level, 15) ORDER BY stock ASC")
    products = cursor.fetchall()
    conn.close()
    return render_template("low_stock.html", products=products, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/purchase", methods=["GET", "POST"])
@admin_bp.route("/purchase_orders", methods=["GET", "POST"])
@admin_required
def purchase_entry():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    try:
        _ensure_item_master_columns(cursor, conn)
        _ensure_purchase_order_tables(cursor, conn)
        ensure_inventory_track_table(cursor, conn)

        if request.method == "POST":
            action = (request.form.get("action") or "create_po").strip()

            try:
                if action == "create_po":
                    supplier_name = (request.form.get("supplier_name") or "").strip()
                    invoice_no = (request.form.get("invoice_no") or "").strip()
                    order_date = (request.form.get("order_date") or _nagpur_now().strftime("%Y-%m-%d")).strip()
                    product_ids = request.form.getlist("product_id[]")
                    ordered_qtys = request.form.getlist("ordered_qty[]")
                    unit_costs = request.form.getlist("unit_cost[]")

                    lines = []
                    for idx, pid_raw in enumerate(product_ids):
                        if not pid_raw:
                            continue
                        qty_val = float(ordered_qtys[idx] or 0) if idx < len(ordered_qtys) else 0.0
                        cost_val = float(unit_costs[idx] or 0) if idx < len(unit_costs) else 0.0
                        if qty_val > 0:
                            cursor.execute("SELECT name FROM products WHERE id = ?", (int(pid_raw),))
                            p_row = cursor.fetchone()
                            pname = p_row[0] if p_row else f"Product #{pid_raw}"
                            lines.append({
                                "product_id": int(pid_raw),
                                "product_name": pname,
                                "ordered_qty": qty_val,
                                "unit_cost": cost_val,
                            })

                    _, po_no = _create_purchase_order(
                        cursor,
                        conn,
                        supplier_name=supplier_name,
                        invoice_no=invoice_no,
                        order_date=order_date,
                        lines=lines,
                    )
                    flash(f"✅ Created Purchase Order {po_no} ({len(lines)} item(s)) with status OPEN.")

                elif action == "receive_po":
                    po_id = int(request.form.get("po_id") or 0)
                    received_date = (request.form.get("received_date") or _nagpur_now().strftime("%Y-%m-%d")).strip()
                    item_ids = request.form.getlist("po_item_id[]")
                    rec_qtys = request.form.getlist("receive_now_qty[]")

                    rec_map = {}
                    for idx, iid_raw in enumerate(item_ids):
                        if not iid_raw:
                            continue
                        val = float(rec_qtys[idx] or 0) if idx < len(rec_qtys) else 0.0
                        rec_map[int(iid_raw)] = val

                    batch_qty, po_status, po_no, grn_no = _receive_purchase_order_items(
                        cursor,
                        conn,
                        po_id=po_id,
                        receive_map=rec_map,
                        received_date=received_date,
                    )
                    if batch_qty > 0:
                        flash(f"✅ {grn_no} recorded for {po_no} on {received_date} (+{batch_qty} units in stock). Status: {po_status}.")
                    else:
                        flash("ℹ️ Enter GRN received quantity (> 0) for at least one item.")

                else:
                    supplier_name = request.form.get("supplier_name")
                    invoice_no = request.form.get("invoice_no")
                    product_id = request.form.get("product_id")
                    qty_added = int(request.form.get("qty") or 0)
                    total_amount = float(request.form.get("total_amount") or 0.0)
                    timestamp = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")

                    cursor.execute("SELECT name, barcode, category, stock, sku_code, unit, pack_size FROM products WHERE id = ?", (product_id,))
                    prod = cursor.fetchone()
                    if prod and qty_added > 0:
                        p_name = prod[0]
                        p_barcode = prod[1] or ""
                        p_category = prod[2] or "Essentials"
                        prev_stock = int(prod[3] or 0)
                        p_code = prod[4] or (f"SG-{int(product_id):04d}" if str(product_id).isdigit() else "")
                        p_unit = prod[5] or "pcs"
                        p_pack = prod[6] or ""
                        disp_unit = f"{p_pack} ({p_unit})" if (p_pack and p_pack.lower() != p_unit.lower()) else p_unit
                        items_summary = f"{p_name} (x{qty_added})"
                        cursor.execute("""
                            INSERT INTO purchases (supplier_name, invoice_no, items_summary, total_amount, timestamp)
                            VALUES (?, ?, ?, ?, ?)
                        """, (supplier_name, invoice_no, items_summary, total_amount, timestamp))
                        cursor.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (qty_added, product_id))
                        if qty_added > 0 and total_amount > 0:
                            unit_cost = round(total_amount / qty_added, 2)
                            cursor.execute("UPDATE products SET cost_price = ?, supplier_name = COALESCE(NULLIF(?, ''), supplier_name) WHERE id = ?", (unit_cost, supplier_name or "", product_id))
                        _sync_linked_weight_variants(cursor, product_id)
                        record_inventory_track(
                            cursor,
                            conn,
                            product_id=product_id,
                            barcode=p_barcode,
                            product_name=p_name,
                            category=p_category,
                            movement_type="PURCHASED",
                            qty_change=abs(float(qty_added)),
                            stock_after=prev_stock + qty_added,
                            source=f"Purchase ({supplier_name or 'Supplier'})",
                            reference_id=invoice_no or "",
                            item_code=p_code,
                            unit=disp_unit,
                        )
                        conn.commit()
                        flash("Purchase recorded, unit cost & inventory stock updated successfully!")
            except Exception as e:
                conn.rollback()
                flash(f"❌ Purchase Error: {str(e)}")

            conn.close()
            return redirect(url_for("admin.purchase_entry"))

        cursor.execute("SELECT id, name, stock FROM products ORDER BY name ASC")
        products = [tuple(r) for r in cursor.fetchall()]
        try:
            cursor.execute("SELECT id, supplier_name, invoice_no, items_summary, total_amount, timestamp FROM purchases ORDER BY id DESC")
            purchases = [tuple(r) for r in cursor.fetchall()]
        except sqlite3.OperationalError:
            purchases = []

        raw_pos = _list_purchase_orders(cursor, conn)
        purchase_orders = []
        for po in raw_pos:
            clean_po = dict(po)
            clean_po["items"] = [dict(x) for x in (po.get("items") or [])]
            clean_po["logs"] = [dict(x) for x in (po.get("logs") or [])]
            purchase_orders.append(clean_po)

        open_pos = [po for po in purchase_orders if po.get("status") != "Complete"]
        completed_pos = [po for po in purchase_orders if po.get("status") == "Complete"]
        conn.close()
        return render_template(
            "purchase.html",
            products=products,
            purchases=purchases,
            purchase_orders=purchase_orders,
            open_pos=open_pos,
            completed_pos=completed_pos,
            today_str=_nagpur_now().strftime("%Y-%m-%d"),
            admin_navbar=ADMIN_NAVBAR_SNIPPET,
        )
    except Exception as e:
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass
        return f"<h3 style='color:red; padding: 20px;'>Purchase / GRN Error: {str(e)}</h3><p style='padding: 0 20px;'><a href='/pos'>&larr; Return to POS</a></p>", 500


@admin_bp.route("/api/bill_items/<int:bill_id>")
@admin_required
def api_get_bill_items(bill_id):
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_bill_returns_table(cursor, conn)

    cursor.execute("SELECT * FROM bills WHERE id = ?", (int(bill_id),))
    bill_row = cursor.fetchone()
    if not bill_row:
        conn.close()
        return {"ok": False, "error": "Bill not found"}, 404

    cursor.execute(
        "SELECT id, item_name, price, qty, gst_rate, total FROM bill_items WHERE bill_id = ? ORDER BY id ASC",
        (int(bill_id),),
    )
    items = []
    for r in cursor.fetchall():
        iname = str(r["item_name"] or "").strip()
        qty_val = float(r["qty"] or 0.0)
        price_val = float(r["price"] or 0.0)
        items.append({
            "id": int(r["id"]),
            "item_name": iname,
            "price": round(price_val, 2),
            "qty": _clean_qty_val(qty_val),
            "max_returnable": _clean_qty_val(qty_val),
            "gst_rate": float(r["gst_rate"] or 0.0),
            "total": round(float(r["total"] or (price_val * qty_val)), 2),
        })

    bill_no = str(bill_row["bill_no"] or bill_row["id"])
    conn.close()
    return {
        "ok": True,
        "bill_id": int(bill_id),
        "bill_no": bill_no,
        "total_amount": round(float(bill_row["total_amount"] or 0.0), 2),
        "items": items,
    }


@admin_bp.route("/daybook")
@admin_required
def daybook():
    try:
        conn = _connect_db(row_factory=True)
        cursor = conn.cursor()
        _ensure_bill_numbers(cursor, conn)
        _ensure_order_columns(cursor, conn)

        cursor.execute("""
            SELECT id, bill_no, customer_name, customer_phone, total_amount,
                   payment_mode, khata_status, COALESCE(order_status, '') AS order_status, timestamp
            FROM bills
            ORDER BY id DESC
        """)
        bills = []
        for r in cursor.fetchall():
            k_status = str(r["khata_status"] or "Paid").strip()
            o_status = str(r["order_status"] or "").strip()
            display_status = o_status if "return" in o_status.lower() else k_status
            bills.append({
                "id": r["id"],
                "bill_no": r["bill_no"] or str(r["id"]),
                "customer_name": r["customer_name"],
                "customer_phone": r["customer_phone"],
                "total_amount": r["total_amount"],
                "payment_mode": r["payment_mode"],
                "khata_status": display_status,
                "timestamp": r["timestamp"],
            })

        cursor.execute("SELECT payment_mode, SUM(total_amount) FROM bills GROUP BY payment_mode")
        totals_by_mode = dict(cursor.fetchall())
        cursor.execute("SELECT SUM(total_amount) FROM bills")
        total_revenue = cursor.fetchone()[0] or 0.0
        cursor.execute("SELECT SUM(amount) FROM expenses")
        total_expenses = cursor.fetchone()[0] or 0.0
        conn.close()
        return render_template(
            "daybook.html",
            bills=bills,
            totals_by_mode=totals_by_mode,
            total_revenue=total_revenue,
            total_expenses=total_expenses,
            admin_navbar=ADMIN_NAVBAR_SNIPPET,
        )
    except Exception as e:
        return f"<h3 style='color:red; padding: 20px;'>Daybook Error: {str(e)}</h3><p style='padding: 0 20px;'><a href='/pos'>&larr; Return to POS</a></p>", 500


@admin_bp.route("/gst_report")
@admin_required
def gst_report():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()

    bills, taxable_total, gst_total, grand_total, available_fys, filters = _fetch_filtered_gst_bills(cursor, conn)
    conn.close()

    return render_template(
        "gst_report.html",
        bills=bills,
        taxable_total=taxable_total,
        gst_total=gst_total,
        grand_total=grand_total,
        available_fys=available_fys,
        filters=filters,
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/gst_report/export_excel")
@admin_required
def export_gst_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()

    bills, taxable_total, gst_total, grand_total, _, filters = _fetch_filtered_gst_bills(cursor, conn)
    conn.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "GST Tax Report"

    ws.merge_cells("A1:I1")
    ws["A1"] = "Shree Super Mart (KATOL STORE) — GST TAX SUMMARY & FILING REPORT"
    ws["A1"].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor="0F766E")
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    ws.merge_cells("A2:I2")
    filter_desc = (
        f"FY: {filters['fy']} | From: {filters['start_date'] or 'Start'} | "
        f"To: {filters['end_date'] or 'Today'} | Generated: {_nagpur_now().strftime('%Y-%m-%d %H:%M:%S IST')}"
    )
    ws["A2"] = filter_desc
    ws["A2"].font = Font(name="Calibri", size=10, italic=True, color="134E4A")
    ws["A2"].fill = PatternFill("solid", fgColor="CCFBF1")
    ws["A2"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[2].height = 20

    headers = [
        "Bill ID (16-Digit)",
        "Financial Year",
        "Date",
        "Time",
        "Items Summary",
        "Taxable Subtotal",
        "CGST",
        "SGST",
        "Total Amount",
    ]
    header_fill = PatternFill("solid", fgColor="1E293B")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    thin_side = Side(style="thin", color="CBD5E1")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    ws.append([])
    ws.append(headers)
    header_row_idx = 4
    ws.row_dimensions[header_row_idx].height = 22
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row_idx, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="right" if col_idx >= 6 else "left", vertical="center")
        cell.border = cell_border

    zebra_fill = PatternFill("solid", fgColor="F8FAFC")
    for idx, b in enumerate(bills, start=1):
        cgst = round(b["gst_amount"] / 2.0, 2)
        sgst = round(b["gst_amount"] - cgst, 2)
        row_vals = [
            b["bill_no"],
            b["fy_label"],
            b["date"],
            b["time"],
            b["items_summary"],
            b["subtotal"],
            cgst,
            sgst,
            b["total_amount"],
        ]
        ws.append(row_vals)
        r_idx = header_row_idx + idx
        for c_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.border = cell_border
            cell.font = Font(name="Calibri", size=10)
            if idx % 2 == 0:
                cell.fill = zebra_fill
            if c_idx >= 6:
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right")

    total_row_idx = header_row_idx + len(bills) + 1
    ws.cell(row=total_row_idx, column=1, value=f"GRAND TOTAL ({len(bills)} Bills)")
    ws.merge_cells(start_row=total_row_idx, start_column=1, end_row=total_row_idx, end_column=5)
    ws.cell(row=total_row_idx, column=6, value=taxable_total)
    ws.cell(row=total_row_idx, column=7, value=round(gst_total / 2.0, 2))
    ws.cell(row=total_row_idx, column=8, value=round(gst_total - round(gst_total / 2.0, 2), 2))
    ws.cell(row=total_row_idx, column=9, value=grand_total)

    total_fill = PatternFill("solid", fgColor="E2E8F0")
    total_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    for c_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=total_row_idx, column=c_idx)
        cell.fill = total_fill
        cell.font = total_font
        cell.border = cell_border
        if c_idx >= 6:
            cell.number_format = "#,##0.00"
            cell.alignment = Alignment(horizontal="right")

    col_widths = [22, 14, 13, 12, 42, 16, 13, 13, 16]
    for i, width in enumerate(col_widths, start=1):
        ws.column_dimensions[ws.cell(row=header_row_idx, column=i).column_letter].width = width

    ws.freeze_panes = "A5"

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"Swaraj_Grocery_GST_Report_{_nagpur_now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@admin_bp.route("/return_bill/<int:bill_id>", methods=["POST"])
@admin_required
def return_bill(bill_id):
    reason = (request.form.get("reason") or "Post-Bill Return / Cancel").strip()
    return_map = {}

    if request.form.get("full_return") == "1":
        conn_q = _connect_db(row_factory=True)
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

    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    try:
        res = _process_bill_return(cursor, conn, bill_id=bill_id, return_qty_by_item=return_map, reason=reason)
        flash(
            f"✅ {res['status']} on Bill {res['bill_no']} ({res['summary']}) — "
            f"Stock restored to inventory & Refund ₹{res['refund_total']:.2f} synced to GST/Tally."
        )
    except Exception as exc:
        conn.rollback()
        flash(f"❌ Return Error: {str(exc)}")
    finally:
        conn.close()

    next_target = request.form.get("next") or url_for("admin.daybook")
    return redirect(next_target if _is_safe_next_url(next_target) else url_for("admin.daybook"))


@admin_bp.route("/tally_report")
@admin_required
def tally_report():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)
    _ensure_order_columns(cursor, conn)
    returns_map = _fetch_bill_returns_map(cursor, conn)

    fy_filter = (request.args.get("fy") or "ALL").strip()
    start_date = (request.args.get("start_date") or "").strip()
    end_date = (request.args.get("end_date") or "").strip()

    cursor.execute("""
        SELECT id, bill_no, customer_name, customer_phone, items_summary,
               subtotal, gst_amount, total_amount, payment_mode, khata_status,
               order_source, timestamp
        FROM bills
        ORDER BY id DESC
    """)
    all_fys = set()
    sales_rows = []
    sales_taxable = 0.0
    sales_gst = 0.0
    sales_total = 0.0

    for r in cursor.fetchall():
        b_no = str(r["bill_no"] or r["id"])
        raw_ts = str(r["timestamp"] or "").strip()
        b_date = raw_ts.split(" ")[0] if raw_ts else ""

        if len(b_no) == 16 and b_no.isdigit():
            fy_code = b_no[:4]
        else:
            fy_code = _get_indian_financial_year(_parse_bill_dt(raw_ts))
        fy_label = f"FY {fy_code[:2]}-{fy_code[2:4]}"
        all_fys.add(fy_label)

        if fy_filter and fy_filter != "ALL" and fy_label != fy_filter:
            continue
        if start_date and b_date and b_date < start_date:
            continue
        if end_date and b_date and b_date > end_date:
            continue

        ret_info = returns_map.get(int(r["id"]), {"ret_sub": 0.0, "ret_gst": 0.0, "ret_tot": 0.0})
        base_sub, _, _, base_gst, base_tot = _reconcile_bill_amounts(
            float(r["subtotal"] or 0.0) + ret_info["ret_sub"],
            float(r["gst_amount"] or 0.0) + ret_info["ret_gst"],
            float(r["total_amount"] or 0.0) + ret_info["ret_tot"],
        )
        sub_val = round(max(0.0, base_sub - ret_info["ret_sub"]), 2)
        gst_val = round(max(0.0, base_gst - ret_info["ret_gst"]), 2)
        tot_val = round(max(0.0, base_tot - ret_info["ret_tot"]), 2)
        cgst_val = round(gst_val / 2.0, 2)
        sgst_val = round(gst_val - cgst_val, 2)

        sales_taxable += sub_val
        sales_gst += gst_val
        sales_total += tot_val

        sales_rows.append({
            "id": r["id"],
            "bill_no": b_no,
            "fy_label": fy_label,
            "date": b_date or "—",
            "tally_date": _format_tally_date(b_date),
            "timestamp": raw_ts,
            "customer_name": r["customer_name"] or "Walking Customer",
            "customer_phone": r["customer_phone"] or "",
            "payment_mode": r["payment_mode"] or "Cash",
            "khata_status": r["khata_status"] or "",
            "order_source": r["order_source"] or "POS",
            "items_summary": r["items_summary"] or "",
            "subtotal": sub_val,
            "cgst": cgst_val,
            "sgst": sgst_val,
            "gst_amount": gst_val,
            "total_amount": tot_val,
            "returned_amount": ret_info["ret_tot"],
        })

    return_rows = []
    return_total = 0.0
    cursor.execute("""
        SELECT br.id, br.bill_id, br.bill_no, br.item_name, br.qty_returned,
               br.refund_subtotal, br.refund_gst, br.refund_total, br.reason, br.returned_at,
               b.customer_name, b.payment_mode
        FROM bill_returns br
        LEFT JOIN bills b ON b.id = br.bill_id
        ORDER BY br.id DESC
    """)
    for rr in cursor.fetchall():
        r_ts = str(rr["returned_at"] or "").strip()
        r_date = r_ts.split(" ")[0] if r_ts else ""
        if start_date and r_date and r_date < start_date:
            continue
        if end_date and r_date and r_date > end_date:
            continue
        r_tot = round(float(rr["refund_total"] or 0.0), 2)
        return_total += r_tot
        return_rows.append({
            "id": rr["id"],
            "bill_id": rr["bill_id"],
            "bill_no": rr["bill_no"],
            "cn_no": f"CN-{int(rr['id']):05d}",
            "date": r_date or "—",
            "tally_date": _format_tally_date(r_date),
            "returned_at": r_ts,
            "customer_name": rr["customer_name"] or "Walking Customer",
            "payment_mode": rr["payment_mode"] or "Cash",
            "item_name": rr["item_name"],
            "qty_returned": _clean_qty_val(rr["qty_returned"]),
            "refund_subtotal": round(float(rr["refund_subtotal"] or 0.0), 2),
            "refund_gst": round(float(rr["refund_gst"] or 0.0), 2),
            "refund_total": r_tot,
            "reason": rr["reason"] or "Customer Return",
        })

    purchase_rows = []
    purchase_total = 0.0
    try:
        cursor.execute("""
            SELECT id, supplier_name, invoice_no, items_summary, total_amount, timestamp
            FROM purchases
            ORDER BY id DESC
        """)
        for pr in cursor.fetchall():
            p_ts = str(pr["timestamp"] or "").strip()
            p_date = p_ts.split(" ")[0] if p_ts else ""
            if start_date and p_date and p_date < start_date:
                continue
            if end_date and p_date and p_date > end_date:
                continue
            amt = round(float(pr["total_amount"] or 0.0), 2)
            purchase_total += amt
            purchase_rows.append({
                "id": pr["id"],
                "date": p_date or "—",
                "tally_date": _format_tally_date(p_date),
                "timestamp": p_ts,
                "supplier_name": pr["supplier_name"] or "Supplier",
                "invoice_no": pr["invoice_no"] or "",
                "items_summary": pr["items_summary"] or "",
                "total_amount": amt,
            })
    except sqlite3.OperationalError:
        pass

    expense_rows = []
    expense_total = 0.0
    try:
        cursor.execute("""
            SELECT id, title, category, amount, timestamp
            FROM expenses
            ORDER BY id DESC
        """)
        for er in cursor.fetchall():
            e_ts = str(er["timestamp"] or "").strip()
            e_date = e_ts.split(" ")[0] if e_ts else ""
            if start_date and e_date and e_date < start_date:
                continue
            if end_date and e_date and e_date > end_date:
                continue
            amt = round(float(er["amount"] or 0.0), 2)
            expense_total += amt
            expense_rows.append({
                "id": er["id"],
                "date": e_date or "—",
                "tally_date": _format_tally_date(e_date),
                "timestamp": e_ts,
                "title": er["title"] or "Expense",
                "category": er["category"] or "General",
                "amount": amt,
            })
    except sqlite3.OperationalError:
        pass

    khata_rows = []
    khata_total = 0.0
    try:
        cursor.execute("""
            SELECT id, bill_no, customer_name, customer_phone, total_amount, timestamp
            FROM bills
            WHERE payment_mode = 'Credit' AND khata_status = 'Unpaid'
            ORDER BY id DESC
        """)
        for kr in cursor.fetchall():
            amt = round(float(kr["total_amount"] or 0.0), 2)
            khata_total += amt
            khata_rows.append({
                "id": kr["id"],
                "bill_no": kr["bill_no"] or str(kr["id"]),
                "customer_name": kr["customer_name"] or "Customer",
                "customer_phone": kr["customer_phone"] or "",
                "total_amount": amt,
                "timestamp": kr["timestamp"] or "",
            })
    except sqlite3.OperationalError:
        pass

    conn.close()

    return render_template(
        "tally_report.html",
        sales_rows=sales_rows,
        return_rows=return_rows,
        purchase_rows=purchase_rows,
        expense_rows=expense_rows,
        khata_rows=khata_rows,
        sales_taxable=round(sales_taxable, 2),
        sales_gst=round(sales_gst, 2),
        sales_total=round(sales_total, 2),
        return_total=round(return_total, 2),
        purchase_total=round(purchase_total, 2),
        expense_total=round(expense_total, 2),
        khata_total=round(khata_total, 2),
        available_fys=sorted(all_fys, reverse=True),
        filters={"fy": fy_filter, "start_date": start_date, "end_date": end_date},
        admin_navbar=ADMIN_NAVBAR_SNIPPET,
    )


@admin_bp.route("/tally_report/export_excel")
@admin_required
def export_tally_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)
    _ensure_order_columns(cursor, conn)
    returns_map = _fetch_bill_returns_map(cursor, conn)

    fy_filter = (request.args.get("fy") or "ALL").strip()
    start_date = (request.args.get("start_date") or "").strip()
    end_date = (request.args.get("end_date") or "").strip()

    wb = Workbook()
    ws_vouch = wb.active
    ws_vouch.title = "Tally Vouchers"

    header_fill = PatternFill("solid", fgColor="1E293B")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    v_headers = [
        "Voucher Date (DD-MM-YYYY)",
        "Voucher Type",
        "Voucher No.",
        "Party / Account Ledger",
        "Contra / Tax / Expense Ledger",
        "Debit (Dr)",
        "Credit (Cr)",
        "Narration",
    ]
    ws_vouch.append(v_headers)
    for c_idx in range(1, len(v_headers) + 1):
        cell = ws_vouch.cell(row=1, column=c_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.border = border
        cell.alignment = Alignment(horizontal="right" if c_idx in (6, 7) else "left")

    row_cursor = 2
    total_debit = 0.0
    total_credit = 0.0

    cursor.execute("""
        SELECT id, bill_no, customer_name, items_summary, subtotal, gst_amount,
               total_amount, payment_mode, order_source, timestamp
        FROM bills
        ORDER BY id ASC
    """)
    for r in cursor.fetchall():
        b_no = str(r["bill_no"] or r["id"])
        raw_ts = str(r["timestamp"] or "").strip()
        b_date = raw_ts.split(" ")[0] if raw_ts else ""
        fy_code = b_no[:4] if (len(b_no) == 16 and b_no.isdigit()) else _get_indian_financial_year(_parse_bill_dt(raw_ts))
        fy_label = f"FY {fy_code[:2]}-{fy_code[2:4]}"

        if fy_filter and fy_filter != "ALL" and fy_label != fy_filter:
            continue
        if start_date and b_date and b_date < start_date:
            continue
        if end_date and b_date and b_date > end_date:
            continue

        ret_info = returns_map.get(int(r["id"]), {"ret_sub": 0.0, "ret_gst": 0.0, "ret_tot": 0.0})
        base_sub, _, _, base_gst, base_tot = _reconcile_bill_amounts(
            float(r["subtotal"] or 0.0) + ret_info["ret_sub"],
            float(r["gst_amount"] or 0.0) + ret_info["ret_gst"],
            float(r["total_amount"] or 0.0) + ret_info["ret_tot"],
        )
        sub_amt = round(max(0.0, base_sub - ret_info["ret_sub"]), 2)
        gst_amt = round(max(0.0, base_gst - ret_info["ret_gst"]), 2)
        tot_amt = round(max(0.0, base_tot - ret_info["ret_tot"]), 2)
        cgst_amt = round(gst_amt / 2.0, 2)
        sgst_amt = round(gst_amt - cgst_amt, 2)

        if tot_amt <= 0 and sub_amt <= 0 and gst_amt <= 0:
            continue

        v_date = _format_tally_date(b_date)
        pmode = (r["payment_mode"] or "Cash").strip()
        party_ledger = (r["customer_name"] or "Walking Customer").strip() if pmode == "Credit" else (
            "Bank / UPI Account" if "upi" in pmode.lower() or "online" in pmode.lower() or "card" in pmode.lower() else "Cash"
        )
        narr = f"{r['order_source'] or 'POS'} ({pmode}) - {r['items_summary'] or ''}".strip()

        ws_vouch.append([v_date, "Sales", b_no, party_ledger, "Sales - Grocery", tot_amt, 0.0, narr])
        ws_vouch.append([v_date, "Sales", b_no, "Sales - Grocery", "Taxable Value", 0.0, sub_amt, f"Invoice {b_no} taxable"])
        total_debit += tot_amt
        total_credit += sub_amt
        row_cursor += 2

        if cgst_amt > 0:
            ws_vouch.append([v_date, "Sales", b_no, "Sales - Grocery", "Output CGST", 0.0, cgst_amt, f"Invoice {b_no} CGST"])
            total_credit += cgst_amt
            row_cursor += 1
        if sgst_amt > 0:
            ws_vouch.append([v_date, "Sales", b_no, "Sales - Grocery", "Output SGST", 0.0, sgst_amt, f"Invoice {b_no} SGST"])
            total_credit += sgst_amt
            row_cursor += 1

    cursor.execute("""
        SELECT br.id, br.bill_no, br.item_name, br.qty_returned,
               br.refund_subtotal, br.refund_gst, br.refund_total, br.reason, br.returned_at,
               b.customer_name, b.payment_mode
        FROM bill_returns br
        LEFT JOIN bills b ON b.id = br.bill_id
        ORDER BY br.id ASC
    """)
    for rr in cursor.fetchall():
        r_ts = str(rr["returned_at"] or "").strip()
        r_date = r_ts.split(" ")[0] if r_ts else ""
        if start_date and r_date and r_date < start_date:
            continue
        if end_date and r_date and r_date > end_date:
            continue
        v_date = _format_tally_date(r_date)
        pmode = (rr["payment_mode"] or "Cash").strip()
        party_ledger = (rr["customer_name"] or "Walking Customer").strip() if pmode == "Credit" else (
            "Bank / UPI Account" if "upi" in pmode.lower() or "online" in pmode.lower() or "card" in pmode.lower() else "Cash"
        )
        r_tot = round(float(rr["refund_total"] or 0.0), 2)
        cn_no = f"CN-{int(rr['id']):05d}"
        narr = f"Credit Note against Bill {rr['bill_no']} — {rr['item_name']} (x{_clean_qty_val(rr['qty_returned'])}) • {rr['reason'] or 'Return'}"
        ws_vouch.append([v_date, "Credit Note", cn_no, "Sales Return / Credit Note", party_ledger, r_tot, r_tot, narr])
        total_debit += r_tot
        total_credit += r_tot
        row_cursor += 1

    try:
        cursor.execute("""
            SELECT id, supplier_name, invoice_no, items_summary, total_amount, timestamp
            FROM purchases
            ORDER BY id ASC
        """)
        for pr in cursor.fetchall():
            p_ts = str(pr["timestamp"] or "").strip()
            p_date = p_ts.split(" ")[0] if p_ts else ""
            if start_date and p_date and p_date < start_date:
                continue
            if end_date and p_date and p_date > end_date:
                continue
            amt = round(float(pr["total_amount"] or 0.0), 2)
            sup = (pr["supplier_name"] or "Supplier").strip()
            ref_no = (pr["invoice_no"] or f"PUR-{pr['id']}").strip()
            narr = f"GRN/Purchase {ref_no} - {pr['items_summary'] or ''}".strip()
            ws_vouch.append([_format_tally_date(p_date), "Purchase", ref_no, "Purchase - Grocery", sup, amt, amt, narr])
            total_debit += amt
            total_credit += amt
            row_cursor += 1
    except sqlite3.OperationalError:
        pass

    try:
        cursor.execute("""
            SELECT id, title, category, amount, timestamp
            FROM expenses
            ORDER BY id ASC
        """)
        for er in cursor.fetchall():
            e_ts = str(er["timestamp"] or "").strip()
            e_date = e_ts.split(" ")[0] if e_ts else ""
            if start_date and e_date and e_date < start_date:
                continue
            if end_date and e_date and e_date > end_date:
                continue
            amt = round(float(er["amount"] or 0.0), 2)
            exp_ledger = (er["category"] or "Indirect Expenses").strip()
            v_no = f"EXP-{er['id']:05d}"
            narr = f"{er['title'] or 'Store Expense'} ({exp_ledger})"
            ws_vouch.append([_format_tally_date(e_date), "Payment", v_no, exp_ledger, "Cash", amt, amt, narr])
            total_debit += amt
            total_credit += amt
            row_cursor += 1
    except sqlite3.OperationalError:
        pass

    for r_idx in range(2, row_cursor):
        for c_idx in range(1, len(v_headers) + 1):
            cell = ws_vouch.cell(row=r_idx, column=c_idx)
            cell.border = border
            cell.font = Font(name="Calibri", size=10)
            if c_idx in (6, 7):
                cell.number_format = "#,##0.00"
                cell.alignment = Alignment(horizontal="right")

    total_fill = PatternFill("solid", fgColor="E2E8F0")
    total_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    ws_vouch.cell(row=row_cursor, column=1, value="TOTAL")
    ws_vouch.merge_cells(start_row=row_cursor, start_column=1, end_row=row_cursor, end_column=5)
    ws_vouch.cell(row=row_cursor, column=6, value=round(total_debit, 2))
    ws_vouch.cell(row=row_cursor, column=7, value=round(total_credit, 2))
    ws_vouch.cell(row=row_cursor, column=8, value="Tally Voucher Schedule Total")
    for c_idx in range(1, len(v_headers) + 1):
        cell = ws_vouch.cell(row=row_cursor, column=c_idx)
        cell.fill = total_fill
        cell.font = total_font
        cell.border = border
        if c_idx in (6, 7):
            cell.number_format = "#,##0.00"
            cell.alignment = Alignment(horizontal="right")

    v_widths = [24, 14, 20, 26, 26, 14, 14, 46]
    for idx, w in enumerate(v_widths, start=1):
        ws_vouch.column_dimensions[ws_vouch.cell(row=1, column=idx).column_letter].width = w
    ws_vouch.freeze_panes = "A2"

    conn.close()

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    filename = f"Swaraj_Grocery_Tally_Report_{_nagpur_now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        output,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@admin_bp.route("/expenses", methods=["GET", "POST"])
@admin_required
def expenses():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    if request.method == "POST":
        title = request.form.get("title")
        amount = float(request.form.get("amount") or 0.0)
        category = request.form.get("category", "General")
        timestamp = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO expenses (title, amount, category, timestamp)
            VALUES (?, ?, ?, ?)
        """, (title, amount, category, timestamp))
        conn.commit()
        flash("Expense recorded successfully!")
    cursor.execute("SELECT * FROM expenses ORDER BY id DESC")
    expense_list = cursor.fetchall()
    cursor.execute("SELECT SUM(amount) FROM expenses")
    total_expenses = cursor.fetchone()[0] or 0.0
    conn.close()
    return render_template("expenses.html", expenses=expense_list, total_expenses=total_expenses, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/profit_loss")
@admin_required
def profit_loss():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    _ensure_item_master_columns(cursor, conn)

    cursor.execute("SELECT SUM(total_amount) FROM bills")
    total_revenue = cursor.fetchone()[0] or 0.0
    cursor.execute("SELECT SUM(total_amount) FROM purchases")
    total_purchases = cursor.fetchone()[0] or 0.0
    cursor.execute("SELECT SUM(amount) FROM expenses")
    total_expenses = cursor.fetchone()[0] or 0.0

    realized_gross_profit = 0.0
    try:
        cursor.execute("""
            SELECT COALESCE(SUM((bi.price - p.cost_price) * bi.qty), 0.0)
            FROM bill_items bi
            JOIN products p ON LOWER(TRIM(bi.item_name)) = LOWER(TRIM(p.name))
            WHERE COALESCE(p.cost_price, 0) > 0
        """)
        realized_gross_profit = float(cursor.fetchone()[0] or 0.0)
    except sqlite3.OperationalError:
        pass

    conn.close()
    net_profit = total_revenue - (total_purchases + total_expenses)
    realized_net_profit = round(realized_gross_profit - total_expenses, 2)
    return render_template(
        "profit_loss.html",
        total_revenue=total_revenue,
        total_purchases=total_purchases,
        total_expenses=total_expenses,
        net_profit=net_profit,
        realized_gross_profit=round(realized_gross_profit, 2),
        realized_net_profit=realized_net_profit,
        admin_navbar=ADMIN_NAVBAR_SNIPPET
    )


@admin_bp.route("/batches")
@admin_required
def batch_tracker():
    conn = _connect_db(row_factory=False)
    cursor = conn.cursor()
    cursor.execute("SELECT id, barcode, name, price, stock, batch_no, expiry_date, rack_location FROM products ORDER BY expiry_date ASC")
    products = cursor.fetchall()
    conn.close()
    return render_template("batches.html", products=products, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/settings", methods=["GET", "POST"])
@admin_required
def store_settings():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("CREATE TABLE IF NOT EXISTS store_settings (key TEXT PRIMARY KEY, value TEXT)")
    if request.method == "POST":
        store_name = request.form.get("store_name", "Shree Super Mart")
        store_address = request.form.get("store_address", "Main Road, Katol, Nagpur, Maharashtra")
        gstin = request.form.get("gstin", "27AAAAA0000A1Z5")
        phone = request.form.get("phone", "9876543210")
        receipt_header = request.form.get("receipt_header", "Thank you for shopping at Shree Super Mart!")
        receipt_footer = request.form.get("receipt_footer", "Goods once sold will be replaced within 3 days.\nNo exchange without bill.\nVisit Again! 🙏")

        for key, val in [
            ("store_name", store_name),
            ("store_address", store_address),
            ("gstin", gstin),
            ("phone", phone),
            ("receipt_header", receipt_header),
            ("receipt_footer", receipt_footer)
        ]:
            cursor.execute("""
                INSERT INTO store_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = ?
            """, (key, val, val))
        conn.commit()
        flash("Bill Header & Footer Settings updated successfully!")

    settings_dict = {}
    try:
        cursor.execute("SELECT key, value FROM store_settings")
        for r in cursor.fetchall():
            if r["key"]:
                settings_dict[r["key"]] = r["value"]
    except sqlite3.OperationalError:
        pass
    conn.close()
    return render_template("settings.html", settings=settings_dict, admin_navbar=ADMIN_NAVBAR_SNIPPET)
@admin_bp.route("/gstr_export")
@admin_required
def gstr_export():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    _ensure_bill_numbers(cursor, conn)

    cursor.execute("SELECT id, bill_no, customer_name, subtotal, gst_amount, total_amount, timestamp FROM bills")
    bills = cursor.fetchall()
    conn.close()

    gstr_data = {
        "gstin": "27AAAAA0000A1Z5",
        "store_name": "Shree Super Mart, Katol",
        "return_period": _nagpur_now().strftime("%m%Y"),
        "b2cs": []
    }
    for b in bills:
        inv_num = b["bill_no"] or f"INV-{b['id']}"
        gstr_data["b2cs"].append({
            "inum": inv_num,
            "idt": b["timestamp"],
            "val": b["total_amount"],
            "pos": "27-Maharashtra",
            "txval": b["subtotal"],
            "iamt": 0.0,
            "camt": round((b["gst_amount"] or 0.0) / 2, 2),
            "samt": round((b["gst_amount"] or 0.0) / 2, 2)
        })
    return Response(json.dumps(gstr_data, indent=4), mimetype="application/json", headers={"Content-Disposition": "attachment;filename=GSTR1_Export.json"})


# --- ADMIN NAVBAR SNIPPET ---
ADMIN_NAVBAR_SNIPPET = """
<style>
    #swaraj-admin-navbar,
    #swaraj-admin-navbar #admin-tabs-bar {
        display: block !important;
        visibility: visible !important;
        opacity: 1 !important;
        max-height: none !important;
        overflow: visible !important;
    }
    #swaraj-admin-navbar {
        margin-top: 12px !important;
    }
    #swaraj-admin-navbar #admin-tabs-bar {
        display: flex !important;
        flex-wrap: wrap !important;
        align-items: center !important;
        gap: 8px !important;
    }
    #swaraj-admin-navbar .admin-nav-tab {
        display: inline-flex !important;
        align-items: center !important;
        visibility: visible !important;
        opacity: 1 !important;
        white-space: nowrap !important;
    }
    .admin-tab-active {
        background-color: #059669 !important;
        color: #FFFFFF !important;
        font-weight: 800 !important;
        box-shadow: 0 0 0 2px rgba(167, 243, 208, 0.55);
    }
    .admin-cat-menu {
        position: absolute;
        top: calc(100% + 6px);
        left: 0;
        min-width: 215px;
        z-index: 9999;
    }
</style>

<div id="swaraj-admin-navbar" class="bg-slate-900 text-white p-4 shadow-xl mt-3 mb-6 rounded-2xl border border-slate-800">
    <div class="flex flex-col sm:flex-row justify-between items-start sm:items-center pb-3 mb-3 border-b border-slate-800 gap-3">
        <div class="flex flex-wrap items-center gap-2.5 min-w-0">
            <span class="text-lg sm:text-xl font-extrabold tracking-wide text-emerald-400 whitespace-nowrap">🛡️ Shree Super Mart ADMIN ERP</span>
            <span class="text-xs bg-emerald-600 text-white px-2.5 py-1 rounded-full font-bold shadow-sm whitespace-nowrap shrink-0">Katol Store</span>
        </div>
        <div class="flex items-center gap-3 text-xs font-mono shrink-0">
            <span class="text-green-400 font-bold whitespace-nowrap">● Secure Admin Mode</span>
            <a href="/admin_logout" class="bg-rose-600 hover:bg-rose-700 text-white px-3 py-1.5 rounded-lg font-bold transition whitespace-nowrap shrink-0">🔒 Logout</a>
        </div>
    </div>

    <div id="admin-tabs-bar" class="flex flex-wrap gap-2 justify-start text-xs font-medium">
        <!-- 1. POS & Orders -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-pos')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-emerald-600 text-emerald-300 hover:text-white font-bold transition shadow-sm gap-1.5">
                🛍️ POS &amp; Orders
                <span id="order-badge" class="bg-rose-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
                <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-pos" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/pos" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-green-600 text-slate-200 hover:text-white transition flex items-center gap-2">🛍️ POS Counter</a>
                <a id="orders-nav-link" href="/online_orders" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-amber-600 text-slate-200 hover:text-white transition flex items-center justify-between gap-2">
                    <span>🔔 Orders</span>
                    <span id="order-badge-sub" class="bg-rose-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
                </a>
</div>
        </div>

        <!-- 2. Catalog -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-catalog')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-teal-600 text-teal-300 hover:text-white font-bold transition shadow-sm gap-1.5">
                🗂️ Catalog <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-catalog" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/categories" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-teal-600 text-slate-200 hover:text-white transition flex items-center gap-2">🏷️ Categories</a>
                <a href="/offers" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-amber-600 text-slate-200 hover:text-white transition flex items-center gap-2">🎁 Offers</a>
                <a href="/item_master" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-emerald-600 text-slate-200 hover:text-white transition flex items-center gap-2">🗂️ Item Master</a>
</div>
        </div>

        <!-- 3. Stock & Purchase -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-stock')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-blue-600 text-sky-300 hover:text-white font-bold transition shadow-sm gap-1.5">
                📦 Stock &amp; Purchase
                <span id="stock-alert-dot" class="w-2 h-2 rounded-full bg-red-500 hidden"></span>
                <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-stock" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/inventory" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-blue-600 text-slate-200 hover:text-white transition flex items-center gap-2">📦 Inventory</a>
                <a href="/low_stock" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-red-600 text-slate-200 hover:text-white transition flex items-center justify-between gap-2">
                    <span>⚠️ Low Stock</span>
                    <span id="low-stock-badge" class="bg-red-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
                </a>
                <a href="/batches" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-orange-600 text-slate-200 hover:text-white transition flex items-center justify-between gap-2">
                    <span>⏳ Batches</span>
                    <span id="expiring-batches-badge" class="bg-orange-600 text-white text-[10px] px-1.5 py-0.5 rounded-full font-extrabold hidden">0</span>
                </a>
                <a href="/purchase" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-indigo-600 text-slate-200 hover:text-white transition flex items-center gap-2">📥 Purchases</a>
            </div>
        </div>

        <!-- 4. Finance & Tax -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-finance')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-amber-600 text-amber-300 hover:text-white font-bold transition shadow-sm gap-1.5">
                💰 Finance &amp; Tax <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-finance" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/khata" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-amber-600 text-slate-200 hover:text-white transition flex items-center gap-2">📒 Khata Dues</a>
                <a href="/khata_limits" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-yellow-600 text-slate-200 hover:text-white transition flex items-center gap-2">🛡️ Credit Limits</a>
                <a href="/daybook" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-purple-600 text-slate-200 hover:text-white transition flex items-center gap-2">📊 Day Book</a>
                <a href="/profit_loss" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-yellow-700 text-slate-200 hover:text-white transition flex items-center gap-2">📈 P&amp;L</a>
                <a href="/gst_report" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-teal-600 text-slate-200 hover:text-white transition flex items-center gap-2">📑 GST Report</a>
                <a href="/tally_report" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-emerald-600 text-slate-200 hover:text-white transition flex items-center gap-2">📊 Tally Report</a>
                <a href="/gstr_export" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-cyan-600 text-slate-200 hover:text-white transition flex items-center gap-2">📥 GSTR JSON</a>
                <a href="/expenses" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-rose-600 text-slate-200 hover:text-white transition flex items-center gap-2">💸 Expenses</a>
            </div>
        </div>

        <!-- 5. Online Store -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-online')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-emerald-600 text-emerald-300 hover:text-white font-bold transition shadow-sm gap-1.5">
                📱 Online Store <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-online" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/apk-users" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-emerald-600 text-slate-200 hover:text-white transition flex items-center gap-2">👥 APK Users</a>
                <a href="/notifications" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-rose-600 text-slate-200 hover:text-white transition flex items-center gap-2">📣 Push Alerts</a>
                <a href="/search-history" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-indigo-600 text-slate-200 hover:text-white transition flex items-center gap-2">🔍 Search History</a>
                <a href="/banners" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-amber-600 text-slate-200 hover:text-white transition flex items-center gap-2">🎨 Banner Editor</a>
                <a href="/product_images" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-teal-600 text-slate-200 hover:text-white transition flex items-center gap-2">🖼️ Online Images</a>
            </div>
        </div>

        <!-- 6. Settings -->
        <div class="admin-cat-wrapper relative inline-block">
            <button type="button" onclick="toggleAdminCatMenu(event, 'cat-menu-settings')"
                class="admin-nav-tab px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 hover:text-white font-bold transition shadow-sm gap-1.5">
                ⚙️ Settings <span class="admin-cat-caret text-[10px]">▾</span>
            </button>
            <div id="cat-menu-settings" class="admin-cat-menu hidden bg-slate-900 border border-slate-700 rounded-xl shadow-2xl p-1.5 flex flex-col gap-1">
                <a href="/settings" class="admin-cat-item px-3 py-2 rounded-lg bg-slate-800/80 hover:bg-slate-700 text-slate-200 hover:text-white transition flex items-center gap-2">⚙️ Bill Settings</a>
            </div>
        </div>
    </div>
</div>

<script>
    (function () {
        const iconHref = '/static/icon-192.png?v=2';
        let link = document.querySelector('link[rel="icon"]');
        if (!link) {
            link = document.createElement('link');
            link.rel = 'icon';
            document.head.appendChild(link);
        }
        link.type = 'image/png';
        link.href = iconHref;
    })();

    function closeAllAdminCatMenus(exceptId) {
        document.querySelectorAll('#swaraj-admin-navbar .admin-cat-menu').forEach(menu => {
            if (menu.id !== exceptId) {
                menu.classList.add('hidden');
                const btn = menu.parentElement?.querySelector('.admin-nav-tab .admin-cat-caret');
                if (btn) btn.innerText = '▾';
            }
        });
    }

    function toggleAdminCatMenu(e, menuId) {
        if (e) e.stopPropagation();
        const menu = document.getElementById(menuId);
        if (!menu) return;
        const willOpen = menu.classList.contains('hidden');
        closeAllAdminCatMenus(willOpen ? menuId : null);
        menu.classList.toggle('hidden', !willOpen);
        const caret = menu.parentElement?.querySelector('.admin-nav-tab .admin-cat-caret');
        if (caret) caret.innerText = willOpen ? '▴' : '▾';
    }

    document.addEventListener('click', function (e) {
        if (!e.target.closest('#swaraj-admin-navbar .admin-cat-wrapper')) {
            closeAllAdminCatMenus(null);
        }
    });

    function ensureAdminTabsVisible() {
        const navbar = document.getElementById('swaraj-admin-navbar');
        if (navbar) {
            navbar.style.display = 'block';
            navbar.style.visibility = 'visible';
            navbar.style.opacity = '1';
        }
        const bar = document.getElementById('admin-tabs-bar');
        if (bar) {
            bar.style.display = 'flex';
            bar.style.flexWrap = 'wrap';
            bar.style.visibility = 'visible';
            bar.style.opacity = '1';
        }
        document.querySelectorAll('#admin-tabs-bar .admin-nav-tab').forEach(tab => {
            tab.style.display = 'inline-flex';
            tab.style.visibility = 'visible';
            tab.style.opacity = '1';
        });
    }

    function setActiveAdminTab(targetLink) {
        ensureAdminTabsVisible();
        document.querySelectorAll('#admin-tabs-bar .admin-nav-tab, .admin-cat-item').forEach(tab => {
            tab.classList.remove('admin-tab-active');
        });
        if (targetLink) {
            targetLink.classList.add('admin-tab-active');
            const catBtn = targetLink.closest('.admin-cat-wrapper')?.querySelector('.admin-nav-tab');
            if (catBtn) catBtn.classList.add('admin-tab-active');
        }
    }

    function syncActiveAdminTab() {
        ensureAdminTabsVisible();
        const currentPath = window.location.pathname || '/';
        const tabs = Array.from(document.querySelectorAll('#admin-tabs-bar a.admin-nav-tab, .admin-cat-item'));
        const matched = tabs.find(tab => {
            try {
                const tabPath = new URL(tab.getAttribute('href'), window.location.origin).pathname;
                if (tabPath === '/purchase' && currentPath === '/purchase_orders') return true; if (tabPath === '/apk-users' && currentPath === '/registered_customers') return true;
                return tabPath === currentPath;
            } catch (e) {
                return false;
            }
        });
        setActiveAdminTab(matched || null);
    }

    document.addEventListener('click', function (e) {
        const clickedTab = e.target.closest('#admin-tabs-bar a.admin-nav-tab, .admin-cat-item');
        if (clickedTab) {
            setActiveAdminTab(clickedTab);
        }
    });

    window.addEventListener('DOMContentLoaded', syncActiveAdminTab);
    window.addEventListener('load', syncActiveAdminTab);
    window.addEventListener('popstate', syncActiveAdminTab);
    window.addEventListener('resize', syncActiveAdminTab);
    setInterval(ensureAdminTabsVisible, 2000);
    syncActiveAdminTab();

    let sharedAudioCtx = null;

    function getAudioContext() {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return null;
        if (!sharedAudioCtx) {
            sharedAudioCtx = new AudioCtx();
        }
        if (sharedAudioCtx.state === 'suspended') {
            sharedAudioCtx.resume().catch(() => {});
        }
        return sharedAudioCtx;
    }

    document.addEventListener('pointerdown', getAudioContext, { passive: true });
    document.addEventListener('keydown', getAudioContext, { passive: true });

    function playTone(ctx, freq, startOffset, duration) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        const now = ctx.currentTime + startOffset;
        osc.type = 'sine';
        osc.frequency.setValueAtTime(freq, now);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.exponentialRampToValueAtTime(0.28, now + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + duration);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now);
        osc.stop(now + duration + 0.02);
    }

    function playBeep() {
        try {
            const ctx = getAudioContext();
            if (!ctx) return;
            playTone(ctx, 880, 0, 0.16);
            playTone(ctx, 1174.66, 0.2, 0.22);
        } catch (e) {
            console.log('Audio Context unsupported or blocked');
        }
    }

    function setOrdersButtonHighlight(active) {
        const link = document.getElementById('orders-nav-link');
        if (!link) return;
        if (active) {
            link.classList.remove('bg-slate-800/80', 'text-slate-200');
            link.classList.add('bg-amber-600', 'hover:bg-amber-700', 'text-white', 'font-bold');
        } else {
            link.classList.remove('bg-amber-600', 'hover:bg-amber-700', 'text-white', 'font-bold');
            link.classList.add('bg-slate-800/80', 'text-slate-200');
        }
    }

    function updateStockAlertDot() {
        const lowCnt = parseInt(document.getElementById('low-stock-badge')?.innerText || '0', 10) || 0;
        const expCnt = parseInt(document.getElementById('expiring-batches-badge')?.innerText || '0', 10) || 0;
        const dot = document.getElementById('stock-alert-dot');
        if (dot) {
            dot.classList.toggle('hidden', (lowCnt + expCnt) <= 0);
        }
    }

    let lastOrderCount = localStorage.getItem('swaraj_last_order_count') !== null
        ? parseInt(localStorage.getItem('swaraj_last_order_count'), 10)
        : null;

    function pollOrders() {
        fetch('/api/unread_orders_count', { cache: 'no-store' })
            .then(res => res.json())
            .then(data => {
                const badge = document.getElementById('order-badge');
                const subBadge = document.getElementById('order-badge-sub');
                const cnt = parseInt(data.count || 0, 10);
                if (lastOrderCount === null) {
                    lastOrderCount = cnt;
                    localStorage.setItem('swaraj_last_order_count', cnt);
                } else if (cnt !== lastOrderCount) {
                    if (cnt > lastOrderCount) {
                        playBeep();
                    }
                    lastOrderCount = cnt;
                    localStorage.setItem('swaraj_last_order_count', cnt);
                }

                if (cnt > 0) {
                    if (badge) {
                        badge.innerText = cnt;
                        badge.classList.remove('hidden');
                    }
                    if (subBadge) {
                        subBadge.innerText = cnt;
                        subBadge.classList.remove('hidden');
                    }
                    setOrdersButtonHighlight(true);
                } else {
                    if (badge) {
                        badge.classList.add('hidden');
                    }
                    if (subBadge) {
                        subBadge.classList.add('hidden');
                    }
                    setOrdersButtonHighlight(false);
                }
            }).catch(err => console.log('Polling error:', err));
    }

    function pollLowStock() {
        fetch('/api/low_stock_count', { cache: 'no-store' })
            .then(res => res.json())
            .then(data => {
                const badge = document.getElementById('low-stock-badge');
                if (!badge) return;
                const cnt = parseInt(data.count || 0, 10);
                if (cnt > 0) {
                    badge.innerText = cnt;
                    badge.classList.remove('hidden');
                } else {
                    badge.classList.add('hidden');
                }
                updateStockAlertDot();
            }).catch(err => {});
    }

    function pollExpiringBatches() {
        fetch('/api/expiring_batches_count', { cache: 'no-store' })
            .then(res => res.json())
            .then(data => {
                const badge = document.getElementById('expiring-batches-badge');
                if (!badge) return;
                const cnt = parseInt(data.count || 0, 10);
                if (cnt > 0) {
                    badge.innerText = cnt;
                    badge.classList.remove('hidden');
                } else {
                    badge.classList.add('hidden');
                }
                updateStockAlertDot();
            }).catch(err => {});
    }

    setInterval(pollOrders, 3000);
    setInterval(pollLowStock, 10000);
    setInterval(pollExpiringBatches, 10000);
    pollOrders();
    pollLowStock();
    pollExpiringBatches();
</script>
"""


@admin_bp.route("/api/vendor_master", methods=["GET", "POST", "DELETE"])
@admin_required
def api_vendor_master():
    import json, sqlite3
    from datetime import datetime
    from flask import request, jsonify

    conn = sqlite3.connect("store_pos.db", timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_vendor_master_table(conn)
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS deleted_default_vendors (vendor_name TEXT PRIMARY KEY)")

        if request.method == "DELETE":
            payload = request.get_json(silent=True) or request.form or {}
            v_name = str(payload.get("vendor_name") or request.args.get("vendor_name") or "").strip()
            if not v_name:
                return jsonify({"ok": False, "error": "Vendor name required"}), 400
            cur.execute(
                "INSERT OR IGNORE INTO deleted_default_vendors (vendor_name) VALUES (?)",
                (v_name.lower(),),
            )
            cur.execute(
                "DELETE FROM vendor_master WHERE LOWER(TRIM(vendor_name)) = LOWER(TRIM(?))",
                (v_name,),
            )
            deleted_count = cur.rowcount or 0
            conn.commit()
            return jsonify({"ok": True, "deleted": deleted_count, "vendor_name": v_name})

        if request.method == "POST":
            payload = request.get_json(silent=True) or request.form or {}
            v_name = str(payload.get("vendor_name") or "").strip()
            ref_prefix = str(payload.get("ref_prefix") or "INV").strip().upper() or "INV"
            raw_skus = payload.get("skus")
            if isinstance(raw_skus, str):
                sku_list = [s.strip() for s in re.split(r"[|,\n]+", raw_skus) if s.strip()][:8]
            elif isinstance(raw_skus, list):
                sku_list = [str(s).strip() for s in raw_skus if str(s).strip()][:8]
            else:
                sku_list = []

            if not v_name:
                return jsonify({"ok": False, "error": "Vendor name required"}), 400

            now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                """
                INSERT INTO vendor_master (vendor_name, ref_prefix, skus_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(vendor_name) DO UPDATE SET
                    ref_prefix = excluded.ref_prefix,
                    skus_json = CASE WHEN excluded.skus_json != '[]' THEN excluded.skus_json ELSE vendor_master.skus_json END,
                    updated_at = excluded.updated_at
                """,
                (v_name, ref_prefix, json.dumps(sku_list), now_s),
            )
            cur.execute("DELETE FROM deleted_default_vendors WHERE vendor_name = ?", (v_name.lower(),))
            conn.commit()
            return jsonify({"ok": True, "vendor_name": v_name, "ref_prefix": ref_prefix, "skus": sku_list})

        cur.execute("SELECT id, vendor_name, ref_prefix, skus_json, updated_at FROM vendor_master ORDER BY vendor_name ASC")
        rows = cur.fetchall()
        cur.execute("SELECT COALESCE(NULLIF(TRIM(sku_code), ''), barcode, CAST(id AS TEXT)) AS sku, name, COALESCE(cost_price, 0) AS cost_price FROM products ORDER BY name ASC")
        items = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT vendor_name FROM deleted_default_vendors")
        deleted_defaults = sorted({str(r[0] or "").strip().lower() for r in cur.fetchall() if r and r[0]})

        deleted_set = set(deleted_defaults)
        vendors = []
        for r in rows:
            vname = str(r["vendor_name"] or "").strip()
            if not vname or vname.lower() in deleted_set:
                continue
            try:
                skus = json.loads(r["skus_json"] or "[]")
            except Exception:
                skus = []
            vendors.append({
                "id": r["id"],
                "vendor_name": vname,
                "ref_prefix": r["ref_prefix"] or "INV",
                "skus": skus,
                "updated_at": r["updated_at"] or "",
            })

        return jsonify({
            "ok": True,
            "vendors": vendors,
            "items": items,
            "deleted_defaults": deleted_defaults,
        })
    finally:
        conn.close()


@admin_bp.route("/api/promo_banners", methods=["GET", "POST"])
@admin_required
def api_promo_banners():
    import sqlite3
    from flask import request, jsonify

    defaults = [
        (1, "SUPER SAVER OFFERS", "Save more on today's Best Deals.", "Special discounted MRP prices & free combo offers", "View Latest Deals", ""),
        (2, "FRESH KATOL DELIVERY", "Farm-Fresh Grains, Dal & Atta.", "Quick doorstep delivery across Katol & Dhantoli", "Shop Essentials", ""),
        (3, "DAILY KITCHEN NEEDS", "Pure Cooking Oils, Salt & Sugar.", "Best everyday rates for your monthly kitchen stock", "Explore Offers", ""),
        (4, "SHREE SUPER MART", "Value Combos & Saver Packs.", "Extra savings on household & grocery combos", "Browse Catalog", ""),
    ]

    conn = sqlite3.connect("store_pos.db", timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS promo_banners (
                slot INTEGER PRIMARY KEY,
                badge TEXT DEFAULT '',
                title TEXT DEFAULT '',
                subtitle TEXT DEFAULT '',
                cta_text TEXT DEFAULT 'Shop Now',
                image_url TEXT DEFAULT '',
                grad_start TEXT DEFAULT '#0f766e',
                grad_end TEXT DEFAULT '#059669'
            )
        """)
        for col_sql in (
            "ALTER TABLE promo_banners ADD COLUMN grad_start TEXT DEFAULT '#0f766e'",
            "ALTER TABLE promo_banners ADD COLUMN grad_end TEXT DEFAULT '#059669'",
        ):
            try:
                cur.execute(col_sql)
            except sqlite3.OperationalError:
                pass
        cur.execute("SELECT COUNT(*) FROM promo_banners")
        if (cur.fetchone()[0] or 0) == 0:
            for row in defaults:
                cur.execute(
                    "INSERT OR IGNORE INTO promo_banners (slot, badge, title, subtitle, cta_text, image_url) VALUES (?, ?, ?, ?, ?, ?)",
                    row,
                )
            conn.commit()

        if request.method == "POST":
            payload = request.get_json(silent=True) or {}
            incoming = payload.get("banners")
            if isinstance(incoming, list):
                for b in incoming[:4]:
                    try:
                        slot_num = int(b.get("slot") or 0)
                    except Exception:
                        slot_num = 0
                    if slot_num < 1 or slot_num > 4:
                        continue
                    cur.execute(
                        """
                        INSERT INTO promo_banners (slot, badge, title, subtitle, cta_text, image_url, grad_start, grad_end)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(slot) DO UPDATE SET
                            badge = excluded.badge,
                            title = excluded.title,
                            subtitle = excluded.subtitle,
                            cta_text = excluded.cta_text,
                            image_url = excluded.image_url,
                            grad_start = excluded.grad_start,
                            grad_end = excluded.grad_end
                        """,
                        (
                            slot_num,
                            str(b.get("badge") or "").strip(),
                            str(b.get("title") or "").strip(),
                            str(b.get("subtitle") or "").strip(),
                            str(b.get("cta_text") or "Shop Now").strip(),
                            str(b.get("image_url") or "").strip(),
                            str(b.get("grad_start") or "#0f766e").strip(),
                            str(b.get("grad_end") or "#059669").strip(),
                        ),
                    )
                conn.commit()

        cur.execute("SELECT slot, badge, title, subtitle, cta_text, image_url, COALESCE(grad_start, '#0f766e') AS grad_start, COALESCE(grad_end, '#059669') AS grad_end FROM promo_banners ORDER BY slot ASC")
        banners = [dict(r) for r in cur.fetchall()]
        while len(banners) < 4:
            idx = len(banners) + 1
            d = defaults[idx - 1]
            banners.append({"slot": d[0], "badge": d[1], "title": d[2], "subtitle": d[3], "cta_text": d[4], "image_url": d[5]})
        return jsonify({"ok": True, "banners": banners[:4]})
    finally:
        conn.close()


@admin_bp.route("/banners", methods=["GET"])
@admin_required
def admin_banners_page():
    from flask import render_template_string
    return render_template_string("""
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>APK Banners - Shree Super Mart</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-[#f4f7fa] text-slate-900 min-h-screen w-full m-0 p-3 sm:p-5">
  <div class="w-full">
    {{ admin_navbar | safe }}
  </div>
  {% include 'banner/apk_banners_editor.html' %}
  <script>
    window.addEventListener('DOMContentLoaded', function () {
      const link = document.getElementById('settings-apk-banners-link');
      if (link) link.click();
    });
  </script>
</body>
</html>
""", admin_navbar=ADMIN_NAVBAR_SNIPPET)
@admin_bp.route("/api/admin/backup_db")
@admin_required
def api_admin_backup_db():
    stamp = _nagpur_now().strftime("%Y%m%d_%H%M%S")
    os.makedirs("backups", exist_ok=True)
    snap_path = os.path.join("backups", f"store_pos_backup_{stamp}.db")
    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(snap_path, timeout=30)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return send_file(snap_path, as_attachment=True, download_name=f"store_pos_backup_{stamp}.db", mimetype="application/x-sqlite3")


@admin_bp.route("/notifications", methods=["GET", "POST"])
@admin_required
def admin_notifications_page():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS apk_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            tag TEXT DEFAULT 'OFFER',
            created_at TEXT NOT NULL
        )
    """)
    if request.method == "POST":
        title = (request.form.get("title") or request.form.get("notification_title") or "").strip()
        body = (request.form.get("body") or request.form.get("message") or request.form.get("notification_message") or "").strip()
        tag = (request.form.get("tag") or request.form.get("alert_tag") or "OFFER").strip() or "OFFER"
        if not title or not body:
            flash("❌ Notification title and message are required.")
        else:
            now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S IST")
            cursor.execute(
                "INSERT INTO apk_notifications (title, body, tag, created_at) VALUES (?, ?, ?, ?)",
                (title, body, tag, now_str),
            )
            conn.commit()
            flash(f"✅ Pushed '{title}' to APK live alerts!")
        conn.close()
        return redirect(url_for("admin.admin_notifications_page"))

    cursor.execute("SELECT id, title, body, tag, created_at FROM apk_notifications ORDER BY id DESC LIMIT 50")
    history = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return render_template("notifications.html", history=history, admin_navbar=ADMIN_NAVBAR_SNIPPET)



def _ensure_fcm_app():
    try:
        from firebase_admin import credentials, initialize_app
        import firebase_admin
        if firebase_admin._apps:
            return True
        sa_json = (os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON") or "").strip()
        sa_path = (
            os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            or os.environ.get("FCM_SERVICE_ACCOUNT_JSON")
            or ""
        ).strip()
        if sa_json:
            initialize_app(credentials.Certificate(json.loads(sa_json)))
            return True
        if sa_path and os.path.exists(sa_path):
            initialize_app(credentials.Certificate(sa_path))
            return True
        initialize_app()
        return True
    except Exception:
        return False


def _send_fcm_broadcast(cur, title, body, tag="OFFER"):
    if not _ensure_fcm_app():
        return {"attempted": 0, "sent": 0, "fcm_ready": False}
    try:
        from firebase_admin import messaging
        cur.execute("""
            CREATE TABLE IF NOT EXISTS apk_device_tokens (
                token TEXT PRIMARY KEY,
                platform TEXT DEFAULT 'android',
                updated_at TEXT NOT NULL
            )
        """)
        tokens = [
            r[0] for r in cur.execute(
                "SELECT token FROM apk_device_tokens WHERE TRIM(token) != ''"
            ).fetchall()
        ]
        sent = 0
        stale = []
        for tok in tokens:
            msg = messaging.Message(
                token=tok,
                notification=messaging.Notification(title=title, body=body),
                data={"tag": tag, "route": "/notifications"},
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        channel_id="shree_offers",
                        sound="default",
                    ),
                ),
            )
            try:
                messaging.send(msg)
                sent += 1
            except Exception as exc:
                err = str(exc)
                if "Requested entity was not found" in err or "registration-token-not-registered" in err:
                    stale.append(tok)
        for tok in stale:
            cur.execute("DELETE FROM apk_device_tokens WHERE token = ?", (tok,))
        return {"attempted": len(tokens), "sent": sent, "fcm_ready": True}
    except Exception:
        return {"attempted": 0, "sent": 0, "fcm_ready": False}


@admin_bp.route("/api/notifications/register_token", methods=["POST"])
def api_register_notification_token():
    from flask import jsonify
    data = request.get_json(silent=True) or request.form or {}
    token = str(data.get("token") or "").strip()
    platform = str(data.get("platform") or "android").strip() or "android"
    if not token:
        return jsonify({"ok": False, "error": "token is required"}), 400
    conn = _connect_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS apk_device_tokens (
            token TEXT PRIMARY KEY,
            platform TEXT DEFAULT 'android',
            updated_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        INSERT INTO apk_device_tokens (token, platform, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            platform = excluded.platform,
            updated_at = excluded.updated_at
    """, (token, platform, _nagpur_now().strftime("%Y-%m-%d %H:%M:%S IST")))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@admin_bp.route("/api/notifications/push", methods=["POST"])
@admin_required
def api_push_notification():
    from flask import jsonify
    data = request.get_json(silent=True) or request.form or {}
    title = str(data.get("title") or data.get("notification_title") or "").strip()
    body = str(data.get("body") or data.get("message") or data.get("notification_message") or "").strip()
    tag = str(data.get("tag") or data.get("alert_tag") or "OFFER").strip() or "OFFER"
    if not title or not body:
        return jsonify({"ok": False, "error": "Title and message are required."}), 400

    now_str = _nagpur_now().strftime("%Y-%m-%d %H:%M:%S IST")
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS apk_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            tag TEXT DEFAULT 'OFFER',
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute(
        "SELECT id FROM apk_notifications WHERE title = ? AND body = ? AND tag = ? ORDER BY id DESC LIMIT 1",
        (title, body, tag),
    )
    prev_row = cursor.fetchone()
    # Deduplicate back-to-back identical inserts triggered by dual handlers
    if prev_row:
        cursor.execute("SELECT created_at FROM apk_notifications WHERE id = ?", (prev_row[0],))
        prev_ts_raw = str((cursor.fetchone() or [""])[0] or "").replace(" IST", "").strip()
        try:
            prev_dt = datetime.strptime(prev_ts_raw, "%Y-%m-%d %H:%M:%S")
            now_dt = datetime.strptime(now_str.replace(" IST", "").strip(), "%Y-%m-%d %H:%M:%S")
            if (now_dt - prev_dt).total_seconds() <= 10:
                cursor.execute("SELECT id, title, body, tag, created_at FROM apk_notifications ORDER BY id DESC LIMIT 50")
                history = [dict(r) for r in cursor.fetchall()]
                conn.close()
                return jsonify({"ok": True, "id": prev_row[0], "deduplicated": True, "notification": history[0], "history": history})
        except Exception:
            pass
    cursor.execute(
        "INSERT INTO apk_notifications (title, body, tag, created_at) VALUES (?, ?, ?, ?)",
        (title, body, tag, now_str),
    )
    new_id = cursor.lastrowid
    conn.commit()
    cursor.execute("SELECT id, title, body, tag, created_at FROM apk_notifications ORDER BY id DESC LIMIT 50")
    history = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({"ok": True, "id": new_id, "notification": history[0], "history": history})


@admin_bp.route("/api/notifications/latest", methods=["GET"])
def api_latest_notification():
    from flask import jsonify
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS apk_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            tag TEXT DEFAULT 'OFFER',
            created_at TEXT NOT NULL
        )
    """)
    cursor.execute("SELECT id, title, body, tag, created_at FROM apk_notifications ORDER BY id DESC LIMIT 1")
    row = cursor.fetchone()
    conn.close()
    latest = dict(row) if row else None
    return jsonify({"ok": True, "notification": latest, "latest": latest})
@admin_bp.route("/search-history", methods=["GET"])
@admin_required
def admin_search_history_page():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("""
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
            cursor.execute(col_def)
        except sqlite3.OperationalError:
            pass
    conn.commit()
    cursor.execute("""
        SELECT
            id,
            query,
            result_count,
            COALESCE(customer_email, '') AS customer_email,
            COALESCE(customer_name, '') AS customer_name,
            COALESCE(customer_phone, '') AS customer_phone,
            created_at
        FROM apk_search_history
        ORDER BY id DESC
        LIMIT 200
    """)
    history = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return render_template("search_history.html", history=history, admin_navbar=ADMIN_NAVBAR_SNIPPET)


@admin_bp.route("/api/search-history", methods=["GET", "POST"])
@admin_required
def api_admin_search_history():
    from flask import jsonify
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    cursor.execute("""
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
            cursor.execute(col_def)
        except sqlite3.OperationalError:
            pass
    conn.commit()
    cursor.execute("""
        SELECT
            id,
            query,
            result_count,
            COALESCE(customer_email, '') AS customer_email,
            COALESCE(customer_name, '') AS customer_name,
            COALESCE(customer_phone, '') AS customer_phone,
            created_at
        FROM apk_search_history
        ORDER BY id DESC
        LIMIT 200
    """)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return jsonify({"ok": True, "history": rows})


@admin_bp.route("/api/search-history/delete/<int:row_id>", methods=["POST", "DELETE"])
@admin_required
def api_delete_search_history(row_id):
    from flask import jsonify
    conn = _connect_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM apk_search_history WHERE id = ?", (row_id,))
    conn.commit()
    deleted = cursor.rowcount
    conn.close()
    return jsonify({"ok": bool(deleted), "deleted": deleted, "id": row_id})


@admin_bp.route("/apk-users", methods=["GET"])
@admin_required
def admin_apk_users_page():
    conn = _connect_db(row_factory=True)
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT
                id,
                COALESCE(name, '') AS name,
                COALESCE(email, '') AS email,
                COALESCE(phone, '') AS phone,
                COALESCE(area, '') AS area,
                COALESCE(locality_town, 'Katol') AS locality_town,
                COALESCE(source, 'APK / Web') AS source,
                COALESCE(updated_at, '') AS updated_at
            FROM customers
            ORDER BY id DESC
            LIMIT 300
        """)
        users = [dict(r) for r in cursor.fetchall()]
    except sqlite3.OperationalError:
        users = []
    finally:
        conn.close()
    return render_template("apk_users.html", users=users, admin_navbar=ADMIN_NAVBAR_SNIPPET)
