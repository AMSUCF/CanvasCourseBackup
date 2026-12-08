"""Click through the real interface in a headless browser and take screenshots.

Run: python -m tests.ui_walkthrough <screenshot-dir>
"""

import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost", PYTHONUNBUFFERED="1")


def main(shots):
    shots = Path(shots)
    shots.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="ccb-ui-"))
    mock = subprocess.Popen([sys.executable, "-m", "tests.mock_canvas", str(tmp / "mock")], cwd=ROOT,
                            env=dict(env, BIG_MB="120", THROTTLE="0.03"), stdout=subprocess.PIPE, text=True)
    canvas_base = mock.stdout.readline().strip()
    app_env = dict(env, HOME=str(tmp / "home"), CCB_BROWSER_HEADLESS="1",
                   CCB_BROWSER_ARGS="--no-sandbox" if os.geteuid() == 0 else "")
    (tmp / "home" / "Downloads").mkdir(parents=True)
    app = subprocess.Popen([sys.executable, "run.py", "--no-browser", "--console"], cwd=ROOT, env=app_env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    url = None
    t0 = time.time()
    lines = []
    while time.time() - t0 < 20 and not url:
        line = app.stdout.readline()
        lines.append(line)
        m = re.search(r"(http://127\.0\.0\.1:\d+/\?k=\S+)", line)
        if m:
            url = m.group(1)
    assert url, "".join(lines)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("CCB_BROWSER") or "/usr/bin/google-chrome",
                                        args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 1100, "height": 1000}, device_scale_factor=1)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url)
            page.wait_for_selector("#canvas-url")
            page.wait_for_function("document.getElementById('version').textContent.length > 0")
            print("sign-in button:", page.is_visible("#browser-signin"), "|", page.inner_text("#browser-signin"))
            page.screenshot(path=str(shots / "0-connect-browser.png"), full_page=True)

            # Sign in through the browser (headless Chrome + self-submitting fake sign-in page).
            page.fill("#canvas-url", canvas_base)
            page.click("#browser-signin")
            page.wait_for_selector("#signin-status:not([hidden])")
            print("sign-in status:", page.inner_text("#signin-message"))
            page.wait_for_selector("#connected:not([hidden])", timeout=60000)
            print("connected line:", page.inner_text("#connected").replace("Use a different account", "").strip())
            page.wait_for_selector("#courses-ui:not([hidden])", timeout=30000)
            page.select_option("#year", "2021")
            page.click("#select-before")
            page.check("#opt-unpack")
            page.check("#opt-grades")
            print("summary:", page.inner_text("#course-summary"))
            print("start button:", page.inner_text("#start"))
            page.screenshot(path=str(shots / "3-choose.png"), full_page=True)

            page.click("#start")
            page.wait_for_selector(".job")
            time.sleep(4)
            page.screenshot(path=str(shots / "4-progress.png"), full_page=False)
            page.wait_for_selector("#alldone:not([hidden]), .job.failed", timeout=180000)
            deadline = time.time() + 180
            while time.time() < deadline and page.locator(".job.queued, .job.packaging, .job.downloading, .job.verifying, .job.extras").count():
                time.sleep(1)
            time.sleep(1.5)
            page.locator("#step-progress").scroll_into_view_if_needed()
            page.screenshot(path=str(shots / "5-finished.png"), full_page=True)
            print("overall:", page.inner_text("#overall"))
            for job in page.locator(".job").all():
                print("  job:", job.inner_text().replace("\n", " | "))

            page.click("#quit")
            page.wait_for_selector(".stopped")
            page.screenshot(path=str(shots / "6-quit.png"))
            print("page errors:", errors or "none")
            browser.close()
        app.wait(timeout=10)
        print("app exited with", app.returncode)
        log_text = (Path(tempfile.gettempdir()) / "canvas-course-backup-log.txt").read_text()
        print("sign-in cookie appears in log file:", "canvas_session" in log_text)
        print("saved:", sorted(p.name for p in (tmp / "home" / "Downloads" / "Canvas Course Backups").iterdir()))
    finally:
        for proc in (app, mock):
            if proc.poll() is None:
                proc.terminate()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ccb-shots")
