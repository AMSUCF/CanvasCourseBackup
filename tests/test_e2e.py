"""End-to-end test: drive the real app server against the fake Canvas server.

Run:  python -m tests.test_e2e [big_mb]
"""

import csv
import http.cookiejar
import json
import os
import resource
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from canvas_backup.canvas import Canvas  # noqa: E402
from canvas_backup.server import AppState, make_server  # noqa: E402
from tests import mock_canvas  # noqa: E402

CHECKS = []


def check(cond, label):
    CHECKS.append((bool(cond), label))
    print(("PASS " if cond else "FAIL ") + label, flush=True)


class App:
    def __init__(self):
        self.state = AppState()
        self.httpd = make_server(self.state)
        import threading
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.state.port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path, body=None, key=True, host=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method="POST" if body is not None else "GET")
        if key:
            req.add_header("X-Session", self.state.secret)
        if host:
            req.add_header("Host", host)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, timeout=60) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def sign_in(self, world, address=None):
        """Sign in to the fake Canvas and hand the app that session, standing in for the
        browser sign-in (which tests.test_browser_signin covers with a real browser)."""
        jar = http.cookiejar.CookieJar()
        web = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        web.open(world.canvas_base + "/", timeout=30).close()
        web.open(world.canvas_base + "/login", data=b"nid=test", timeout=30).close()
        client = Canvas(address or world.canvas_base, cookies=jar)
        me = client.get_self()
        self.state.client = client
        self.state.user = {"id": me["id"], "name": me["name"]}
        self.state.courses = None
        self.state.manager.set_client(client, me["id"])
        return me

    def wait_idle(self, timeout=600):
        t0 = time.time()
        while time.time() - t0 < timeout:
            _, st = self.call("/api/status")
            if st["active"] == 0:
                return st["jobs"]
            time.sleep(0.5)
        raise TimeoutError("jobs still running")


def main():
    big_mb = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    tmp = Path(tempfile.mkdtemp(prefix="ccb-test-"))
    print(f"workdir {tmp}; building fake course packages ({big_mb} MB big course)…", flush=True)
    world, _, _ = mock_canvas.start(tmp / "mock", big_mb=big_mb)
    app = App()
    out = tmp / "My Backups"

    # -- security --
    code, _ = app.call("/api/info", key=False)
    check(code == 403, "app refuses requests without the session key")
    code, _ = app.call("/api/info", host="evil.example:80")
    check(code == 403, "app refuses requests with a foreign Host header (DNS rebinding)")

    # -- connect --
    code, r = app.call("/api/courses")
    check(code == 401, "course list needs a sign-in first")
    me = app.sign_in(world, world.canvas_base + "/courses/123")
    _, info = app.call("/api/info")
    check(me["name"] == "Test Professor" and info["connected"] and info["canvas_url"] == world.canvas_base,
          "connects with a signed-in session (and tolerates a pasted course URL)")

    # -- courses --
    code, r = app.call("/api/courses")
    ids = {c["id"] for c in r.get("courses", [])}
    check(code == 200, "course list loads despite a one-time rate-limit response")
    check(101 in ids, "concluded course (completed enrollment) is included")
    check(105 not in ids, "student-only course is excluded")
    check(len(ids) == 30, f"all teaching courses across pages returned ({len(ids)})")
    check(r["courses"][0]["id"] == 101, "courses sorted oldest first")

    # -- run backups --
    ids_to_run = [101, 102, 103, 104, 106]
    code, r = app.call("/api/start", {"course_ids": ids_to_run, "folder": str(out),
                                       "options": {"unpack": True, "grades": True, "submissions": True}})
    check(code == 200 and r["started"] == 5, "five backups queued")

    # Arrange for the big course's download connection to drop once, mid-file.
    t0 = time.time()
    while time.time() - t0 < 30:
        big = [e for e in world.exports.values() if e["course_id"] == 102]
        if big:
            world.drop_once.add(big[0]["file_id"])
            break
        time.sleep(0.05)

    jobs = {j["course"]["id"]: j for j in app.wait_idle()}
    for cid, j in sorted(jobs.items()):
        print(f"   course {cid}: {j['state']:9} {j['message']}  warnings={j['warnings']}")

    j = jobs[101]
    check(j["state"] == "done", "small course saved (no-students note keeps it green)")
    folder = Path(j["folder"])
    imscc = list(folder.glob("*.imscc"))
    check(len(imscc) == 1 and zipfile.is_zipfile(imscc[0]), f"valid .imscc saved: {imscc[0].name if imscc else None}")
    check((folder / "Course files" / "Syllabus.pdf").exists(), "unpacked uploaded files")
    check((folder / "Course files" / "Readings" / "Week 1- Barthes-.pdf").exists(), "unsafe characters in file names cleaned up")
    check((folder / "Course pages" / "welcome.html").exists(), "unpacked course pages")

    j = jobs[102]
    big_file = next(Path(j["folder"]).glob("*.imscc"), None)
    check(j["state"] in ("done", "warning") and big_file and big_file.stat().st_size == world.cc_big.stat().st_size,
          f"large course saved intact ({big_file.stat().st_size / 1e6:.0f} MB)" if big_file else "large course saved")
    check(world.range_requests >= 1, "interrupted download resumed with a Range request instead of restarting")
    check(world.signin_sent_to_filehost == 0, "sign-in never sent to the separate file host")
    check(not list(Path(j["folder"]).glob("*.part")), "no partial files left behind")

    j = jobs[103]
    check(j["state"] == "failed" and j["can_files_only"], f"failed export reported with a files-only option: {j['message']!r}")
    j = jobs[104]
    check(j["state"] == "failed" and "allowed" in j["message"] and not j["can_files_only"],
          f"permission problem explained: {j['message']!r}")

    j = jobs[106]
    check(j["state"] == "warning", "course with student records saved (with a note about media)")
    folder = Path(j["folder"])
    grades = list(folder.glob("*grades*.csv"))
    check(len(grades) == 1, "grades spreadsheet written")
    if grades:
        rows = list(csv.reader(open(grades[0], encoding="utf-8-sig")))
        check(rows[0][2].startswith("Essay 1") and rows[0][3].startswith("'="), "assignment columns present; formula injection neutralised")
        check(rows[1][0] == "Lovelace, Ada" and rows[1][2] == "95" and rows[1][3] == "EX", "scores and excused marks recorded")
        check(rows[2][-4:] == ["77", "77", "C+", "C+"], "final grades recorded")
    subs = folder / "Submissions"
    check((subs / "Essay 1- Close reading" / "Lovelace, Ada - Lovelace essay.pdf").exists(), "student file submission downloaded")
    check((subs / "Essay 1- Close reading" / "Nelson, Ted - text entry.html").exists(), "text-entry submission saved")
    check(any("recording" in w for w in j["warnings"]), "media recordings flagged as not saved")

    # -- files-only fallback for the failing course --
    code, _ = app.call("/api/retry", {"job_id": jobs[103]["id"], "files_only": True})
    jobs2 = {j["course"]["id"]: j for j in app.wait_idle()}
    j = jobs2[103]
    zips = list(Path(j["folder"]).glob("*course files*.zip"))
    check(j["state"] in ("done", "warning") and len(zips) == 1, f"files-only fallback works: {j['message']!r}")

    # -- reuse a recent export, cancel mid-download, resume --
    world.throttle = 0.01
    started_before = len(world.exports_started)
    _, st = app.call("/api/status")
    old_ids = {x["id"] for x in st["jobs"]}
    app.call("/api/start", {"course_ids": [102], "folder": str(out), "options": {}})
    t0 = time.time()
    job = None
    while time.time() - t0 < 60:
        _, st = app.call("/api/status")
        job = next((x for x in st["jobs"] if x["id"] not in old_ids), None)
        if job and job["state"] == "downloading" and (job["bytes_done"] or 0) > 20 * 1024 * 1024:
            break
        time.sleep(0.1)
    check(len(world.exports_started) == started_before, "recent export on Canvas reused (no new export requested)")
    app.call("/api/cancel", {"job_id": job["id"]})
    app.wait_idle()
    _, st = app.call("/api/status")
    job = next(x for x in st["jobs"] if x["id"] == job["id"])
    check(job["state"] == "cancelled", "download can be cancelled")
    world.throttle = 0
    ranges_before = world.range_requests
    app.call("/api/retry", {"job_id": job["id"]})
    app.wait_idle()
    _, st = app.call("/api/status")
    job = next(x for x in st["jobs"] if x["id"] == job["id"])
    check(job["state"] == "done" and world.range_requests > ranges_before, "cancelled download resumes where it left off")
    copies = list(Path(job["folder"]).glob("*.imscc"))
    check(len(copies) == 2 and all(c.stat().st_size == world.cc_big.stat().st_size for c in copies),
          "second copy saved alongside the first without overwriting")

    # -- bookkeeping --
    check((out / "About these files.txt").exists(), "plain-language 'About these files' note written")
    log_rows = list(csv.reader(open(out / "Backup log.csv", encoding="utf-8-sig")))
    check(log_rows[0][0] == "Date" and len(log_rows) >= 7, f"backup log has a row per finished course ({len(log_rows) - 1})")

    code, r = app.call("/api/courses")
    saved = {c["id"] for c in r["courses"] if c["saved"]}
    check({101, 102, 103, 106} <= saved and 104 not in saved, "course list marks courses already saved")

    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    check(peak_mb < 250, f"memory stayed low while moving {big_mb * 3} MB+ ({peak_mb:.0f} MB peak)")

    failed = [label for ok, label in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
