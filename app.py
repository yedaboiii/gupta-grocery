import os
from flask import Flask, send_from_directory
from database import init_db
from routes.admin import admin_bp
from routes.customer import customer_bp
from routes.pos import pos_bp

app = Flask(__name__)
app.secret_key = (`napp.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
if os.environ.get("RENDER") or os.environ.get("HTTPS") == "1":
    app.config.setdefault("SESSION_COOKIE_SECURE", True)
    os.environ.get("FLASK_SECRET_KEY")
    or os.environ.get("SECRET_KEY")
    or "swaraj_grocery_secure_admin_secret_key"
)

# Initialize SQLite database on startup
init_db()

# Register Blueprints
app.register_blueprint(customer_bp)
app.register_blueprint(pos_bp)
app.register_blueprint(admin_bp)


@app.route("/favicon.ico")
def favicon():
  return send_from_directory(
      os.path.join(app.root_path, "static"),
      "icon-192.png",
      mimetype="image/png",
  )


# --- APPLE ONE-TAP AUTH ROUTES ---
import jwt
from jwt import PyJWKClient
from flask import jsonify, request

APPLE_CLIENT_ID = (os.environ.get("APPLE_CLIENT_ID") or "").strip()
APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
_apple_jwk_client = PyJWKClient(APPLE_JWKS_URL)


def _lookup_customer_by_email(email):
    norm_email = (email or "").strip().lower()
    if not norm_email:
        return None
    try:
        from database import get_db
        conn = get_db()
        row = conn.execute(
            "SELECT * FROM customers WHERE LOWER(TRIM(COALESCE(email, ''))) = ? LIMIT 1",
            (norm_email,),
        ).fetchone()
        if row:
            return dict(row)
    except Exception:
        pass
    return None


@app.route("/api/auth/config", methods=["GET"])
def auth_config():
    return jsonify({
        "ok": True,
        "google_client_id": (os.environ.get("GOOGLE_CLIENT_ID") or "").strip(),
        "apple_client_id": APPLE_CLIENT_ID,
        "apple_redirect_uri": (
            os.environ.get("APPLE_REDIRECT_URI")
            or f"{request.host_url.rstrip('/')}/customer_login"
        ).strip(),
    })


@app.route("/api/auth/apple", methods=["POST"])
def auth_apple():
    if not APPLE_CLIENT_ID:
        return jsonify({
            "ok": False,
            "error": "APPLE_CLIENT_ID is not configured on the server.",
        }), 500

    payload = request.get_json(silent=True) or {}
    id_token = (payload.get("id_token") or "").strip()
    fallback_email = (payload.get("email") or "").strip().lower()
    fallback_name = (payload.get("name") or "").strip()

    if not id_token:
        return jsonify({"ok": False, "error": "Missing Apple id_token."}), 400

    try:
        signing_key = _apple_jwk_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=APPLE_CLIENT_ID,
            issuer="https://appleid.apple.com",
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Invalid Apple token: {str(exc)}"}), 401

    email = (claims.get("email") or fallback_email or "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "Apple did not return an email address."}), 400

    existing = _lookup_customer_by_email(email)
    if existing:
        return jsonify({
            "ok": True,
            "exists": True,
            "customer": {
                "name": existing.get("name") or fallback_name or "Customer",
                "phone": existing.get("phone") or "",
                "email": email,
                "area": existing.get("area") or "",
                "house_no": existing.get("house_no") or "",
                "locality_town": existing.get("locality_town") or "Katol",
            },
        })

    return jsonify({
        "ok": True,
        "exists": False,
        "prefill": {
            "email": email,
            "name": fallback_name,
        },
    })
# --- END APPLE ONE-TAP AUTH ROUTES ---


if __name__ == "__main__":
  port = int(os.environ.get("PORT", 5001))
  app.run(host="0.0.0.0", port=port)