import sys
import threading

WEB_HOST = "0.0.0.0"  # noqa: S104 - LAN access is an explicit application feature.
WEB_PORT = 5050


def run_web_server(web_app):
    """Run the Flask Web UI (safe to run in a background thread)."""
    try:
        web_app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)
    except OSError as e:
        # Common on Windows if the port is already in use.
        print(f"Web UI could not start on {WEB_HOST}:{WEB_PORT} -> {e}")


if __name__ == "__main__":
    # If the first argument is "headless", launch only the web UI
    if len(sys.argv) > 1 and sys.argv[1].lower() == "headless":
        from headless import (
            app as web_app,
            start_daily_reset_watcher,
            start_headless_autotune_supervisor,
            start_pool_health_watcher,
        )

        print(f"Starting Web UI in headless mode on http://{WEB_HOST}:{WEB_PORT} ...")
        # No GUI in this mode, so the web process owns its maintenance workers.
        start_daily_reset_watcher()
        start_headless_autotune_supervisor()
        start_pool_health_watcher()
        run_web_server(web_app)
    else:
        from gui import BitaxeAutotuningApp
        from headless import app as web_app, start_pool_health_watcher

        # Default: run the desktop GUI AND start the Web UI in the background
        start_pool_health_watcher()
        threading.Thread(target=run_web_server, args=(web_app,), daemon=True).start()
        print(f"Web UI running at http://localhost:{WEB_PORT} (and http://<this-pc-ip>:{WEB_PORT})")

        try:
            gui_app = BitaxeAutotuningApp()
            gui_app.run()
        except KeyboardInterrupt:
            print("\nProgram interrupted and exiting cleanly...")
