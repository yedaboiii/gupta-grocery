import os
from flask import Flask, send_from_directory
from database import init_db
from routes.admin import admin_bp
from routes.customer import customer_bp
from routes.pos import pos_bp

app = Flask(__name__)
app.secret_key = (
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


if __name__ == "__main__":
  port = int(os.environ.get("PORT", 5001))
  app.run(host="0.0.0.0", port=port)