#!/usr/bin/env python
from __future__ import annotations

import base64
import binascii
import datetime
import errno
import html
import json
import logging
import os
import queue
import re
import socket
import sys
import threading
from pathlib import Path
from time import sleep, time
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import dateutil.parser
import httplib2
from dateutil.relativedelta import relativedelta
from gi.repository import Gio, GLib, Gtk
from googleapiclient import discovery
from googleapiclient.errors import Error, HttpError
from oauth2client import client, tools
from oauth2client.file import Storage
from zim.actions import action, get_gtk_actiongroup, ActionClassMethod
from zim.config import XDG_CONFIG_HOME, XDG_DATA_HOME
from zim.formats import get_dumper
from zim.formats.wiki import Parser

from zim.plugins.zim_page_content import insert_after_first_blank_line

try:
    from zim.gui.widgets import Dialog, ErrorDialog
    from zim.gui.widgets import InputEntry
    from zim.gui.pageview import TextBuffer
    from zim.gui.mainwindow import MainWindow
except RuntimeError:  # headless (command line): "could not create GtkClipboard object"
    class Dialog:
        pass

    ErrorDialog = None
from zim.formats import CHECKED_BOX, UNCHECKED_BOX, XCHECKED_BOX, MIGRATED_BOX, TRANSMIGRATED_BOX
from zim.main import NotebookCommand
from zim.main.command import GtkCommand
from zim.notebook import build_notebook, Path as ZimPath
from zim.notebook.operations import NotebookOperationOngoing, ongoing_operation
from zim.notebook.page import Page
from zim.plugins import PluginClass
from zim.gui.mainwindow import MainWindowExtension

if TYPE_CHECKING:
    _ = str

logger = logging.getLogger('zim.plugins.googletasks')
CACHE_FILE = "googletasks.cache"
CACHE_SCHEMA_VERSION = 1
PENDING_FILE = "googletasks.pending"
WORKDIR = str(XDG_DATA_HOME.folder(('zim', 'plugins')))
BUNDLED_CLIENT_SECRET_FILE = os.path.join(WORKDIR, 'googletasks_client_id.json')
CLIENT_SECRET_ENV = 'GOOGLETASKS_CLIENT_SECRET_FILE'
OWN_CLIENT_SECRET_NAME = 'googletasks_client_secret.json'


def find_client_secret_file():
    """ Path to the OAuth client secret. Optional own secret (for those hitting the quota of the bundled one):
        1. env var GOOGLETASKS_CLIENT_SECRET_FILE (path to the json)
        2. googletasks_client_secret.json in Zim's config dir (~/.config/zim/ on Linux)
        3. the bundled googletasks_client_id.json next to the plugin (default)
    """
    env = os.environ.get(CLIENT_SECRET_ENV)
    if env:
        return env
    own = os.path.join(str(XDG_CONFIG_HOME), 'zim', OWN_CLIENT_SECRET_NAME)
    if os.path.isfile(own):
        return own
    return BUNDLED_CLIENT_SECRET_FILE


CLIENT_SECRET_FILE = find_client_secret_file()
APPLICATION_NAME = 'googletasks2zim'
TASK_ANCHOR_SYMBOL = "✋"
LIST_ICONS = (TASK_ANCHOR_SYMBOL, "💼", "🏠", "🛒", "📚", "⭐", "🔧", "🎯")
"icons given in turn to the task lists that have no icon of their own in the preferences"
DEFAULT_LIST = "@default"
TASK_URL = "https://tasks.google.com/task/"
taskAnchorTreeRe = re.compile(r'(\[.\]\s)?\[\[((?:gtasks://|' + re.escape(TASK_URL) + r')[^|\]]*)\|([^\]]*)\]\]\s?(.*)')
""" A task line: 1 checkbox, 2 href of the task anchor (see task_href), 3 icon, 4 task text.
    Ex: `[ ] [[https://tasks.google.com/task/<web_id>?list=<list_id>|💼]] Task title` """


def task_href(task_id, list_id=None, web_link=None):
    """ The href of the task anchor: the task's page in Google Tasks, so that clicking the anchor opens it.

    The task ID of the API is the URL-safe base64 (without padding) of the ID in the web link
    (`webViewLink`: https://tasks.google.com/task/<web_id>?sa=6), so the link keeps it, and the list ID
    goes to the `list` parameter. If the web ID cannot be had (it is computed when the task comes
    without `webViewLink`), the original `gtasks://<list_id>/<task_id>` is written instead.
    """
    if web_link and "/task/" in web_link:
        web_id = web_link.split("/task/", 1)[1].split("?", 1)[0].split("#", 1)[0]
    else:
        try:
            web_id = base64.urlsafe_b64decode(task_id + "=" * (-len(task_id) % 4)).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            web_id = None
    if web_id and _api_task_id(web_id) == task_id:
        return TASK_URL + quote(web_id, safe=":") + (f"?{urlencode({'list': list_id})}" if list_id else "")
    return "gtasks://{}{}".format(f"{list_id}/" if list_id else "", task_id)


def parse_task_href(href):
    """ (list_id, task_id) of a task anchor href, None if it is not one. See task_href.
        list_id is None for the links written before multiple lists were supported. """
    if href.startswith("gtasks://"):
        list_id, _sep, task_id = href[len("gtasks://"):].rpartition("/")
        return list_id or None, task_id
    if href.startswith(TASK_URL):
        url = urlsplit(href)
        web_id = url.path.rsplit("/task/", 1)[1]
        return parse_qs(url.query).get("list", [None])[0], _api_task_id(web_id)
    return None


def task_line(line):
    """ (indent, match of taskAnchorTreeRe) of a page line, possibly indented; the match is None if not a task """
    text = line.lstrip("\t")
    return line[:len(line) - len(text)], taskAnchorTreeRe.match(text)


def _api_task_id(web_id):
    return base64.urlsafe_b64encode(web_id.encode()).decode().rstrip("=")
SOURCE_ICONS = {"DOCUMENT": "📄", "SPACE": "💬", "email": "📧", "keep_note": "📝"}
""" Labels of the links to where a task comes from: a Google Doc or a Chat space it was assigned from
    (assignmentInfo.surfaceType), an e-mail or a Keep note it was created from (links[].type).
    🔗 for an unknown one. """
SOURCE_ARROW = "↗"
""" Follows the icon in the link label. Zim opens a link on Enter only with the caret inside its label,
    which a one-character label has no room for (the caret is either before or after it). """
sourceLinkRe = re.compile(r'\[\[(https?://[^|\]]+)\|(📄|💬|📧|📝|🔗)' + SOURCE_ARROW + r'?\]\]\s*')
""" A link to where the task comes from, see SOURCE_ICONS: 1 URL, 2 icon. """
start_date_in_title = re.compile(r'(.*)>(\d{4}-\d{2}(-\d{2})?)(.*)')  # (_\{//)?  (//})?
dateMarkupRe = re.compile(r'\s*_\{//((?:\s*[<>] ?\d{4}-\d{2}-\d{2})+)\s*//\}')
""" Dates in small markup, as the inbox writes them: `_{//<2026-11-11//}`, `_{//>2026-11-11 <2026-11-11//}` """
checkboxRe = re.compile(r'^\[[ *x<>]\] ')
INVALID_DAY = "N/A"
HTTP_TIMEOUT = 30
"seconds; without it, a dead network would keep a job (and the jobs queued after it) waiting forever"
RETRIES = 1
"""execute(num_retries) of every request: once more (after a second or two) on a dropped connection (SSL EOF, reset),
a timeout or a 5xx/429 answer. The retried request may have reached Google: an insert may then make a duplicate
(accepted, rare). A batch request is not retried (BatchHttpRequest.execute has no num_retries)."""
NETWORK_ERRORS = (httplib2.ServerNotFoundError, OSError, Error, client.Error)
"no network, a timeout (OSError), an error answer of Google (of its API, or of its token endpoint – client.Error)"
OFFLINE_ERRNOS = {errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH}
API_VERSIONS = {"tasks": "v1", "calendar": "v3"}
TASKS_MISSING = "Google Tasks access not granted yet – add a task from Zim once to grant it"
BUSY_SUFFIX = " ⟳ Google Tasks"
"appended to the window title while the jobs talking to Google run"
OFFLINE_SUFFIX = " ⚠ Google Tasks offline"
"appended to the window title since a request failed for no connection, until one succeeds"
QUEUED_SUFFIX = " 📤 {}"
"appended to the window title while tasks from the dialog wait in the queue to be sent (see submit_queued)"
queuedSuffixRe = re.compile(r" 📤 \d+")
INBOX_ICON = "📥"
"marks the plain Zim tasks imported from the inbox calendar"
INBOX_CALENDAR_TITLE = "Zim inbox"
INBOX_CALENDAR_DESCRIPTION = ("📥 Managed by the Google Tasks plugin for Zim. Its events are imported into Zim as tasks"
                              " at every sync and then deleted from this calendar.")
INBOX_CALENDAR_MISSING = "Inbox calendar not accessible – run Tools / Google Tasks / Create inbox calendar again"
INBOX_CALENDAR_CLAUDE_PROMPT = (
    "When I ask you to make a task for me (\"make a task\", \"udělej mi úkol\"…), create an event in my Google"
    " Calendar \"Zim inbox\" (calendar ID {calendar_id}): summary = the task, an all-day event on the date I mention"
    " (today if none), description = optional details. Only create events there, never edit or delete them.")
INBOX_CALENDAR_BATCH = 50
"events deleted in one batch request (the Calendar API takes up to 50)"
TASKS_BATCH = 50
"tasks asked for in one batch request by the full status sync"
SYNC_OVERLAP = 300
""" seconds the incremental status sync looks back before its cursor: clocks differ, and `updated` of a task
    may be a bit older than its `completed` """
htmlLinkRe = re.compile(r'<a\s[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)
activationUrlRe = re.compile(r'https://console\.(?:developers|cloud)\.google\.com/\S+?(?=["\s]|$)')


def disabled_api_message(exc):
    """ A readable message if `exc` is the 403 Google returns when the API is not enabled in the Google Cloud
        project of the OAuth client secret (e.g. the Calendar API for the inbox), else None. """
    if not isinstance(exc, HttpError) or exc.resp.status != 403:
        return None
    content = exc.content.decode("utf-8", "replace")
    if "SERVICE_DISABLED" not in content and "accessNotConfigured" not in content:
        return None
    try:
        details = json.loads(content)["error"].get("details", [])
        meta = next(d["metadata"] for d in details if d.get("reason") == "SERVICE_DISABLED")
        api, url = meta.get("serviceTitle"), meta.get("activationUrl")
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        api = url = None
    if not url:
        url = (activationUrlRe.findall(content) or [None])[0]
    msg = f"{api or 'This API'} is not enabled in the Google Cloud project of the OAuth client secret."
    return f"{msg} Enable it at {url} and try again in a few minutes." if url else f"{msg} Enable it there."


def get_inbox_text(text, due="", note="", start_at_due=False):
    """ Zim markup of a task from the inbox calendar: a plain Zim task (it does not live in Google Tasks),
        the due date in the Zim notation `<2026-10-28`, the note on the next line(s), as Google Tasks notes are.
        A task with only a note takes the note as its text. None for a blank one.
        :param start_at_due: A future due date is the start date as well (`>2026-11-11 <2026-11-11`), so that
                             the Zim Task List keeps the task hidden till then. """
    text, note = " ".join(text.split()), note.strip()
    if not text:
        text, note = " ".join(note.split()), ""
    if not text:
        return None
    s = f"[ ] {INBOX_ICON} {text}"
    if due:
        try:
            date = dateutil.parser.parse(due, default=datetime.datetime(2020, 1, 1)).date().isoformat()
            start = f">{date} " if start_at_due and date > datetime.date.today().isoformat() else ""
            s += f" _{{//{start}<{date}//}}"
        except (ValueError, OverflowError):
            s += f" (due: {due})"
    if note:
        s += "\n" + note
    return s


def html_to_text(s):
    """ Plain text of an event description, which Google Calendar may keep as HTML. A link keeps its URL. """
    s = htmlLinkRe.sub(lambda m: m[1] if m[2] in (m[1], "") else f"{m[2]} {m[1]}", s)
    s = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", s, flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def get_event_task(event):
    """ (text, due, note) of an event of the inbox calendar, as get_inbox_text takes them. The due date is
        the day of the event, the time of a timed one leads the text (Google Tasks keep no time), the end follows
        it when on another day; the place and the video call link go to the note, as nothing else is kept
        (the event gets deleted). An event with no summary takes its description as the text, a blank one
        is not lost either. """
    start, end = event.get("start") or {}, event.get("end") or {}
    text = " ".join((event.get("summary") or "").split())
    note = html_to_text(event.get("description") or "")
    if not text:
        text, note = " ".join(note.split()) or "(no title)", ""
    due = start.get("date") or ""
    if start.get("dateTime"):  # in the time zone of the calendar (UTC for the one the plugin created)
        local = dateutil.parser.isoparse(start["dateTime"]).astimezone()
        due = local.date().isoformat()
        time_ = local.strftime("%H:%M")
        if end.get("dateTime"):
            local_end = dateutil.parser.isoparse(end["dateTime"]).astimezone()
            if local_end.date() == local.date():
                time_ += local_end.strftime("–%H:%M") if local_end > local else ""
            else:
                text += local_end.strftime(" (until %Y-%m-%d %H:%M)")
        text = f"{time_} {text}"
    elif due and end.get("date"):  # all-day, the end day is exclusive
        last = datetime.date.fromisoformat(end["date"]) - datetime.timedelta(days=1)
        if last.isoformat() > due:
            text += f" (until {last.isoformat()})"
    video = event.get("hangoutLink") or next(
        (p.get("uri") for p in (event.get("conferenceData") or {}).get("entryPoints") or ()
         if p.get("entryPointType") == "video"), None)
    note = "\n".join(filter(None, (note, event.get("location"), video)))
    return text, due, note


def is_repeated_event(event):
    """ A series, or one occurrence of it. The inbox calendar leaves them be: deleting the event would delete
        the whole series, a task cannot repeat, and every occurrence changed comes as another event. """
    return bool(event.get("recurrence") or event.get("recurringEventId"))


def parse_tasklists(pref):
    """ Preference string -> [(title, icon)] of the task lists to work with, the first one being primary.

    'My Tasks, Work=💼' -> [('My Tasks', '✋'), ('Work', '💼')]. Lists with no icon get the first unused one
    from LIST_ICONS. An empty string means just the default list - the only behaviour before
    multiple lists were supported, as was a single title.
    """
    entries = []
    for part in (pref or "").split(","):
        title, _sep, icon = part.partition("=")
        title, icon = title.strip(), re.sub(r"[|\]\[/]", "", icon).strip()  # the icon goes into a link label
        if title and title not in (t for t, _i in entries):
            entries.append([title, icon])
    if not entries:
        entries = [[DEFAULT_LIST, ""]]
    free = (i for i in LIST_ICONS if i not in {icon for _t, icon in entries})
    for entry in entries:
        if not entry[1]:
            entry[1] = next(free, TASK_ANCHOR_SYMBOL)
    return [tuple(e) for e in entries]


def format_tasklists(entries):
    """ [(title, icon)] -> preference string, the counterpart of parse_tasklists """
    return ", ".join(f"{title}={icon}" if icon else title for title, icon in entries)


class GoogletasksPlugin(PluginClass):
    plugin_info = {
        'name': _('Google Tasks'),
        'description': _('''\
Connects to your Google Tasks lists (the default one or the ones chosen, each marked by its own icon).
Append today's tasks to your Home file. At first run,
it appends today's tasks; next, it'll append new tasks added since last synchronisation every Zim startup
 (and every day, when set in anacron). Every task should be imported only once, unless changed on the server.

It preserves most of Zim formatting (notably links).
You may create new task from inside Zim - just select some text, choose menu item Task from selection and set the date
 it should be restored in Zim from Google server.
See `File / Properties / Google Tasks` for options, `Tools / Google Tasks` for actions
 and https://github.com/e3rd/zim-plugin-googletasks for more info.
'''),
        'author': "Edvard Rejthar",
    }

    plugin_notebook_properties = (
        # T: label for plugin preferences dialog
        ('startup_check', 'bool', _('Import new tasks on Zim startup'
                                    '\nIncludes today\'s or since last time due date tasks'), True),
        ('include_undated', 'bool', _('Import tasks without a due date'
                                      '\nEach one only once, when it first appears.'), True),
        ('include_assigned', 'bool', _('Import tasks assigned to me from Google Docs or Chat'), True),
        ('include_start_date', 'bool', _('Include start date'
                                         '\nStandard Zim notation, ex: ">2021-01-01" means you want'
                                         ' the task to appear not sooner than in January.'), False),
        ('page', 'page', _('Page to be updated (empty = homepage)'), ""),
        ('inbox_calendar', 'string', _('Inbox calendar (empty = off)'
                                       '\nFilled in by Tools / Google Tasks / Create inbox calendar. Its events are'
                                       ' imported as tasks, then deleted from the calendar.'), ""),
        ('inbox_calendar_tasklist', 'string', _('Inbox calendar: make Google Tasks of its events in this list'
                                                '\n(empty = plain Zim tasks 📥, "@default" = the default list).'
                                                ' Future ones come into Zim when due.'), ""),
        ('tasklist', 'string', _('Task lists to import (empty = default)'
                                 '\nComma separated, optionally with an icon, ex: "My Tasks, Work=💼".'
                                 '\nThe first one is used for new tasks.'), ""),
        ('postponing_days', 'int', _('Submitting a task: how many day buttons'), 9, (0, 40)),
        ('button_monday', 'bool', _('Monday button'), True),
        ('button_next_monday', 'bool', _('Next Monday button (Monday in two weeks)'), True),
        ('button_next_month', 'bool', _('Next month button (1st next month)'), True),
        ('button_3_months', 'bool', _('Three months button (+3 months)'), True),
        ('button_6_months', 'bool', _('Half a year button (+6 months)'), True),
        ('button_next_year', 'bool', _('Next year button (1st Feb)'), True),
    )

    def __init__(self):
        super().__init__()

        # noinspection PyShadowingNames
        @monkeypatch_method(TextBuffer)
        def set_bullet(self, line, bullet, indent=None):
            """ Overriding of pageview.py/TextBuffer/set_bullet. The class (and so this patch) is shared by all
                windows, the controller is looked up by the notebook of the buffer, never taken from a closure. """
            if bullet in [CHECKED_BOX, UNCHECKED_BOX]:
                controller: GoogletasksController = self.notebook.plugin_googletasks
                list_id, task_id = controller.get_task_id(line, buffer=self)
                if task_id:
                    # ticked at once, the server is told in the background; if it fails, the tick is undone
                    revert = (self.page.name, task_id, self.get_bullet(line), controller.line_markup(self, line),
                              controller.tick(task_id))
                    self.set_bullet_original(line, bullet, indent=indent)

                    def job():
                        if controller.task_checked(list_id, task_id, bullet) is False:
                            on_main(controller.revert_bullet, *revert)

                    controller.background(job)
                    return
            self.set_bullet_original(line, bullet, indent=indent)

        # noinspection PyShadowingNames
        @monkeypatch_method(Page)
        def reload_textbuffer(self):
            """ Overriding of notebook/page.py/Page/reload_textbuffer, which leaves the caret (and the view) at the
                page end, e.g. after insert_note.py: the caret is put back. Fires for every page of every notebook,
                so each step of the lookup (Page has no `.notebook`, its buffer has) may find nothing. """
            buffer = self._textbuffer
            notebook = getattr(buffer, "notebook", None) if buffer else None
            controller: GoogletasksController = getattr(notebook, "plugin_googletasks", None)
            window = getattr(controller, "window", None)
            pageview = window.pageview if (window and window.page is self) else None
            anchor = get_cursor_anchor(pageview) if pageview else None

            self.reload_textbuffer_original()

            if anchor:
                restore_cursor_anchor(pageview, anchor)


class GoogletasksCommand(NotebookCommand, GtkCommand):
    """Class to handle "zim --plugin googletasks" """
    arguments = ('[NOTEBOOK]',)

    def run(self):
        ntb_name = self.get_notebook_argument()[0] or self.get_default_or_only_notebook()
        ntb, _ = build_notebook(ntb_name)
        # With Zim running, this command is dispatched into its process and build_notebook() returns the
        # cached Notebook of the open window. Its controller knows the window, so the caret stays put;
        # a new windowless one would replace it in ntb.plugin_googletasks and throw the caret to the page end.
        controller = getattr(ntb, "plugin_googletasks", None)
        if controller and controller.window:
            controller.import_and_sync(force=True)
            return  # we are inside the GUI process, no exit code reaches cron
        # the notebook properties, as the GUI uses them; preferences.conf holds only their defaults
        # (reading it imported just the default task list, not the ones chosen for the notebook)
        preferences = GoogletasksPlugin().notebook_properties(ntb)
        controller = GoogletasksController(notebook=ntb, preferences=preferences)
        controller.import_and_sync(force=True)  # add new lines, then the status
        if controller.failed:
            sys.exit(1)  # let cron/anacron notice


class GoogleApi:
    """ The Google services (Tasks, and the inbox Calendar), each scope with its own credentials file """
    permission_write_file = os.path.join(WORKDIR, 'googletasks_oauth_write.json')
    permission_read_file = os.path.join(WORKDIR, 'googletasks_oauth.json')
    permission_inbox_calendar_file = os.path.join(WORKDIR, 'googletasks_oauth_calendar.json')
    inbox_calendar_scope = 'https://www.googleapis.com/auth/calendar.app.created'
    """ Only the calendars the plugin created itself – the inbox calendar. The other calendars of the user
        do not exist for it: reading, changing or deleting them (or their events) ends with 404. """

    def __init__(self, controller):
        self.controller: GoogletasksController = controller

    @staticmethod
    def service_obtainable(write_access=False):
        return os.path.isfile(GoogleApi.permission_write_file if write_access else GoogleApi.permission_read_file)

    def get_service(self, info=None, write_access=False, claim=True):
        """ Tasks service. :param claim: see _service """
        if info:
            self.controller.info(info)
        if write_access:
            return self._service(GoogleApi.permission_write_file, 'https://www.googleapis.com/auth/tasks',
                                 'tasks', TASKS_MISSING, claim)
        return self._service(GoogleApi.permission_read_file, 'https://www.googleapis.com/auth/tasks.readonly',
                             'tasks', TASKS_MISSING, claim)

    def get_inbox_calendar_service(self, claim=False):
        """ Calendar service for the inbox calendar, with its own credentials (see inbox_calendar_scope). """
        return self._service(GoogleApi.permission_inbox_calendar_file, GoogleApi.inbox_calendar_scope,
                             'calendar', INBOX_CALENDAR_MISSING, claim)

    def _service(self, credential_path, scope, api, missing, claim):
        """ :param claim: Run the OAuth flow if not granted yet. Otherwise raise LookupError(missing) then – the import
                          (maybe headless, from cron) must not stop and wait for the browser. """
        credentials = self.get_credentials(credential_path, scope, claim)
        if not credentials:
            raise LookupError(missing)
        http = credentials.authorize(OnlineHttp(self.controller, timeout=HTTP_TIMEOUT))
        return discovery.build(api, API_VERSIONS[api], http=http)

    def get_credentials(self, credential_path, scope, claim=True):
        """ Valid user credentials from storage. If there are none (or invalid), the OAuth2 flow obtains them
            (if `claim`, else None is returned). """
        store = Storage(credential_path)
        credentials = store.get()
        if credentials and credentials.invalid and credentials.refresh_token:
            credentials = self._revive(credentials)
        if not credentials or credentials.invalid:
            if not claim:
                return None
            flow = client.flow_from_clientsecrets(CLIENT_SECRET_FILE, scope)
            flow.user_agent = APPLICATION_NAME
            argv = sys.argv
            sys.argv = sys.argv[:1]  # tools.run_flow unfortunately parses arguments and would die from any zim args
            credentials = tools.run_flow(flow, store)
            self.controller.info('Storing credentials to ' + credential_path)
            sys.argv = argv
        return credentials

    def _revive(self, credentials):
        """ Credentials stored as `invalid` may well be valid. oauth2client stores the flag after *any* error answer
            of a token refresh, a transient one too, and never clears it on its own – the plugin then took them
            for missing for good ("run Create inbox calendar again", or the OAuth flow in the browser).
            Refresh them once: success stores them valid again; `invalid_grant` (revoked, expired) leaves them
            invalid; any other error (network, a transient one of Google) is raised, the next run tries again. """
        try:
            credentials.refresh(OnlineHttp(self.controller, timeout=HTTP_TIMEOUT))
        except client.HttpAccessTokenRefreshError as e:
            if "invalid_grant" not in str(e):
                raise
            self.controller.info(f"Stored credentials revoked: {e}")
        return credentials


class OnlineHttp(httplib2.Http):
    """ Tells the controller that Google answers, which ends its offline state (see set_offline). """

    def __init__(self, controller, **kwargs):
        super().__init__(**kwargs)
        self.controller = controller

    def request(self, *args, **kwargs):
        response = super().request(*args, **kwargs)
        if self.controller.offline:
            self.controller.set_offline(False)
        return response


def monkeypatch_method(cls):
    """ Decorator used for extend features of a method
        If it seems the methods has been already monkey patched (func.__name__ + "_original" exists), it does nothing.
    """

    def decorator(func):
        if not hasattr(cls, func.__name__ + "_original"):
            setattr(cls, func.__name__ + "_original", getattr(cls, func.__name__))
            setattr(cls, func.__name__, func)
        return func

    return decorator


def is_offline_error(exc):
    """ True if the exception (or the one it was raised from) means there is no connection to Google:
        no DNS, no route, a timeout. Not an answer of Google (HttpError) – that one is a real problem. """
    while exc is not None:
        if isinstance(exc, (httplib2.ServerNotFoundError, ConnectionError, TimeoutError, socket.gaierror)) \
                or isinstance(exc, OSError) and exc.errno in OFFLINE_ERRNOS:
            return True
        exc = getattr(exc, "__cause__", None)  # (a message made of it is a str, see disabled_api_message)
    return False


def is_transient_error(exc):
    """ True if trying again later may help: no connection (is_offline_error), a dropped one or a timeout (OSError),
        an error of the token endpoint (but a revoked grant), a 5xx/429 answer of Google. """
    if isinstance(exc, HttpError):
        return exc.resp.status >= 500 or exc.resp.status == 429
    if isinstance(exc, client.Error):
        return "invalid_grant" not in str(exc)
    return is_offline_error(exc) or isinstance(exc, (httplib2.ServerNotFoundError, OSError))


def network_available():
    """ False if the system knows it has no network (no default route), so that there is no point asking Google.
        True if it cannot tell. """
    try:
        return Gio.NetworkMonitor.get_default().get_network_available()
    except Exception as e:  # no GIO network monitor here
        logger.debug("Cannot ask the network monitor: %s", e)
        return True


def on_main(fn, *args):
    """ Call `fn(*args)` in the GTK main thread and return its result (or raise its exception).

    Anything touching GTK – a page, the buffer, a dialog, the preferences (their `changed` signal) – must
    run there; the jobs of Worker call it from their thread. Called in the main thread (always so when
    headless), it simply calls `fn`. The main thread never waits for the worker, so this cannot deadlock.
    """
    if threading.current_thread() is threading.main_thread():
        return fn(*args)
    done = threading.Event()
    result = {}

    def call():
        try:
            result["value"] = fn(*args)
        except BaseException as e:  # handed over to the waiting thread
            result["error"] = e
        finally:
            done.set()
        return False  # once, not again (GLib.idle_add)

    GLib.idle_add(call)
    done.wait()
    if "error" in result:
        raise result["error"]
    return result["value"]


def wait_for_notebook(notebook, timeout=300):
    """ Wait (in a Worker job) until Zim finishes its notebook operation, e.g. the index update after its start.
        Meanwhile it refuses to store pages. Headless, in the main thread, there is nothing to wait for. """
    if threading.current_thread() is threading.main_thread():
        return
    deadline = time() + timeout
    while on_main(ongoing_operation, notebook) and time() < deadline:
        sleep(1)


class Worker:
    """ Runs the jobs that talk to Google one by one in a background thread, so that Zim does not freeze.

    A job does the network part itself and hands the GTK part (the page, dialogs) over by on_main().
    One at a time, in order: they share the cache and the page, and a checkbox ticked during
    an import must not overtake it. A named job (an import) is not queued again while it is queued or running.
    While there are jobs, the window title gets BUSY_SUFFIX (Zim 0.75 has no status bar), while offline
    OFFLINE_SUFFIX, while tasks wait in the queue QUEUED_SUFFIX with their number; when Zim rewrites the title
    (another page opened – also the very first one, after the startup import has been queued), the suffixes
    are put back.
    """

    def __init__(self, window, on_error):
        self.window = window
        self.on_error = on_error
        "called (in the main thread) with an exception a job raised, a bug - expected failures are reported by the job"
        self.queue = queue.Queue()
        self.thread = None
        self.count = 0
        "jobs queued or running; changed in the main thread only"
        self.names = set()
        self.offline = False
        "shown in the title, see GoogletasksController.set_offline"
        self.queued = 0
        "number of the tasks waiting in the queue, shown in the title, see GoogletasksController.show_queued"
        if hasattr(window, "connect"):
            window.connect("notify::title", lambda *_: (self.count or self.offline or self.queued) and self._title())

    def submit(self, job, name=None):
        """ Queue the job. Returns False if a job of this name is queued or running already. """
        if name and name in self.names:
            logger.info("[Googletasks] %s is running already", name)
            return False
        if name:
            self.names.add(name)
        self.count += 1
        if self.count == 1:
            self._title()
        self.queue.put((job, name))
        if not self.thread:
            self.thread = threading.Thread(target=self._run, name="googletasks", daemon=True)
            self.thread.start()
        return True

    def _run(self):
        while True:
            job, name = self.queue.get()
            # noinspection PyBroadException
            try:
                job()
            except Exception as e:
                logger.exception("[Googletasks] job failed")
                GLib.idle_add(self._report, e)
            GLib.idle_add(self._finished, name)

    def _report(self, exc):
        self.on_error(exc)
        return False

    def _finished(self, name):
        self.names.discard(name)
        self.count -= 1
        if not self.count:
            self._title()
        return False

    def set_offline(self, offline):
        self.offline = offline
        self._title()

    def set_queued(self, number):
        self.queued = number
        self._title()

    def _title(self):
        try:
            current = self.window.get_title() or ""
            title = queuedSuffixRe.sub("", current.replace(BUSY_SUFFIX, "").replace(OFFLINE_SUFFIX, ""))
            if self.queued:
                title += QUEUED_SUFFIX.format(self.queued)
            if self.offline:
                title += OFFLINE_SUFFIX
            if self.count:
                title += BUSY_SUFFIX
            if title != current:  # (setting it again would notify again, see __init__)
                self.window.set_title(title)
        except Exception as e:  # a cosmetic thing, never worth failing a job for
            logger.debug("Cannot set the window title: %s", e)


CHECKBOXES = (UNCHECKED_BOX, CHECKED_BOX, XCHECKED_BOX, MIGRATED_BOX, TRANSMIGRATED_BOX)
BOX_MARKUP = {UNCHECKED_BOX: "[ ]", CHECKED_BOX: "[*]", XCHECKED_BOX: "[x]", MIGRATED_BOX: "[>]",
              TRANSMIGRATED_BOX: "[<]"}
"the checkboxes in the wiki markup"


def ends_task(buffer, line):
    """ True if the line no longer belongs to the task above it (see send_as_task): there is no such line,
        or it is blank, a heading or another task – any checkbox, ours (whatever its list icon) or Zim's own.
        A bulleted line is a part of the task (a note). """
    if line >= buffer.get_line_count():
        return True
    text = _line_text(buffer, line)
    return (not text.strip() or buffer.get_bullet(line) in CHECKBOXES or TASK_ANCHOR_SYMBOL in text
            or bool(buffer.get_heading_text(buffer.get_iter_at_line(line))))


def line_bounds(buffer, line):
    """ (start, end) iters of a line of a Gtk.TextBuffer, without the trailing newline. """
    start = buffer.get_iter_at_line(line)
    end = start.copy()
    if not end.ends_line():
        end.forward_to_line_end()
    return start, end


def _line_text(buffer, line):
    """ Plain text of a single line of a Gtk.TextBuffer, without the trailing newline. """
    return buffer.get_text(*line_bounds(buffer, line), True)


def get_cursor_anchor(pageview):
    """ Where the caret is, in a form that survives a reload: (line number, that line's text,
        column within the line). See restore_cursor_anchor() and the reload_textbuffer patch. """
    buffer = pageview.textview.get_buffer()
    it = buffer.get_iter_at_mark(buffer.get_insert())
    return it.get_line(), _line_text(buffer, it.get_line()), it.get_line_offset()


def restore_cursor_anchor(pageview, anchor):
    """ Put the caret back onto the line it was on, located by that line's text (lines are inserted above it),
        the occurrence closest to the original line number; a blank or vanished line falls back to that number. """
    line, text, column = anchor
    buffer = pageview.textview.get_buffer()
    last_line = buffer.get_line_count() - 1
    candidates = [i for i in range(last_line + 1) if _line_text(buffer, i) == text] if text else []
    target = min(candidates, key=lambda i: abs(i - line)) if candidates else min(line, last_line)
    it = buffer.get_iter_at_line(target)
    it.forward_chars(min(column, len(_line_text(buffer, target))))
    pageview.set_cursor_pos(it.get_offset())


class GoogletasksWindow(MainWindowExtension):

    def __init__(self, plugin, window):
        controller = self.controller = GoogletasksController(
            window=window,
            preferences=plugin.notebook_properties(window.notebook)
        )
        MainWindowExtension.__init__(self, plugin, window)  # super(WindowExtension, self).__init__(*args, **kwargs)

        controller.restore_pending_tasks()
        if controller.preferences['startup_check']:  # of the notebook, not the global default of the plugin
            controller.import_and_sync()

    def _add_actions(self, uimanager):
        """ Set up menu items.
            Here we override parent function that adds menu items.

            If we did not override, all the items would be placed directly in Tools, not in Tools / Google Tasks.
        """

        def get_actions(obj):
            import inspect
            return inspect.getmembers(obj.__class__, lambda m: isinstance(m, ActionClassMethod))

        actions = get_actions(self)
        if actions:
            self._uimanager = uimanager

            action_group = get_gtk_actiongroup(self)
            uimanager.insert_action_group(action_group, 0)

            # Set up menu items. Here we change parent function behaviour.
            permissions = []
            if GoogleApi.service_obtainable():
                permissions.append("<menuitem action='permission_readonly'/>")
            if GoogleApi.service_obtainable(write_access=True):
                permissions.append("<menuitem action='permission_write'/>")
            if permissions:
                permissions = ["<separator/>"] + permissions

            xml = '''
                    <ui>
                    <menubar name='menubar'>
                            <menu action='tools_menu'>
                                <menu action='googletasks_menu'>
                                    <menuitem action='import_tasks'/>
                                    <menuitem action='sync_status'/>
                                    <menuitem action='send_as_task'/>
                                    <menuitem action='add_new_task'/>
                                    <menuitem action='queued_tasks'/>
                                    <menuitem action='import_history'/>
                                    <menuitem action='create_inbox_calendar'/>
                                    ''' + "\n".join(permissions) + '''
                                    <menu action='choose_task_list'>
                                        <placeholder name='googletasks_lists'/>
                                        <separator/>
                                        <menuitem action='refresh_task_lists'/>
                                    </menu>
                                </menu>
                            </menu>
                    </menubar>
                    </ui>
                    '''

            # Add menu actions seen in XML
            action_group.add_actions((('googletasks_menu', None, _('_Google tasks')),))
            action_group.add_actions((('choose_task_list', None, _('_Task lists')),))
            # (the ids are what the parent's teardown() removes when the plugin gets disabled)
            self._uimanager_ids = [self._uimanager.add_ui_from_string(xml)]
            self._list_actions = []
            self._lists_ui_id = None
            self._menu_tasklist = None
            self.build_list_menu()
            # the menu follows the `tasklist` property, whether edited here or in File / Properties
            self.connectto(self.controller.preferences, 'changed', self._preferences_changed)

    def _preferences_changed(self, _preferences):
        if self.controller.preferences["tasklist"] != self._menu_tasklist:
            # not from within the signal of the very action being replaced (when toggled in the menu)
            GLib.idle_add(self.build_list_menu)

    def build_list_menu(self):
        """ (Re)build the task lists in `Tools / Google Tasks / Task lists`: a check item per list known
            from the server. Checked lists are imported, toggling one edits the `tasklist` preference. """
        action_group = self.actiongroup
        if self._lists_ui_id is not None:
            self._uimanager.remove_ui(self._lists_ui_id)
            self._uimanager_ids.remove(self._lists_ui_id)
        for gtk_action in self._list_actions:
            action_group.remove_action(gtk_action)
        self._list_actions = []
        self._menu_tasklist = self.controller.preferences["tasklist"]

        chosen = self.controller.chosen_lists()
        icons = self.controller.remember_icons()
        items = []
        for title in self.controller.cache.lists:
            # Apostrophe suppressed; I was not able to reliably slash it, getting a strange error:
            # gi.repository.GLib.GError: g-markup-error-quark: Error on line 12 char 82:
            # Odd character “l”, expected a “=” after attribute name “s” of element “menuitem” (2)
            el = "change_list_{}".format(title.replace(r"'", r""))
            # menu labels are mnemonic, a single underscore in the title would vanish
            gtk_action = Gtk.ToggleAction(name=el, label=f"{icons.get(title, '   ')} {title.replace('_', '__')}")
            gtk_action.set_active(title in chosen)
            gtk_action.connect("toggled", self._list_toggled, title)
            action_group.add_action(gtk_action)
            self._list_actions.append(gtk_action)
            items.append(f"<menuitem action='{el}'/>")

        self._lists_ui_id = self._uimanager.add_ui_from_string('''
            <ui><menubar name='menubar'><menu action='tools_menu'><menu action='googletasks_menu'>
                <menu action='choose_task_list'><placeholder name='googletasks_lists'>
                ''' + "\n".join(items) + '''
                </placeholder></menu>
            </menu></menu></menubar></ui>''')
        self._uimanager_ids.append(self._lists_ui_id)

    def _list_toggled(self, gtk_action, title):
        self.controller.toggle_list(title, gtk_action.get_active())
        chosen = title in self.controller.chosen_lists()
        if gtk_action.get_active() != chosen:  # refused (the last list cannot be unchosen)
            gtk_action.set_active(chosen)

    @action(_('_Task from cursor or selection...'), accelerator='<ctrl><alt><shift>g')  # T: menu item
    def send_as_task(self):
        """ cut current text and call send to tasks dialog """
        buffer = self.window.pageview.textview.get_buffer()

        if not buffer.get_selection_bounds():
            # no text is selected yet - we try to detect and auto-select a task: its line and the ones below it
            line_i = buffer.get_insert_iter().get_line()
            start_iter = buffer.get_iter_at_line(line_i)
            while not ends_task(buffer, line_i + 1):
                line_i += 1

            end_iter = buffer.get_iter_at_line(line_i)
            end_iter.forward_to_line_end()
            buffer.select_range(start_iter, end_iter)

        if buffer.get_selection_bounds():  # a task is selected
            task = self.controller.read_task_from_selection(buffer)
            page = self.window.pageview.page
            if page:  # journaled until safe, before Zim autosaves the page without it (the main loop is ours now)
                task["_pending"] = self.controller.pending.add(page.name, task["_markup"])
            self.add_new_task(task=task)

    @action(_('_Add new task...'))  # T: menu item
    def add_new_task(self, task=None):
        # gui window
        if task is None:
            task = {}
        GoogletasksNewTaskDialog(self.window,
                                 _('Search'),
                                 task=task,
                                 controller=self.controller,
                                 defaultwindowsize=(300, -1)) \
            .setup()

    @action(_('_Queued tasks...'))  # T: menu item
    def queued_tasks(self):
        """ The tasks waiting to be sent (see PendingTasks): to put back to their pages, or to send now. """
        dialog = Gtk.Dialog(title=_("Queued Google tasks"), transient_for=self.window, modal=True)
        dialog.add_buttons(_("_Put back to the page"), 1, _("_Send now"), 2, _("_Close"), Gtk.ResponseType.CLOSE)
        dialog.set_default_size(600, 300)
        label = Gtk.Label(wrap=True, xalign=0)
        store = Gtk.ListStore(str, str, str, str, str)  # key, task, due, page, why not sent
        view = Gtk.TreeView(model=store)
        for i, name in enumerate((_("Task"), _("Due"), _("Page"), _("Not sent because")), 1):
            view.append_column(Gtk.TreeViewColumn(name, Gtk.CellRendererText(), text=i))
        view.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        scrolled = Gtk.ScrolledWindow(vexpand=True)
        scrolled.add(view)
        box = dialog.get_content_area()
        box.pack_start(label, False, False, 6)
        box.pack_start(scrolled, True, True, 0)

        def fill(note=""):
            store.clear()
            for key, entry in self.controller.pending.waiting().items():
                task = entry.get("task")
                store.append([key, task.get("title", "") if task else entry["text"].split("\n", 1)[0],
                              (task or {}).get("due", "")[:10], entry["page"],
                              entry.get("error", "") if task else _("not sent, to be put back")])
            label.set_text(note or (_("They are sent as soon as Google can be reached. Expecting to be offline"
                                      " for long, put them back to the top of their pages.") if len(store)
                                    else _("No task waits to be sent.")))

        fill()
        dialog.show_all()
        while True:
            response = dialog.run()
            if response == 1:
                model, paths = view.get_selection().get_selected_rows()
                failed = self.controller.put_back_queued([model[path][0] for path in paths])
                fill(_("{} of them not put back – being sent right now, or the notebook busy.").format(failed)
                     if failed else "")
            elif response == 2:
                self.controller.submit_queued()
                break
            else:
                break
        dialog.destroy()

    @action(_('_Claim read only access'))  # T: menu item
    def permission_readonly(self):
        self.controller.background(self.controller.api.get_service, "claim")

    @action(_('_Claim write access'))  # T: menu item
    def permission_write(self):
        self.controller.background(lambda: self.controller.api.get_service(write_access=True), "claim")

    @action(_('_Import new tasks'), accelerator='<ctrl><alt>g')  # T: menu item
    def import_tasks(self):
        self._import()

    @action(_('_Import all non-completed even already imported tasks from the past'))  # T: menu item
    def import_history(self):
        self._import(all_history=True)

    def _import(self, all_history=False):
        self.controller.import_and_sync(force=True, all_history=all_history)

    @action(_('Create inbox _calendar...'))  # T: menu item
    def create_inbox_calendar(self):
        """ Create the inbox calendar (or show the one already set) and how to tell Claude about it. """
        def job():
            calendar_id = self.controller.create_inbox_calendar()
            if calendar_id:  # not waited for, the dialog would hold the jobs queued after this one
                GLib.idle_add(self._show_inbox_calendar, calendar_id)
        self.controller.background(job, "inbox_calendar")

    def _show_inbox_calendar(self, calendar_id):
        tasklist = self.controller.preferences["inbox_calendar_tasklist"]
        self._show_inbox_dialog(
            _("Inbox calendar is ready"), "https://calendar.google.com/calendar/r",
            f"Calendar \"{INBOX_CALENDAR_TITLE}\" ({calendar_id}) is in your Google Calendar now. Its events get"
            " imported here at every sync – as "
            + (f"Google Tasks of the list {tasklist}" if tasklist else f"tasks {INBOX_ICON}")
            + " (see File / Properties / Google Tasks) – and deleted from the calendar. The plugin sees no other"
            " calendar of yours.\n\n"
            "To let Claude (e.g. in the mobile app, through its Google Calendar connector with the permission"
            " to create events) add tasks there, paste this into its instructions"
            " (claude.ai / Settings / Profile, or a project's instructions):\n\n",
            INBOX_CALENDAR_CLAUDE_PROMPT.format(calendar_id=calendar_id), _("_Open calendar"))
        return False  # once (GLib.idle_add)

    def _show_inbox_dialog(self, title, url, text, prompt, open_label):
        dialog = Gtk.MessageDialog(transient_for=self.window, modal=True, message_type=Gtk.MessageType.INFO,
                                   text=title)
        dialog.format_secondary_text(text + prompt)
        for label in dialog.get_message_area().get_children():
            label.set_selectable(True)
        dialog.add_buttons(_("_Copy instructions for Claude"), 1, open_label, 2, _("_Close"),
                           Gtk.ResponseType.CLOSE)
        while True:
            response = dialog.run()
            if response == 1:
                Gtk.Clipboard.get_default(dialog.get_display()).set_text(prompt, -1)
            elif response == 2:
                Gtk.show_uri_on_window(dialog, url, Gtk.get_current_event_time())
            else:
                break
        dialog.destroy()

    @action(_('_Sync tasks status from server'))  # T: menu item
    def sync_status(self):
        self.controller.queue_sync(full=True)

    @action(_('_Refresh task lists'))  # T: menu item
    def refresh_task_lists(self):
        self.controller.background(lambda: self.controller.refresh_task_lists() and on_main(self.build_list_menu),
                                   "lists")


class GoogletasksNewTaskDialog(Dialog):

    def __init__(self, *args, task=None, controller: "GoogletasksController" = None, **kwargs):
        self.input_title = None
        self.input_due = None
        self.input_notes = None
        self.label_object = None
        self.label_due = None
        self.input_list = None
        self.list_ids = []
        "IDs of the task lists offered in input_list, in the same order"
        self.initial_list = 0
        self.task = task
        self.controller = controller
        page = controller.window.pageview.page if controller and controller.window else None
        self.page_name = page.name if page else None
        "The page the task was cut from (send_as_task): a failed submit puts it back there, see do_response_cancel"
        super().__init__(*args, **kwargs)

    # noinspection PyArgumentList
    def setup(self):
        self.resize(300, 100)  # reset size

        # title
        self.label_object = Gtk.Label(label='Update Google task' if self.task.get("id", "") else 'Create Google tasks')
        self.label_object.set_size_request(300, -1)
        self.vbox.pack_start(self.label_object, expand=False, fill=True, padding=0)

        # editable text fields (title and notes)
        self.input_title = InputEntry(allow_empty=False, placeholder_text="task title")
        self.vbox.pack_start(self.input_title, expand=False, fill=True, padding=0)
        self.input_notes = Gtk.TextView()
        self.input_notes.set_accepts_tab(False)  # Tab / Shift+Tab move the focus, not insert a tab

        # date field
        self.input_due = InputEntry(allow_empty=False)
        try:
            s = self.controller.get_time(mode="date-only", from_string=self.task["due"], past_dates=False)
        except (ValueError, KeyError):  # task["due"] is not set or is in past
            s = self.controller.get_time(add_days=1, mode="date-only")
        self.input_due.set_text(s)
        self.input_due.connect('changed', self.update_date)
        self.label_due = Gtk.Label(self.controller.get_time(add_days=1, mode="day"))
        hbox = Gtk.HBox(spacing=1)
        hbox.pack_start(self.input_due, expand=True, fill=True, padding=0)
        hbox.pack_start(self.label_due, expand=True, fill=True, padding=0)
        self.vbox.pack_start(hbox, expand=False, fill=True, padding=0)

        # notes; TextView has no placeholder in GTK 3, a dimmed label over it shows while it is empty
        placeholder = Gtk.Label(label="description", halign=Gtk.Align.START, valign=Gtk.Align.START)
        placeholder.get_style_context().add_class("dim-label")
        notes_buffer = self.input_notes.get_buffer()
        notes_buffer.connect("changed", lambda b: placeholder.set_visible(not b.get_char_count()))
        overlay = Gtk.Overlay()
        overlay.add(self.input_notes)
        overlay.add_overlay(placeholder)
        overlay.set_overlay_pass_through(placeholder, True)  # clicks reach the text view
        self.vbox.pack_start(overlay, expand=False, fill=True, padding=0)

        # task list (the primary one, or the one the edited task lives in)
        self._setup_list_choice()

        # arbitrary postponing buttons
        hbox = Gtk.HBox()

        def butt(label=None, date=None, days=None):
            """ Call either with label and date are with days."""
            if days:
                label = f"{'_' if days < 10 else ''}{days} {self.controller.get_time(add_days=days, mode='day')}"
                date = self.controller.get_time(add_days=days, mode="date-only")
            b = Gtk.Button.new_with_mnemonic(label=label)
            b.connect("clicked", self.postpone(date))
            b.set_tooltip_text(date)
            hbox.pack_start(b, expand=False, fill=True, padding=0)

        if self.controller.preferences["button_monday"]:
            butt("_Monday", self._slippy_date(next_monday=True))
        if self.controller.preferences["button_next_monday"]:
            butt("_Next Monday", self._slippy_date(next_monday=True, relative_delta={"days": 7}))
        if self.controller.preferences["button_next_month"]:
            butt("Mon_th", self._slippy_date(relative_delta={"months": 1, "day": 1}))
        if self.controller.preferences["button_3_months"]:
            butt("3 month_s", self._slippy_date(relative_delta={"months": 3}))
        if self.controller.preferences["button_6_months"]:
            butt("_Half a year", self._slippy_date(relative_delta={"months": 6}))
        if self.controller.preferences["button_next_year"]:
            butt("_Year", self._slippy_date(relative_delta={"years": 1, "month": 2, "day": 1}))

        if hbox.get_children():  # there were some buttons to display
            self.vbox.add(hbox)

        # 9 (or more) postponing buttons
        days = self.controller.preferences["postponing_days"]
        if days:
            hbox = Gtk.HBox()
            self.vbox.add(hbox)
            hbox.pack_start(Gtk.Label(label='Days: '), expand=False, fill=True, padding=0)
            for i in range(1, days + 1):
                butt(days=i)
                if not i % 9:  # put every 9 buttons to another line, do not expand the row to infinity
                    hbox = Gtk.HBox()
                    self.vbox.add(hbox)

        # predefined fields
        if "title" in self.task:
            self.input_title.set_text(self.task["title"])
        if "notes" in self.task:
            self.input_notes.get_buffer().set_text(self.task["notes"])

        # display window
        self.show_all()
        notes_buffer.emit("changed")  # hide the placeholder when the notes are prefilled
        return self

    def _setup_list_choice(self):
        """ Offer the chosen task lists; with a single one, there is nothing to choose. """
        self.input_list = Gtk.ComboBoxText()
        for title, icon in self.controller.chosen_lists().items():
            try:
                self.list_ids.append(self.controller.list_id(title))
            except LookupError as e:
                self.controller.error("Cannot offer the task list", e)
                continue
            self.input_list.append_text(f"{icon} {title}")
        if len(self.list_ids) < 2:
            return
        current = self.task.get("_list_id")
        if current == DEFAULT_LIST and self.controller.cache.lists:  # the default list is the first one cached
            current = next(iter(self.controller.cache.lists.values()))
        if self.task.get("id") and not current:  # link written before multiple lists were supported
            current = self.list_ids[0]
        self.initial_list = self.list_ids.index(current) if current in self.list_ids else 0
        self.input_list.set_active(self.initial_list)
        # Alt+L pops the lists up (a mnemonic would only focus the combo box)
        label = Gtk.Label.new_with_mnemonic("_List: ")
        label.set_mnemonic_widget(self.input_list)
        self.input_list.connect("mnemonic-activate", lambda combo, _: combo.popup() or True)
        hbox = Gtk.HBox()
        hbox.pack_start(label, expand=False, fill=True, padding=0)
        hbox.pack_start(self.input_list, expand=True, fill=True, padding=0)
        self.vbox.pack_start(hbox, expand=False, fill=True, padding=0)

    def _slippy_date(self, add_days=0, next_monday=False, relative_delta=None):

        def next_weekday(d, weekday):
            days_ahead = weekday - d.weekday()
            if days_ahead <= 0:  # Target day already happened this week
                days_ahead += 7
            return d + datetime.timedelta(days_ahead)

        d = datetime.date.today() + datetime.timedelta(add_days)

        if next_monday:
            d = next_weekday(d, 0)  # 0 = Monday, 1=Tuesday, 2=Wednesday...
        if relative_delta:
            d += relativedelta(**relative_delta)
        return d.isoformat()

    def update_date(self, _):
        try:
            day = self.controller.get_time(from_string=self.input_due.get_text(), mode="day", past_dates=False)
        except ValueError:
            day = INVALID_DAY
        self.label_due.set_text(day)

    def _load_task(self):
        try:
            o = self.input_notes.get_buffer()
            self.task["notes"] = o.get_text(*o.get_bounds(), include_hidden_chars=True)
            self.task["title"] = self.input_title.get_text()
            if self.input_due.get_text():
                self.task["due"] = self.controller.get_time(from_string=self.input_due.get_text(), mode="morning")
            chosen = self.input_list.get_active()
            if len(self.list_ids) > 1 and chosen not in (-1, self.initial_list):
                self.task["_target_list_id"] = self.list_ids[chosen]
        except Exception as e:
            self.controller.error("Failed reading the task form", e)

    def do_response(self, id_):
        """ we cant use parent function because Esc is not handled as cancel """
        if id_ == Gtk.ResponseType.OK:
            self.do_response_ok()
        else:
            self.do_response_cancel()

    def do_response_ok(self):
        if self.label_due.get_text() == INVALID_DAY:
            return False
        self._load_task()
        self.destroy()  # immediately close (so that we wont hit Ok twice)
        self.controller.queue_task(self.task, self.page_name, self.task_text())
        return True

    def task_text(self):
        """ Wiki markup of the task (as edited), to put it back to the page. """
        return self.controller.get_task_text(self.task, self.controller.preferences["include_start_date"],
                                             self.task.get("_list_id"),
                                             self.controller.list_icon(self.task.get("_list_id"))) \
            or self.task.get("_markup", "")

    def do_response_cancel(self):
        """ Cancelled: restore the task text in the page it was cut from – at the cursor if the page is still shown,
            else at the top of that page. """
        text = self.task_text()
        safe = True
        if text:
            pageview = self.controller.window.pageview
            if self.page_name is None or pageview.page and pageview.page.name == self.page_name:
                pageview.textview.get_buffer().insert_parsetree_at_cursor(Parser().parse(text))
                try:  # now, not by the autosave in 15 s: the journal entry is dropped
                    pageview.save_changes()
                    safe = not pageview.page.modified  # a failure is reported by Zim's own dialog
                except Exception as e:
                    safe = False
                    logger.warning("Cannot save the page with the task put back: %s", e)
                if not safe:  # kept journaled, put back (once more) at the next start
                    logger.warning("Task put back not saved, it stays journaled: %s", text)
            else:
                safe = self.controller.put_back_task(self.page_name, text)
        if safe:
            self.controller.pending.remove(self.task.get("_pending"))
        self.destroy()

    def postpone(self, date):

        def _(_):
            self.input_due.set_text(date)
            self.do_response_ok()

        return _


class GoogletasksController:
    offline = False
    "since a request failed for no connection (or the system had no network), until a request succeeds"
    offline_errors = 0
    "the errors for no connection so far: a step that raised the number failed for it, the next ones are skipped"
    dialog_open = False
    "an ErrorDialog is shown, another error is only logged then – no pile of dialogs"

    def __init__(self, window: MainWindow | None = None, notebook=None, preferences=None):
        self.window = window
        self.notebook = notebook
        self.preferences = preferences

        if not self.notebook and self.window:
            self.notebook = self.window.notebook
        self.notebook.plugin_googletasks = self

        self.cache = Cache(Path(str(self.notebook.cache_dir), CACHE_FILE)).load()
        self.pending = PendingTasks(Path(str(self.notebook.cache_dir), PENDING_FILE))
        self.api = GoogleApi(self)
        self.failed = False
        "True once error() was called; the headless command turns it into a non-zero exit code"
        self.ticks = {}
        "{task_id: number of its last tick}, see tick()"
        self.worker = Worker(window, lambda e: self.error("Unexpected error", e, fatal=True)) if window else None

    def background(self, job, name=None):
        """ Run the job talking to Google in the background (see Worker), or right now when headless
            (nothing to freeze, and the command must know whether it failed). """
        if self.worker:
            return self.worker.submit(job, name)
        job()
        return True

    def tick(self, task_id):
        """ Number the tick of the task's checkbox (in the main thread, see set_bullet), so that revert_bullet
            knows whether the user has un/ticked the task again since. """
        self.ticks[task_id] = self.ticks.get(task_id, 0) + 1
        return self.ticks[task_id]

    @staticmethod
    def line_markup(buffer, line):
        """ Wiki markup of the line in the buffer, without the newline. """
        return "".join(get_dumper("wiki").dump(buffer.get_parsetree(line_bounds(buffer, line)))).rstrip("\n")

    def revert_bullet(self, page_name, task_id, bullet, markup, tick):
        """ The server refused the un/tick of the task: put its checkbox back to `bullet`.
            If the line is gone meanwhile (the task ticked as done and deleted), it is put back – its `markup`
            from before the tick – to the top of the page (after the first blank line, where new tasks go).

            The page is taken from the notebook, as the import does (see _store_to_page), never through the
            buffer of the tick: the user may have left the page meanwhile and a buffer of a page no longer shown
            is not saved, or worse, saved later over what has been written to the page file since (cron import).
            :param tick: see tick(); if the task has been un/ticked again since, the newest tick decides.
        """
        if self.ticks.get(task_id) != tick:
            return
        page = self.notebook.get_page(ZimPath(page_name))
        if not page.exists():  # deleted or moved meanwhile, not to be recreated
            page = self._get_page()
        lines = page.dump("wiki")
        for i, line in enumerate(lines):
            indent, match = task_line(line)
            if match and parse_task_href(match[2])[1] == task_id:
                box = BOX_MARKUP.get(bullet)
                lines[i] = indent + (box + " " if box else "") + line[len(indent) + len(match[1] or ""):]
                message = f"Checkbox of task {task_id} reverted"
                break
        else:
            lines = insert_after_first_blank_line(lines, markup + "\n")
            message = f"Task {task_id} put back to the page {page.name}"
        try:
            self._store_to_page(lines, page)
        except NotebookOperationOngoing as e:
            self.error(f"Notebook busy, cannot revert the checkbox of task {task_id}: {markup}", e)
            return
        self.info(message)

    def put_back_task(self, page_name, text, message="Task not submitted put back"):
        """ Put the `text` of a task not submitted back to the top of its page (after the first blank line, where new
            tasks go), through the notebook as revert_bullet does – the page is not shown any more.
            :return: True if it is stored in the page. """
        page = self.notebook.get_page(ZimPath(page_name))
        if not page.exists():  # deleted or moved meanwhile, not to be recreated
            page = self._get_page()
        try:
            self._store_to_page(insert_after_first_blank_line(page.dump("wiki"), text + "\n"), page)
        except NotebookOperationOngoing as e:
            self.error(f"Notebook busy, cannot put the task back to the page {page.name}: {text}", e)
            return False
        self.info(f"{message} to the page {page.name}: {text}")
        return True

    def restore_pending_tasks(self):
        """ Queue putting back the tasks cut by send_as_task and lost by a crash or a power cut before their dialog
            was confirmed (see PendingTasks), then sending the queued ones. """
        def restore():
            for key, entry in self.pending.left().items():
                if self.put_back_task(entry["page"], entry["text"], "Task cut and maybe not submitted (Zim ended)"
                                                                     " put back"):
                    self.pending.remove(key)
            self.show_queued()

        self.background(lambda: on_main(restore), "restore")
        self.submit_queued()

    @property
    def tasklists(self):
        """ [(title, icon)] of the task lists chosen in the preferences, the first one being primary """
        return parse_tasklists(self.preferences["tasklist"])

    def list_id(self, title):
        """ Returns task list ID from cache (or fetches new one).
        If task list ID cannot be fetched, raise LookupError."""
        # we have to pass ID or @default as task list
        if title == DEFAULT_LIST:  # never in the cache
            return DEFAULT_LIST
        if title not in self.cache.lists:
            self.refresh_task_lists()
            if title not in self.cache.lists:
                raise LookupError(f"Cannot identify task list {title}")
        return self.cache.lists[title]

    @property
    def primary_list_id(self):
        """ The list new tasks go to and that the task links written before multiple lists were supported
            belong to (they could only point to the single list set in the preferences). """
        return self.list_id(self.tasklists[0][0])

    def list_icon(self, list_id):
        for title, icon in self.tasklists:
            if self.cache.lists.get(title, title) == list_id:
                return icon
        return TASK_ANCHOR_SYMBOL

    def chosen_lists(self):
        """ {title: icon} of the chosen lists, '@default' replaced by the real title of the default list
            when known (refresh_task_lists() keeps the default list first in the cache). """
        default_title = next(iter(self.cache.lists), DEFAULT_LIST)
        return {(default_title if title == DEFAULT_LIST else title): icon for title, icon in self.tasklists}

    def remember_icons(self):
        """ Store the icons of the chosen lists, so that a list unchosen and chosen again gets its icon back
            (the icon is part of the links already on the pages). Returns {title: icon} of all lists ever seen. """
        icons = self.cache.load().icons
        if not icons.items() >= self.chosen_lists().items():
            icons.update(self.chosen_lists())
            self.cache.save()
        return icons

    def toggle_list(self, title, active):
        """ Add the list to the imported ones or remove it from them, keeping the icons already given
            (written explicitly, so that the remaining lists do not swap their icons). """
        remembered = self.remember_icons()
        lists = self.chosen_lists()
        if active and title not in lists:
            icon = remembered.get(title, "")
            lists[title] = "" if icon in lists.values() else icon  # taken by another list meanwhile
            lists = dict(parse_tasklists(format_tasklists(lists.items())))
        elif not active and title in lists:
            if len(lists) == 1:
                self.info("At least one task list must stay chosen")
                return
            del lists[title]
        else:
            return
        self.preferences["tasklist"] = format_tasklists(lists.items())
        self.info(f"Task lists changed to {self.preferences['tasklist']}")

    def task_checked(self, list_id, task_id, bullet):
        """ un/mark task on Google server
        :param list_id: None for the links written before multiple lists were supported
        :return: True if done, False if failed, None if the task is not on the server any more
        """
        task = {"status": "completed" if bullet is CHECKED_BOX else "needsAction"}
        try:
            service = self.api.get_service(write_access=True,
                                                    info=f"Marking task ID {task_id} as {task['status']}")
            list_id = list_id or self.primary_list_id
            if bullet is CHECKED_BOX:  # small patch will be sufficient
                service.tasks().patch(tasklist=list_id, task=task_id, body=task).execute(num_retries=RETRIES)
            else:  # we need to delete the automatically generated completed field, need to do a whole update
                task = service.tasks().get(tasklist=list_id, task=task_id).execute(num_retries=RETRIES)
                task.pop("completed", None)
                task["status"] = "needsAction"
                service.tasks().update(tasklist=list_id, task=task_id, body=task).execute(num_retries=RETRIES)
        except Exception as e:  # LookupError: unknown list
            if isinstance(e, HttpError) and e.resp.status in (404, 410):  # deleted on the server, nothing to revert to
                self.error(f"Task {task_id} is not on the server any more", e)
                return None
            self.error("Cannot un/check the task", e, quiet_offline=False)  # the checkbox is reverted, say why
            return False
        self.info(f'Marked as {task["status"]}')
        return True

    def submit_task(self, task, claim=False):
        """ Upload the task to Google. Raises what fails (see submit_queued).
        :param task: Besides the Google fields, `_list_id` is the list an existing task lives in
            (None for the links written before multiple lists were supported) and `_target_list_id`
            the list the task should go to (if differs, an existing task is moved there).
        :param claim: Run the OAuth flow if write access is not granted yet.
        """
        if "due" not in task:  # fallback - default is to postpone the task by a day
            task["due"] = self.get_time(add_days=1, mode="morning")
        # Not the status: the dialog does not change it, and a task that waited in the queue may have been completed
        # elsewhere meanwhile – the patch would open it again.
        body = {k: v for k, v in task.items() if not k.startswith("_") and k != "status"}
        service = self.api.get_service(write_access=True, info=f"Submitting task {task.get('title')}", claim=claim)
        source = task.get("_list_id") or self.primary_list_id
        target = task.get("_target_list_id") or source
        if "id" in task:
            if target != source:
                service.tasks().move(tasklist=source, task=task["id"], destinationTasklist=target) \
                    .execute(num_retries=RETRIES)
            service.tasks().patch(tasklist=target, task=task["id"], body=body).execute(num_retries=RETRIES)
            self.info("Task '{}' updated.".format(task["title"]))
        else:
            service.tasks().insert(tasklist=target, body=body).execute(num_retries=RETRIES)
            self.info("Task '{}' created.".format(task["title"]))

    def queue_task(self, task, page_name, text):
        """ The dialog is confirmed (main thread): queue the task (see PendingTasks) and send it.
            :param page_name: where the task is put back if it is not sent; None = the import page
            :param text: the task as edited, to be put back """
        page_name = page_name or self._get_page().name
        key = task.get("_pending") or self.pending.add(page_name, text)
        self.pending.queue(key, page_name, text, task)
        self.show_queued()
        self.submit_queued(claim=True)

    def submit_queued(self, claim=False):
        """ Queue the job sending the queued tasks (main thread). Only a window does: a headless run (cron)
            alongside it would send them twice. Not a named job: an entry queued just as a running job finishes
            would wait for the next import. Two jobs at once do not send a task twice (see PendingTasks.claim).
            :param claim: Run the OAuth flow if write access is not granted yet – the user has just confirmed
                          the dialog, not when it is sent automatically. """
        if self.worker and self.pending.queued():
            self.background(lambda: self._submit_queued(claim))

    def _submit_queued(self, claim=False):
        """ Send the queued tasks, the oldest first. One that fails for no connection, a timeout or a 5xx/429 answer
            stays queued and stops the rest (they would fail too), quietly – the window title shows how many wait.
            One that Google refuses for good is reported and put back to its page. """
        if not self.connected():
            return
        tried = set()
        while True:  # read again: the user may confirm another task meanwhile
            entries = {k: v for k, v in self.pending.queued().items() if k not in tried}
            if not entries:
                return
            key, entry = next(iter(entries.items()))
            tried.add(key)
            if not self.pending.claim(key):  # being put back or sent by another job
                continue
            title = entry["task"].get("title")
            try:
                try:
                    self.submit_task(entry["task"], claim=claim)
                except Exception as e:
                    if is_transient_error(e):
                        self.pending.set_error(key, str(e))
                        if is_offline_error(e):
                            self.error(f"Task '{title}' stays queued", e)  # quiet, sets the offline state
                        else:
                            logger.warning("[Googletasks] Task '%s' stays queued: %s", title, e)
                        return
                    self.error(f"Cannot submit the task '{title}', it goes back to the page {entry['page']}", e)
                    if not on_main(self.put_back_task, entry["page"], entry["text"]):
                        self.pending.unqueue(key, str(e))
                        continue
                self.pending.remove(key)
            finally:
                self.pending.release(key)
                self.show_queued()

    def put_back_queued(self, keys):
        """ Put the queued tasks back to their pages, out of the queue (main thread; the user expects to be offline
            for long). :return: the number of those not put back: being sent right now, or the notebook busy. """
        failed = 0
        for key in keys:
            entry = self.pending.waiting().get(key)
            if not entry or not self.pending.claim(key):
                failed += 1
                continue
            try:
                if self.put_back_task(entry["page"], entry["text"], "Queued task put back"):
                    self.pending.remove(key)
                else:
                    failed += 1
            finally:
                self.pending.release(key)
        self.show_queued()
        return failed

    def show_queued(self):
        """ Show the number of the tasks waiting (queued, or not put back yet) in the window title (any thread). """
        if self.worker:
            on_main(self.worker.set_queued, len(self.pending.waiting()))

    @staticmethod
    def get_time(add_days=0, mode=None, from_string=None, use_date=None, past_dates=True):
        """ `use_date`, else parsed `from_string` (missing parts from 2020-01-01: '2021-05' → '2021-05-01'),
            else now; plus `add_days`. Raises ValueError if it is in the past and not `past_dates`.
            :param mode: date-only | midnight | morning | day (two letters of the weekday); None = ISO format
        """
        d = use_date or (dateutil.parser.parse(from_string, default=datetime.datetime(2020, 1, 1)) if from_string
                         else datetime.datetime.now())
        d += datetime.timedelta(add_days)
        date = d.isoformat()[:10]
        if not past_dates and date < datetime.date.today().isoformat():
            raise ValueError
        return {None: d.isoformat(), "date-only": date, "midnight": date + "T00:00:00.000Z",
                "morning": date + "T08:00:00.000Z", "day": d.strftime("%A").lower()[:2]}[mode]

    def info(self, text):
        """ Log the text (Zim 0.74+ has no status bar to show it in). """
        logger.info("[Googletasks] " + str(text))

    def error(self, msg, exc=None, fatal=False, quiet_offline=True):
        """ Report a problem so that somebody notices it (unlike a bare `logger.error`).

        Always logged. In the GUI it goes to the status bar if this Zim has one; a `fatal` error
        (or any error when there is no status bar, which Zim 0.74+ lacks) opens an ErrorDialog,
        unless one is open already. Headless (`zim --plugin googletasks`) it is written to stderr and marks
        the controller as `failed`, which makes the command exit with a non-zero code.

        No connection (is_offline_error) is not a failure: working offline, the startup import and every cron run
        would open a dialog. It sets the offline state (the window title shows it) and goes to the status bar
        at most; headless just to the log. :param quiet_offline: False for what the user has just done
        (a tick that is going to be reverted), it is reported as any error.
        """
        if threading.current_thread() is not threading.main_thread():
            return on_main(self.error, msg, exc, fatal, quiet_offline)
        exc = disabled_api_message(exc) or exc
        text = f"{msg}: {exc}" if exc else str(msg)
        statusbar = getattr(self.window, "statusbar", None)
        if is_offline_error(exc):
            self.offline_errors += 1
            self.set_offline(True)
            if quiet_offline:
                logger.info("[Googletasks] Offline: %s", text)
                if statusbar is not None:
                    statusbar.push(0, "[Googletasks] " + text)
                return
        else:
            self.failed = True
        logger.error("[Googletasks] %s", text, exc_info=exc if isinstance(exc, BaseException) else None)
        if not self.window:
            print(f"[Googletasks] ERROR: {text}", file=sys.stderr)
            return
        if statusbar is not None and not fatal:
            statusbar.push(0, "[Googletasks] " + text)
        elif ErrorDialog and not self.dialog_open:
            self.dialog_open = True  # the dialog runs its own loop, where the next job may report again
            try:
                # the primary text is ellipsized by Zim, the secondary one wraps: the message goes there in full
                ErrorDialog(self.window, ("Google Tasks", text)).run()
            finally:
                self.dialog_open = False

    def set_offline(self, offline):
        """ Enter or leave the offline state (see `offline`), shown in the window title. """
        if offline == self.offline:
            return
        self.offline = offline
        logger.info("[Googletasks] %s", "Offline, Google cannot be reached" if offline else "Online again")
        if self.worker:
            on_main(self.worker.set_offline, offline)
            if not offline:
                on_main(self.submit_queued)

    def connected(self):
        """ False if the system has no network at all: a job then skips quietly, instead of asking Google
            and failing (and waiting for the timeout first). The offline state is set then. """
        if on_main(network_available):
            return True
        logger.info("[Googletasks] No network, Google Tasks not asked")
        self.set_offline(True)
        return False

    def _read_service(self, info):
        """ Service for reading. In case of an error, informs user and raises LookupError. """
        try:
            return self.api.get_service(info=info)
        except Exception as e:  # OAuth flow, missing/invalid client secret, network...
            self.error("Cannot connect to Google Tasks", e, fatal=True)
            raise LookupError from e

    def _read_task_list(self, due_min, show_completed=False, service=None, list_id=DEFAULT_LIST, undated=False):
        """ All the tasks of the list due since `due_min`, page by page (the server returns at most 100 at once).
            :param undated: Instead, all the tasks that have no due date. The server never returns them when
                            filtering by the due date, so we read the list without the filter and pick them.
            Tasks assigned to the user from Google Docs or Chat are returned only if `include_assigned` is set.
            In case of an error, informs user and raises LookupError. """
        if not service:
            service = self._read_service("Reading task list")
        due = {} if undated else {"dueMin": due_min,
                                  "dueMax": self.get_time(add_days=1, mode="midnight")}  # for format see #17
        items = []
        page_token = None
        try:
            while True:
                results = service.tasks().list(maxResults=100,
                                               tasklist=list_id,
                                               showCompleted=show_completed,
                                               showAssigned=self.preferences["include_assigned"],
                                               pageToken=page_token,
                                               **due
                                               ).execute(num_retries=RETRIES)
                items.extend(results.get('items', []))
                page_token = results.get('nextPageToken')
                if not page_token:
                    return [item for item in items if not item.get("due")] if undated else items
        except NETWORK_ERRORS as e:
            self.error("Cannot read the task list", e)
            raise LookupError from e

    def _read_chosen_lists(self, due_min, show_completed=False, service=None, undated=False):
        """ [(item, list_id, icon)] from all the chosen lists.
            :param undated: Add the tasks that have no due date as well.
            :return: (items, complete) - complete is False if some of the lists could not be read.
            Raises LookupError if none could be read. """
        if not service:
            service = self._read_service("Reading task lists")
        items = []
        failures = 0
        offline_errors = self.offline_errors
        for title, icon in self.tasklists:
            try:
                list_id = self.list_id(title)
                items.extend((item, list_id, icon)
                             for item in self._read_task_list(due_min, show_completed, service, list_id))
                if undated:
                    items.extend((item, list_id, icon)
                                 for item in self._read_task_list(due_min, show_completed, service, list_id, True))
            except LookupError as e:
                if e.args:  # list_id() failure, the others are reported already
                    self.error("Cannot read the task list", e)
                if offline_errors != self.offline_errors:  # no connection, the other lists would only wait and fail
                    raise LookupError from e
                failures += 1
        if failures == len(self.tasklists):
            raise LookupError
        return items, not failures

    @staticmethod
    def get_task_text(task, include_due=False, list_id=None, icon=TASK_ANCHOR_SYMBOL):
        """ formats task object to zim markup
        :type task: dict, ex: {'id': '...', 'etag': '"..."', 'title': '...',
                               'updated': '2019-07-25T10:11:12.000Z',
                               'status': 'needsAction', 'due': '2018-12-14T00:00:00.000Z'
                               }
        :param include_due: If True, small start date string is included.
        :param list_id: The task list, written to the link so that we know where the task lives.
        :param icon: The link label, distinguishing the task lists on the page.

        A task assigned from Google Docs or Chat or created from an e-mail or a Keep note gets a link there before
        its title, so that it is clear what it belongs to (its title is often just the comment text or the subject).
        Read back by read_task_from_selection.
        """
        s = "[*] " if task.get("completed") else "[ ] "
        # the icons go together, a single space separates them from the title
        meta = ""
        if task.get("id", ""):
            meta += f"[[{task_href(task['id'], list_id, task.get('webViewLink'))}|{icon}]]"
        if "title" not in task:
            logger.error("Task text is missing")
            return False
        for url, source_icon in task.get("_source_links") or GoogletasksController.source_links(task):
            meta += f"[[{url}|{source_icon}{SOURCE_ARROW}]]"
        if meta:
            s += meta + " "
        # we dont want to have the task started with: "[ ] [ ] "
        s += task['title'][4:] if task['title'].startswith("[ ] ") else task['title']
        if include_due and task.get("due"):
            d = GoogletasksController.get_time(mode="date-only", from_string=task['due'])
            s += " _{//>" + d + "//}"
        if task.get("notes"):  # insert other lines
            s += "\n" + task["notes"]
        return s

    @staticmethod
    def source_links(task):
        """ [(URL, icon)] of where the task comes from, see SOURCE_ICONS. """
        links = []
        info = task.get("assignmentInfo") or {}
        if info.get("linkToTask"):
            links.append((info["linkToTask"], SOURCE_ICONS.get(info.get("surfaceType"), "🔗")))
        links.extend((link["link"], SOURCE_ICONS.get(link.get("type"), "🔗"))
                     for link in task.get("links") or () if link.get("link"))
        return links

    @classmethod
    def get_task_id(cls, line_i, buffer):
        """ (list_id, task_id) of the task anchor on the line, (None, None) if there is none.
            list_id is None for the links written before multiple lists were supported. """
        start, end = line_bounds(buffer, line_i)
        # the icon is only the link label (and differs per list), the link itself is what we look for
        for offset in range(start.get_offset(), end.get_offset()):
            # noinspection PyBroadException
            try:
                href = (buffer.get_link_data(buffer.get_iter_at_offset(offset)) or {}).get("href") or ""
            except Exception:
                continue
            parsed = parse_task_href(href)
            if parsed:
                return parsed
        return None, None

    def read_task_from_selection(self, buffer=None):
        if not buffer:
            buffer = self.window.pageview.textview.get_buffer()
        task = {}

        lines = get_dumper("wiki").dump(buffer.get_parsetree(buffer.get_selection_bounds()))
        match = taskAnchorTreeRe.match("".join(lines))
        if match:
            list_id, task_id = parse_task_href(match.group(2))
            task = {"id": task_id,
                    "_list_id": list_id,
                    "title": match.group(4).split("\n", 1)[0],
                    "status": "completed" if (match.group(1) or "").startswith("[*]") else "needsAction"
                    }
        else:
            try:  # a plain Zim task, e.g. from the inbox
                task["title"] = checkboxRe.sub("", lines[0].strip())
                task["title"] = task["title"].removeprefix(INBOX_ICON).lstrip()
            except IndexError:
                task["title"] = ""
        dates = dateMarkupRe.search(task["title"])
        if dates:  # the due date is preferred to the start date, Google Tasks have just one
            dates_ = dict(re.findall(r'([<>]) ?(\d{4}-\d{2}-\d{2})', dates[1]))
            task["due"] = dates_.get("<") or dates_[">"]
            task["title"] = (task["title"][:dates.start()] + task["title"][dates.end():]).strip()
        elif self.preferences["include_start_date"]:
            m = start_date_in_title.match(task["title"])
            if m:
                # ex: 'test 13 _{//>2020-06-03//}' (start date in 'small' markup)
                task["due"] = m[2]  # → "2020-06-03"
                task["title"] = (m[1] + m[4]).replace("_{////}", "").rstrip()  # → "test 13"
        # keep the links out of the title on the server, but put them back to the page if the dialog is cancelled
        task["_source_links"] = [(m[1], m[2]) for m in sourceLinkRe.finditer(task["title"])]
        task["title"] = sourceLinkRe.sub("", task["title"]).strip()
        task["notes"] = "".join(lines[1:])

        task["_markup"] = "".join(lines).rstrip("\n")
        buffer.delete(*buffer.get_selection_bounds())  # cuts the task
        return task

    def fetch(self, force=False, all_history=False):
        """ Get the new tasks and insert them into page
        :type force: Cancels the action if False and cache file have been accessed recently.
        :type all_history: If True, imports all non-completed tasks. `force` is implied
        """
        if all_history:
            force = True
        # independent of the tasks, it is not throttled: the inbox should not wait
        offline_errors = self.offline_errors
        self.import_inbox_calendar()
        if offline_errors != self.offline_errors:  # no connection, the tasks would only fail the same
            return

        # Set the date since that we fetch the tasks
        cache_exists = self.cache.exists()
        if cache_exists:
            self.cache.load()
            # the inbox calendar saves the cache before the very first import, which still takes today's tasks only
            cache_exists = bool(self.cache.last_time())
        if cache_exists:  # recently seen tasks since last import
            if not force:
                max_hours = 3
                now = time()
                last_time = self.cache.last_time()
                if now - last_time < max_hours * 3600 and \
                        datetime.datetime.now().day is datetime.datetime.fromtimestamp(last_time).day:
                    # if checked in last hours and there wasn't midnight (new tasks time) since then
                    return
            due_min = self.get_time(use_date=datetime.datetime.fromtimestamp(self.cache.last_time()),
                                    mode="midnight")
        else:  # load today's task (first run)
            due_min = self.get_time(mode="midnight")

        if all_history:  # all non-completed tasks
            self.cache.items_ids.clear()  # re-import everything
            self.cache.undated_ids.clear()
            due_min = None

        # Do internal fetching of new tasks text
        try:
            items, complete = self._read_chosen_lists(due_min, undated=self.preferences["include_undated"])
        except LookupError:
            return
        if not items:
            self.info('No tasks found.')
            return

        texts = []
        icons = []
        items_ids = set()
        undated_ids = set()
        # The cache knows the tasks of the last response only: one completed on the server drops out of it
        # and, uncompleted there later, would come as a new one – while its line is still on the page.
        on_page = set() if all_history else set(on_main(self.page_tasks))
        for item, list_id, icon in items:
            # the task ID, not the etag, which changes with anything (even the position in the list);
            # `or item["etag"]` keeps the caches of older versions working
            already_imported = item["id"] in self.cache.items_ids or item["etag"] in self.cache.items_ids \
                or item["id"] in self.cache.undated_ids or item["id"] in on_page
            # every task returned, also the past-due ones: the next import (due_min = the midnight of this one)
            # gets them again; the set stays bounded, it is rebuilt from one response each time
            (items_ids if item.get("due") else undated_ids).add(item["id"])
            if already_imported:
                logger.debug('Text already imported {}.'.format(item.get("title")))
                continue
            logger.info("Appending {}.".format(item.get("title")))
            logger.debug(item)
            text = self.get_task_text(item, self.preferences["include_start_date"], list_id, icon)
            if text:
                texts.append(text)
                icons.append(icon)
            else:
                self.error(f"Task {item['id']} has no title, skipped")
        if not complete:
            # The IDs of the list(s) that failed are not in this response, keep them so that their tasks
            # are not imported again. And do not move the time on, the next import has to read them again.
            items_ids |= self.cache.items_ids
            undated_ids |= self.cache.undated_ids
        # A task without a date is remembered until it shows up dated. Had it got a date in the future, it would
        # vanish from both the undated and the dated (only up to tomorrow) response, so we cannot rebuild the set
        # from the response the way we do with items_ids - it would be imported a second time when it falls due.
        self.cache.undated_ids = undated_ids | (self.cache.undated_ids - items_ids)
        self.cache.items_ids = items_ids
        save = self.cache.touch_save if complete else self.cache.save
        # if busy, the cache is not saved, the tasks are imported next time
        self._when_free("tasks", self._insert_tasks, texts, icons, save if texts or cache_exists else None)

    def _when_free(self, what, fn, *args):
        """ Call `fn(*args)` in the main thread once Zim's notebook operation (if any) is over. If the notebook
            stays busy, reports that `what` will be imported at the next sync and returns False. """
        wait_for_notebook(self.notebook)
        try:
            on_main(fn, *args)
        except NotebookOperationOngoing as e:
            self.error(f"Notebook busy, {what} will be imported at the next sync", e)
            return False
        return True

    def _insert_lines(self, texts):
        """ Insert the lines after the first blank line of the page. Returns the page. """
        page = self._get_page()
        if texts:
            self._store_to_page(insert_after_first_blank_line(page.dump("wiki"), "\n".join(texts) + "\n"), page)
        return page

    def _insert_tasks(self, texts, icons, save):
        """ Insert the imported tasks into the page (in the main thread, see on_main), then call `save`
            (the cache, which must not remember them as imported before they are on the page). """
        page = self._insert_lines(texts)
        per_list = ", ".join(f"{icon} {icons.count(icon)}" for icon in dict.fromkeys(icons))
        self.info(f"New tasks: {len(texts)}{f' ({per_list})' if len(self.tasklists) > 1 and texts else ''},"
                  f" page: {page.get_title()}")
        if save:
            save()

    def _insert_inbox(self, texts):
        page = self._insert_lines(texts)
        self.info(f"New tasks from the inbox calendar: {len(texts)}, page: {page.get_title()}")

    def _set_preference(self, name, value):
        """ Set the notebook property and save them – Zim itself writes notebook.zim only from its Properties
            dialog, the inbox calendar would be forgotten at the next start. """
        self.preferences[name] = value
        self.notebook.config.write()

    # --- Inbox calendar: events of a calendar the plugin created are imported as tasks and deleted from it ---

    def import_inbox_calendar(self):
        """ Import the events of the inbox calendar (the `inbox_calendar` preference) as tasks, all of them,
            the future ones too, and delete them from the calendar. As plain Zim tasks (see get_inbox_text),
            or as Google Tasks of the list in `inbox_calendar_tasklist`. Repeated events are left there.
            Does nothing if no calendar is set. Returns the number of events imported (None on error). """
        calendar_id = (self.preferences["inbox_calendar"] or "").strip()
        if not calendar_id:
            return 0
        try:
            calendar = self.api.get_inbox_calendar_service()
            events, token = [], None
            while True:
                response = calendar.events().list(calendarId=calendar_id, pageToken=token,
                                                  maxResults=2500).execute(num_retries=RETRIES)
                events += response.get("items", [])
                token = response.get("nextPageToken")
                if not token:
                    break
        except LookupError as e:
            self.error(str(e))
            return None
        except NETWORK_ERRORS as e:
            self.error(INBOX_CALENDAR_MISSING, e)
            return None
        repeated = [e.get("summary") or e["id"] for e in events if is_repeated_event(e)]
        if repeated:
            self.error(f"Repeated events are left in the inbox calendar, delete them there: {', '.join(repeated)}")
            events = [e for e in events if not is_repeated_event(e)]
        if not events:
            return 0
        tasklist = (self.preferences["inbox_calendar_tasklist"] or "").strip()
        if tasklist:
            texts, done, task_ids, passed = self._inbox_events_to_tasks(events, tasklist)
        else:
            texts = [text for text in (get_inbox_text(*get_event_task(e), start_at_due=True) for e in events) if text]
            done, task_ids, passed = events, [], []
        if texts and not self._when_free("the inbox calendar", self._insert_inbox, texts):
            # the events stay in the calendar, imported next time (their Google Tasks are not made twice,
            # see Cache.inbox_tasks); those whose tasks come with the import of the list go
            self._delete_inbox_events(calendar, calendar_id, passed)
            return None
        if task_ids:  # imported, the import of the task list must not bring them again (see fetch)
            self.cache.load()
            self.cache.items_ids |= set(task_ids)
            for task in self.cache.inbox_tasks.values():
                if task["id"] in task_ids:
                    task["in_page"] = True  # (should its event not be deleted)
            self.cache.save()
        self._delete_inbox_events(calendar, calendar_id, done)
        return len(done)

    def _inbox_events_to_tasks(self, events, tasklist):
        """ Make a Google Task of each event in the task list. Stops at the first failure, the events left
            are imported next time. A task due later than today is not put into the page if the list is imported:
            the import brings it when due.
            Returns (texts of the tasks for the page, events done, IDs of the tasks for the page,
            events done whose tasks come with the import). """
        texts, done, task_ids, passed = [], [], [], []
        self.cache.load()
        ids = {event["id"] for event in events}  # (an event deleted by hand meanwhile is forgotten)
        made = self.cache.inbox_tasks = {k: v for k, v in self.cache.inbox_tasks.items() if k in ids}
        try:
            list_id = self.list_id(tasklist)
            service = self.api.get_service(write_access=True, claim=False)
            imported = self._is_imported_list(list_id)
            today = datetime.date.today().isoformat()
            for event in events:
                title, due, notes = get_event_task(event)
                task = made.get(event["id"])
                if not task:
                    body = {"title": title, **({"notes": notes} if notes else {})}
                    if due:
                        body["due"] = f"{due}T00:00:00.000Z"
                    task = made[event["id"]] = service.tasks().insert(tasklist=list_id, body=body) \
                        .execute(num_retries=RETRIES)
                if imported and due > today:
                    passed.append(event)
                elif not task.get("in_page"):  # with the date, even when the dates are not included, it may be past
                    shown = {**task, "title": task["title"] + (f" _{{//<{due}//}}" if due else "")}
                    texts.append(self.get_task_text(shown, False, list_id, self.list_icon(list_id)))
                    task_ids.append(task["id"])
                done.append(event)
        except LookupError as e:
            self.error("Cannot make Google Tasks of the inbox calendar", e)
        except NETWORK_ERRORS as e:
            self.error("Error in communication while making Google Tasks of the inbox calendar", e)
        self.cache.save()
        return texts, done, task_ids, passed

    def _is_imported_list(self, list_id):
        """ Whether the import of tasks reads the list, i.e. it is a chosen one ('@default' = the default list,
            first in the cache, see refresh_task_lists). """
        default = next(iter(self.cache.lists.values()), DEFAULT_LIST)

        def real(id_):
            return default if id_ == DEFAULT_LIST else id_
        return any(real(self.cache.lists.get(title, title)) == real(list_id) for title, _icon in self.tasklists)

    def _delete_inbox_events(self, calendar, calendar_id, events):
        failed, gone = [], []

        def deleted(event_id, _response, exc):
            if exc and not (isinstance(exc, HttpError) and exc.resp.status in (404, 410)):  # (gone already)
                failed.append(exc)
            else:
                gone.append(event_id)

        try:
            for i in range(0, len(events), INBOX_CALENDAR_BATCH):
                batch = calendar.new_batch_http_request(callback=deleted)
                for event in events[i:i + INBOX_CALENDAR_BATCH]:
                    batch.add(calendar.events().delete(calendarId=calendar_id, eventId=event["id"]),
                              request_id=event["id"])
                batch.execute()
        except NETWORK_ERRORS as e:
            failed.append(e)
        self.cache.load()
        if self.cache.inbox_tasks.keys() & set(gone):
            for event_id in gone:
                self.cache.inbox_tasks.pop(event_id, None)
            self.cache.save()
        if failed:
            self.error(f"Tasks imported from the inbox calendar, but {len(failed)} not deleted from it – delete"
                       " them by hand, else they are imported again", failed[0], fatal=True)

    def create_inbox_calendar(self):
        """ Create the inbox calendar and set it in the preferences. If one is set and accessible already,
            just return it. Returns its ID, None on error. """
        try:
            calendar = self.api.get_inbox_calendar_service(claim=True)
        except Exception as e:  # OAuth flow, missing/invalid client secret, network...
            self.error("Cannot connect to Google Calendar", e, fatal=True)
            return None
        calendar_id = (self.preferences["inbox_calendar"] or "").strip()
        if calendar_id:
            try:
                calendar.calendars().get(calendarId=calendar_id).execute(num_retries=RETRIES)
                return calendar_id
            except NETWORK_ERRORS as e:
                self.info(f"The inbox calendar set is not accessible, creating a new one: {e}")
        try:
            body = {"summary": INBOX_CALENDAR_TITLE, "description": INBOX_CALENDAR_DESCRIPTION}
            calendar_id = calendar.calendars().insert(body=body).execute(num_retries=RETRIES)["id"]
        except (*NETWORK_ERRORS, KeyError) as e:
            self.error("Cannot create the inbox calendar", e, fatal=True)
            return None
        on_main(self._set_preference, "inbox_calendar", calendar_id)
        self.info(f"Inbox calendar created: {calendar_id}")
        return calendar_id

    # --- (end of inbox calendar) ---

    def _store_to_page(self, contents, page):
        """ Store the lines into the page. page.parse() leaves the caret at the page end: on the page being
            displayed it is put back onto its line (see restore_cursor_anchor). """
        operation = ongoing_operation(self.notebook)
        if operation:  # store_page() would be refused after the page had been changed already – and autosaved later
            raise NotebookOperationOngoing(operation.message)
        pageview = anchor = None
        if self.window and self.window.pageview.page and self.window.pageview.page.name == page.name:
            pageview = self.window.pageview
            anchor = get_cursor_anchor(pageview)
        page.parse('wiki', "".join(contents))
        self.notebook.store_page(page)
        if anchor:
            restore_cursor_anchor(pageview, anchor)

    def _get_page(self):
        return self.notebook.get_page(ZimPath(self.preferences["page"])) if self.preferences["page"] \
            else self.notebook.get_home_page()

    def page_tasks(self):
        """ {task_id: (list_id, checkbox markup or None, task text)} of the tasks on the page (in the main thread) """
        tasks = {}
        for line in self._get_page().dump("wiki"):
            _indent, match = task_line(line)
            if match:
                list_id, task_id = parse_task_href(match[2])
                tasks[task_id] = (list_id, match[1], match[4])
        return tasks

    def import_and_sync(self, force=False, all_history=False):
        """ Queue the import (see fetch), then the incremental status sync, also when the import is throttled:
            the sync is cheap. A failing sync leaves the import be, it is a job of its own. After an import
            that failed (or found no connection), the sync is left for the next time: it would only fail again.
            Without network, neither asks Google. """
        before = self.page_tasks()  # see queue_sync
        imported = [True]
        self.submit_queued()  # first: an update of a task sent after the import could be imported back as it was

        def job():
            if not self.connected():
                imported[0] = False
                return
            failed, self.failed = self.failed, False
            offline_errors = self.offline_errors
            try:
                self.fetch(force=force, all_history=all_history)
            finally:
                imported[0] = not self.failed and offline_errors == self.offline_errors
                self.failed = self.failed or failed

        self.background(job, "import")
        self.background(lambda: imported[0] and self.sync_bullets_from_server(before), "sync")

    def queue_sync(self, full=False):
        """ Queue the status sync. The checkboxes are taken now (in the main thread): a tick from now on
            goes to the server after the sync, which must not undo it. """
        before = self.page_tasks()
        self.background(lambda: self.sync_bullets_from_server(before, full), "sync")

    def sync_bullets_from_server(self, before, full=False):
        """ Un/check the tasks on the page according to their status on the server.

        Incremental: only the tasks updated since the last sync (`Cache.last_synced`, minus SYNC_OVERLAP),
        a couple of requests per list whatever the page size. Full (also when there was no sync yet):
        every task on the page, see _read_statuses. The cursor moves on only if all was read and the page written.
        :param before: page_tasks() taken when the sync was queued; a checkbox changed since is left as is
        :return: True if done completely
        """
        if not self.connected():
            return False
        self.cache.load()
        full = full or not self.cache.last_synced
        cursor = time()  # taken before asking: what changes meanwhile is asked for again next time
        try:
            service = self.api.get_service(info=f"Syncing tasks status{' (full)' if full else ''}")
        except Exception as e:  # OAuth flow, missing/invalid client secret, network...
            self.error("Cannot connect to Google Tasks", e)
            return False
        if full:
            statuses, complete = self._read_statuses(service, before)
        else:
            statuses, complete = self._read_updated(service, before, self.cache.last_synced - SYNC_OVERLAP)
        if statuses and not self._when_free("tasks status", self._set_bullets, statuses, before):
            return False
        if complete:
            self.cache.load()
            self.cache.last_synced = cursor
            self.cache.save()
        return complete

    def _read_updated(self, service, before, since):
        """ {task_id: completed} of the page tasks updated on the server since the timestamp. Every list the page
            refers to is asked, not only the chosen ones: the page keeps the tasks of a list unchosen later.
            A list gone from the server is skipped, its tasks cannot change any more.
            :return: (statuses, complete) - complete is False if a list could not be read """
        updated_min = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        statuses = {}
        try:
            list_ids = {list_id or self.primary_list_id for list_id, _box, _text in before.values()}
        except LookupError as e:
            self.error("Cannot sync tasks status", e)
            return statuses, False
        complete = True
        for list_id in list_ids:
            page_token = None
            try:
                while True:
                    # showHidden: the tasks completed in Google's own apps are hidden, missing otherwise;
                    # showAssigned: the page may hold assigned ones whatever include_assigned is now
                    results = service.tasks().list(tasklist=list_id, updatedMin=updated_min, showCompleted=True,
                                                   showHidden=True, showAssigned=True, maxResults=100,
                                                   pageToken=page_token).execute(num_retries=RETRIES)
                    statuses.update((task["id"], task.get("status") == "completed")
                                    for task in results.get("items", []) if task.get("id") in before)
                    page_token = results.get("nextPageToken")
                    if not page_token:
                        break
            except NETWORK_ERRORS as e:
                if isinstance(e, HttpError) and e.resp.status in (404, 410):  # deleted, must not block the cursor
                    logger.warning("[Googletasks] Task list %s not on the server any more: %s", list_id, e)
                    continue
                offline_errors = self.offline_errors
                self.error("Cannot sync tasks status", e)
                complete = False
                if offline_errors != self.offline_errors:  # no connection, the other lists would fail the same
                    break
        return statuses, complete

    def _read_statuses(self, service, before):
        """ {task_id: completed} of all the tasks on the page, asked for in batches (TASKS_BATCH per request).
            A task the server does not know (deleted, a bad ID) is reported and left out.
            :return: (statuses, complete) - complete is False if some task could not be asked for """
        statuses, unknown, failed = {}, [], []

        def got(task_id, response, exc):
            if exc is None:
                statuses[task_id] = response.get("status") == "completed"
            elif isinstance(exc, HttpError) and exc.resp.status in (400, 404, 410):
                logger.warning("Task %s not found on the server: %s", task_id, exc)
                unknown.append(before[task_id][2])
            else:
                failed.append(exc)

        try:
            ids = [(task_id, list_id or self.primary_list_id) for task_id, (list_id, _box, _text) in before.items()]
            for i in range(0, len(ids), TASKS_BATCH):
                batch = service.new_batch_http_request(callback=got)
                for task_id, list_id in ids[i:i + TASKS_BATCH]:
                    batch.add(service.tasks().get(tasklist=list_id, task=task_id), request_id=task_id)
                batch.execute()
        except (LookupError, *NETWORK_ERRORS) as e:  # LookupError: unknown primary list
            failed.append(e)
        if unknown:
            self.info(f"Cannot identify {len(unknown)} tasks: " + ", ".join(unknown))
        if failed:
            self.error("Cannot look up task status", failed[0])
        return statuses, not failed

    def _set_bullets(self, statuses, before):
        """ Un/check the tasks on the page by {task_id: completed} (missing or None = unknown, left as is).
            The page is read again, it may have changed while the server was asked. A checkbox that differs
            from `before` (see page_tasks) has been un/ticked by the user meanwhile: the server status is older
            and the tick is sent after the sync, so it is left as is. So is a task not on the page before.
            The page is stored only if a line changed. Returns whether it was. """
        page = self._get_page()
        contents = []
        changed = False
        for line in page.dump("wiki"):
            indent, match = task_line(line)
            if match:
                _list_id, task_id = parse_task_href(match[2])
                completed = statuses.get(task_id)
                if completed is not None and task_id in before and before[task_id][1] == match[1]:
                    # "[.] " (a dot may be "*", "x", " ") replaced by "[*] " or "[ ] ", the line end kept
                    rest = line[len(indent) + (len(match[1]) if match[1] else 0):]
                    new = indent + ("[*] " if completed else "[ ] ") + rest
                    changed |= new != line
                    line = new
            contents.append(line)
        if changed:
            self._store_to_page(contents, page)
        return changed

    def refresh_task_lists(self):
        self.cache.load()
        service = self.api.get_service(info="Refreshing task lists")
        try:
            results = service.tasklists().list().execute(num_retries=RETRIES)
            default_id = service.tasklists().get(tasklist=DEFAULT_LIST).execute(num_retries=RETRIES)["id"]
        except NETWORK_ERRORS as e:
            self.error("Cannot refresh task lists", e)
            return False
        items = results.get('items', [])
        if not items:
            self.info('No task lists found.')
            return False

        # the default list first, chosen_lists() relies on that to put a title to '@default';
        # replaced at once, not cleared and refilled: the menu may be reading it from the main thread
        self.cache.lists = {tasklist["title"]: tasklist["id"]
                            for tasklist in sorted(items, key=lambda tl: tl["id"] != default_id)}
        self.info(f'{len(items)} task lists discovered you can choose in the menu.')
        self.cache.save()
        return True


class Cache:

    def __init__(self, path: Path):
        self._path = path
        self._mtime = None
        "mtime of the cache file as we last read it, so that we notice another process rewriting it"
        self.items_ids = set()
        """ IDs of the tasks returned by the last import, so that they are not imported twice.
            If user changes to another taks list, imports and changes back, items_ids are lost. """
        self.undated_ids = set()
        "IDs of the imported tasks without a due date, kept until they get one (see fetch)"
        self.lists = {}
        "{title: id}"
        self.icons = {}
        "{title: icon} of every list ever chosen, kept when the list is unchosen"
        self.inbox_tasks = {}
        """ {event ID: Google Task} made of an inbox calendar event not deleted yet, so that it is not made twice
            when the deleting fails or the notebook is busy (the events are kept then). `in_page` is set in the task
            once it is in the page. """
        self.last_fetched = 0
        "get initial datetime"
        self.last_synced = 0
        "when the last status sync started that read everything (0 = never), the cursor of the incremental one"

    def load(self):
        """ (Re)read the cache file whenever it changed on disk since we last looked: the headless command
            (cron) writes it from another process. An old jsonpickle file is migrated, a corrupt one yields
            an empty cache. """
        if self.exists() and os.path.getmtime(self._path) != self._mtime:
            mtime = os.path.getmtime(self._path)
            try:
                data, migrated = self.parse(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:  # ValueError: json errors, bad encoding
                logger.warning("Cannot read cache %s, starting with an empty one: %s", self._path, e)
                data, migrated = None, False
            data = data or {"items_ids": set(), "undated_ids": set(), "lists": {}, "icons": {}, "inbox_tasks": {},
                            "last_fetched": 0, "last_synced": 0}
            self.__dict__.update(data)
            self._mtime = mtime
            if migrated:
                self.save()
        return self

    @staticmethod
    def parse(text):
        """ Cache file content -> ({items_ids, lists, last_fetched, ...}, migrated) or (None, False) if unusable.

        Current format: {"version": 1, "items_ids": [...], "undated_ids": [...], "lists": {...}, "icons": {...},
         "inbox_tasks": {...}, "last_fetched": float, "last_synced": float}. (`undated_ids`, `icons`, `inbox_tasks`
         and `last_synced` were added later, a file without them is fine.)
        Old format (no "version") was written by jsonpickle: the set of IDs is wrapped as {"py/set": [...]},
        the timestamp may be called `date_at`.
        """
        raw = json.loads(text)
        if not isinstance(raw, dict):
            return None, False
        version = raw.get("version")
        migrated = version is None
        if migrated and not {"items_ids", "lists", "last_fetched", "date_at"} & raw.keys():
            return None, False
        if version is not None and version != CACHE_SCHEMA_VERSION:
            return None, False  # written by some future version, we do not know what it means
        ids = raw.get("items_ids", [])
        if isinstance(ids, dict):  # jsonpickle set
            ids = ids.get("py/set", [])
        lists = raw.get("lists", {})
        icons = raw.get("icons", {})
        if not isinstance(icons, dict):
            icons = {}
        inbox_tasks = raw.get("inbox_tasks", {})
        if not isinstance(inbox_tasks, dict):
            inbox_tasks = {}
        undated = raw.get("undated_ids", [])
        if not isinstance(undated, list):
            undated = []
        last_fetched = raw.get("last_fetched", raw.get("date_at", 0))
        last_synced = raw.get("last_synced", 0)
        if not isinstance(last_synced, (int, float)) or isinstance(last_synced, bool):
            last_synced = 0
        if not isinstance(ids, list) or not isinstance(lists, dict) or \
                not isinstance(last_fetched, (int, float)) or isinstance(last_fetched, bool):
            return None, False
        return {"items_ids": {i for i in ids if isinstance(i, str)},
                "undated_ids": {i for i in undated if isinstance(i, str)},
                "lists": {k: v for k, v in lists.items() if isinstance(k, str) and isinstance(v, str)},
                "icons": {k: v for k, v in icons.items() if isinstance(k, str) and isinstance(v, str)},
                "inbox_tasks": {k: v for k, v in inbox_tasks.items() if isinstance(v, dict)
                                and isinstance(v.get("id"), str) and isinstance(v.get("title"), str)},
                "last_fetched": last_fetched, "last_synced": last_synced}, migrated

    def save(self):
        data = {"version": CACHE_SCHEMA_VERSION,
                "items_ids": sorted(self.items_ids),
                "undated_ids": sorted(self.undated_ids),
                "lists": self.lists,
                "icons": self.icons,
                "inbox_tasks": self.inbox_tasks,
                "last_fetched": self.last_fetched,
                "last_synced": self.last_synced}
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(self._path)  # atomic, so that a concurrent reader never sees half a file
        self._mtime = os.path.getmtime(self._path)

    def exists(self):
        return os.path.isfile(self._path)

    def touch_save(self):
        self.last_fetched = datetime.datetime.now().timestamp()
        self.save()

    def last_time(self):
        return self.last_fetched


class PendingTasks:
    """ Journal of the tasks from the dialog that are not on the server yet: {key: entry}, entry =
        {"page": page name, "text": wiki markup to put back there, "task": the task to submit, "error": why not sent}.
        Synced to disk (fsync) on every change. Its own small file, not the Cache: it is written from the main thread
        while the worker may hold the cache loaded.

        Cut: a task cut from a page (send_as_task) is journaled at once, without "task". Until the dialog is answered
        it lives in memory only, while Zim autosaves the page without it – a power cut would lose it. An entry left
        so by a process gone is put back to its page at startup (GoogletasksController.restore_pending_tasks).

        Queued: confirmed in the dialog, the entry gets "task" and the text of the task as edited. It waits until
        Google can be reached (GoogletasksController.submit_queued), across restarts too; the user expecting to be
        offline for long puts it back to its page (Tools / Google Tasks / Queued tasks). """

    lock = threading.Lock()
    active = set()
    "keys of the dialogs running in this process, not to be restored"
    busy = set()
    "keys being sent or put back right now (see claim)"

    def __init__(self, path: Path):
        self._path = path

    def _read(self):
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            logger.warning("Cannot read pending tasks %s: %s", self._path, e)
            return {}
        return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("page"), str)
                and isinstance(v.get("text"), str) and isinstance(v.get("task", {}), dict)} \
            if isinstance(data, dict) else {}

    def _write(self, data):
        tmp = self._path.with_name(self._path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=1, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self._path)
        try:  # the rename itself survives a power cut once the directory is synced
            fd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    def _change(self, key, change):
        """ Apply change(entry) to the entry, if it is still there. """
        with self.lock:
            data = self._read()
            if key in data:
                change(data[key])
                self._write(data)

    def add(self, page_name, text):
        """ Journal the `text` cut from the page, return its key (active in this process). """
        key = f"{time():.6f}-{os.getpid()}-{threading.get_ident()}"
        with self.lock:
            data = self._read()
            data[key] = {"page": page_name, "text": text}
            self._write(data)
            self.active.add(key)
        return key

    def queue(self, key, page_name, text, task):
        """ The dialog is confirmed: the task waits to be sent, `text` is put back to the page if it is not. """
        with self.lock:
            data = self._read()
            data[key] = {"page": page_name, "text": text,
                         "task": {k: v for k, v in task.items() if k not in ("_pending", "_markup")}}
            self._write(data)
            self.active.discard(key)

    def set_error(self, key, error):
        """ Note why the queued task was not sent (shown in the Queued tasks dialog). """
        self._change(key, lambda entry: entry.update(error=error))

    def unqueue(self, key, error):
        """ The task cannot be sent, but could not be put back either: to be put back, not sent. """
        self._change(key, lambda entry: (entry.pop("task", None), entry.update(error=error)))

    def remove(self, key):
        """ The task is safe (back in a page on disk, or on the server). """
        if not key:
            return
        with self.lock:
            data = self._read()
            if data.pop(key, None) is not None:
                self._write(data)
            self.active.discard(key)

    def claim(self, key):
        """ Take the entry for sending or putting back. False if it is gone or taken already (by another thread):
            a task put back while it is being sent would end up both in the page and on the server. """
        with self.lock:
            if key in self.busy or key not in self._read():
                return False
            self.busy.add(key)
            return True

    def release(self, key):
        with self.lock:
            self.busy.discard(key)

    def left(self):
        """ {key: entry} of the tasks cut by a process gone (a crash, a power cut), not queued """
        return {k: v for k, v in self.waiting().items() if "task" not in v}

    def queued(self):
        """ {key: entry} of the tasks waiting to be sent, the oldest first """
        return {k: v for k, v in self.waiting().items() if "task" in v}

    def waiting(self):
        """ {key: entry} of all but the tasks in a dialog of this process, the oldest first """
        with self.lock:
            return {k: v for k, v in sorted(self._read().items()) if k not in self.active}


# initial check
if not os.path.isfile(CLIENT_SECRET_FILE):
    quit(f"{GoogletasksPlugin.plugin_info['name']}: client secret file not found: {CLIENT_SECRET_FILE}")
