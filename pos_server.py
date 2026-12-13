import os
import sys
from flask import Flask, redirect, render_template, url_for


def get_base_dir():
  if getattr(sys, "frozen", False):
    exe_dir = os.path.dirname(sys.executable)
    if os.path.exists(os.path.join(exe_dir, "templates")):
      return exe_dir
    for fallback in (r"E:\Swaraj Grocery\templates", r"E:\Shree Super Mart\templates"):
      if os.path.exists(fallback):
        return os.path.dirname(fallback)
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