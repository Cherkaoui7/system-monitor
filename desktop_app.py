import os
import sys
import threading
import webbrowser
from pathlib import Path

from PIL import Image
import pystray
import webview

import system_monitor as sm


def _ensure_icon() -> Path:
    icon_path = sm.ASSET_ROOT / "app.ico"
    if icon_path.exists():
        return icon_path
    fallback = sm.DATA_ROOT / "app.ico"
    if not fallback.exists():
        from generate_icon import create_icon

        create_icon(fallback)
    return fallback


def _launch_tray(window, url: str, icon_path: Path, on_quit):
    try:
        tray_image = Image.open(icon_path)
    except OSError:
        return None

    menu = pystray.Menu(
        pystray.MenuItem("Show System Monitor", lambda: window.show(), default=True),
        pystray.MenuItem("Hide Window", lambda: window.hide()),
        pystray.MenuItem("Open in Browser", lambda: webbrowser.open(url)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", lambda: on_quit()),
    )
    tray = pystray.Icon("SystemMonitor", tray_image, "System Monitor", menu)
    tray.run_detached()
    return tray


def main():
    smoke_test = "--smoke-test" in sys.argv
    icon_path = _ensure_icon()

    server, port = sm.start_server()
    url = f"http://{sm.HOST}:{port}"

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

    window = webview.create_window(
        "System Monitor",
        url=url,
        width=1360,
        height=860,
        min_size=(940, 620),
        background_color="#090e1c",
        text_select=True,
        zoomable=True,
    )

    state = {"tray": None, "closing": False}

    def shutdown():
        if state["closing"]:
            return
        state["closing"] = True
        if state["tray"] is not None:
            try:
                state["tray"].stop()
            except Exception:
                pass
        sm.stop_server(server)

    def quit_from_tray():
        shutdown()
        try:
            window.destroy()
        except Exception:
            pass

    window.events.closing += shutdown

    def on_started():
        if not smoke_test:
            state["tray"] = _launch_tray(window, url, icon_path, quit_from_tray)
            return

        # Smoke test: wait for dashboard DOM to settle, evaluate title & metrics, then exit cleanly.
        def _verify():
            import time

            time.sleep(2.5)
            try:
                title = window.evaluate_js("document.title")
                updated = window.evaluate_js("document.getElementById('updated')?.textContent || ''")
                print(f"SMOKE_TEST title={title!r} updated={updated!r}")
            finally:
                quit_from_tray()

        threading.Thread(target=_verify, daemon=True).start()

    storage_dir = sm.DATA_ROOT / "webview_cache"
    storage_dir.mkdir(parents=True, exist_ok=True)

    try:
        webview.start(
            on_started,
            gui="edgechromium",
            private_mode=False,
            storage_path=str(storage_dir),
            icon=str(icon_path),
        )
    except Exception as exc:
        print(f"Desktop WebView fallback to browser: {exc}")
        webbrowser.open(url)
        try:
            while not sm.stop_event.is_set():
                sm.stop_event.wait(0.5)
        except KeyboardInterrupt:
            pass
    finally:
        shutdown()


if __name__ == "__main__":
    main()
