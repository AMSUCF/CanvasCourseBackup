"""End-to-end test of "sign in with your browser" using a real Chrome against the fake Canvas.

Run:  python -m tests.test_browser_signin
Needs Chrome/Chromium; set CCB_BROWSER to its path if it isn't found automatically.
"""

import glob
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
os.environ.setdefault("CCB_BROWSER_HEADLESS", "1")
if hasattr(os, "geteuid") and os.geteuid() == 0:
    os.environ.setdefault("CCB_BROWSER_ARGS", "--no-sandbox")  # Chrome refuses to run as root otherwise
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from canvas_backup import browser_login  # noqa: E402
from tests import mock_canvas  # noqa: E402
from tests.test_e2e import App, CHECKS, check  # noqa: E402


def wait_login(app, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, st = app.call("/api/browser-login")
        if st["state"] in ("connected", "failed", "cancelled"):
            return st
        time.sleep(0.5)
    raise TimeoutError(st)


def main():
    found = browser_login.find_browser()
    check(found is not None, f"found a browser to sign in with: {found}")
    if not found:
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="ccb-signin-test-"))
    world, _, _ = mock_canvas.start(tmp / "mock", big_mb=150)
    app = App()
    out = tmp / "Backups"
    profiles_before = set(glob.glob(os.path.join(tempfile.gettempdir(), "ccb-signin-*")))

    # -- cancel while waiting for the person to sign in --
    world.auto_login = False
    app.call("/api/browser-login", {"canvas_url": world.canvas_base})
    t0 = time.time()
    while time.time() - t0 < 30:
        _, st = app.call("/api/browser-login")
        if st["state"] == "waiting":
            break
        time.sleep(0.3)
    check(st["state"] == "waiting" and "Sign in to" in st["message"], f"waits for the person to sign in: {st['message']!r}")
    app.call("/api/browser-login/cancel", {})
    st = wait_login(app)
    check(st["state"] == "cancelled", "sign-in can be cancelled")

    # -- sign in (the fake sign-in page submits itself, standing in for the person) --
    world.auto_login = True
    t0 = time.time()
    app.call("/api/browser-login", {"canvas_url": world.canvas_base})
    st = wait_login(app)
    check(st["state"] == "connected" and st["user"]["name"] == "Test Professor",
          f"signs in through Chrome ({time.time() - t0:.1f}s): {st['state']} {st.get('message')}")
    _, info = app.call("/api/info")
    check(info["connected"] and info["canvas_url"] == world.canvas_base, "app reports it's connected")
    leftover = set(glob.glob(os.path.join(tempfile.gettempdir(), "ccb-signin-*"))) - profiles_before
    check(not leftover, "temporary browser profile deleted after sign-in")

    # -- everything else works on the signed-in session --
    code, r = app.call("/api/courses")
    check(code == 200 and len(r.get("courses", [])) == 30, "course list loads using the signed-in session")
    code, r = app.call("/api/start", {"course_ids": [101, 102, 106], "folder": str(out),
                                       "options": {"unpack": True, "grades": True, "submissions": True}})
    jobs = {j["course"]["id"]: j for j in app.wait_idle()}
    for cid, j in sorted(jobs.items()):
        print(f"   course {cid}: {j['state']:9} {j['message']}")
    check(all(j["state"] in ("done", "warning") for j in jobs.values()), "three courses backed up on the signed-in session")
    check(world.csrf_ok >= 3 and world.csrf_rejected == 0, f"exports started with Canvas's CSRF check satisfied ({world.csrf_ok} ok)")
    big = next(Path(jobs[102]["folder"]).glob("*.imscc"), None)
    check(big and big.stat().st_size == world.cc_big.stat().st_size, "large course downloaded intact")
    check(world.signin_sent_to_filehost == 0, "sign-in never sent to the separate file host")
    check((Path(jobs[106]["folder"]) / "Submissions").is_dir(), "student submissions saved via the session too")

    # -- sign-in expires mid-run, person signs in again, course resumes by itself --
    world.throttle = 0
    _, st = app.call("/api/status")
    old = {x["id"] for x in st["jobs"]}
    app.call("/api/start", {"course_ids": [103], "folder": str(out), "options": {}})
    world.cc_files_only  # noqa: B018 (course 103 export fails; use files-only path below instead)
    time.sleep(0.3)
    world.sessions.clear()  # Canvas session expires while Canvas is packaging the course
    app.wait_idle()
    _, st = app.call("/api/status")
    job = next(x for x in st["jobs"] if x["id"] not in old)
    check(job["state"] == "failed" and job["needs_signin"], f"expired sign-in is recognised: {job['message']!r}")
    app.call("/api/browser-login", {"canvas_url": world.canvas_base})
    st = wait_login(app)
    check(st["state"] == "connected" and st.get("restarted") == 1, "signing in again restarts the paused course automatically")
    app.wait_idle()
    _, st = app.call("/api/status")
    job = next(x for x in st["jobs"] if x["id"] == job["id"])
    check(job["state"] == "failed" and not job["needs_signin"] and job["can_files_only"],
          "after re-sign-in the course continues (this fake course then fails to package, as designed)")

    failed = [label for ok, label in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
