import os
import sys
import time
import urllib.request
import webbrowser

DEFAULT_RENDER_URL = "https://your-swaraj-grocery-app.onrender.com/pos"


def get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resolve_render_url() -> str:
    # 1. Environment variable override (useful for quick testing)
    env_url = (os.environ.get("SWARAJ_RENDER_URL") or "").strip()
    if env_url:
        return env_url

    # 2. Optional text file next to the .exe (lets you update URL without rebuilding)
    config_path = os.path.join(get_app_dir(), "render_url.txt")
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                file_url = f.read().strip()
                if file_url:
                    return file_url
        except OSError:
            pass

    return DEFAULT_RENDER_URL


def is_render_reachable(url: str, timeout: float = 4.0) -> bool:
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 500
        except Exception:
            continue
    return False


def main() -> None:
    target_url = resolve_render_url()

    # Retry briefly in case Render is waking up from free-tier spin-down
    for _ in range(5):
        if is_render_reachable(target_url):
            break
        time.sleep(2.0)

    webbrowser.open(target_url)


if __name__ == "__main__":
    main()