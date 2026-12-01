"""Sign in to Canvas through the user's own Chrome or Edge, without an access token.

How it works
1. Open the user's installed Chrome or Edge in a brand-new, temporary profile (so it
   doesn't touch their usual browser), with a normal address bar showing the real
   Webcourses/UCF sign-in pages.
2. The user signs in as they always do (NID, multi-factor).
3. Through the browser's built-in DevTools protocol (the same interface Playwright and
   Puppeteer use) the app reads the signed-in session cookies, checks they work with
   the Canvas API, then closes the window and deletes the temporary profile.
4. The export engine uses those cookies exactly as Canvas's own web pages do,
   including the CSRF header Canvas requires when starting an export.

Nothing is typed or clicked for the user, and passwords never pass through the app.
"""

import http.cookiejar
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from .canvas import Canvas, CanvasError, Cancelled, normalize_base_url

log = logging.getLogger("browser_login")

SIGN_IN_TIMEOUT = 20 * 60  # seconds the window waits for the user


class BrowserLoginError(Exception):
    pass


# -- finding a browser ---------------------------------------------------------------------

def _candidates():
    if os.environ.get("CCB_BROWSER"):
        yield "Browser", os.environ["CCB_BROWSER"]
        return
    if sys.platform == "darwin":
        for name, app, exe in [
            ("Google Chrome", "Google Chrome.app", "Google Chrome"),
            ("Microsoft Edge", "Microsoft Edge.app", "Microsoft Edge"),
            ("Brave", "Brave Browser.app", "Brave Browser"),
            ("Chromium", "Chromium.app", "Chromium"),
        ]:
            for root in ("/Applications", str(Path.home() / "Applications")):
                yield name, f"{root}/{app}/Contents/MacOS/{exe}"
    elif os.name == "nt":
        roots = [os.environ.get(v) for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for name, rel in [
            ("Google Chrome", r"Google\Chrome\Application\chrome.exe"),
            ("Microsoft Edge", r"Microsoft\Edge\Application\msedge.exe"),
            ("Brave", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        ]:
            for root in roots:
                if root:
                    yield name, os.path.join(root, rel)
    else:
        for name, exe in [("Google Chrome", "google-chrome"), ("Google Chrome", "google-chrome-stable"),
                          ("Chromium", "chromium"), ("Chromium", "chromium-browser"), ("Microsoft Edge", "microsoft-edge")]:
            found = shutil.which(exe)
            if found:
                yield name, found


def find_browser():
    """(display name, path) of a Chrome-family browser, or None."""
    for name, path in _candidates():
        if path and os.path.isfile(path):
            return name, path
    return None


# -- DevTools protocol ---------------------------------------------------------------------------

class _DevTools:
    def __init__(self, ws_url):
        import websocket  # websocket-client

        # suppress_origin: Chrome refuses DevTools connections that send an unexpected Origin.
        self.ws = websocket.create_connection(ws_url, suppress_origin=True, timeout=15)
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        msg_id = self.next_id
        self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise BrowserLoginError(msg["error"].get("message", "browser error"))
                return msg.get("result", {})

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


def _cookie_jar(cdp_cookies, host):
    jar = http.cookiejar.CookieJar()
    for c in cdp_cookies:
        domain = c.get("domain", "")
        bare = domain.lstrip(".")
        if not (host == bare or host.endswith("." + bare)):
            continue
        expires = c.get("expires")
        jar.set_cookie(http.cookiejar.Cookie(
            version=0, name=c["name"], value=c["value"], port=None, port_specified=False,
            domain=domain, domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
            path=c.get("path") or "/", path_specified=True, secure=bool(c.get("secure")),
            expires=int(expires) if isinstance(expires, (int, float)) and expires > 0 else None,
            discard=bool(c.get("session")), comment=None, comment_url=None,
            rest={"HttpOnly": None} if c.get("httpOnly") else {}, rfc2109=False,
        ))
    return jar


# -- the sign-in flow --------------------------------------------------------------------------------

def sign_in(base_url, status=lambda state, message: None, cancel: threading.Event = None):
    """Open a browser window, wait for the user to sign in, and return (cookie_jar, user)."""
    base = normalize_base_url(base_url)
    host = urllib.parse.urlsplit(base).hostname
    found = find_browser()
    if not found:
        raise BrowserLoginError(
            "Signing in this way needs Google Chrome or Microsoft Edge, and neither was found on this computer. "
            "Install Google Chrome (google.com/chrome) and try again, or connect with an access token instead."
        )
    browser_name, browser_path = found
    profile = tempfile.mkdtemp(prefix="ccb-signin-")
    args = [
        browser_path,
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-features=Translate,PrivacySandboxSettings4",
        "--new-window",
    ]
    if sys.platform == "darwin":
        args.append("--use-mock-keychain")  # no macOS keychain prompt for the throwaway profile
    if os.environ.get("CCB_BROWSER_HEADLESS"):  # automated tests only
        args.append("--headless=new")
    args += os.environ.get("CCB_BROWSER_ARGS", "").split()
    args.append(base + "/")

    status("starting", f"Opening {browser_name}…")
    log.info("Opening %s for sign-in to %s", browser_name, host)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    devtools = None
    try:
        port_file = Path(profile) / "DevToolsActivePort"
        deadline = time.time() + 45
        while not (port_file.exists() and len(port_file.read_text().splitlines()) >= 2):
            if proc.poll() is not None:
                raise BrowserLoginError(f"{browser_name} closed before the sign-in page loaded. Please try again.")
            if time.time() > deadline:
                raise BrowserLoginError(f"{browser_name} didn't start properly. Close it and try again.")
            if cancel is not None and cancel.wait(0.25):
                raise Cancelled()
        port, ws_path = port_file.read_text().splitlines()[:2]
        devtools = _DevTools(f"ws://127.0.0.1:{port.strip()}{ws_path.strip()}")

        status("waiting", f"A {browser_name} window opened. Sign in to {host} there, the same way you always do.")
        last_seen = None
        deadline = time.time() + SIGN_IN_TIMEOUT
        while time.time() < deadline:
            if cancel is not None and cancel.wait(1.5):
                raise Cancelled()
            if proc.poll() is not None:
                raise BrowserLoginError("The sign-in window was closed before you finished signing in.")
            try:
                cookies = devtools.call("Storage.getCookies").get("cookies", [])
            except Exception as e:  # noqa: BLE001 - browser busy or closing
                log.info("cookie read failed: %s", e)
                if proc.poll() is not None:
                    raise BrowserLoginError("The sign-in window was closed before you finished signing in.") from None
                continue
            jar = _cookie_jar(cookies, host)
            fingerprint = sorted((c.name, c.value) for c in jar)
            if not fingerprint or fingerprint == last_seen:
                continue
            last_seen = fingerprint
            client = Canvas(base, cookies=jar)
            try:
                me = client.request_json("GET", "/api/v1/users/self", retries=0)[0]
            except CanvasError as e:
                if e.status in (401, 403):
                    continue  # not signed in yet
                log.info("sign-in check failed: %s", e)
                continue
            if isinstance(me, dict) and me.get("id"):
                status("finishing", "Signed in. Closing the sign-in window…")
                log.info("Browser sign-in succeeded for user %s", me["id"])
                return jar, me
        raise BrowserLoginError("Sign-in timed out. Click the sign-in button to try again.")
    finally:
        if devtools is not None:
            try:
                devtools.call("Browser.close")
            except Exception:  # noqa: BLE001
                pass
            devtools.close()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(profile, ignore_errors=True)
