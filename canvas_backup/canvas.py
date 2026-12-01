"""Minimal Canvas REST API client (standard library only, plus optional trust store).

Design notes
- Token-authenticated calls go straight from this program to Canvas; nothing is
  proxied through any other server.
- File downloads from Canvas redirect to a separate file host (often a pre-signed
  cloud-storage URL). The Authorization header must NOT follow that redirect: it
  would leak the token and storage services reject requests that carry it.
- Downloads are streamed to disk in 1 MB chunks and resume with HTTP Range.
"""

import http.client
import http.cookiejar
import json
import logging
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from . import VERSION

log = logging.getLogger("canvas")

USER_AGENT = f"CanvasCourseBackup/{VERSION}"
TEACHING_TYPES = {"teacher", "ta", "designer"}
CHUNK = 1024 * 1024


class CanvasError(Exception):
    def __init__(self, message, status=None, detail=None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class Cancelled(Exception):
    pass


class IncompleteDownload(Exception):
    pass


def make_ssl_context():
    """Prefer the operating system's certificate store (works with campus
    networks that inspect TLS); fall back to certifi, then Python's default."""
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001
        pass
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


class _StripAuthOnHostChange(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).netloc.lower()
            new_host = urllib.parse.urlsplit(newurl).netloc.lower()
            if old_host != new_host:
                new.remove_header("Authorization")
        return new


def normalize_base_url(text):
    text = (text or "").strip()
    if not text:
        raise CanvasError("Please enter your Canvas web address.")
    if "://" not in text:
        text = "https://" + text
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise CanvasError("That doesn't look like a web address. Example: https://webcourses.ucf.edu")
    return f"{parts.scheme}://{parts.netloc}"


def parse_next_link(link_header):
    for part in (link_header or "").split(","):
        m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part)
        if m:
            return m.group(1)
    return None


def _backoff(attempt, retry_after=None):
    if retry_after:
        try:
            return min(60.0, float(retry_after))
        except ValueError:
            pass
    return min(30.0, (2 ** attempt) * 0.5) + random.random()


def _friendly_http_error(code, body):
    low = (body or "").lower()
    if code == 401 and ("unauthenticated" in low or "authorization required" in low):
        return "Your Canvas sign-in has expired or isn't valid. Sign in again."
    if code == 401:
        if "invalid access token" in low or "invalid_token" in low or "expired" in low:
            return "Canvas didn't accept that access token. It may be mistyped, expired, or deleted."
        return "Canvas says your account isn't allowed to do this in this course."
    if code == 403:
        return "Canvas says your account isn't allowed to do this."
    if code == 404:
        return "Canvas couldn't find this. It may already have been deleted."
    if code >= 500:
        return f"Canvas had a problem on its end (error {code}). Try again in a few minutes."
    return f"Canvas returned an unexpected error ({code})."


def _friendly_network_error(exc):
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError):
        return "A secure connection to Canvas couldn't be set up. Check your network or VPN."
    if isinstance(reason, socket.gaierror):
        return "Couldn't find that Canvas address. Check the spelling and your internet connection."
    return "Couldn't reach Canvas. Check your internet connection and try again."


class Canvas:
    """Talks to Canvas either with an access token, or with the cookies of a browser
    session the user signed in to (see browser_login.py)."""

    def __init__(self, base_url, token=None, timeout=60, cookies=None):
        self.base = normalize_base_url(base_url)
        self.token = (token or "").strip()
        self.cookies = cookies
        if not self.token and cookies is None:
            raise CanvasError("Please paste your Canvas access token.")
        self.timeout = timeout
        handlers = [_StripAuthOnHostChange(), urllib.request.HTTPSHandler(context=make_ssl_context())]
        if cookies is not None:
            # The jar only sends cookies back to the hosts that set them, and keeps
            # them up to date when Canvas refreshes the session.
            handlers.append(urllib.request.HTTPCookieProcessor(cookies))
        self.opener = urllib.request.build_opener(*handlers)

    @property
    def session_mode(self):
        return self.cookies is not None and not self.token

    def replace_cookies(self, jar):
        """After the user signs in again, swap in the fresh session (jobs keep their client)."""
        self.cookies.clear()
        for cookie in jar:
            self.cookies.set_cookie(cookie)

    def _csrf_token(self):
        host = urllib.parse.urlsplit(self.base).hostname
        for cookie in self.cookies or []:
            if cookie.name == "_csrf_token" and host and host.endswith(cookie.domain.lstrip(".")):
                return urllib.parse.unquote(cookie.value)
        return None

    def session_alive(self):
        """False only when Canvas clearly says the signed-in session is gone."""
        try:
            self.request_json("GET", "/api/v1/users/self", retries=1)
            return True
        except CanvasError as e:
            return e.status not in (401, 403)

    # -- low level -------------------------------------------------------------

    def _url(self, path_or_url, params=None):
        url = path_or_url if path_or_url.startswith(("http://", "https://")) else self.base + path_or_url
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        return url

    def _open(self, url, method="GET", data=None, headers=None, auth=True, timeout=None):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", USER_AGENT)
        if auth and self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if self.session_mode and method not in ("GET", "HEAD"):
            csrf = self._csrf_token()  # Canvas requires this for signed-in (cookie) requests that change things
            if csrf:
                req.add_header("X-CSRF-Token", csrf)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        return self.opener.open(req, timeout=timeout or self.timeout)

    def request_json(self, method, path, params=None, form=None, retries=5):
        url = self._url(path, params)
        data = urllib.parse.urlencode(form, doseq=True).encode() if form is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        attempt = 0
        while True:
            try:
                with self._open(url, method, data, headers) as resp:
                    body = resp.read()
                    link = resp.headers.get("Link", "")
                    ctype = resp.headers.get("Content-Type", "")
                if body.startswith(b"while(1);"):
                    body = body[len(b"while(1);"):]
                if body and "json" not in ctype.lower() and body.lstrip()[:1] == b"<":
                    raise CanvasError("That address answered with a web page, not Canvas data. Is it your Canvas address?")
                return (json.loads(body.decode("utf-8")) if body else None), link
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:4000]
                rate_limited = e.code == 403 and "rate limit" in body.lower()
                if (e.code in (429, 500, 502, 503, 504) or rate_limited) and attempt < retries:
                    attempt += 1
                    wait = _backoff(attempt, e.headers.get("Retry-After") if e.headers else None)
                    log.info("Canvas %s on %s; retry %s in %.1fs", e.code, path, attempt, wait)
                    time.sleep(wait)
                    continue
                log.warning("Canvas HTTP %s on %s %s: %s", e.code, method, path, body[:300])
                raise CanvasError(_friendly_http_error(e.code, body), status=e.code, detail=body) from None
            except json.JSONDecodeError:
                raise CanvasError("That address didn't answer like a Canvas site. Is it your Canvas address?") from None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException) as e:
                if attempt < retries:
                    attempt += 1
                    wait = _backoff(attempt)
                    log.info("Network error on %s (%s); retry %s in %.1fs", path, e, attempt, wait)
                    time.sleep(wait)
                    continue
                raise CanvasError(_friendly_network_error(e)) from None

    def get_all(self, path, params=None, max_pages=500):
        items, url = [], self._url(path, params)
        for _ in range(max_pages):
            data, link = self.request_json("GET", url)
            if isinstance(data, list):
                items.extend(data)
            elif data:
                items.append(data)
            url = parse_next_link(link)
            if not url:
                break
        return items

    # -- account and courses ------------------------------------------------------

    def get_self(self):
        data, _ = self.request_json("GET", "/api/v1/users/self", retries=2)
        return data

    def list_teaching_courses(self):
        """Courses where the user is a teacher, TA or designer, including concluded ones.

        Canvas's default list hides some concluded courses, so two queries are
        merged: one by course state and one for completed enrollments."""
        base = [
            ("per_page", "100"),
            ("include[]", "term"),
            ("include[]", "concluded"),
            ("include[]", "storage_quota_used_mb"),
            ("state[]", "unpublished"),
            ("state[]", "available"),
            ("state[]", "completed"),
        ]
        merged = {}
        for extra in ([], [("enrollment_state", "completed")]):
            for course in self.get_all("/api/v1/courses", base + extra):
                if not isinstance(course, dict) or "id" not in course or not course.get("name"):
                    continue
                if course["id"] in merged:
                    known = merged[course["id"]].setdefault("enrollments", [])
                    known.extend(course.get("enrollments") or [])
                else:
                    merged[course["id"]] = course
        result = []
        for course in merged.values():
            enrollments = course.get("enrollments") or []
            types = {e.get("type") for e in enrollments}
            if enrollments and not (types & TEACHING_TYPES):
                continue
            result.append(summarize_course(course))
        return result

    # -- exports ------------------------------------------------------------------

    def start_export(self, course_id, export_type="common_cartridge"):
        data, _ = self.request_json(
            "POST",
            f"/api/v1/courses/{course_id}/content_exports",
            form=[("export_type", export_type), ("skip_notifications", "true")],
            retries=2,
        )
        return data

    def get_export(self, course_id, export_id):
        data, _ = self.request_json("GET", f"/api/v1/courses/{course_id}/content_exports/{export_id}")
        return data

    def recent_exports(self, course_id):
        data, _ = self.request_json("GET", f"/api/v1/courses/{course_id}/content_exports", params=[("per_page", "20")])
        return data if isinstance(data, list) else []

    def get_progress(self, progress_url):
        data, _ = self.request_json("GET", progress_url)
        return data

    # -- grades and submissions ------------------------------------------------------

    def assignments(self, course_id):
        return self.get_all(
            f"/api/v1/courses/{course_id}/assignments", [("per_page", "100"), ("order_by", "position")]
        )

    def student_enrollments(self, course_id):
        rows = self.get_all(
            f"/api/v1/courses/{course_id}/enrollments",
            [
                ("per_page", "100"),
                ("type[]", "StudentEnrollment"),
                ("state[]", "active"),
                ("state[]", "completed"),
                ("state[]", "inactive"),
            ],
        )
        seen, out = set(), []
        for row in rows:
            uid = row.get("user_id")
            if uid in seen:
                continue
            seen.add(uid)
            out.append(row)
        return out

    def submissions_for(self, course_id, student_ids):
        out = []
        ids = list(student_ids)
        for i in range(0, len(ids), 50):
            params = [("per_page", "100")] + [("student_ids[]", str(s)) for s in ids[i:i + 50]]
            out.extend(self.get_all(f"/api/v1/courses/{course_id}/students/submissions", params))
        return out

    # -- downloads ------------------------------------------------------------------

    def download(self, url, part_path, progress_cb=None, cancel=None, expected_size=None):
        """Stream url into part_path, resuming from its current size when possible."""
        existing = part_path.stat().st_size if part_path.exists() else 0
        if expected_size and existing == expected_size:
            return existing
        headers = {"Range": f"bytes={existing}-"} if existing else {}
        try:
            resp = self._open(url, headers=headers, timeout=120)
        except urllib.error.HTTPError as e:
            if e.code == 416 and existing:
                return existing
            body = e.read().decode("utf-8", "replace")[:2000]
            raise CanvasError(_friendly_http_error(e.code, body), status=e.code, detail=body) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException) as e:
            raise CanvasError(_friendly_network_error(e)) from None

        with resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                raise CanvasError("Canvas sent a web page instead of the file (the download link may have expired).")
            if resp.status == 206:
                mode, done = "ab", existing
                m = re.search(r"/(\d+)\s*$", resp.headers.get("Content-Range", ""))
                total = int(m.group(1)) if m else expected_size
            else:
                mode, done = "wb", 0
                length = resp.headers.get("Content-Length")
                total = int(length) if length and length.isdigit() else expected_size
            if progress_cb:
                progress_cb(done, total)
            with open(part_path, mode) as fh:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    try:
                        chunk = resp.read(CHUNK)
                    except (socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException, ssl.SSLError) as e:
                        raise IncompleteDownload(f"connection interrupted after {done} bytes: {e}") from None
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total)
        if total and done < total:
            raise IncompleteDownload(f"got {done} of {total} bytes")
        return done


def summarize_course(course):
    term = course.get("term") or {}
    term_name = (term.get("name") or "").strip()
    start = term.get("start_at") or course.get("start_at") or course.get("created_at")
    end = term.get("end_at") or course.get("end_at")
    if not term_name or term_name.lower() == "default term":
        term_name = f"No term ({start[:4]})" if start else "No term"
    roles = sorted({e.get("type") for e in course.get("enrollments") or [] if e.get("type")})
    return {
        "id": course["id"],
        "name": course.get("name") or course.get("course_code") or f"Course {course['id']}",
        "code": course.get("course_code") or "",
        "term": term_name,
        "start": start,
        "end": end,
        "concluded": bool(course.get("concluded")),
        "state": course.get("workflow_state"),
        "size_mb": course.get("storage_quota_used_mb"),
        "roles": roles,
    }
