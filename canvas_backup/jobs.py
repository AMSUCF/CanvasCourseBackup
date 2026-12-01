"""Background jobs: one job per course, run a few at a time."""

import csv
import datetime as dt
import errno
import html
import logging
import os
import queue
import shutil
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path

from .canvas import CanvasError, Cancelled, IncompleteDownload, CHUNK
from .keepawake import KeepAwake
from .util import free_space, human_size, safe_name, unique_path

log = logging.getLogger("jobs")

WORKING_STATES = {"queued", "packaging", "downloading", "verifying", "extras"}
EXPORT_FAILED_MSG = "Canvas couldn't package this course. Try again, or save just the course files."
LOG_COLUMNS = ["Date", "Term", "Course", "Course code", "Canvas course ID", "Result", "Saved file", "Size", "Notes"]

ABOUT_TEXT = """About your Canvas course backups
================================

Each folder here holds one course.

THE .imscc FILE
  This is a complete Canvas course export: pages, assignments, quizzes,
  discussions, modules, settings, and uploaded files. It is the official
  Canvas format for moving a course.

  To put it back into Canvas: open any course you teach, go to
  Settings > Import Course Content, choose "Canvas Course Export Package",
  and select the .imscc file.

  To look inside without Canvas: make a copy, rename the copy so it ends in
  .zip instead of .imscc, and open it. Uploaded files are in "web_resources".

"Course files" AND "Course pages" FOLDERS (if you chose to unpack)
  Plain copies of your uploaded files and Canvas pages, for easy browsing.

GRADES (.csv) AND "Submissions" FOLDERS (if you chose them)
  These contain student records protected by FERPA. Keep them only on
  secure, university-approved storage and delete them when no longer needed.

NOT INCLUDED
  - Student work and grades are not part of the .imscc course export.
  - Videos hosted in Panopto or Kaltura are not stored in Canvas, so they are
    not in these exports. Save those from Panopto or Kaltura directly.

"Backup log.csv" lists every course this app saved, with dates and sizes.
"""


class ExportFailed(Exception):
    pass


def fs_path(path: Path) -> Path:
    """On Windows, use the extended-length form so deep folders don't hit the
    260-character limit. Elsewhere, return the path unchanged."""
    if os.name != "nt":
        return Path(path)
    s = os.path.abspath(str(path))
    if s.startswith("\\\\?\\"):
        return Path(s)
    if s.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + s[2:])
    return Path("\\\\?\\" + s)


def display_path(path) -> str:
    s = str(path)
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


def course_folder_name(course):
    return f"{safe_name(course['term'] + ' - ' + course['name'], 60)} ({course['id']})"


def already_saved(root, course):
    folder = Path(root) / course_folder_name(course)
    try:
        return folder.is_dir() and any(
            p.suffix.lower() == ".imscc" or p.name.lower().endswith("course files.zip") or " - course files " in p.name.lower()
            for p in folder.iterdir()
        )
    except OSError:
        return False


def _parse_time(value):
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _csv_text(value):
    """Prevent spreadsheet formula injection in text cells."""
    s = "" if value is None else str(value)
    if s[:1] in ("=", "+", "-", "@") :
        return "'" + s
    return s


class Job:
    def __init__(self, course, options, root):
        self.id = uuid.uuid4().hex[:10]
        self.course = course
        self.options = dict(options)
        self.root = fs_path(Path(root))
        self.folder = self.root / course_folder_name(course)
        self.export_type = "common_cartridge"
        self.state = "queued"
        self.message = "Waiting its turn"
        self.percent = None
        self.bytes_done = 0
        self.bytes_total = None
        self.file_path = None
        self.export_id = None
        self.warnings = []
        self.notes = []  # informational; doesn't turn the course yellow
        self.can_files_only = False
        self.needs_signin = False  # failed because the browser sign-in expired
        self.cancel = threading.Event()
        self.created = time.time()
        self.finished = None

    def update(self, **kw):
        for key, value in kw.items():
            setattr(self, key, value)

    def to_dict(self):
        return {
            "id": self.id,
            "course": self.course,
            "state": self.state,
            "message": self.message,
            "percent": self.percent,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "size_text": human_size(self.bytes_total) if self.bytes_total else None,
            "file_path": display_path(self.file_path) if self.file_path else None,
            "folder": display_path(self.folder),
            "export_type": self.export_type,
            "warnings": list(self.warnings),
            "notes": list(self.notes),
            "can_files_only": self.can_files_only,
            "needs_signin": self.needs_signin,
        }


class JobManager:
    def __init__(self, workers=3):
        self.jobs = {}
        self.lock = threading.RLock()
        self.log_lock = threading.Lock()
        self.q = queue.Queue()
        self.client = None
        self.user_id = None
        self.keep_awake = KeepAwake()
        for i in range(workers):
            threading.Thread(target=self._worker, name=f"backup-worker-{i}", daemon=True).start()

    # -- public API used by the web server ---------------------------------------------

    def set_client(self, client, user_id):
        self.client = client
        self.user_id = user_id

    def submit(self, courses, options, root):
        root = Path(root)
        _makedirs(fs_path(root))
        self._write_about(fs_path(root))
        created = []
        with self.lock:
            busy = {j.course["id"] for j in self.jobs.values() if j.state in WORKING_STATES}
            for course in courses:
                if course["id"] in busy:
                    continue
                job = Job(course, options, root)
                self.jobs[job.id] = job
                created.append(job)
                self.q.put(job.id)
        self._update_awake()
        return created

    def retry(self, job_id, files_only=False):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.state in WORKING_STATES:
                return None
            if files_only:
                job.export_type = "zip"
                job.export_id = None
            job.update(state="queued", message="Waiting its turn", percent=None, bytes_done=0,
                       bytes_total=None, warnings=[], notes=[], can_files_only=False, needs_signin=False,
                       finished=None)
            job.cancel = threading.Event()
            self.q.put(job.id)
        self._update_awake()
        return job

    def cancel(self, job_id=None):
        with self.lock:
            targets = [self.jobs[job_id]] if job_id in self.jobs else ([] if job_id else list(self.jobs.values()))
            for job in targets:
                if job.state in WORKING_STATES:
                    job.cancel.set()
                    if job.state == "queued":
                        job.update(state="cancelled", message="Cancelled")

    def retry_signin_failures(self):
        """Restart every course that stopped because the sign-in expired."""
        with self.lock:
            ids = [j.id for j in self.jobs.values() if j.state == "failed" and j.needs_signin]
        for jid in ids:
            self.retry(jid)
        return len(ids)

    def clear_finished(self):
        with self.lock:
            for jid in [j.id for j in self.jobs.values() if j.state not in WORKING_STATES]:
                del self.jobs[jid]

    def snapshot(self):
        with self.lock:
            return [j.to_dict() for j in self.jobs.values()]

    def active_count(self):
        with self.lock:
            return sum(1 for j in self.jobs.values() if j.state in WORKING_STATES)

    # -- worker ------------------------------------------------------------------------

    def _update_awake(self):
        self.keep_awake.set(self.active_count() > 0)

    def _worker(self):
        while True:
            job_id = self.q.get()
            job = self.jobs.get(job_id)
            if job is None or job.state != "queued":
                continue
            if job.cancel.is_set():
                job.update(state="cancelled", message="Cancelled")
                continue
            try:
                self._run(job)
            except Cancelled:
                job.update(state="cancelled", message="Cancelled. Click Try again to resume.")
            except ExportFailed as e:
                job.update(state="failed", message=str(e), can_files_only=job.export_type == "common_cartridge")
            except CanvasError as e:
                client = self.client
                if e.status in (401, 403) and client is not None and client.session_mode and not client.session_alive():
                    job.update(state="failed", needs_signin=True,
                               message="Your Canvas sign-in expired. Click \u201cSign in again\u201d and this course will pick up where it left off.")
                else:
                    job.update(state="failed", message=str(e),
                               can_files_only=job.export_type == "common_cartridge" and e.status not in (401, 403))
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    msg = "Your computer ran out of space. Free up space or choose another folder, then click Try again."
                elif e.errno in (errno.EACCES, errno.EPERM):
                    msg = "This app isn't allowed to save in that folder. Choose a different folder."
                    if sys.platform == "darwin":
                        msg += (" (Or allow it in System Settings > Privacy & Security > Files and Folders,"
                                " then click Try again.)")
                else:
                    msg = f"Couldn't save the file ({e.strerror or e})."
                log.exception("File error in job %s", job.id)
                job.update(state="failed", message=msg)
            except Exception as e:  # noqa: BLE001
                log.exception("Unexpected error in job %s", job.id)
                job.update(state="failed", message=f"Something unexpected went wrong ({type(e).__name__}). Click Try again.")
            finally:
                job.finished = time.time()
                job.percent = 100.0 if job.state in ("done", "warning") else job.percent
                self._append_log(job)
                self._update_awake()

    def _sleep(self, job, seconds):
        if job.cancel.wait(seconds):
            raise Cancelled()

    def _run(self, job):
        client = self.client
        if client is None:
            raise CanvasError("Not connected to Canvas.")
        course = job.course
        _makedirs(job.folder)

        job.update(state="packaging", message="Asking Canvas to package the course…", percent=None)
        export = self._get_or_start_export(job)
        export = self._wait_for_export(job, export)

        attachment = export.get("attachment") or {}
        size = attachment.get("size")
        free = free_space(job.folder)
        if size and free is not None and free < size + 200 * 1024 * 1024:
            raise OSError(errno.ENOSPC, "not enough space")

        is_cc = job.export_type == "common_cartridge"
        label = "course export" if is_cc else "course files"
        ext = ".imscc" if is_cc else ".zip"
        stamp = dt.date.today().isoformat()
        final = unique_path(job.folder / f"{safe_name(course['code'] or course['name'], 40)} - {label} {stamp}{ext}")
        part = job.folder / f".download-{job.export_id}.part"

        self._download_with_retries(job, export, part, size)

        job.update(state="verifying", message="Checking the downloaded file…", percent=None)
        if not zipfile.is_zipfile(part):
            part.unlink(missing_ok=True)
            raise CanvasError("The downloaded file was damaged. Click Try again.")
        os.replace(part, final)
        for leftover in job.folder.glob(".download-*.part"):
            leftover.unlink(missing_ok=True)
        job.file_path = str(final)
        job.bytes_done = job.bytes_total = final.stat().st_size

        if job.options.get("unpack"):
            try:
                self._unpack(job, final, is_cc)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("Unpack failed")
                job.warnings.append(f"The course was saved, but unpacking its files failed ({e}).")

        if job.options.get("grades") or job.options.get("submissions"):
            try:
                self._student_records(job)
            except Cancelled:
                raise
            except CanvasError as e:
                job.warnings.append(f"The course was saved, but student records couldn't be: {e}")
            except Exception as e:  # noqa: BLE001
                log.exception("Student records failed")
                job.warnings.append(f"The course was saved, but student records couldn't be ({type(e).__name__}).")

        summary = f"Saved ({human_size(job.bytes_total)})"
        if not is_cc:
            summary = f"Saved course files only ({human_size(job.bytes_total)})"
        job.update(state="warning" if job.warnings else "done", message=summary, percent=100.0)

    # -- export steps ------------------------------------------------------------------

    def _get_or_start_export(self, job):
        client, cid = self.client, job.course["id"]
        if job.export_id:
            try:
                existing = client.get_export(cid, job.export_id)
                state = existing.get("workflow_state")
                if state in ("created", "exporting") or (state == "exported" and (existing.get("attachment") or {}).get("url")):
                    return existing
            except CanvasError:
                pass
        try:
            recent = client.recent_exports(cid)
        except CanvasError:
            recent = []
        now = dt.datetime.now(dt.timezone.utc)
        for exp in recent:
            if exp.get("export_type") != job.export_type:
                continue
            if self.user_id and exp.get("user_id") not in (self.user_id, None):
                continue
            created = _parse_time(exp.get("created_at"))
            if created is None:
                continue
            age = now - created
            state = exp.get("workflow_state")
            if state == "exported" and (exp.get("attachment") or {}).get("url") and age < dt.timedelta(days=3):
                job.update(export_id=exp["id"], message="Found a recent export on Canvas; reusing it")
                return exp
            if state in ("created", "exporting") and age < dt.timedelta(hours=2):
                job.update(export_id=exp["id"])
                return exp
        exp = client.start_export(cid, job.export_type)
        if not exp or "id" not in exp:
            raise ExportFailed(EXPORT_FAILED_MSG)
        job.export_id = exp["id"]
        return exp

    def _wait_for_export(self, job, export):
        client, cid = self.client, job.course["id"]
        started = time.time()
        delay = 2.0
        restarted = False
        while True:
            if job.cancel.is_set():
                raise Cancelled()
            state = export.get("workflow_state")
            url = (export.get("attachment") or {}).get("url")
            if state == "exported" and url:
                return export
            if state == "failed":
                raise ExportFailed(EXPORT_FAILED_MSG)
            if state == "exported" and not url:
                # Finished long ago and the file has expired: make a fresh one.
                if restarted:
                    raise ExportFailed(EXPORT_FAILED_MSG)
                restarted = True
                export = client.start_export(cid, job.export_type)
                job.export_id = export["id"]
                continue
            pct = None
            progress_url = export.get("progress_url")
            if progress_url:
                try:
                    progress = client.get_progress(progress_url) or {}
                    pct = progress.get("completion")
                    if progress.get("workflow_state") == "failed":
                        raise ExportFailed(EXPORT_FAILED_MSG)
                except CanvasError as e:
                    log.info("progress check failed: %s", e)
            if pct is not None:
                job.update(percent=float(pct), message=f"Canvas is packaging the course ({int(pct)}%)…")
            else:
                job.update(message="Canvas is packaging the course…")
            if time.time() - started > 6 * 3600:
                raise ExportFailed("Canvas has been packaging this course for over 6 hours. Try again later, or save just the files.")
            self._sleep(job, delay)
            delay = min(delay * 1.5, 10.0)
            export = client.get_export(cid, export["id"])

    def _download_with_retries(self, job, export, part, size):
        client, cid = self.client, job.course["id"]
        url = export["attachment"]["url"]
        job.update(state="downloading", message="Starting download…", bytes_total=size, percent=0.0)

        def progress(done, total):
            total = total or size
            job.bytes_done = done
            job.bytes_total = total
            if total:
                job.percent = min(100.0, done * 100.0 / total)
                job.message = f"Downloading {human_size(done)} of {human_size(total)}"
            else:
                job.message = f"Downloading {human_size(done)}"

        attempts = 6
        for attempt in range(1, attempts + 1):
            try:
                client.download(url, part, progress, job.cancel, expected_size=size)
                return
            except Cancelled:
                raise
            except (CanvasError, IncompleteDownload) as e:
                log.info("download attempt %s failed for course %s: %s", attempt, cid, e)
                if isinstance(e, CanvasError) and e.status in (401, 403):
                    raise  # not a flaky connection: permission or expired sign-in
                if attempt == attempts:
                    raise CanvasError("The download kept getting interrupted. Click Try again to pick up where it left off.") from None
                job.message = f"Connection interrupted; resuming (attempt {attempt + 1} of {attempts})…"
                self._sleep(job, min(60, 5 * attempt))
                try:  # download links can expire; ask Canvas for a fresh one
                    fresh = client.get_export(cid, job.export_id)
                    url = (fresh.get("attachment") or {}).get("url") or url
                except CanvasError:
                    pass

    # -- optional extras -------------------------------------------------------------------

    def _unpack(self, job, archive, is_cc):
        files_dir, pages_dir = job.folder / "Course files", job.folder / "Course pages"
        count = 0
        with zipfile.ZipFile(archive) as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            for i, info in enumerate(members):
                if job.cancel.is_set():
                    raise Cancelled()
                name = info.filename
                if is_cc:
                    if name.startswith("web_resources/"):
                        rel, dest = name[len("web_resources/"):], files_dir
                    elif name.startswith("wiki_content/") and name.lower().endswith(".html"):
                        rel, dest = name[len("wiki_content/"):], pages_dir
                    else:
                        continue
                else:
                    rel, dest = name, files_dir
                parts = [safe_name(p, 100) for p in rel.split("/") if p not in ("", ".", "..")]
                if not parts:
                    continue
                target = dest.joinpath(*parts)
                _makedirs(target.parent)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
                count += 1
                if i % 20 == 0:
                    job.update(state="extras", message=f"Unpacking course files ({count})…")
        if count == 0:
            job.notes.append("There were no uploaded files or pages to unpack.")

    def _student_records(self, job):
        client, course = self.client, job.course
        cid = course["id"]
        job.update(state="extras", message="Looking up students…", percent=None)
        enrollments = client.student_enrollments(cid)
        if not enrollments:
            job.notes.append("No students were found, so there were no grades or submissions to save.")
            return
        names = {}
        for e in enrollments:
            user = e.get("user") or {}
            names[e["user_id"]] = user.get("sortable_name") or user.get("name") or f"Student {e['user_id']}"
        job.update(message="Looking up assignments…")
        assignments = client.assignments(cid)
        job.update(message="Looking up submissions…")
        subs = client.submissions_for(cid, list(names))
        if job.options.get("grades"):
            self._write_grades(job, enrollments, names, assignments, subs)
        if job.options.get("submissions"):
            self._save_submissions(job, names, assignments, subs)

    def _write_grades(self, job, enrollments, names, assignments, subs):
        course = job.course
        by_key = {(s.get("user_id"), s.get("assignment_id")): s for s in subs}
        path = unique_path(job.folder / f"{safe_name(course['code'] or course['name'], 40)} - grades {dt.date.today().isoformat()}.csv")
        header = ["Student", "SIS user ID"]
        for a in assignments:
            pts = a.get("points_possible")
            header.append(f"{a.get('name', 'Assignment')} ({pts:g} pts)" if isinstance(pts, (int, float)) else a.get("name", "Assignment"))
        header += ["Current score (%)", "Final score (%)", "Current grade", "Final grade"]
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow([_csv_text(h) for h in header])
            for e in sorted(enrollments, key=lambda e: names.get(e["user_id"], "").lower()):
                uid = e["user_id"]
                user = e.get("user") or {}
                row = [_csv_text(names.get(uid)), _csv_text(user.get("sis_user_id") or "")]
                for a in assignments:
                    s = by_key.get((uid, a.get("id"))) or {}
                    if s.get("excused"):
                        row.append("EX")
                    elif s.get("score") is not None:
                        row.append(s["score"])
                    else:
                        row.append(_csv_text(s.get("grade") or ""))
                grades = e.get("grades") or {}
                row += [grades.get("current_score"), grades.get("final_score"),
                        _csv_text(grades.get("current_grade")), _csv_text(grades.get("final_grade"))]
                writer.writerow(["" if v is None else v for v in row])

    def _save_submissions(self, job, names, assignments, subs):
        client = self.client
        by_assignment = {a.get("id"): a for a in assignments}
        root = job.folder / "Submissions"
        plan, media_skipped = [], 0
        for s in subs:
            attachments = s.get("attachments") or []
            if s.get("workflow_state") == "unsubmitted" and not attachments and not s.get("body") and not s.get("url"):
                continue
            a = by_assignment.get(s.get("assignment_id")) or {}
            adir = root / safe_name(a.get("name") or f"Assignment {s.get('assignment_id')}", 35)
            who = safe_name(names.get(s.get("user_id")) or f"Student {s.get('user_id')}", 25)
            for att in attachments:
                fname = safe_name(att.get("display_name") or att.get("filename") or "file", 40)
                plan.append(("file", adir / f"{who} - {fname}", att))
            if s.get("body"):
                plan.append(("text", adir / f"{who} - text entry.html", s["body"]))
            if s.get("submission_type") == "online_url" and s.get("url"):
                plan.append(("link", adir / f"{who} - website link.txt", s["url"]))
            if s.get("submission_type") == "media_recording" and not attachments:
                media_skipped += 1
        if not plan:
            job.notes.append("No student submissions were found.")
            return
        needed = sum((item[2].get("size") or 0) for item in plan if item[0] == "file")
        free = free_space(job.folder)
        if free is not None and needed and free < needed + 200 * 1024 * 1024:
            raise OSError(errno.ENOSPC, "not enough space")
        failures = 0
        for i, (kind, target, payload) in enumerate(plan, 1):
            if job.cancel.is_set():
                raise Cancelled()
            job.update(message=f"Saving student submissions ({i} of {len(plan)})…", percent=i * 100.0 / len(plan))
            _makedirs(target.parent)
            if kind == "file":
                size = payload.get("size")
                if target.exists() and size and target.stat().st_size == size:
                    continue  # saved on an earlier run
                target = unique_path(target)
                part = target.with_name(target.name + ".part")
                ok = False
                for attempt in range(3):
                    try:
                        client.download(payload.get("url"), part, None, job.cancel, expected_size=size)
                        os.replace(part, target)
                        ok = True
                        break
                    except Cancelled:
                        raise
                    except (CanvasError, IncompleteDownload) as e:
                        log.info("submission file failed (%s): %s", attempt, e)
                        self._sleep(job, 2 * (attempt + 1))
                if not ok:
                    failures += 1
                    part.unlink(missing_ok=True)
            elif kind == "text":
                if not target.exists():
                    target.write_text(
                        f"<!doctype html><meta charset='utf-8'><title>{html.escape(target.stem)}</title>\n{payload}\n",
                        encoding="utf-8")
            else:
                if not target.exists():
                    target.write_text(payload + "\n", encoding="utf-8")
        if failures:
            job.warnings.append(f"{failures} student submission file(s) couldn't be downloaded.")
        if media_skipped:
            job.warnings.append(f"{media_skipped} audio/video recording submission(s) live in Canvas's media service and weren't saved.")

    # -- bookkeeping ---------------------------------------------------------------------

    def _write_about(self, root):
        about = root / "About these files.txt"
        if not about.exists():
            try:
                about.write_text(ABOUT_TEXT, encoding="utf-8")
            except OSError:
                pass

    def _append_log(self, job):
        if job.state not in ("done", "warning", "failed"):
            return
        result = {"done": "Saved", "warning": "Saved with notes", "failed": "Failed"}[job.state]
        notes = " | ".join(job.warnings + job.notes) if job.state != "failed" else job.message
        row = [
            dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            job.course.get("term"),
            job.course.get("name"),
            job.course.get("code"),
            job.course.get("id"),
            result,
            display_path(job.file_path) if job.file_path else "",
            human_size(job.bytes_total) if job.file_path else "",
            notes,
        ]
        path = job.root / "Backup log.csv"
        with self.log_lock:
            try:
                new = not path.exists()
                with open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as fh:
                    writer = csv.writer(fh)
                    if new:
                        writer.writerow(LOG_COLUMNS)
                    writer.writerow([_csv_text(v) if isinstance(v, str) else v for v in row])
            except OSError:
                log.warning("couldn't write backup log", exc_info=True)


def _makedirs(path):
    os.makedirs(path, exist_ok=True)
