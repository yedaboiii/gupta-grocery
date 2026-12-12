import os
import sys
from flask import Flask, render_template, redirect, url_for

def get_base_dir():
    if getattr(sys, "frozen", False):
        # When running as an .exe, look in the folder containing the .exe first,
        # falling back to E:\Shree Super Mart if present.
        exe_dir = os.path.dirname(sys.executable)
        if os.path.exists(os.path.join(exe_dir, "templates")):
            return exe_dir
        if os.path.exists(r"E:\Shree Super Mart\templates"):
            return r"E:\Shree Super Mart"
        return exe_dir
    return os.path.dirname(os.path.abspath(__file__))

BASE_DIR = get_base_dir()
app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
)
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True

@app.route("/")
@app.route("/pos")
def pos_home():
    return render_template("pos_under_construction.html", base_dir=BASE_DIR)

@app.route("/admin")
def admin_home():
    return render_template("pos_under_construction.html", section="Admin Portal", base_dir=BASE_DIR)

@app.route("/refresh")
def refresh_app():
    return redirect(url_for("pos_home"))

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5050, debug=False)