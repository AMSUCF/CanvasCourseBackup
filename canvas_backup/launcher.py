"""Entry point: start the local server, open the browser, show a small control window."""

import logging
import os
import queue
import sys
import threading
from pathlib import Path

from . import APP_NAME, VERSION
from .server import AppState, app_url, make_server
from .util import open_url, setup_logging

log = logging.getLogger("launcher")


def _run_window(state, url):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(APP_NAME)
    root.resizable(False, False)

    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=f"{APP_NAME} is running", font=("TkDefaultFont", 15, "bold")).pack(anchor="w")
    ttk.Label(
        frame,
        text="The backup page opens in your web browser.\n"
             "Keep this small window open until your downloads finish.",
        justify="left",
    ).pack(anchor="w", pady=(8, 10))
    status = tk.StringVar(value="")
    ttk.Label(frame, textvariable=status).pack(anchor="w")
    buttons = ttk.Frame(frame)
    buttons.pack(anchor="w", pady=(14, 0))

    requests = queue.Queue()

    def pick_folder(initial):
        # Called from a server thread; the dialog must run on the Tk main thread.
        done, box = threading.Event(), {}
        requests.put((initial, done, box))
        done.wait(timeout=900)
        return box.get("path")

    state.pick_folder = pick_folder

    def on_close():
        n = state.manager.active_count()
        if n and not messagebox.askyesno(
            APP_NAME,
            f"{n} course backup(s) are still running.\n\n"
            "Quit anyway? You can start them again later and they'll pick up where they left off.",
            parent=root,
        ):
            return
        state.manager.cancel()
        root.destroy()

    ttk.Button(buttons, text="Open the backup page", command=lambda: open_url(url)).pack(side="left")
    ttk.Button(buttons, text="Quit", command=on_close).pack(side="left", padx=(10, 0))

    def poll():
        try:
            while True:
                initial, done, box = requests.get_nowait()
                try:
                    root.deiconify()
                    root.lift()
                    root.attributes("-topmost", True)
                    root.focus_force()
                    start = initial if Path(initial).exists() else str(Path.home())
                    chosen = filedialog.askdirectory(
                        parent=root, initialdir=start, mustexist=False,
                        title="Choose where to save your course backups",
                    )
                    box["path"] = chosen or None
                finally:
                    root.attributes("-topmost", False)
                    done.set()
        except queue.Empty:
            pass
        n = state.manager.active_count()
        status.set(f"{n} course backup(s) in progress." if n else "No backups running right now.")
        if state.quit_requested.is_set():
            root.destroy()
            return
        root.after(300, poll)

    root.protocol("WM_DELETE_WINDOW", on_close)
    try:
        root.createcommand("tk::mac::Quit", on_close)  # Cmd-Q on macOS
    except tk.TclError:
        pass
    root.after(300, poll)
    root.mainloop()


def _run_console(state, url):
    print(f"\n{APP_NAME} {VERSION} is running.\n", flush=True)
    print("If your browser didn't open, copy this address into it:\n", flush=True)
    print(f"   {url}\n", flush=True)
    print("Leave this window open while downloading. Close it, or press Ctrl+C, to quit.\n", flush=True)
    try:
        while not state.quit_requested.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    setup_logging()
    state = AppState()
    httpd = make_server(state, port=int(os.environ.get("CCB_PORT", "0")))
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    url = app_url(state)
    log.info("%s %s started on port %s", APP_NAME, VERSION, state.port)

    if "--no-browser" not in argv:
        threading.Timer(0.6, lambda: open_url(url)).start()

    try:
        if "--console" in argv:
            raise ImportError("console requested")
        _run_window(state, url)
    except Exception as e:  # noqa: BLE001 - no Tk available (or no display): fall back to console
        if not isinstance(e, ImportError):
            log.info("window unavailable (%s); using console mode", e)
        state.pick_folder = None
        _run_console(state, url)
    finally:
        if state.login_cancel is not None:
            state.login_cancel.set()  # closes a sign-in window that's still open
        state.manager.cancel()
        state.manager.keep_awake.set(False)
        httpd.shutdown()
        log.info("stopped")


if __name__ == "__main__":
    main()
