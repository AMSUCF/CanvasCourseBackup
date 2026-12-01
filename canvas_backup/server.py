"""Local web server that serves the interface and talks to Canvas for it.

Security: binds to 127.0.0.1 only, checks the Host header (blocks DNS-rebinding
attacks), and requires a per-launch secret in a custom header on every API call
(blocks other web pages from driving the app). The Canvas token is held only in
memory and is never written to disk or to the log.
"""

import json
import logging
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import (APP_NAME, DEFAULT_CANVAS_URL, TOKEN_REQUEST_NOTE, TOKEN_REQUEST_SITE, TOKEN_REQUEST_TEXT,
               TOKEN_REQUEST_URL, VERSION)
from . import browser_login
from .canvas import Canvas, CanvasError, Cancelled, normalize_base_url
from .jobs import JobManager, already_saved, display_path
from .util import default_backup_dir, log_file_path, open_in_file_manager, resource_dir

log = logging.getLogger("server")


class AppState:
    def __init__(self):
        self.secret = secrets.token_urlsafe(24)
        self.client = None
        self.user = None
        self.courses = None
        self.manager = JobManager(workers=3)
        self.backup_dir = default_backup_dir()
        self.pick_folder = None  # set by the launcher when a native folder dialog is available
        self.quit_requested = threading.Event()
        self.port = None
        self.lock = threading.RLock()
        self.login = {"state": "idle", "message": ""}
        self.login_cancel = None
        self.login_thread = None


class Handler(BaseHTTPRequestHandler):
    server_version = f"CanvasCourseBackup/{VERSION}"
    state: AppState = None  # assigned in make_server

    def log_message(self, fmt, *args):  # keep request noise (and URLs) out of the log
        pass

    # -- plumbing ---------------------------------------------------------------------

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{self.state.port}", f"localhost:{self.state.port}")

    def _send(self, code, payload=None, content_type="application/json", body=None):
        if body is None:
            body = json.dumps(payload if payload is not None else {}).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, message):
        self._send(code, {"error": message})

    def _authorized(self):
        if not self._host_ok():
            self._error(403, "Forbidden")
            return False
        if not secrets.compare_digest(self.headers.get("X-Session", ""), self.state.secret):
            self._error(403, "This page is out of date. Close it and click 'Open the backup page' in the app window.")
            return False
        return True

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            return {}
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            return {}

    # -- routes -----------------------------------------------------------------------

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            if not self._host_ok():
                return self._error(403, "Forbidden")
            html = (resource_dir() / "static" / "index.html").read_bytes()
            return self._send(200, content_type="text/html; charset=utf-8", body=html)
        if path == "/favicon.ico":
            return self._send(204, body=b"")
        if not path.startswith("/api/") or not self._authorized():
            if not path.startswith("/api/"):
                self._error(404, "Not found")
            return
        try:
            if path == "/api/info":
                return self._send(200, self._info())
            if path == "/api/courses":
                return self._courses(refresh="refresh=1" in self.path)
            if path == "/api/status":
                return self._status()
            if path == "/api/browser-login":
                return self._send(200, dict(self.state.login, user=self.state.user))
            self._error(404, "Not found")
        except CanvasError as e:
            self._error(502, str(e))
        except Exception:  # noqa: BLE001
            log.exception("GET %s failed", path)
            self._error(500, "Something went wrong. See the log file for details.")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._authorized():
            return
        body = self._json_body()
        try:
            if path == "/api/connect":
                return self._connect(body)
            if path == "/api/disconnect":
                return self._disconnect()
            if path == "/api/browser-login":
                return self._browser_login(body)
            if path == "/api/browser-login/cancel":
                if self.state.login_cancel is not None:
                    self.state.login_cancel.set()
                return self._send(200, {"ok": True})
            if path == "/api/start":
                return self._start(body)
            if path == "/api/retry":
                job = self.state.manager.retry(body.get("job_id"), bool(body.get("files_only")))
                return self._send(200, {"ok": job is not None})
            if path == "/api/cancel":
                self.state.manager.cancel(body.get("job_id"))
                return self._send(200, {"ok": True})
            if path == "/api/clear":
                self.state.manager.clear_finished()
                return self._send(200, {"ok": True})
            if path == "/api/open-folder":
                return self._open_folder(body)
            if path == "/api/pick-folder":
                return self._pick_folder()
            if path == "/api/set-folder":
                return self._set_folder(body)
            if path == "/api/quit":
                if self.state.manager.active_count() and not body.get("force"):
                    return self._send(409, {"error": "Backups are still running.", "active": True})
                self._send(200, {"ok": True})
                self.state.manager.cancel()
                if self.state.login_cancel is not None:
                    self.state.login_cancel.set()
                self.state.quit_requested.set()
                return
            self._error(404, "Not found")
        except CanvasError as e:
            self._error(400 if e.status is None else 502, str(e))
        except Exception:  # noqa: BLE001
            log.exception("POST %s failed", path)
            self._error(500, "Something went wrong. See the log file for details.")

    # -- handlers -----------------------------------------------------------------------

    def _info(self):
        s = self.state
        return {
            "app": APP_NAME,
            "version": VERSION,
            "default_canvas_url": DEFAULT_CANVAS_URL,
            "connected": s.client is not None,
            "connected_via": ("browser" if s.client.session_mode else "token") if s.client else None,
            "user": s.user,
            "browser": (browser_login.find_browser() or (None,))[0],
            "canvas_url": s.client.base if s.client else None,
            "backup_dir": display_path(s.backup_dir),
            "can_pick_folder": s.pick_folder is not None,
            "log_file": str(log_file_path()),
            "token_request": {
                "site": TOKEN_REQUEST_SITE,
                "url": TOKEN_REQUEST_URL,
                "note": TOKEN_REQUEST_NOTE,
                "text": TOKEN_REQUEST_TEXT,
            },
        }

    def _connect(self, body):
        if self.state.manager.active_count():
            return self._error(409, "Wait for the current backups to finish before connecting again.")
        client = Canvas(body.get("canvas_url") or DEFAULT_CANVAS_URL, body.get("token"))
        try:
            me = client.get_self()
        except CanvasError as e:
            if e.status == 404:
                raise CanvasError("That address doesn't look like a Canvas site. Check the address.") from None
            if e.status in (401, 403):
                raise CanvasError("Canvas didn't accept that access token. Check that you copied the whole code, "
                                  "or make a new token and try again.") from None
            raise
        if not isinstance(me, dict) or "id" not in me:
            raise CanvasError("That address didn't answer like a Canvas site.")
        self.state.client = client
        self.state.user = {"id": me["id"], "name": me.get("name") or me.get("short_name") or "you"}
        self.state.courses = None
        self.state.manager.set_client(client, me["id"])
        log.info("Connected to %s as user %s", client.base, me["id"])
        return self._send(200, {"ok": True, "user": self.state.user, "canvas_url": client.base})

    def _browser_login(self, body):
        s = self.state
        with s.lock:
            if s.login_thread is not None and s.login_thread.is_alive():
                return self._send(200, dict(s.login, user=s.user))
            base = normalize_base_url(body.get("canvas_url") or DEFAULT_CANVAS_URL)
            if s.manager.active_count() and s.client is not None and s.client.base != base:
                return self._error(409, "Wait for the current backups to finish before switching Canvas sites.")
            s.login = {"state": "starting", "message": "Opening your browser…"}
            s.login_cancel = threading.Event()
            s.login_thread = threading.Thread(target=_run_browser_login, args=(s, base, s.login_cancel),
                                              name="browser-login", daemon=True)
            s.login_thread.start()
        return self._send(200, dict(s.login, user=s.user))

    def _disconnect(self):
        if self.state.manager.active_count():
            return self._error(409, "Wait for the current backups to finish, or cancel them, first.")
        self.state.client = None
        self.state.user = None
        self.state.courses = None
        self.state.manager.set_client(None, None)
        return self._send(200, {"ok": True})

    def _courses(self, refresh=False):
        s = self.state
        if s.client is None:
            return self._error(401, "Connect to Canvas first.")
        if s.courses is None or refresh:
            s.courses = s.client.list_teaching_courses()
        root = s.backup_dir
        out = [dict(c, saved=already_saved(root, c)) for c in s.courses]
        out.sort(key=lambda c: (c.get("start") or "9999", c.get("name") or ""))
        return self._send(200, {"courses": out})

    def _status(self):
        m = self.state.manager
        return self._send(200, {"jobs": m.snapshot(), "active": m.active_count()})

    def _start(self, body):
        s = self.state
        if s.client is None or s.courses is None:
            return self._error(401, "Connect to Canvas first.")
        wanted = {int(x) for x in body.get("course_ids") or [] if str(x).isdigit()}
        courses = sorted((c for c in s.courses if c["id"] in wanted), key=lambda c: (c.get("start") or "9999", c["name"]))
        if not courses:
            return self._error(400, "Choose at least one course.")
        folder = Path(body.get("folder") or s.backup_dir).expanduser()
        if not folder.is_absolute():
            return self._error(400, "Please choose a full folder location.")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".write-test"
            probe.write_text("ok")
            probe.unlink()
        except OSError:
            msg = "This app can't save into that folder. Please choose a different one."
            if sys.platform == "darwin":
                msg += " (If your Mac asked about folder access and you clicked Don't Allow, turn it on in System Settings > Privacy & Security > Files and Folders.)"
            return self._error(400, msg)
        s.backup_dir = folder
        options = {k: bool((body.get("options") or {}).get(k)) for k in ("unpack", "grades", "submissions")}
        jobs = s.manager.submit(courses, options, folder)
        return self._send(200, {"ok": True, "started": len(jobs)})

    def _open_folder(self, body):
        target = Path(body.get("path") or self.state.backup_dir)
        if not target.exists():
            target = self.state.backup_dir
        target.mkdir(parents=True, exist_ok=True)
        open_in_file_manager(target)
        return self._send(200, {"ok": True})

    def _pick_folder(self):
        if self.state.pick_folder is None:
            return self._error(400, "Folder picker isn't available; type the folder location instead.")
        chosen = self.state.pick_folder(str(self.state.backup_dir))
        if chosen:
            self.state.backup_dir = Path(chosen)
        return self._send(200, {"folder": display_path(self.state.backup_dir), "changed": bool(chosen)})

    def _set_folder(self, body):
        folder = Path(str(body.get("folder") or "")).expanduser()
        if not str(body.get("folder") or "").strip() or not folder.is_absolute():
            return self._error(400, "Please enter a full folder location.")
        self.state.backup_dir = folder
        return self._send(200, {"folder": display_path(folder)})


def _run_browser_login(s: AppState, base, cancel):
    def status(state, message):
        s.login = {"state": state, "message": message}

    try:
        jar, me = browser_login.sign_in(base, status=status, cancel=cancel)
    except Cancelled:
        s.login = {"state": "cancelled", "message": "Sign-in cancelled."}
        return
    except browser_login.BrowserLoginError as e:
        s.login = {"state": "failed", "message": str(e)}
        return
    except Exception as e:  # noqa: BLE001
        log.exception("browser sign-in failed")
        s.login = {"state": "failed", "message": f"Signing in didn't work ({type(e).__name__}). Please try again."}
        return
    with s.lock:
        same_person = (s.client is not None and s.client.session_mode and s.client.base == base
                       and s.user is not None and s.user.get("id") == me["id"])
        if same_person:
            s.client.replace_cookies(jar)  # running backups keep going with the fresh sign-in
        else:
            if s.manager.active_count():
                s.login = {"state": "failed",
                           "message": "You signed in as a different person. Finish or cancel the running backups first."}
                return
            client = Canvas(base, cookies=jar)
            s.client = client
            s.courses = None
            s.manager.set_client(client, me["id"])
        s.user = {"id": me["id"], "name": me.get("name") or me.get("short_name") or "you"}
        restarted = s.manager.retry_signin_failures()
        s.login = {"state": "connected", "message": "Signed in.", "canvas_url": base, "restarted": restarted}
    log.info("Connected to %s through browser sign-in (restarted %s paused courses)", base, restarted)


def make_server(state: AppState, port=0):
    handler = type("BoundHandler", (Handler,), {"state": state})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    state.port = httpd.server_address[1]
    return httpd


def app_url(state: AppState):
    # A query string survives every OS's "open URL" path (fragments sometimes don't).
    return f"http://127.0.0.1:{state.port}/?k={state.secret}"
