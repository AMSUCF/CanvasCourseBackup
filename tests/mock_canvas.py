"""A fake Canvas server used only for testing. It imitates the parts of the
Canvas API the app uses, plus the awkward real-world behaviour:

- paginated course lists (10 per page) and a one-time rate-limit response
- concluded courses that only appear when asking for completed enrollments
- exports that take time, report progress, or fail
- file downloads that redirect to a *different host* which rejects any
  Authorization header (like a pre-signed cloud-storage URL)
- a large download whose connection drops part-way the first time
"""

import datetime as dt
import http.cookies
import json
import secrets
import os
import re
import shutil
import threading
import time
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "test-token-123"
USER_ID = 1


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def course(cid, name, code, term, start, role="teacher", state="available", enr_state="active", size=5):
    return {
        "id": cid, "name": name, "course_code": code, "workflow_state": state,
        "term": {"id": cid, "name": term, "start_at": start, "end_at": None},
        "enrollments": [{"type": role, "role": role, "enrollment_state": enr_state}],
        "storage_quota_used_mb": size, "concluded": enr_state == "completed",
    }


class World:
    def __init__(self, workdir, big_mb=64):
        self.lock = threading.Lock()
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.files = {}
        self.exports = {}
        self.next_id = 5000
        self.rate_limited_once = False
        self.drop_once = set()
        self.auth_rejected_on_filehost = 0
        self.filehost_requests = 0
        self.range_requests = 0
        self.exports_started = []
        self.canvas_base = None
        self.files_base = None
        # Browser sign-in simulation
        self.sessions = set()
        self.csrf = "csrf+token/with=odd&chars"
        self.auto_login = True
        self.logins = 0
        self.csrf_ok = 0
        self.csrf_rejected = 0
        self.session_api_calls = 0

        self.courses = [
            course(101, "Literary Theory", "ENG3014-15Fall", "Fall 2015", "2015-08-24T04:00:00Z", enr_state="completed"),
            course(102, "Electronic Literature", "ENG4815-19Spring", "Spring 2019", "2019-01-07T05:00:00Z", size=big_mb),
            course(103, "Game Studies: Play & Narrative", "DIG3725-20Fall", "Fall 2020", "2020-08-24T04:00:00Z"),
            course(104, "Digital Humanities Methods", "ENG6812-24Spring", "Spring 2024", "2024-01-08T05:00:00Z", role="ta"),
            course(105, "A course I took as a student", "STU1000", "Fall 2016", "2016-08-22T04:00:00Z", role="student"),
            course(106, "Writing with AI", "ENC3250-18Fall", "Fall 2018", "2018-08-20T04:00:00Z"),
        ]
        for i in range(25):  # filler courses to force several pages
            self.courses.append(course(200 + i, f"Filler Seminar {i:02d}", f"FIL{i:03d}", "Fall 2022", "2022-08-22T04:00:00Z"))

        # Build export packages.
        self.cc_small = self._make_cc("small.imscc", {
            "web_resources/Syllabus.pdf": b"%PDF-1.4 syllabus" * 100,
            "web_resources/Readings/Week 1: Barthes?.pdf": b"%PDF-1.4 reading" * 200,
            "wiki_content/welcome.html": b"<html><body>Welcome to Literary Theory</body></html>",
            "course_settings/course_settings.xml": b"<course/>",
        })
        self.cc_big = self._make_big_cc("big.imscc", big_mb)
        self.cc_files_only = self._make_cc("filesonly.zip", {"Readings/notes.docx": b"PK fake docx" * 50})
        self.sub_file = self.workdir / "essay.pdf"
        self.sub_file.write_bytes(b"%PDF-1.4 student essay" * 300)
        self.register_file(9001, self.sub_file)

    def _make_cc(self, name, members):
        path = self.workdir / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("imsmanifest.xml", "<manifest/>")
            for member, data in members.items():
                zf.writestr(member, data)
        return path

    def _make_big_cc(self, name, mb):
        path = self.workdir / name
        block = os.urandom(1024 * 1024)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
            zf.writestr("imsmanifest.xml", "<manifest/>")
            with zf.open("web_resources/Lectures/lecture-recording.mp4", "w", force_zip64=True) as fh:
                for _ in range(mb):
                    fh.write(block)
        return path

    def register_file(self, fid, path):
        self.files[fid] = Path(path)

    def new_id(self):
        with self.lock:
            self.next_id += 1
            return self.next_id

    # -- export simulation ---------------------------------------------------------------

    def start_export(self, cid, export_type):
        eid = self.new_id()
        if export_type == "zip":
            source, duration, fails = self.cc_files_only, 1.0, False
        elif cid == 102:
            source, duration, fails = self.cc_big, 2.5, False
        elif cid == 103:
            source, duration, fails = None, 1.5, True
        else:
            source, duration, fails = self.cc_small, 2.0, False
        fid = self.new_id()
        if source:
            self.register_file(fid, source)
        exp = {"id": eid, "course_id": cid, "export_type": export_type, "t0": time.time(),
               "duration": duration, "fails": fails, "file_id": fid, "source": source}
        self.exports[eid] = exp
        self.exports_started.append((cid, export_type))
        return self.export_json(exp)

    def export_json(self, exp):
        elapsed = time.time() - exp["t0"]
        done = elapsed >= exp["duration"]
        if exp["fails"] and elapsed >= exp["duration"]:
            state = "failed"
        elif done:
            state = "exported"
        else:
            state = "exporting"
        out = {
            "id": exp["id"], "export_type": exp["export_type"], "workflow_state": state,
            "created_at": iso(exp["t0"]), "user_id": USER_ID,
            "progress_url": f"{self.canvas_base}/api/v1/progress/{exp['id']}",
        }
        if state == "exported":
            out["attachment"] = {
                "id": exp["file_id"], "display_name": "export.imscc", "size": exp["source"].stat().st_size,
                "url": f"{self.canvas_base}/files/{exp['file_id']}/download?download_frd=1&verifier=v{exp['file_id']}",
            }
        return out

    def progress_json(self, eid):
        exp = self.exports[eid]
        elapsed = time.time() - exp["t0"]
        pct = min(100.0, round(elapsed / exp["duration"] * 100, 1))
        if exp["fails"] and pct >= 100:
            return {"id": eid, "workflow_state": "failed", "completion": pct, "message": "boom"}
        return {"id": eid, "workflow_state": "completed" if pct >= 100 else "running", "completion": pct}


def make_handlers(world: World):
    class CanvasHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _session(self):
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            sid = jar["canvas_session"].value if "canvas_session" in jar else None
            return sid if sid in world.sessions else None

        def _json(self, code, obj, headers=None):
            body = json.dumps(obj).encode()
            if self._session() and not self.headers.get("Authorization"):
                body = b"while(1);" + body  # Canvas prefixes JSON for cookie-authenticated requests
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _authed(self, write=False):
            if self.headers.get("Authorization") == f"Bearer {TOKEN}":
                return True
            if self._session():
                world.session_api_calls += 1
                if write:
                    if self.headers.get("X-CSRF-Token") != world.csrf:
                        world.csrf_rejected += 1
                        self._json(422, {"errors": [{"message": "Invalid authenticity token"}]})
                        return False
                    world.csrf_ok += 1
                return True
            if self.headers.get("Authorization"):
                self._json(401, {"errors": [{"message": "Invalid access token."}]})
            else:
                self._json(401, {"status": "unauthenticated", "errors": [{"message": "user authorization required"}]})
            return False

        def _html(self, code, html, headers=None):
            body = html.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            q = urllib.parse.parse_qs(parsed.query)
            path = parsed.path
            if path in ("/", "/login"):
                if self._session():
                    return self._html(200, "<h1>Dashboard</h1>")
                anon = [("Set-Cookie", f"_csrf_token={urllib.parse.quote(world.csrf, safe='')}; Path=/")]
                auto = "<script>setTimeout(() => document.forms[0].submit(), 800)</script>" if world.auto_login else ""
                return self._html(200, "<h1>UCF sign-in</h1><form method=post action=/login>"
                                       "<input name=nid><input name=password type=password><button>Sign in</button></form>" + auto, anon)
            m = re.fullmatch(r"/files/(\d+)/download", path)
            if m:
                fid = int(m.group(1))
                if q.get("verifier") != [f"v{fid}"] and not self._authed():
                    return
                self.send_response(302)
                self.send_header("Location", f"{world.files_base}/presigned/{fid}?X-Signature=abc{fid}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._authed():
                return
            if path == "/api/v1/users/self":
                return self._json(200, {"id": USER_ID, "name": "Test Professor", "short_name": "Prof"})
            if path == "/api/v1/courses":
                if not world.rate_limited_once:
                    world.rate_limited_once = True
                    body = b"403 Forbidden (Rate Limit Exceeded)"
                    self.send_response(403)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                completed_only = q.get("enrollment_state") == ["completed"]
                rows = [c for c in world.courses
                        if (c["enrollments"][0]["enrollment_state"] == "completed") == completed_only]
                page = int(q.get("page", ["1"])[0])
                per = min(int(q.get("per_page", ["10"])[0]), 10)
                chunk = rows[(page - 1) * per: page * per]
                headers = {}
                if page * per < len(rows):
                    nq = dict(q)
                    nq["page"] = [str(page + 1)]
                    nxt = f"{world.canvas_base}/api/v1/courses?" + urllib.parse.urlencode(nq, doseq=True)
                    headers["Link"] = f'<{nxt}>; rel="next", <{world.canvas_base}/api/v1/courses?page=1>; rel="first"'
                return self._json(200, chunk, headers)
            m = re.fullmatch(r"/api/v1/courses/(\d+)/content_exports(?:/(\d+))?", path)
            if m:
                cid = int(m.group(1))
                if m.group(2):
                    exp = world.exports.get(int(m.group(2)))
                    return self._json(200, world.export_json(exp)) if exp else self._json(404, {"errors": [{"message": "not found"}]})
                mine = [world.export_json(e) for e in world.exports.values() if e["course_id"] == cid]
                return self._json(200, list(reversed(mine)))
            m = re.fullmatch(r"/api/v1/progress/(\d+)", path)
            if m:
                return self._json(200, world.progress_json(int(m.group(1))))
            m = re.fullmatch(r"/api/v1/courses/(\d+)/(assignments|enrollments|students/submissions)", path)
            if m and int(m.group(1)) == 106:
                kind = m.group(2)
                if kind == "assignments":
                    return self._json(200, [
                        {"id": 1, "name": "Essay 1: Close reading", "points_possible": 100},
                        {"id": 2, "name": "=HYPERLINK(evil)", "points_possible": 10},
                        {"id": 3, "name": "Video reflection", "points_possible": 5},
                    ])
                if kind == "enrollments":
                    return self._json(200, [
                        {"user_id": 11, "user": {"name": "Ada Lovelace", "sortable_name": "Lovelace, Ada", "sis_user_id": "N123"},
                         "grades": {"current_score": 91.5, "final_score": 88.0, "current_grade": "A-", "final_grade": "B+"}},
                        {"user_id": 12, "user": {"name": "Ted Nelson", "sortable_name": "Nelson, Ted", "sis_user_id": "N456"},
                         "grades": {"current_score": 77, "final_score": 77, "current_grade": "C+", "final_grade": "C+"}},
                    ])
                ids = {int(x) for x in q.get("student_ids[]", [])}
                subs = [
                    {"user_id": 11, "assignment_id": 1, "score": 95, "workflow_state": "graded", "submission_type": "online_upload",
                     "attachments": [{"display_name": "Lovelace essay.pdf", "size": world.sub_file.stat().st_size,
                                      "url": f"{world.canvas_base}/files/9001/download?download_frd=1&verifier=v9001"}]},
                    {"user_id": 11, "assignment_id": 2, "score": None, "excused": True, "workflow_state": "graded"},
                    {"user_id": 12, "assignment_id": 1, "score": 80, "workflow_state": "graded", "submission_type": "online_text_entry",
                     "body": "<p>My close reading of the poem…</p>"},
                    {"user_id": 12, "assignment_id": 2, "score": None, "workflow_state": "unsubmitted"},
                    {"user_id": 12, "assignment_id": 3, "score": 5, "workflow_state": "graded", "submission_type": "media_recording"},
                ]
                return self._json(200, [s for s in subs if s["user_id"] in ids])
            if m:  # other courses: no students or assignments
                return self._json(200, [])
            self._json(404, {"errors": [{"message": "The specified resource does not exist."}]})

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode())
            if self.path == "/login":
                sid = secrets.token_hex(16)
                world.sessions.add(sid)
                world.logins += 1
                self.send_response(302)
                self.send_header("Set-Cookie", f"canvas_session={sid}; Path=/; HttpOnly")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self._authed(write=True):
                return
            m = re.fullmatch(r"/api/v1/courses/(\d+)/content_exports", self.path)
            if m:
                cid = int(m.group(1))
                if cid == 104:
                    return self._json(401, {"status": "unauthorized", "errors": [{"message": "user not authorized to perform that action"}]})
                return self._json(200, world.start_export(cid, form.get("export_type", ["common_cartridge"])[0]))
            self._json(404, {"errors": [{"message": "not found"}]})

    class FileHostHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            world.filehost_requests += 1
            if self.headers.get("Authorization"):
                world.auth_rejected_on_filehost += 1
                body = b"<Error><Code>InvalidArgument</Code><Message>Only one auth mechanism allowed</Message></Error>"
                self.send_response(400)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            m = re.fullmatch(r"/presigned/(\d+)", urllib.parse.urlsplit(self.path).path)
            path = world.files.get(int(m.group(1))) if m else None
            if not path:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            fid = int(m.group(1))
            size = path.stat().st_size
            start = 0
            rng = self.headers.get("Range")
            if rng:
                world.range_requests += 1
                start = int(re.match(r"bytes=(\d+)-", rng).group(1))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size - start))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            drop_at = None
            if fid in world.drop_once and start == 0:
                world.drop_once.discard(fid)
                drop_at = size // 3
            with open(path, "rb") as fh:
                fh.seek(start)
                sent = 0
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    if drop_at is not None and sent + len(chunk) > drop_at:
                        self.wfile.write(chunk[: max(0, drop_at - sent)])
                        self.wfile.flush()
                        self.close_connection = True
                        self.connection.shutdown(2)
                        return
                    self.wfile.write(chunk)
                    sent += len(chunk)
                    if world.throttle:
                        time.sleep(world.throttle)

    return CanvasHandler, FileHostHandler


def start(workdir, big_mb=64):
    world = World(workdir, big_mb=big_mb)
    world.throttle = 0
    canvas_h, files_h = make_handlers(world)
    canvas = ThreadingHTTPServer(("127.0.0.1", 0), canvas_h)
    files = ThreadingHTTPServer(("127.0.0.1", 0), files_h)
    canvas.daemon_threads = files.daemon_threads = True
    world.canvas_base = f"http://127.0.0.1:{canvas.server_address[1]}"
    world.files_base = f"http://127.0.0.1:{files.server_address[1]}"
    for srv in (canvas, files):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return world, canvas, files


if __name__ == "__main__":
    import sys
    w, c, f = start(sys.argv[1] if len(sys.argv) > 1 else "/tmp/mockcanvas", big_mb=int(os.environ.get("BIG_MB", "64")))
    w.throttle = float(os.environ.get("THROTTLE", "0"))
    print(w.canvas_base, flush=True)
    threading.Event().wait()
