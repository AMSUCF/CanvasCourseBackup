# Maintainer notes

## How it works

A small Python program (standard library, plus `truststore`/`certifi` for certificates) that:

1. starts a web server on `127.0.0.1` on a random port and opens the browser to it;
2. shows a small Tk window ("running" / Open page / Quit), falling back to console mode if Tk isn't available;
3. makes all requests to Canvas itself. Canvas doesn't send CORS headers, so a plain web page couldn't make them.

It connects by having the person sign in with their browser:

- `browser_login.py` finds Chrome, Edge or Brave and opens it with
  a throwaway profile (`--user-data-dir` in a temp folder) and `--remote-debugging-port=0`, pointed at the Canvas site.
  The person signs in normally. Through the DevTools protocol (`Storage.getCookies`, the same interface Playwright
  uses), the app reads the Canvas-domain cookies every ~1.5 s and asks Canvas who is signed in. Once that
  succeeds, it closes the window and deletes the profile. From then on the client sends those cookies, plus Canvas's
  CSRF header (from the `_csrf_token` cookie) on POSTs, exactly as Canvas's own pages do.
  Playwright itself isn't bundled: it would add ~100 MB and break the single universal Mac build.
  - Tested against real webcourses.ucf.edu up to the point of signing in: the window receives `canvas_session`,
    `_csrf_token` and `log_session_id`, and unauthenticated checks return
    `{"status":"unauthenticated","errors":[{"message":"user authorization required"}]}`, which the app handles.
  - If the session expires mid-run, affected courses pause with a **Sign in again** banner. Signing in again
    swaps the cookies into the running client and restarts those courses automatically, resuming partial downloads.
  - The DevTools port is open only on 127.0.0.1, only while the sign-in window is open (normally under a minute).

```
run.py                        entry point (PyInstaller + `python run.py`)
canvas_backup/launcher.py     server thread, browser, Tk control window, folder picker
canvas_backup/server.py       local web server for the page (session key + Host check)
canvas_backup/canvas.py       Canvas client (signed-in session): pagination, retries, rate limits, downloads
canvas_backup/browser_login.py   sign in through the user's Chrome/Edge and capture the session
canvas_backup/jobs.py         per-course jobs (3 at a time): export → poll → download → verify → extras
canvas_backup/static/index.html   the whole interface (no external assets)
tests/mock_canvas.py          fake Canvas server for testing
tests/test_e2e.py             38 automated checks against the fake server (signed-in session, no browser needed)
tests/test_browser_signin.py  15 checks: real headless Chrome signs in to the fake Canvas, backs up, survives expiry
tests/ui_walkthrough.py       headless-browser click-through with screenshots (needs playwright)
packaging/                    PyInstaller spec + macOS entitlements
site/                         the public download page (index.html) and its builder
.github/workflows/build.yml   builds Mac (.app, universal) and Windows (.exe); publishes releases
.github/workflows/pages.yml   publishes the download page to GitHub Pages
```

### What the app asks Canvas for
Who is signed in · the course list (twice: by course state, and completed enrollments, merged; filtered to
teacher/TA/designer) · start a course export (Common Cartridge, or a zip for "files only") · export progress ·
recent exports of a course · optional: assignments, enrollments, student submissions. The exact requests are in
`canvas_backup/canvas.py`.

### Behaviours worth knowing
- **Large files:** streamed in 1 MB chunks to a `.part` file, then resumed with HTTP `Range` after a dropped
  connection, up to 6 tries per run. Each retry asks Canvas for a fresh link. Memory stayed under 40 MB
  while 4.5 GB moved in testing. Canvas itself refuses exports over 20 GB.
- **Redirects:** Canvas file links redirect to a separate storage host. The sign-in cookies are only ever sent
  to the Canvas site itself, never to the storage host.
- **Verification:** each download is checked as a valid zip before it's renamed to `.imscc`.
- **Reuse:** if the same user made an export of that course on Canvas in the last 3 days (or one is still
  running), it's reused rather than requesting a new one.
- **Security:** binds to 127.0.0.1 only, checks the `Host` header (blocks DNS rebinding), and every request from the page
  needs a per-launch secret header (blocks other web pages). The signed-in session lives only in memory and isn't logged.
- **Sleep:** `caffeinate` (Mac) / `SetThreadExecutionState` (Windows) while jobs run.
- **Windows long paths:** files are written with `\\?\` paths, so deep submission folders don't hit the 260-character limit.

## Run from source

```
pip install -r requirements.txt
python run.py                # opens the browser; add --console to skip the Tk window
python -m tests.test_e2e     # automated checks (default: 300 MB fake course)
python -m tests.test_browser_signin   # needs Chrome; as root add CCB_BROWSER_ARGS=--no-sandbox
```

### Settings (`canvas_backup/__init__.py`)

| Setting | What it controls |
|---|---|
| `DEFAULT_CANVAS_URL` | Canvas address pre-filled on the page. Users can edit it, and the browser remembers the last one used. |
| `VERSION` | Shown in the app's footer. |

Each deletion cycle, update the deadline in `README.md` and the banner in `site/index.html`. Pushing
to `main` refreshes the download page right away.

## Making downloadable apps

1. To test a build, open **Actions → Build Mac and Windows apps → Run workflow**. Both apps appear as
   downloadable artifacts on the run page, but nothing is published.
2. To publish, either push a tag (`git tag v1.1.0 && git push --tags`) or, on GitHub, go to **Releases → Draft a
   new release**, type a new tag such as `v1.1.0`, and publish. The workflow builds both apps, attaches
   `CanvasCourseBackup-Mac.zip` and `CanvasCourseBackup-Windows.exe` to the release, and refreshes the download page.
3. Send people the download page: **https://anastasiasalter.net/CanvasCourseBackup/**. It always points to the
   newest release, highlights the visitor's operating system, and tells phone visitors to switch to their computer.

### The download page
`site/index.html` is plain HTML. `site/build_site.py` fills in the latest release links. The
**Publish download page** workflow runs when `site/` or `canvas_backup/__init__.py` changes, after every release, or by hand.
Preview locally with `python site/build_site.py /tmp/site && open /tmp/site/index.html`.
The deadline banner at the top of `site/index.html` is plain text, so update it each deletion cycle.

The Mac build uses the python.org *universal2* Python, so one app runs on both Intel and Apple-silicon Macs.

### Signing (strongly recommended for non-technical users)
Unsigned apps trigger the "Open Anyway" (Mac) and "More info → Run anyway" (Windows) steps in the README.
Some university-managed computers block unsigned apps entirely.

**Mac:** with an Apple Developer account ($99/year), add these repository secrets, and the workflow will
sign and notarize the app so it opens with a normal double-click:

| Secret | Value |
|---|---|
| `MACOS_CERT_P12` | base64 of your *Developer ID Application* certificate exported as .p12 (`base64 -i cert.p12`) |
| `MACOS_CERT_PASSWORD` | the .p12 export password |
| `MACOS_SIGN_IDENTITY` | e.g. `Developer ID Application: Jane Doe (ABCDE12345)` |
| `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD` | for notarization (use an app-specific password) |

**Windows:** SmartScreen warnings fade as a signed file builds reputation. The options are an OV code-signing
certificate or Microsoft's Azure Trusted Signing.

## Before handing this out

- **Pilot first:** the course listing and export flow were tested against a fake Canvas built from Instructure's
  documentation. Live checks against webcourses.ucf.edu confirmed connection, certificates, and the
  browser sign-in up to the password step. **Sign in with your browser and back up two or three old courses** before
  sharing, ideally on both a Mac and a Windows PC.
- **License:** add one before publishing (MIT is common for tools like this).
