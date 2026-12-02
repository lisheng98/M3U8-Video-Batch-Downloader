#!/usr/bin/env python3
"""Localhost web UI for parallel yt-dlp downloads."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SUPPORTED_OUTPUT_FORMATS = ("mp4", "mp3", "mkv", "webm", "mov", "original")
AUDIO_OUTPUT_FORMATS = {"mp3"}
AUDIO_SUFFIXES = frozenset(f".{fmt}" for fmt in AUDIO_OUTPUT_FORMATS)
DEFAULT_OUTPUT_FORMAT = "mp4"
NORMALIZED_EXTENSIONS = {"mp4", "mkv", "webm", "mov", "avi", "flv", "m4v", "mp3"}
DOWNLOAD_PROGRESS_RE = re.compile(
    r"^\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+(~)?\s*([0-9.]+)\s*([A-Za-z]+))?"
)
COOKIES_BROWSER_CANDIDATES = ("chrome", "brave", "edge", "firefox", "safari")
COOKIES_RETRY_RE = re.compile(
    r"sign in to confirm"
    r"|sign in if you've been granted"
    r"|use --cookies"
    r"|--cookies-from-browser"
    r"|login required"
    r"|members-only content"
    r"|account cookies are no longer valid"
    r"|could not (?:find|copy|read).{0,40}cookie"
    r"|failed to decrypt",
    re.IGNORECASE,
)

# An edge/CDN refusal (Cloudflare et al). Distinct from COOKIES_RETRY_RE: the site
# never says "use --cookies", it just slams the door, so the cookie escalation
# below has to be triggered on the bare status code instead.
BLOCKED_RE = re.compile(
    r"HTTP Error 40[13]"
    r"|HTTPError 40[13]"
    r"|attention required"
    r"|just a moment"
    r"|cf-browser-verification"
    r"|cloudflare",
    re.IGNORECASE,
)

# Signs that yt-dlp itself is too old for YouTube's current player. YouTube changes
# its player every few weeks, and an outdated yt-dlp shows up as a 403 partway through
# the stream or a failed "n challenge" -- not as anything cookies or a VPN can fix.
STALE_YTDLP_RE = re.compile(
    r"yt-dlp version .{0,30}is older than"
    r"|n challenge solving failed"
    r"|error solving n challenge"
    r"|the page needs to be reloaded",
    re.IGNORECASE,
)
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url.strip()).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def ytdlp_update_command() -> str:
    found = shutil.which("yt-dlp")
    path = os.path.realpath(found) if found else ""
    if "/Cellar/" in path or "/homebrew/" in path:
        return "brew upgrade yt-dlp"
    if "site-packages" in path or "/Python/" in path or "/python" in path:
        return 'python3 -m pip install -U "yt-dlp[default]"'
    return "yt-dlp -U"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_name(raw_name: str) -> str:
    name = raw_name.strip()
    suffix = Path(name).suffix.lower().lstrip(".")
    if suffix in NORMALIZED_EXTENSIONS:
        name = name[: -(len(suffix) + 1)]
    return name.strip()


def normalize_output_format(raw_format: str | None) -> str:
    value = str(raw_format or "").strip().lower()
    if not value:
        return DEFAULT_OUTPUT_FORMAT
    if value not in SUPPORTED_OUTPUT_FORMATS:
        allowed = ", ".join(SUPPORTED_OUTPUT_FORMATS)
        raise ValueError(f"Invalid output format '{value}'. Allowed: {allowed}.")
    return value


def parse_download_progress(line: str) -> tuple[float, str] | None:
    match = DOWNLOAD_PROGRESS_RE.search(line.strip())
    if match is None:
        return None
    value = max(0.0, min(100.0, float(match.group(1))))
    label = f"{value:.1f}".rstrip("0").rstrip(".") + "%"
    size_prefix = match.group(2) or ""
    size_value = match.group(3)
    size_unit = match.group(4)
    if size_value and size_unit:
        label = f"{label} · {size_prefix}{size_value} {size_unit}"
    return value, label


def _cookie_browser_profile_paths() -> dict[str, list[Path]]:
    home = Path.home()
    if sys.platform == "darwin":
        app_support = home / "Library" / "Application Support"
        return {
            "chrome": [app_support / "Google" / "Chrome"],
            "brave": [app_support / "BraveSoftware" / "Brave-Browser"],
            "edge": [app_support / "Microsoft Edge"],
            "firefox": [app_support / "Firefox" / "Profiles"],
            "safari": [
                home / "Library" / "Cookies" / "Cookies.binarycookies",
                home / "Library" / "Containers" / "com.apple.Safari" / "Data" / "Library" / "Cookies" / "Cookies.binarycookies",
            ],
        }
    if sys.platform.startswith("win"):
        local_app_data = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        roaming_app_data = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        return {
            "chrome": [local_app_data / "Google" / "Chrome" / "User Data"],
            "brave": [local_app_data / "BraveSoftware" / "Brave-Browser" / "User Data"],
            "edge": [local_app_data / "Microsoft" / "Edge" / "User Data"],
            "firefox": [roaming_app_data / "Mozilla" / "Firefox" / "Profiles"],
        }
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
    return {
        "chrome": [config_home / "google-chrome"],
        "brave": [config_home / "BraveSoftware" / "Brave-Browser"],
        "edge": [config_home / "microsoft-edge"],
        "firefox": [home / ".mozilla" / "firefox"],
    }


def detect_cookie_browsers() -> list[str]:
    profile_paths = _cookie_browser_profile_paths()
    return [
        browser
        for browser in COOKIES_BROWSER_CANDIDATES
        if any(path.exists() for path in profile_paths.get(browser, []))
    ]


@dataclass
class Task:
    id: str
    url: str
    name: str
    output_format: str = DEFAULT_OUTPUT_FORMAT
    status: str = "Queued"
    progress: float = 0.0
    progress_text: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    @property
    def is_audio(self) -> bool:
        return self.output_format in AUDIO_OUTPUT_FORMATS

    @property
    def log_label(self) -> str:
        # A video and an audio task may share a name, so audio lines carry the extension
        # to keep the two logs apart.
        return f"{self.name}.{self.output_format}" if self.is_audio else self.name

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "name": self.name,
            "output_format": self.output_format,
            "log_label": self.log_label,
            "status": self.status,
            "progress": self.progress,
            "progress_text": self.progress_text,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class DownloadManager:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tasks: dict[str, Task] = {}
        self.task_order: list[str] = []
        self.logs: list[dict] = []
        self.log_seq = 0
        self.running = False

        self.threads: dict[str, threading.Thread] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.active_run: set[str] = set()
        self.cancel_requested: set[str] = set()
        self.remove_after_finish: set[str] = set()

    def _remove_task_from_queue_locked(self, task_id: str) -> None:
        self.tasks.pop(task_id, None)
        self.task_order = [queued_id for queued_id in self.task_order if queued_id != task_id]

    def _matching_output_files(self, output_dir: Path, name: str) -> set[Path]:
        literal_name = glob.escape(name)
        return {path for path in output_dir.glob(f"{literal_name}.*") if path.is_file()}

    def _find_conflicting_task_locked(
        self, name: str, output_format: str, *, ignore_task_id: str | None = None
    ) -> Task | None:
        # One video and one audio task may share a name: they end up as NAME.mp4 and NAME.mp3.
        wanted = name.casefold()
        wanted_audio = output_format in AUDIO_OUTPUT_FORMATS
        for existing_id in self.task_order:
            if existing_id == ignore_task_id:
                continue
            task = self.tasks.get(existing_id)
            if task is not None and task.name.casefold() == wanted and task.is_audio == wanted_audio:
                return task
        return None

    @staticmethod
    def _conflict_message(output_format: str) -> str:
        kind = "An audio" if output_format in AUDIO_OUTPUT_FORMATS else "A video"
        return f"{kind} task with this name is already in the queue."

    def _publish_staged_audio(self, label: str, work_dir: Path, final_path: Path) -> None:
        staged = work_dir / final_path.name
        if staged.is_file():
            os.replace(staged, final_path)
            self.log(f"[{label}] Saved {final_path}\n")
        elif not final_path.is_file():
            raise RuntimeError(f"yt-dlp finished but produced no {final_path.suffix} file.")
        shutil.rmtree(work_dir, ignore_errors=True)

    def _cleanup_cancelled_outputs(
        self,
        output_dir: Path,
        name: str,
        label: str,
        existing_files: set[Path],
        *,
        keep_suffixes: frozenset[str] = frozenset(),
    ) -> list[str]:
        removed: list[str] = []
        for path in sorted(self._matching_output_files(output_dir, name)):
            if path in existing_files or path.suffix.lower() in keep_suffixes:
                continue
            try:
                path.unlink()
                removed.append(path.name)
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.log(f"[{label}] Failed to remove partial file {path.name}: {exc}\n")
        return removed

    def _queue_task_locked(self, task_id: str, output_dir: Path, output_format: str) -> bool:
        task = self.tasks.get(task_id)
        if task is None or task.status not in {"Queued", "Failed", "Cancelled"}:
            return False
        task.status = "Running"
        task.progress = 0.0
        task.progress_text = "0%"
        task.updated_at = utc_now_iso()
        self.cancel_requested.discard(task_id)
        self.remove_after_finish.discard(task_id)
        self.active_run.add(task_id)
        self.running = True
        thread = threading.Thread(target=self._run_one, args=(task_id, output_dir, output_format), daemon=True)
        self.threads[task_id] = thread
        thread.start()
        return True

    def _cancel_task_locked(self, task_id: str, *, remove_after_finish: bool = False) -> bool:
        task = self.tasks.get(task_id)
        if task is None or task.status != "Running":
            return False

        self.cancel_requested.add(task_id)
        if remove_after_finish:
            self.remove_after_finish.add(task_id)

        proc = self.processes.get(task_id)
        if proc is not None and proc.poll() is None:
            proc.terminate()
        self._log_locked(f"[{task.log_label}] Stop requested.\n")
        return True

    def _log_locked(self, text: str) -> None:
        self.log_seq += 1
        self.logs.append({"seq": self.log_seq, "text": text})
        if len(self.logs) > 6000:
            self.logs = self.logs[-6000:]

    def log(self, text: str) -> None:
        with self.lock:
            self._log_locked(text)

    def list_tasks(self) -> list[dict]:
        with self.lock:
            return [self.tasks[task_id].to_json() for task_id in self.task_order if task_id in self.tasks]

    def get_state(self) -> dict:
        with self.lock:
            running = self.running
        return {
            "tasks": self.list_tasks(),
            "running": running,
            "yt_dlp_found": shutil.which("yt-dlp") is not None,
            "default_output_dir": DEFAULT_OUTPUT_DIR,
            "output_formats": list(SUPPORTED_OUTPUT_FORMATS),
            "default_output_format": DEFAULT_OUTPUT_FORMAT,
        }

    def logs_since(self, since_seq: int) -> dict:
        with self.lock:
            rows = [row for row in self.logs if row["seq"] > since_seq]
            return {"rows": rows, "last_seq": self.log_seq}

    def add_task(self, url: str, name: str, output_format: str | None = None) -> dict:
        url = url.strip()
        name = normalize_name(name)
        if not url or not name:
            raise ValueError("Link and video name are required.")
        chosen_format = normalize_output_format(output_format)

        task_id = uuid.uuid4().hex[:10]
        task = Task(id=task_id, url=url, name=name, output_format=chosen_format)
        with self.lock:
            if self._find_conflicting_task_locked(name, chosen_format) is not None:
                raise ValueError(self._conflict_message(chosen_format))
            self.tasks[task_id] = task
            self.task_order.append(task_id)
        return task.to_json()

    def edit_task(self, task_id: str, url: str, name: str, output_format: str | None = None) -> dict:
        url = url.strip()
        name = normalize_name(name)
        if not url or not name:
            raise ValueError("Link and video name are required.")
        # None keeps the task's current format, so older clients that omit it can still edit.
        chosen_format = normalize_output_format(output_format) if output_format is not None else None

        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError("Task not found.")
            if task.status == "Running":
                raise RuntimeError("Cannot edit a running task.")
            next_format = chosen_format or task.output_format
            if self._find_conflicting_task_locked(name, next_format, ignore_task_id=task_id) is not None:
                raise ValueError(self._conflict_message(next_format))
            task.url = url
            task.name = name
            task.output_format = next_format
            task.status = "Queued"
            task.progress = 0.0
            task.progress_text = ""
            task.updated_at = utc_now_iso()
            return task.to_json()

    def remove_tasks(self, task_ids: list[str]) -> int:
        removed_ids: set[str] = set()
        with self.lock:
            for task_id in task_ids:
                task = self.tasks.get(task_id)
                if task is None:
                    continue

                removed_ids.add(task_id)
                if task.status == "Running":
                    self._cancel_task_locked(task_id, remove_after_finish=True)
                    continue
                self._remove_task_from_queue_locked(task_id)

            if removed_ids:
                self._maybe_finish_run_locked()

        return len(removed_ids)

    def clear_finished(self) -> int:
        done = {"Completed", "Failed", "Cancelled"}
        with self.lock:
            removable = [task_id for task_id in self.task_order if self.tasks.get(task_id) and self.tasks[task_id].status in done]
            for task_id in removable:
                self._remove_task_from_queue_locked(task_id)
            return len(removable)

    def clear_logs(self) -> None:
        with self.lock:
            self.logs = []
            self.log_seq = 0

    def start_downloads(self, output_dir: str) -> int:
        if shutil.which("yt-dlp") is None:
            raise RuntimeError("yt-dlp not found. Install it first (example: brew install yt-dlp).")

        out_dir = Path(output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            pending = [
                task_id
                for task_id in self.task_order
                if task_id in self.tasks and self.tasks[task_id].status in {"Queued", "Failed", "Cancelled"}
            ]
            if not pending:
                self._log_locked("No queued downloads found.\n")
                return 0

            format_counts: dict[str, int] = {}
            for task_id in pending:
                fmt = self.tasks[task_id].output_format
                format_counts[fmt] = format_counts.get(fmt, 0) + 1
            breakdown = ", ".join(f"{count} {fmt}" for fmt, count in format_counts.items())
            self._log_locked(f"Starting {len(pending)} download(s): {breakdown}.\n")

            started = 0
            for task_id in pending:
                if self._queue_task_locked(task_id, out_dir, self.tasks[task_id].output_format):
                    started += 1

            return started

    def start_task(self, task_id: str, output_dir: str) -> dict:
        if shutil.which("yt-dlp") is None:
            raise RuntimeError("yt-dlp not found. Install it first (example: brew install yt-dlp).")

        out_dir = Path(output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError("Task not found.")
            if task.status not in {"Queued", "Failed", "Cancelled"}:
                raise RuntimeError("Task is already running.")

            if not self._queue_task_locked(task_id, out_dir, task.output_format):
                raise RuntimeError("Task could not be started.")
            self._log_locked(f"[{task.log_label}] Queued to start, output format: {task.output_format}.\n")
            return task.to_json()

    def stop_task(self, task_id: str) -> dict:
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                raise KeyError("Task not found.")
            if not self._cancel_task_locked(task_id):
                raise RuntimeError("Task is not running.")
            return task.to_json()

    def _run_attempt(self, task_id: str, label: str, cmd: list[str]) -> tuple[int, bool, bool, bool]:
        cmd_text = " ".join(shlex.quote(part) for part in cmd)
        self.log(f"\n[{label}] {cmd_text}\n")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        with self.lock:
            self.processes[task_id] = proc
            should_cancel = task_id in self.cancel_requested

        if should_cancel and proc.poll() is None:
            proc.terminate()

        needs_cookies = False
        blocked = False
        stale = False
        assert proc.stdout is not None
        last_progress_line: str | None = None
        for line in proc.stdout:
            clean = line.rstrip("\r\n")
            if COOKIES_RETRY_RE.search(clean):
                needs_cookies = True
            if BLOCKED_RE.search(clean):
                blocked = True
            if STALE_YTDLP_RE.search(clean):
                stale = True
            if clean.startswith("[download]"):
                if clean == last_progress_line:
                    continue
                last_progress_line = clean
                progress = parse_download_progress(clean)
                if progress is not None:
                    progress_value, progress_text = progress
                    with self.lock:
                        progress_task = self.tasks.get(task_id)
                        if progress_task is not None:
                            progress_task.progress = progress_value
                            progress_task.progress_text = progress_text
            else:
                last_progress_line = None
            self.log(f"[{label}] {clean}\n")

        return proc.wait(), needs_cookies, blocked, stale

    def _run_one(self, task_id: str, output_dir: Path, output_format: str) -> None:
        final_status = "Failed"

        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                self.cancel_requested.discard(task_id)
                self.remove_after_finish.discard(task_id)
                self.threads.pop(task_id, None)
                self.active_run.discard(task_id)
                self._maybe_finish_run_locked()
                return
            if task_id in self.cancel_requested:
                final_status = "Cancelled"
                task.status = final_status
                task.progress_text = ""
                task.updated_at = utc_now_iso()
                should_remove_after_finish = task_id in self.remove_after_finish
                self.cancel_requested.discard(task_id)
                self.remove_after_finish.discard(task_id)
                if should_remove_after_finish:
                    self._remove_task_from_queue_locked(task_id)
                self.threads.pop(task_id, None)
                self.active_run.discard(task_id)
                self._maybe_finish_run_locked()
                return
            url = task.url
            name = task.name
            label = task.log_label

        work_dir = output_dir
        final_audio: Path | None = None
        if output_format in AUDIO_OUTPUT_FORMATS:
            # To extract audio, yt-dlp first fetches the source as NAME.<ext>. In the shared
            # folder it would take a same-named NAME.mp4 as that source and delete it after
            # extracting, so audio is staged in a private folder and only NAME.mp3 is moved out.
            work_dir = output_dir / f".{name}.{output_format}.partial"
            final_audio = output_dir / f"{name}.{output_format}"
        existing_output_files = self._matching_output_files(work_dir, name)
        output_template = str(work_dir / f"{name}.%(ext)s")
        cmd = [
            "yt-dlp",
            url,
            "-o",
            output_template,
            "--extractor-args",
            "generic:impersonate=chrome",
        ]
        if output_format in AUDIO_OUTPUT_FORMATS:
            cmd.extend(["-x", "--audio-format", output_format, "--audio-quality", "0"])
        elif output_format != "original":
            cmd.extend(["--merge-output-format", output_format, "--remux-video", output_format])

        try:
            if final_audio is not None and final_audio.exists():
                self.log(f"[{label}] {final_audio.name} is already in the output folder; not downloading it again.\n")
                code, needs_cookies, blocked, stale = 0, False, False, False
            else:
                code, needs_cookies, blocked, stale = self._run_attempt(task_id, label, cmd)

            # On YouTube a bare 403 is not a CDN wall: it is YouTube rejecting requests
            # from a yt-dlp that no longer matches its player. Cookies do not help (with
            # an old yt-dlp they make it worse) and the VPN/bookmarklet advice below is
            # for other sites, so skip the escalation and say what actually fixes it.
            # A sign-in prompt still gets the cookie retry: that is what fixes it.
            youtube = is_youtube_url(url)
            youtube_stale = youtube and code != 0 and (blocked or stale) and not needs_cookies

            # A bare 403 carries no "use --cookies" hint, so the escalation below has
            # to be triggered on the status code. But it is a long shot -- it only pays
            # off if the browser holds a clearance cookie from a challenge already
            # passed on this same IP -- and reading a cookie jar costs a keychain
            # prompt. So try exactly one browser, not every browser on the machine.
            cookies_are_a_long_shot = code != 0 and blocked and not needs_cookies and not youtube
            if cookies_are_a_long_shot:
                self.log(
                    f"[{label}] The site's CDN refused the request (403) before reading the link. "
                    "That is an edge/IP-level block, not a bad link. "
                    "Trying your browser's session cookies once, in case it holds a clearance cookie.\n"
                )
                needs_cookies = True

            if code != 0 and needs_cookies:
                browsers = detect_cookie_browsers()
                if not browsers:
                    self.log(
                        f"[{label}] This link requires sign-in cookies, but no supported browser profile was found "
                        "(Chrome, Brave, Edge, Firefox, Safari). Sign in to the site in one of those browsers, then retry.\n"
                    )
                attempted: list[str] = []
                for browser in browsers:
                    with self.lock:
                        if task_id in self.cancel_requested or task_id not in self.tasks:
                            break
                        retry_task = self.tasks[task_id]
                        retry_task.progress = 0.0
                        retry_task.progress_text = f"Retrying with {browser.capitalize()} cookies"
                        retry_task.updated_at = utc_now_iso()
                    keychain_hint = (
                        " (macOS may ask for keychain access - click Allow)"
                        if sys.platform == "darwin" and browser in {"chrome", "brave", "edge"}
                        else ""
                    )
                    self.log(
                        f"[{label}] The site asks for sign-in cookies. "
                        f"Retrying with cookies from {browser.capitalize()}{keychain_hint}.\n"
                    )
                    attempted.append(browser)
                    code, needs_cookies, blocked, retry_stale = self._run_attempt(
                        task_id, label, cmd + ["--cookies-from-browser", browser]
                    )
                    stale = stale or retry_stale
                    if code == 0 or not needs_cookies or cookies_are_a_long_shot:
                        break
                youtube_stale = youtube and code != 0 and (blocked or stale)
                if code != 0 and needs_cookies and attempted:
                    tried = ", ".join(browser.capitalize() for browser in attempted)
                    if blocked and not youtube:
                        self.log(
                            f"[{label}] Still refused by the CDN after trying cookies from: {tried}. "
                            "A clearance cookie is tied to the IP that earned it, so it only helps if "
                            "this machine is on the same connection as the browser. What actually works: "
                            "turn the VPN on, then re-grab a fresh link with the Grab .m3u8 bookmarklet "
                            "in that same browser (see grab-m3u8-bookmarklet.md).\n"
                        )
                    else:
                        self.log(
                            f"[{label}] Still blocked after trying cookies from: {tried}. "
                            "Make sure you are signed in to the site in one of those browsers.\n"
                        )

            with self.lock:
                was_cancelled = task_id in self.cancel_requested
            if youtube_stale and not was_cancelled:
                self.log(
                    f"[{label}] YouTube refused the download. On YouTube that almost always means "
                    "yt-dlp is out of date: YouTube changes its player every few weeks and an older "
                    "yt-dlp gets cut off (HTTP 403) or fails the \"n challenge\". Cookies, a VPN or "
                    f"the bookmarklet will not fix it. Update with:  {ytdlp_update_command()}  "
                    "then start this task again; it resumes from the partial file.\n"
                )
            final_status = "Cancelled" if was_cancelled else ("Completed" if code == 0 else "Failed")
            if final_status == "Completed" and final_audio is not None:
                self._publish_staged_audio(label, work_dir, final_audio)
        except Exception as exc:  # pragma: no cover - defensive
            self.log(f"[{label}] Error: {exc}\n")
            with self.lock:
                was_cancelled = task_id in self.cancel_requested
            final_status = "Cancelled" if was_cancelled else "Failed"
        finally:
            removed_files: list[str] = []
            should_remove_after_finish = False
            with self.lock:
                self.processes.pop(task_id, None)
                self.threads.pop(task_id, None)
                self.cancel_requested.discard(task_id)
                should_remove_after_finish = task_id in self.remove_after_finish
                self.remove_after_finish.discard(task_id)
                task = self.tasks.get(task_id)
                if task is not None:
                    task.status = final_status
                    if final_status == "Completed":
                        task.progress = 100.0
                        task.progress_text = "100%"
                    elif final_status != "Running":
                        task.progress_text = ""
                    task.updated_at = utc_now_iso()
                self.active_run.discard(task_id)

            if final_status == "Cancelled":
                removed_files = self._cleanup_cancelled_outputs(
                    work_dir,
                    name,
                    label,
                    existing_output_files,
                    # A same-named audio task may have finished NAME.mp3 here in the meantime.
                    keep_suffixes=frozenset() if final_audio else AUDIO_SUFFIXES,
                )
                if final_audio is not None:
                    try:
                        work_dir.rmdir()
                    except OSError:
                        pass

            with self.lock:
                task = self.tasks.get(task_id)
                if removed_files:
                    self._log_locked(f"[{label}] Removed partial files after interruption: {', '.join(removed_files)}\n")
                if task is not None:
                    if final_status == "Completed":
                        self._log_locked(f"[{task.log_label}] Removed from queue after success.\n")
                        self._remove_task_from_queue_locked(task_id)
                    elif final_status == "Cancelled" and should_remove_after_finish:
                        self._remove_task_from_queue_locked(task_id)
                self._maybe_finish_run_locked()

    def _maybe_finish_run_locked(self) -> None:
        if self.running and not self.active_run:
            self.running = False
            self._log_locked("\nAll downloads finished.\n")

    def stop_all(self) -> int:
        with self.lock:
            target_ids = list(self.active_run)
            stopped = 0
            for task_id in target_ids:
                if self._cancel_task_locked(task_id):
                    stopped += 1
            return stopped


MANAGER = DownloadManager()
BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
DEFAULT_OUTPUT_DIR = str(Path.home() / "Downloads")


class AppHandler(BaseHTTPRequestHandler):
    server_version = "m3u8-video-web/1.0"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, text: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _serve_file(self, filename: str, content_type: str) -> None:
        path = WEB_DIR / filename
        if not path.exists():
            self._send_text("Not found", HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            self._serve_file("index.html", "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/app.js":
            self._serve_file("app.js", "application/javascript; charset=utf-8")
            return
        if path == "/styles.css":
            self._serve_file("styles.css", "text/css; charset=utf-8")
            return
        if path == "/api/state":
            self._send_json(MANAGER.get_state())
            return
        if path == "/api/logs":
            query = parse_qs(parsed.query)
            try:
                since = int(query.get("since", ["0"])[0])
            except (TypeError, ValueError):
                since = 0
            self._send_json(MANAGER.logs_since(since))
            return
        self._send_text("Not found", HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            payload = self._read_json()
            if path == "/api/tasks":
                task = MANAGER.add_task(payload.get("url", ""), payload.get("name", ""), payload.get("output_format"))
                self._send_json({"task": task}, HTTPStatus.CREATED)
                return
            if path.startswith("/api/tasks/") and path.endswith("/start"):
                task_id = path.removeprefix("/api/tasks/").removesuffix("/start").strip("/")
                output_dir = str(payload.get("output_dir", "")).strip() or DEFAULT_OUTPUT_DIR
                task = MANAGER.start_task(task_id, output_dir=output_dir)
                self._send_json({"task": task})
                return
            if path.startswith("/api/tasks/") and path.endswith("/stop"):
                task_id = path.removeprefix("/api/tasks/").removesuffix("/stop").strip("/")
                task = MANAGER.stop_task(task_id)
                self._send_json({"task": task})
                return
            if path == "/api/remove":
                ids = payload.get("ids", [])
                if not isinstance(ids, list):
                    raise ValueError("ids must be a list.")
                removed = MANAGER.remove_tasks([str(task_id) for task_id in ids])
                self._send_json({"removed": removed})
                return
            if path == "/api/clear-finished":
                removed = MANAGER.clear_finished()
                self._send_json({"removed": removed})
                return
            if path in {"/api/logs/clear", "/api/clear-logs"}:
                MANAGER.clear_logs()
                self._send_json({"ok": True})
                return
            if path == "/api/start":
                output_dir = str(payload.get("output_dir", "")).strip() or DEFAULT_OUTPUT_DIR
                count = MANAGER.start_downloads(output_dir=output_dir)
                self._send_json({"started": count})
                return
            if path == "/api/stop-all":
                removed = MANAGER.stop_all()
                self._send_json({"stopped": removed})
                return
            self._send_text("Not found", HTTPStatus.NOT_FOUND)
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON body."}, HTTPStatus.BAD_REQUEST)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except Exception as exc:  # pragma: no cover - defensive
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:  # noqa: N802 - stdlib method name
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/tasks/"):
            self._send_text("Not found", HTTPStatus.NOT_FOUND)
            return

        task_id = path.rsplit("/", 1)[-1]
        try:
            payload = self._read_json()
            task = MANAGER.edit_task(
                task_id, payload.get("url", ""), payload.get("name", ""), payload.get("output_format")
            )
            self._send_json({"task": task})
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON body."}, HTTPStatus.BAD_REQUEST)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
        except Exception as exc:  # pragma: no cover - defensive
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run localhost yt-dlp web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", default=8765, type=int, help="Port to bind (default: 8765)")
    parser.add_argument("--open-browser", action="store_true", help="Open the browser automatically")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), AppHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"Server running at {url}")
    if args.open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
