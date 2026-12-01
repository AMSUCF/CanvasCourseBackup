# Canvas Course Backup

Save complete copies of your Canvas courses to your own computer: pages, assignments,
quizzes, discussions, modules, and uploaded files. If you want them, it can also save grades and student submissions.

**Why now?** Webcourses@UCF is deleting academic courses six years after the semester they were
last taught. The first round, covering courses from Summer 2012 through Fall 2020, is scheduled for
**December 17, 2026**. UCF keeps no copies of deleted courses.
([UCF's announcement](https://cdl.ucf.edu/webcoursesucf-course-retention-and-deletion-preparation/))

**👉 Download page with step-by-step instructions: https://anastasiasalter.net/CanvasCourseBackup/**

*This is an independent tool. UCF and Instructure (the company that makes Canvas) didn't make it and don't support it. It works with any Canvas site.*

> **Heads-up:** because this isn't an official application, **both Macs and Windows PCs will block it the first time
> you open it.** That's expected. Approve it once, as described in step 2 below.

---

## What you need

- A Mac (macOS 11 or newer) or a Windows 10/11 computer
- **Google Chrome or Microsoft Edge** installed (every Windows PC has Edge). The app borrows it so you can sign in.
- Your usual Webcourses sign-in (NID and multi-factor)
- Free disk space. The app shows roughly how big each course is.

## 1. Download the app

From the **[download page](https://anastasiasalter.net/CanvasCourseBackup/)** (or this repository's **Releases**), download one file:

- **Mac:** `CanvasCourseBackup-Mac.zip`. Your Mac will usually unzip it for you. You'll get an app called *Canvas Course Backup*.
- **Windows:** `CanvasCourseBackup-Windows.exe`

## 2. Open it (the first time needs one extra click)

The app isn't from an app store, so your computer asks you to confirm the first time you open it.

**Mac**
1. Double-click **Canvas Course Backup**. If a message says Apple could not verify it, click **Done**.
2. Open **System Settings → Privacy & Security**, scroll down, and click **Open Anyway** next to the
   message about Canvas Course Backup. Enter your Mac password if asked, then click **Open**.
   (On older Macs: Control-click the app, choose **Open**, then click **Open** again.)
3. If your Mac asks whether the app may use your **Downloads** folder, click **Allow**.

**Windows**
1. Double-click the file. If a blue box says **Windows protected your PC**, click **More info**, then **Run anyway**.

A small window will say *Canvas Course Backup is running*, and your web browser will open the backup page.
Keep that small window open until your backups finish.

## 3. Follow the three steps on the page

1. **Connect to Canvas.** Click **Sign in to webcourses.ucf.edu**. A new Chrome or Edge window opens at Webcourses.
   Sign in there the way you always do. When you're signed in, the window closes by itself and your courses appear.
   You type your password only into the real UCF sign-in page, never into the app.
2. **Choose courses.** Your oldest courses are listed first. To pick everything in UCF's first deletion round,
   use **Select every course that started before 2021**. You can also tick courses one at a time.
3. **Save.** Leave the folder as it is, or choose another one. Click **Back up**.

Canvas prepares each course before it downloads, so a large course can take a while. You can keep working
in other windows, and your computer won't fall asleep while backups run. If a download is interrupted,
it picks up where it left off.

## What you get

Your files go into **Downloads → Canvas Course Backups**, with one folder per course:

| File | What it is |
|---|---|
| `… course export ….imscc` | The complete course in Canvas's official format. To restore it, open any Canvas course, go to **Settings → Import Course Content → Canvas Course Export Package**, and choose this file. |
| `Course files`, `Course pages` | *(If you ticked "Unpack")* Ordinary copies of your uploaded files and pages, so you can browse them. |
| `… grades ….csv` | *(If you ticked it)* A spreadsheet of scores. It opens in Excel. |
| `Submissions` | *(If you ticked it)* The files and text that students turned in, one folder per assignment. |
| `Backup log.csv` | A list of every course saved, with dates and sizes. |

To look inside an `.imscc` file without Canvas, copy it and rename the copy to end in `.zip`.

**Not included:** Videos stored in Panopto or Kaltura live outside Canvas. Save those from Panopto or Kaltura directly.

## No Chrome or Edge? Use an access token instead

Most people don't need this. If you can't sign in with your browser (for example, you can't install Chrome or Edge),
the app can use an *access token* instead. UCF faculty can't create these themselves, so you request one:

1. Open the **[access token request form](https://cdl.ucf.edu/support/webcourses/contact/)** on UCF's ServiceNow
   site and sign in with your NID.
2. Ask for a **Canvas access token**, and paste this into the description:

   > I am requesting a Webcourses@UCF (Canvas) API access token so I can export my old courses before they
   > are deleted under the Webcourses@UCF course retention and deletion process (first deletion: December 17, 2026).
   > I will use the token only with Canvas Course Backup, a program that runs on my own computer and connects
   > only to webcourses.ucf.edu, to download course exports (and, where needed, grades and student submissions)
   > for courses I taught. A short expiration, such as 30 days, is fine. I will delete the token when my exports
   > are complete.

3. When your request is approved, follow UCF's instructions to get your token. In the app, choose
   **Use an access token** and paste it in.

The app shows this same form link and text, with a **Copy** button, under **Use an access token**.

## When you're done

- Click **Quit the app** on the page, or close the small window.
- If you used an access token, delete it when your exports are finished: go to Canvas **Account → Settings →
  Approved Integrations** and click the trash icon next to it, or ask Webcourses@UCF Support to remove it.

## If something goes wrong

| You see | What to do |
|---|---|
| The app says Chrome or Edge wasn't found | Install [Google Chrome](https://www.google.com/chrome/), then quit and reopen the app. Or use an access token (below). |
| *Your Canvas sign-in expired* | Click **Sign in again** on the backup page. Paused courses continue where they stopped. |
| The sign-in window closed before you finished | Click the sign-in button again. |
| *Canvas didn't accept that access token* | Copy the whole code again, or make a new token. |
| *Canvas couldn't package this course* | Click **Try again**. If it keeps failing, click **Save just the course files**. |
| *…isn't allowed to do this in this course* | Your role in that course (for example TA) can't export it. Ask the instructor of record or Webcourses@UCF Support. |
| *Your computer ran out of space* | Free up space, or choose a folder on an external drive, then click **Try again**. |
| A download keeps stopping | Check your internet connection and click **Try again**. It resumes instead of starting over. |
| No **+ New Access Token** button in Canvas | That's expected at UCF. Sign in with your browser, or use the token request form. |
| Your token request hasn't been answered | Contact Webcourses@UCF Support (407-823-0407, webcourses@ucf.edu) and mention the deletion deadline. |

The page footer shows where the app's log file is. The log never contains your token. Sending it to whoever
gave you this app helps them fix problems.

## Privacy

- Everything runs on your own computer. The app talks only to your Canvas site.
- When you sign in with your browser, you type your password into the real UCF sign-in page, not into the app. The
  sign-in window uses a temporary, separate browser profile, which is deleted once you're signed in. Your normal
  browser and its saved passwords aren't touched.
- The app keeps your signed-in session (or token) in memory only, never saved to disk, and forgets it when you quit.
- Grades and submissions are student records protected by FERPA. Keep them on secure,
  university-approved storage and delete them when you no longer need them.
