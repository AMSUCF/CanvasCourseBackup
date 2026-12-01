"""Canvas Course Backup: save Canvas course exports to your own computer."""

APP_NAME = "Canvas Course Backup"
VERSION = "1.2.0"
DEFAULT_CANVAS_URL = "https://webcourses.ucf.edu"

# --- Access-token request (shown only when the Canvas address is the site below) ---------------
# UCF faculty can't create their own Canvas access tokens; they request an exception through
# ServiceNow. Update these each deletion cycle. TOKEN_REQUEST_URL should be the exact ServiceNow
# form; the CDL support link below redirects into UCF's ServiceNow Webcourses@UCF Support form.
TOKEN_REQUEST_SITE = "webcourses.ucf.edu"
TOKEN_REQUEST_URL = "https://cdl.ucf.edu/support/webcourses/contact/"
TOKEN_REQUEST_NOTE = (
    "Most people don't need a token: signing in with your browser works without one. If you do need one, "
    "request it today. Approval can take a few days, and the first round of course deletions is December 17, 2026."
)
TOKEN_REQUEST_TEXT = (
    "I am requesting a Webcourses@UCF (Canvas) API access token so I can export my old courses "
    "before they are deleted under the Webcourses@UCF course retention and deletion process "
    "(first deletion: December 17, 2026).\n\n"
    "I will use the token only with Canvas Course Backup, a program that runs on my own computer "
    "and connects only to webcourses.ucf.edu, to download course exports (and, where needed, grades "
    "and student submissions) for courses I taught. A short expiration, such as 30 days, is fine. "
    "I will delete the token when my exports are complete."
)
