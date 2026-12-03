# 1.3.3 (2026-12-03)
* enh: a task from the task dialog that cannot be sent (offline, a timeout, a 5xx answer of Google) is no longer put back to the page: it waits in a queue (on disk, across restarts too) and is sent at the next import, when Google answers again, or by `Send now`; the window title shows how many wait (`📤 2`); `Tools / Google Tasks / Queued tasks…` lists them and puts the chosen ones back to the top of their pages (when you expect to be offline for long); a task Google refuses for good (e.g. deleted there) still goes back to the page with an error
* fix: updating a task from the dialog no longer sends its status – a task completed elsewhere meanwhile is not reopened
* fix: credentials flagged invalid after a single failed token refresh (oauth2client stores the flag after any error answer, even a transient one) were taken for missing for good – "Inbox calendar not accessible – run … Create inbox calendar again", or a new OAuth flow in the browser; they are refreshed once now and stay missing only if Google says they were revoked
* enh: a request failing on a dropped connection (`SSL: UNEXPECTED_EOF_WHILE_READING`, reset), a timeout or a 5xx answer of Google is retried once before it is reported
* fix: a task not submitted from the task dialog (network error) was put back at the cursor even if the user had gone to another page meanwhile; it goes to the top of its own page now
* fix: a task cut into the task dialog (Ctrl+Alt+Shift+G) was lost if Zim ended (power cut, crash) before it got to the server – the page was autosaved without it meanwhile; it is journaled on disk until safe and put back to the top of its page at the next start (it may come twice if the submit was done just before)
* fix: error dialogs show the whole message (it was cut off in the dialog's title line)

# 1.3.2 (2026-11-18)
* enh: working offline no longer piles up error dialogs: no connection is not reported as an error, the window title shows `⚠ Google Tasks offline` until Google answers again; without network the import and sync do not even try, with the network down they stop at the first request; a headless run (cron) offline exits with 0, quietly; at most one error dialog is open at a time
* fix: `Import new tasks on Zim startup` unchecked in the notebook properties was ignored, the import ran anyway

# 1.3.1 (2026-11-16)
* enh: tasks status is synced from the server after every import (startup, menu, cron), cheaply: only the tasks changed since the last sync are asked for (a request or two per list, ~0.2 s), including tasks of lists no longer imported and tasks completed in Google's own apps; the `Sync tasks status before import` property is gone
* enh: `Sync tasks status from server` asks for all the tasks on the page in batches (a few requests, ~1 s instead of one per task, ~15 s for 135 tasks)
* enh: the status sync rewrites the page only when a checkbox changes
* fix: a task completed on the server and uncompleted there later was imported a second time; a task whose line is already on the page is skipped

# 1.3 (2026-11-13)
* fix: ticking a task on the very last line of a page (no newline after it) was not sent to the server
* fix: the task dialog logged a false "Not yet implemented" error for every task with a date
* fix: `Sync tasks status from server` unticked a task ticked while the sync was running (the server got the tick, the page did not); it also skipped indented tasks
* new: tasks without a due date are imported (once, when they first appear) – `Import tasks without a due date` property, on by default
* new: tasks assigned from Google Docs or Chat are imported – `Import tasks assigned to me from Google Docs or Chat` property, on by default
* new: a link before the task title leads to where the task comes from: 📄↗ document, 💬↗ Chat space, 📧↗ e-mail, 📝↗ Keep note (the arrow makes room for the caret, so that Enter opens it)
* enh: the task anchor (list icon) links to the task in Google Tasks, a click opens it; old `gtasks://` anchors still work
* enh: Zim no longer freezes while talking to Google: imports, status sync, ticking a checkbox, submitting a task, claiming access run in the background, one by one (the window title shows ⟳ Google Tasks meanwhile); a checkbox is ticked at once and put back if the server refuses; requests time out after 30 s
* new: inbox calendar – events of a Google Calendar the plugin creates (and the only one it can see) are imported, all of them, as tasks 📥 or as Google Tasks of a chosen list, and deleted from it; for adding tasks from the phone's calendar or from Claude (`Tools / Google Tasks / Create inbox calendar...`, off by default); a future event as a Google Task comes into Zim only when due, as a Zim task it starts on its day; the time (with the end), place and video link are kept; repeated events are left in the calendar
* enh: `Task from cursor or selection` takes the date of the line (`<2026-11-11` or `>2026-11-11` in small markup) into the dialog, and leaves the checkbox and 📥 out of the title
* fix: a tick the server refused was put back into the page only when the page was still open (otherwise lost, or the stale copy could later overwrite what cron wrote meanwhile); now through the page file, and a task line deleted meanwhile comes back to the top of its page; only the newest un/tick of a task is reverted; a task deleted on the server is not reverted
* fix: `Task from cursor or selection` (Ctrl+Alt+Shift+G) took the lines below the task up to a ✋ task only, swallowing Zim's own tasks, 📥 tasks or tasks of other lists; now stops at any checkbox, heading or blank line (bulleted lines are taken as notes)
* fix: the caret jumped to the end of the page when tasks were imported into the open page (also by `zim --plugin googletasks` from cron while Zim is running)
* fix: the nightly `zim --plugin googletasks` imported only the default task list, ignoring the lists chosen in the notebook properties

# 1.2 (2026-10-14)
* new: import from multiple task lists at once, each with its own icon (`Task lists` property / check items in `Tools / Google Tasks / Task lists`); the task dialog chooses (or moves to) the list; a list unchecked and checked again gets its icon back
* enh: Alt+L in the task dialog pops up the choice of the task list
* enh: Tab / Shift+Tab in the task dialog's notes moves the focus instead of getting stuck there
* fix: only the first 99 tasks were read from the server (no paging), the rest were never imported
* new: pytest suite (no GTK/network needed) and GitHub Actions CI (ruff + pytest, Python 3.9-3.13)
* fix: `get_task_text` crashed on a task without due date when start dates are included
* new: errors are reported (`controller.error`): status bar / error dialog in the GUI, stderr and a non-zero exit code for `zim --plugin googletasks`, instead of vanishing into the log
* changed: cache is plain versioned JSON instead of jsonpickle (old cache files are migrated once, so nothing is re-imported); `jsonpickle` dependency dropped
* new: optional own OAuth client secret (env var `GOOGLETASKS_CLIENT_SECRET_FILE` or `googletasks_client_secret.json` in Zim's config dir); bundled one stays the default
* new: `install.py --link` and `--uninstall`
* removed leftover debug menu items `_Test halo*`
* fix: tasks imported by the nightly cron run were imported again by the next manual import in an already running Zim (the window read the cache file only once, at startup)
* fix: tasks imported yesterday were imported again today (dedup cache keyed on the volatile etag and dropped past-due tasks that the next import still asks the server for)
* fix: view no longer jumps to the end of the page when an external process reloads it; the caret keeps its line even when text was inserted above it
* fix: silent ImportError was disabling the whole plugin (checkbox sync included)
* new: `bin/insert_note.py` standalone tool to insert arbitrary text into a Zim page from any script/cron job

# 1.1 (2021-11-02) 0.74 compatible
* CHANGED:
    * Plugin options become Notebook properties.
* multiple windows of Zim supported
* user can set up which task list will be used both in the notebook parameters and in the Tools menu
* tasks status sync (if you mark the task on the server, it will propagate to the notebook)
* Zim start date pre-filled
* explicitly download all non-complete history
* relative postponing buttons  

# 1.0 (2018-06-18) 0.68 compatible
Fully working version, last compatible with Zim 0.68 and older. Current main supports only newer versions. 