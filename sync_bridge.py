import sqlite3
import time
from firebase_admin import credentials, firestore, initialize_app

# Initialize Firebase Admin SDK using your local credential key
cred = credentials.Certificate("serviceAccountKey.json")
try:
  initialize_app(cred)
except ValueError:
  # App already initialized
  pass

db = firestore.client()


def _connect_sqlite():
  conn = sqlite3.connect("store_pos.db", timeout=30)
  cur = conn.cursor()
  try:
    cur.execute("PRAGMA busy_timeout=30000;")
  except sqlite3.OperationalError:
    pass
  return conn


def sync_inventory_to_cloud():
  print("\n🔄 [Sync Bridge] Starting local-to-cloud inventory sync...")

  # Connect to local SQLite store POS database
  try:
    conn = _connect_sqlite()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, barcode, name, price, stock, gst_rate FROM products"
    )
    products = cursor.fetchall()
    conn.close()
  except Exception as e:
    print(f"❌ Error reading local SQLite database: {e}")
    return

  # Push each local product to Firebase Firestore
  for p in products:
    p_id, barcode, name, price, stock, gst = p
    doc_id = str(barcode) if barcode else str(p_id)

    product_data = {
        "id": p_id,
        "barcode": barcode or "",
        "name": name,
        "price": price,
        "stock": stock,
        "gst_rate": gst,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }

    # Save/Update in Firebase Firestore 'products' collection
    db.collection("products").document(doc_id).set(product_data, merge=True)
    print(
        f"☁️ Synced to Cloud -> Product: {name} | Price: ₹{price} | Stock:"
        f" {stock}"
    )

  print("✅ Inventory sync cycle completed successfully!")


if __name__ == "__main__":
  print("==================================================")
  print("🚀 Nabira's Shree Super Market Hybrid Sync Bridge Active")
  print("Bridging Local SQLite POS ⇄ Cloud Firebase Firestore")
  print("==================================================")

  try:
    while True:
      sync_inventory_to_cloud()
      print(
          "💤 Waiting 60 seconds before the next automatic sync... (Press"
          " Ctrl+C to stop)"
      )
      time.sleep(60)  # Runs sync loop every 1 minute when online
  except KeyboardInterrupt:
    print("\n🛑 Sync bridge stopped by user.")