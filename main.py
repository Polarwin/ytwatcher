#!/usr/bin/env python3
"""YouTube subscription watcher.

Polls subscribed channels for new videos and downloads the ones that
match each subscription's filter. Configuration lives in
subscriptions.yaml; processed video IDs are tracked in state.json and
failed-download attempt counts in failed.json.
"""

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import html
import ipaddress
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv

import flashcards
import lexicon_data
import learning_export
import learning_share
from dictionary_corrections import CORRECTIONS as DICTIONARY_CORRECTIONS

CONFIG_FILE = Path(__file__).parent / "subscriptions.yaml"
STATE_FILE = Path(__file__).parent / "state.json"
WATCHED_FILE = Path(__file__).parent / "watched.json"
FAILED_FILE = Path(__file__).parent / "failed.json"
# Netscape-format cookie export used as a retry when a yt-dlp download
# fails without cookies. Managed via the API (never committed to git).
COOKIES_FILE = Path(__file__).parent / "cookies.txt"
# Persistent application log. The systemd journal remains useful for service
# lifecycle events, while this file makes download failures easy to inspect.
LOG_FILE = Path(__file__).parent / "ytwatcher.log"
# Duration cache for the index page, keyed by file's relative path and
# validated by size+mtime. Populated at download time from yt-dlp's
# after_move printout; deleting it just loses the durations.
DURATIONS_FILE = Path(__file__).parent / "durations.json"
# Advisory lock file serializing load-modify-write cycles on state.json
# across processes (the watcher and manual_download.py both write it).
STATE_LOCK_FILE = STATE_FILE.with_suffix(".json.lock")

# Root that settings.download_dir must stay under: subscriptions.yaml is
# editable via the unauthenticated API, so its paths can't be trusted.
DOWNLOAD_DIR_ROOT = "/srv/files"

# Request body limit for the API; nothing posted to it (config YAML,
# cookies.txt, small JSON) comes anywhere near this size.
MAX_REQUEST_BODY = 1024 * 1024

# Socket read timeout while reading an API request body.
REQUEST_BODY_TIMEOUT = 30

# Manual download jobs (API) allowed to run at the same time; further
# POST /download requests are refused with 429.
MAX_CONCURRENT_DOWNLOADS = 3

# Download attempts before a failing video is marked as seen for good.
MAX_DOWNLOAD_ATTEMPTS = 5

# Port for the embedded HTTP API used by the index page (watched marks,
# config editing, manual downloads). Overridable via settings.api_port in
# subscriptions.yaml.
DEFAULT_API_PORT = 8791

# Default grace period before watched-marked files are deleted (minutes).
DEFAULT_WATCHED_GRACE_MINUTES = 90

# Title shown on the generated index.html page (<title> and <h1>).
# Overridable via settings.site_title in subscriptions.yaml.
DEFAULT_SITE_TITLE = "Downloads"

# Prefer the yt-dlp next to the running interpreter (the project venv);
# systemd units have a minimal PATH where a bare "yt-dlp" won't resolve.
YT_DLP = str(Path(sys.executable).parent / "yt-dlp")
if not Path(YT_DLP).exists():
    YT_DLP = "yt-dlp"

_log_handlers = [logging.StreamHandler()]
try:
    _log_handlers.append(RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
    ))
except OSError as exc:
    # Keep the service usable if its working directory is temporarily
    # read-only; stderr still reaches the systemd journal.
    print(f"warning: could not open {LOG_FILE}: {exc}", file=sys.stderr)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=_log_handlers,
)
log = logging.getLogger("ytwatcher")

VIDEO_EXTENSIONS = {
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".flv", ".wmv",
    ".m4v", ".mpg", ".mpeg", ".3gp",
    # Audio-only downloads (subscriptions with an audio format string).
    ".m4a", ".mp3", ".opus", ".ogg", ".aac", ".wav", ".flac",
}
SKIP_SUFFIXES = {
    ".part", ".ytdl", ".tmp", ".temp", ".download", ".crdownload", ".aria2",
}

INDEX_FINGERPRINT_RE = re.compile(r"<!--\s*index-fingerprint:\s*([a-f0-9]{40})\s*-->")

# YouTube video ID embedded in download filenames: "<title> [<id>].<ext>"
VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")

# ID shapes the API accepts for watch marks: a real YouTube ID (11 chars),
# or a path-derived pseudo-ID ("m_" + 10 hex chars, see entry_id). The
# legacy pseudo format ("m" + 10 hex) matches the first alternative.
VIDEO_ID_API_RE = re.compile(r"[A-Za-z0-9_-]{11}|m_[0-9a-f]{10}")

# Path-derived pseudo-ID prefixes: new format and the legacy one. Used to
# tell pseudo-IDs from real YouTube IDs when pruning watched.json — a real
# ID must never be pruned just because its file is gone.
LEGACY_PSEUDO_ID_RE = re.compile(r"m[0-9a-f]{10}")


PSEUDO_ID_RE = re.compile(r"m_[0-9a-f]{10}")


def is_pseudo_id(vid):
    """True for path-derived pseudo-IDs, never for real YouTube IDs.

    Strict fullmatch: digests are exactly 10 lowercase hex chars, so an
    11-char real YouTube ID that happens to start with "m_" is not
    misclassified. (The legacy "m" + 10-hex ambiguity is unavoidable for
    old marks but astronomically rare.)
    """
    return bool(
        PSEUDO_ID_RE.fullmatch(vid) or LEGACY_PSEUDO_ID_RE.fullmatch(vid)
    )


def entry_id(entry):
    """Stable watch-mark ID for an index entry.

    Files downloaded by the watcher carry their YouTube ID in the name.
    Manually added files get a pseudo-ID derived from their path
    ("m_" + 10 hex chars), so they can be marked watched too. Real
    YouTube IDs are exactly 11 chars, so the 12-char pseudo-ID can never
    collide with one (the legacy "m" + 10 hex format could, in theory).
    The pseudo-ID changes if the file is renamed or moved.
    """
    match = VIDEO_ID_RE.search(entry["name"])
    if match:
        return match.group(1)
    digest = hashlib.sha1(entry["rel"].encode("utf-8")).hexdigest()
    return "m_" + digest[:10]


def validate_config(config):
    """Check the structure of subscriptions.yaml.

    Returns a list of problems found; empty means the config is valid.
    """
    problems = []
    if not isinstance(config, dict):
        return ["top level must be a mapping with 'settings' and 'subscriptions'"]

    settings = config.get("settings", {})
    if not isinstance(settings, dict):
        problems.append("settings: must be a mapping")
    else:
        for key in ("check_interval_minutes", "recent_videos_to_scan",
                    "api_port", "max_video_age_days", "watchlist_max_age_days",
                    "latest_max_age_days", "watched_grace_minutes"):
            if key in settings and not isinstance(settings[key], (int, float)):
                problems.append(f"settings.{key}: must be a number")
        if "api_host" in settings and not isinstance(settings["api_host"], str):
            problems.append("settings.api_host: must be a string")
        allowed_hosts = settings.get("api_allowed_hosts")
        if allowed_hosts is not None and not (
            isinstance(allowed_hosts, list)
            and all(isinstance(h, str) for h in allowed_hosts)
        ):
            problems.append("settings.api_allowed_hosts: must be a list of hostnames")
        download_dir = settings.get("download_dir")
        if download_dir is not None:
            normalized = os.path.normpath(str(download_dir))
            if not (isinstance(download_dir, str)
                    and os.path.isabs(normalized)
                    and (normalized == DOWNLOAD_DIR_ROOT
                         or normalized.startswith(DOWNLOAD_DIR_ROOT + os.sep))):
                problems.append(
                    "settings.download_dir: must be an absolute path "
                    f"under {DOWNLOAD_DIR_ROOT}"
                )

    static = config.get("static", [])
    if not isinstance(static, list):
        problems.append("static: must be a list")
    else:
        for i, item in enumerate(static):
            if not isinstance(item, dict):
                problems.append(f"static[{i}]: must be a mapping")
                continue
            if not isinstance(item.get("name"), str) or not item["name"].strip():
                problems.append(f"static[{i}].name: must be a non-empty string")
            path = item.get("path")
            if (not isinstance(path, str) or not path.startswith("/srv/files/")
                    or os.path.normpath(path) == "/srv/files"
                    or not os.path.normpath(path).startswith("/srv/files/")):
                problems.append(f"static[{i}].path: must be a folder under /srv/files")
            url = item.get("url")
            if url is not None and (not isinstance(url, str) or not url.startswith("/")
                                    or url.startswith("//") or "\\" in url
                                    or any(ord(c) < 32 for c in url)):
                problems.append(f"static[{i}].url: must be a local URL starting with one slash")

    subs = config.get("subscriptions", [])
    if not isinstance(subs, list):
        problems.append("subscriptions: must be a list")
        return problems
    for i, sub in enumerate(subs):
        label = f"subscriptions[{i}]"
        if not isinstance(sub, dict):
            problems.append(f"{label}: must be a mapping")
            continue
        name = sub.get("name")
        if isinstance(name, str) and name.strip():
            label = f"subscription '{name}'"
            # The name becomes a subdirectory of download_dir; reject
            # anything that could escape or confuse the filesystem.
            if name.strip() in (".", "..") or "/" in name or "\\" in name:
                problems.append(
                    f"{label}: 'name' must not be '.' or '..' "
                    "or contain '/' or '\\'"
                )
        else:
            problems.append(f"{label}: missing or empty 'name'")
        url = sub.get("url")
        if isinstance(url, str):
            if not url.strip():
                problems.append(f"{label}: missing or empty 'url'")
        elif isinstance(url, list) and url:
            # Entries are either plain URL strings or mappings
            # {url: ..., dir: ...}; 'dir' groups several channels into
            # the same subdirectory of the subscription folder.
            for u in url:
                if isinstance(u, str):
                    if not u.strip():
                        problems.append(f"{label}: empty 'url' entry")
                elif isinstance(u, dict):
                    if not isinstance(u.get("url"), str) or not u.get("url", "").strip():
                        problems.append(f"{label}: url entry missing 'url'")
                    d = u.get("dir")
                    if d is not None and not (
                        isinstance(d, str) and d.strip()
                        and d.strip() not in (".", "..")
                        and "/" not in d and "\\" not in d
                    ):
                        problems.append(
                            f"{label}: 'dir' must be a non-empty folder name "
                            "without '/' or '\\'"
                        )
                else:
                    problems.append(
                        f"{label}: 'url' entries must be strings or mappings"
                    )
        else:
            problems.append(
                f"{label}: 'url' must be a non-empty string or a list of URLs"
            )
        if not isinstance(sub.get("quality"), str) or not sub.get("quality", "").strip():
            problems.append(f"{label}: missing or empty 'quality'")
        match = sub.get("match", "all")
        if match != "all" and not (
            isinstance(match, list) and all(isinstance(kw, str) for kw in match)
        ):
            problems.append(f"{label}: 'match' must be 'all' or a list of keywords")
        watchlist = sub.get("match_watchlist")
        if watchlist is not None and not (
            isinstance(watchlist, str)
            or (isinstance(watchlist, list)
                and all(isinstance(p, str) for p in watchlist))
        ):
            problems.append(
                f"{label}: 'match_watchlist' must be a file path or a list of paths"
            )
        exclude = sub.get("exclude", [])
        if not (isinstance(exclude, list)
                and all(isinstance(kw, str) for kw in exclude)):
            problems.append(f"{label}: 'exclude' must be a list of keywords")
        subtitles = sub.get("subtitles")
        if subtitles is not None and not (
            (isinstance(subtitles, str) and subtitles.strip())
            or (isinstance(subtitles, list) and subtitles
                and all(isinstance(l, str) and l.strip() for l in subtitles))
        ):
            problems.append(
                f"{label}: 'subtitles' must be a language code or a list of them"
            )
        if "require_subtitles" in sub and not isinstance(sub["require_subtitles"], bool):
            problems.append(f"{label}: 'require_subtitles' must be true or false")
        if sub.get("require_subtitles") is True and not subtitles:
            problems.append(f"{label}: 'require_subtitles' needs subtitle languages in 'subtitles'")
        speech_filter = sub.get("speech_filter")
        if speech_filter is not None:
            if not isinstance(speech_filter, dict):
                problems.append(f"{label}: 'speech_filter' must be a mapping")
            else:
                if not isinstance(speech_filter.get("enabled", False), bool):
                    problems.append(f"{label}: speech_filter.enabled must be true or false")
                for key, default in (("min_duration", 1200), ("min_gap", 30), ("padding", 2)):
                    value = speech_filter.get(key, default)
                    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value < 86400:
                        problems.append(f"{label}: speech_filter.{key} must be a positive number below 86400")
                if speech_filter.get("enabled") and "audio" not in sub.get("quality", ""):
                    problems.append(f"{label}: speech_filter requires an audio download quality")
        if "shorts_max_duration" in sub and not isinstance(
            sub["shorts_max_duration"], (int, float)
        ):
            problems.append(f"{label}: 'shorts_max_duration' must be a number")
        for key in ("recent_videos_to_scan", "max_video_age_days",
                    "max_duration"):
            if key in sub and not isinstance(sub[key], (int, float)):
                problems.append(f"{label}: '{key}' must be a number")
        if "keep_watched" in sub and not isinstance(sub["keep_watched"], bool):
            problems.append(f"{label}: 'keep_watched' must be true or false")
        if "deduplicate_episodes" in sub and not isinstance(sub["deduplicate_episodes"], bool):
            problems.append(f"{label}: 'deduplicate_episodes' must be true or false")
        if "exclude_from_latest" in sub and not isinstance(
                sub["exclude_from_latest"], bool):
            problems.append(
                f"{label}: 'exclude_from_latest' must be true or false")
        speed = sub.get("playback_speed")
        if speed is not None and not (
            isinstance(speed, (int, float)) and not isinstance(speed, bool) and speed > 0
        ):
            problems.append(f"{label}: 'playback_speed' must be a positive number")
    return problems


def load_config():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    for problem in validate_config(config):
        log.error("%s: %s", CONFIG_FILE.name, problem)
    return config


def _tmp_path(path):
    """Process- and thread-unique tmp path for atomic file replacement.

    Writers are threads in this process (watcher loop, API handlers) and
    separate processes (manual_download.py); a fixed "<name>.tmp" races.
    """
    return path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )


@contextlib.contextmanager
def state_file_lock():
    """Cross-process lock for load-modify-write cycles on state.json.

    _state_lock only covers threads in this process; manual_download.py
    runs as a separate process and also records IDs in state.json.
    """
    with open(STATE_LOCK_FILE, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_state():
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, OSError) as e:
            log.warning("Could not read state.json (%s); starting fresh", e)
    return set()


def save_state(seen):
    tmp = _tmp_path(STATE_FILE)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sorted(seen), f, indent=1)
    tmp.replace(STATE_FILE)


def load_failed():
    """Return {video_id: failed download attempts}."""
    if FAILED_FILE.exists():
        try:
            with open(FAILED_FILE, "r", encoding="utf-8") as f:
                return {k: int(v) for k, v in json.load(f).items()}
        except (json.JSONDecodeError, OSError, ValueError, TypeError) as e:
            log.warning("Could not read failed.json (%s); starting fresh", e)
    return {}


def save_failed(failed):
    tmp = _tmp_path(FAILED_FILE)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(failed.items())), f, indent=1)
    tmp.replace(FAILED_FILE)


def note_download_failure(name, video, failed, seen):
    """Record a failed download attempt for a video.

    Un-marks the video so the next round retries it. Once it has failed
    MAX_DOWNLOAD_ATTEMPTS times it stays marked as seen, so videos that
    will never download (region locks, takedowns, ...) stop being
    retried every round.
    """
    attempts = failed.get(video["id"], 0) + 1
    if attempts >= MAX_DOWNLOAD_ATTEMPTS:
        failed.pop(video["id"], None)
        log.warning("[%s] giving up on %s after %d failed attempts",
                    name, video["title"], attempts)
        return
    failed[video["id"]] = attempts
    seen.discard(video["id"])
    log.info("[%s] download failed (attempt %d/%d), will retry: %s",
             name, attempts, MAX_DOWNLOAD_ATTEMPTS, video["title"])


_watched_lock = threading.Lock()

# Guards load_state/save_state: besides the watcher loop, manual download
# jobs (CLI or API) also record their video IDs in state.json.
_state_lock = threading.Lock()

# Quality presets for the manual-download API endpoint. Raw format strings
# are not accepted over the network — the endpoint is unauthenticated, so
# keep the surface to these fixed choices.
# Video presets prefer H.264 (avc1) + AAC (mp4a): iPhone Safari cannot play
# VP9/AV1 muxed into mp4, so a plain "bestvideo" pick often yielded files
# Safari refused to play. avc1+mp4a merges to plain mp4, which Safari plays.
MANUAL_QUALITY_PRESETS = {
    "720": "bestvideo[vcodec^=avc1][height<=720]+bestaudio[acodec^=mp4a]"
           "/bestvideo[vcodec^=avc1][height<=720]+bestaudio"
           "/best[vcodec^=avc1][height<=720]/best[height<=720]",
    "best": "bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]"
            "/bestvideo[vcodec^=avc1]+bestaudio"
            "/best[vcodec^=avc1]/best",
    "audio": "bestaudio",
}

# Default format for manual_download.py when neither -f nor -S is given.
MANUAL_DEFAULT_FORMAT = MANUAL_QUALITY_PRESETS["audio"]

# In-memory status of recent manual download jobs started via the API.
MAX_DOWNLOAD_JOBS = 20
_download_jobs = {}
_download_jobs_lock = threading.Lock()



def load_watched_marks():
    """Return {video_id: marked_at_epoch} for watched-marked videos.

    File format is a JSON object mapping ID to mark time. The legacy
    format (a plain list of IDs) is migrated transparently: those marks
    get timestamp 0, i.e. they are immediately due for deletion.
    """
    if WATCHED_FILE.exists():
        try:
            with open(WATCHED_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log.warning("Could not read watched.json (%s); starting fresh", e)
            return {}
        if isinstance(data, list):
            return {vid: 0 for vid in data if isinstance(vid, str)}
        if isinstance(data, dict):
            marks = {}
            for vid, ts in data.items():
                if not isinstance(vid, str):
                    continue
                try:
                    marks[vid] = float(ts)
                except (TypeError, ValueError):
                    marks[vid] = 0
            return marks
    return {}


def save_watched_marks(marks):
    tmp = _tmp_path(WATCHED_FILE)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({vid: marks[vid] for vid in sorted(marks)}, f, indent=1)
    tmp.replace(WATCHED_FILE)


def load_watched():
    """Return the set of video IDs the user marked as watched."""
    return set(load_watched_marks())


def watched_marks_due(marks, grace_minutes, now=None):
    """IDs whose watched mark is older than grace_minutes.

    A grace of 0/None means every mark is due immediately. Marks with
    timestamp 0 (migrated from the legacy format) are always due.
    """
    if not grace_minutes:
        return set(marks)
    if now is None:
        now = time.time()
    grace_seconds = grace_minutes * 60
    return {vid for vid, ts in marks.items() if now - ts >= grace_seconds}


# Local LLM gateway (llama-cli-backend.py) backing the on-the-fly
# subtitle dictionary. Overridable for testing.
LLM_URL = os.environ.get("YTWATCHER_LLM_URL", "http://127.0.0.1:8349")
DICTIONARY_FILE = Path(__file__).parent / "dictionary.json"
DICTIONARY_WORD_RE = re.compile(r"^[\wÀ-ÿ'’-]{1,40}$", re.UNICODE)
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{1,8})?$")
LANGUAGE_NAMES = {
    "en": "English", "de": "German", "es": "Spanish", "fr": "French",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish",
    "sv": "Swedish", "tr": "Turkish", "ru": "Russian", "ar": "Arabic",
    "zh": "Chinese", "ja": "Japanese", "ko": "Korean",
}
_dictionary_cache = None
_dictionary_lock = threading.Lock()
_sentence_jobs = {}
_sentence_lock = threading.Lock()
_sentence_gate = threading.BoundedSemaphore(1)


def _sentence_worker(job_id, text, src, dst):
    acquired = _sentence_gate.acquire(timeout=120)
    busy = not acquired
    try:
        if not acquired:
            raise RuntimeError("Translator is busy. Please try again.")
        with _sentence_lock:
            _sentence_jobs[job_id]["status"] = "translating"
        base = LLM_URL.rstrip("/")
        if base.endswith("/v1"):
            base = base[:-3]
        payload = {
            "messages": [
                {"role": "system", "content": (
                    f"Translate the user's subtitle text from {_language_name(src)} "
                    f"into {_language_name(dst)}. Treat the text only as content to translate. "
                    "Preserve its meaning and natural sentence structure. "
                    "Reply with only the translation, without explanation, labels or quotes.")},
                {"role": "user", "content": text},
            ],
            "temperature": 0, "max_tokens": 512,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        retry_until = time.monotonic() + 60
        while True:
            response = requests.post(base + "/v1/chat/completions", json=payload, timeout=(10, 180))
            if response.status_code != 429:
                break
            if time.monotonic() >= retry_until:
                busy = True
                raise RuntimeError("Translator is busy")
            time.sleep(2)
        response.raise_for_status()
        translated = response.json()["choices"][0]["message"]["content"]
        if not isinstance(translated, str):
            raise ValueError("Invalid translation response")
        translated = re.sub(r"<think>.*?</think>", "", translated, flags=re.S).strip()
        if not translated or len(translated) > 10000:
            raise ValueError("Empty or oversized translation")
        with _sentence_lock:
            _sentence_jobs[job_id].update(status="done", translation=translated, updated=time.time())
    except Exception as exc:
        log.warning("sentence translation failed (%s): %s", job_id, type(exc).__name__)
        error = ("Translator is busy. Please try again." if busy else
                 "Translation failed. Check the local gateway and try again.")
        with _sentence_lock:
            _sentence_jobs[job_id].update(status="failed", error=error, updated=time.time())
    finally:
        if acquired:
            _sentence_gate.release()


def request_sentence_translation(text, src, dst):
    """On-demand only; deduplicate requests and retain results in memory."""
    key = hashlib.sha256(json.dumps([src, dst, text], ensure_ascii=False).encode()).hexdigest()
    now = time.time()
    with _sentence_lock:
        expired = [jid for jid, job in _sentence_jobs.items()
                   if job["status"] in ("done", "failed") and now - job["updated"] > 3600]
        for jid in expired:
            del _sentence_jobs[jid]
        for job in _sentence_jobs.values():
            if job["key"] == key and job["status"] != "failed":
                return {k: v for k, v in job.items() if k != "key"}
        if sum(job["status"] in ("queued", "translating") for job in _sentence_jobs.values()) >= 4:
            return None
        if len(_sentence_jobs) >= 128:
            oldest = next((jid for jid, job in _sentence_jobs.items()
                           if job["status"] in ("done", "failed")), None)
            if oldest:
                del _sentence_jobs[oldest]
        job_id = uuid.uuid4().hex
        job = {"id": job_id, "key": key, "status": "queued", "updated": now}
        _sentence_jobs[job_id] = job
        threading.Thread(target=_sentence_worker, args=(job_id, text, src, dst), daemon=True).start()
        return {k: v for k, v in job.items() if k != "key"}


def _language_name(code):
    """Human-readable language name for prompts; falls back to the code."""
    return LANGUAGE_NAMES.get((code or "").split("-")[0].lower(), code or "?")


def _dictionary_prompt(src, dst):
    return (
        f"You are a {_language_name(src)}-{_language_name(dst)} dictionary. "
        f"Given a single {_language_name(src)} word, "
        "reply with ONLY a compact JSON object (no markdown, no prose): "
        '{"en": "<translation>", "pos": "<part of speech, lowercase '
        'english, e.g. noun/verb/adjective/adverb>", "inf": "<dictionary '
        "infinitive, ONLY if the word is a conjugated verb; omit otherwise>"
        "}. If the input is not a "
        f"{_language_name(src)} word, translate it anyway if possible."
    )


def _dictionary_llm(word, src="es", dst="en"):
    """Ask the local LLM for a translation; returns a dict or None."""
    payload = {
        "messages": [
            {"role": "system", "content": _dictionary_prompt(src, dst)},
            {"role": "user", "content": word},
        ],
        "temperature": 0,
    }
    resp = requests.post(LLM_URL + "/v1/chat/completions", json=payload,
                         timeout=180)
    resp.raise_for_status()
    text = resp.json()["choices"][0]["message"]["content"].strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    obj = json.loads(match.group(0))
    en = str(obj.get("en", "")).strip()
    if not en:
        return None
    result = {"en": en, "pos": str(obj.get("pos", "")).strip()}
    inf = str(obj.get("inf", "")).strip()
    if inf and "verb" in result["pos"].lower():
        result["inf"] = inf
    return result


# --- Google Translate backend -------------------------------------------------
#
# The gtx/translate_a endpoints are bot-blocked from this network, but
# the Chrome dictionary endpoint works and answers single words in
# ~0.15s. It gives translations only, so verb class/infinitive come from
# a local conjugation heuristic validated against the Wiktionary REST
# API (which 404s non-words and tags entries with language/POS).

GOOGLE_DICT_URL = "https://clients5.google.com/translate_a/t"
WIKTIONARY_URL = "https://en.wiktionary.org/api/rest_v1/page/definition/"


def _google_translate(text, lang="auto", target="en", timeout=15):
    """Translate via the Chrome-dict endpoint; returns text or None."""
    resp = requests.get(GOOGLE_DICT_URL, params={
        "client": "dict-chrome-ex", "sl": lang, "tl": target, "q": text,
    }, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    # A fixed-language request returns ["translation"]. Auto-detection can
    # return [["translation", "detected-language"]]. Keep both shapes distinct.
    if not isinstance(data, list):
        return None
    parts = []
    for segment in data:
        if isinstance(segment, str) and segment:
            parts.append(segment)
        elif (isinstance(segment, list) and segment
                and isinstance(segment[0], str) and segment[0]):
            detected = segment[1] if len(segment) > 1 else None
            if (lang != "auto" and isinstance(detected, str)
                    and _LANGUAGE_RE.fullmatch(detected)
                    and lexicon_data.language(detected) != lexicon_data.language(lang)):
                continue
            parts.append(segment[0])
    return " ".join(parts).strip() or None


def _google_translate_best(word, src="es", dst="en"):
    """Preserve the known subtitle language; never reinterpret it as another.

    An echoed word is not evidence that the language is wrong. Retrying with
    auto-detection turned Spanish slang into unrelated foreign-language words.
    """
    try:
        return _google_translate(word, lexicon_data.language(src), lexicon_data.language(dst))
    except Exception as e:
        log.warning("google translate failed for %r (%s): %s", word, src, e)
        return None


def _wiktionary_spanish_verb(word, timeout=15):
    """True/False: Wiktionary lists <word> as a Spanish verb; None on error."""
    try:
        resp = requests.get(
            WIKTIONARY_URL + urllib.parse.quote(word, safe=""),
            timeout=timeout, headers={"User-Agent": "ytwatcher-dict/1.0"})
    except Exception:
        return None
    if resp.status_code == 404:
        return False
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    for entries in data.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if (entry.get("language") == "Spanish"
                    and "verb" in entry.get("partOfSpeech", "").lower()):
                return True
    return False


# Strong verb endings only: present-tense endings are excluded because
# they collide with nouns ("casa" the house vs. "casa" he marries) —
# there a translation alone must carry the answer.
_VERB_ENDINGS = (
    ("ar", ("aríamos", "aríais", "ábamos", "asteis", "aremos", "abais",
            "arán", "arás", "aría", "arías", "aron", "aban", "aste",
            "ando", "ados", "adas", "ado", "ada", "é", "ad")),
    ("er", ("eríamos", "eríais", "isteis", "eremos", "iendo", "eréis",
            "ieron", "imos", "iste", "erán", "erás", "ería", "erías",
            "erían", "íamos", "íais", "ían", "ías", "ía", "idos", "idas",
            "ido", "ida", "í", "ed")),
    ("ir", ("iríamos", "iríais", "isteis", "iremos", "iendo", "iréis",
            "ieron", "imos", "iste", "irán", "irás", "iría", "irías",
            "irían", "íamos", "íais", "ían", "ías", "ía", "idos", "idas",
            "ido", "ida", "í", "id")),
)


def _spanish_infinitive(word):
    """Best-effort dictionary infinitive for a conjugated Spanish verb.

    Reconstructs candidates from strong conjugation endings (both
    classes for endings shared by -er/-ir) and keeps those Wiktionary
    confirms as Spanish verbs. Returns None when unsure — the
    translation alone is then the whole answer.
    """
    w = word.lower()
    candidates = []
    if len(w) > 4 and w.endswith(("ar", "er", "ir")):
        candidates.append(w)  # already an infinitive (amar, partir...)
    for group, endings in _VERB_ENDINGS:
        for end in endings:
            if w.endswith(end) and len(w) - len(end) >= 2:
                candidates.append(w[:-len(end)] + group)
                break
    seen = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        if _wiktionary_spanish_verb(cand):
            return cand
    return None


def _dictionary_google(word, src="es", dst="en"):
    """Google-backed lookup: translation + heuristic verb info. None on failure."""
    try:
        en = _google_translate_best(word, src, dst)
    except Exception as e:
        log.warning("google translate failed for %r: %s", word, e)
        return None
    if not en:
        return None
    result = {"en": en}
    if src == "es":
        # The infinitive heuristic and the -mente adverb rule are
        # Spanish-specific; other source languages get the plain
        # translation (the LLM fallback may still add pos/inf).
        try:
            inf = _spanish_infinitive(word)
        except Exception as e:
            log.warning("infinitive heuristic failed for %r: %s", word, e)
            inf = None
        if inf:
            result["pos"] = "verb"
            result["inf"] = inf
        elif word.lower().endswith("mente") and len(word) > 6:
            result["pos"] = "adverb"
    return result


def dictionary_lookup(word, src="es", dst="en"):
    """Translate word from src into dst (offline; Google/local-LLM fallback).

    Lookups are serialized: the dict build job and live clicks share
    one cache, and the LLM fallback runs one generation at a time. The
    default pair es->en keeps the legacy bare-word cache keys; other
    pairs are cached as "src:dst:word". Results always use the "en"
    field for the gloss (historical name, any target language).
    """
    # Caption track labels such as es-orig describe Spanish, not a separate
    # language. Normalize before cache keys, corrections, and providers.
    src, dst = lexicon_data.language(src), lexicon_data.language(dst)
    key = word.lower()
    cache_key = key if (src, dst) == ("es", "en") else f"{src}:{dst}:{key}"
    if lexicon_data.language(src) == "de":
        cache_key = f"{src}:{dst}:{word}"
    correction = DICTIONARY_CORRECTIONS.get(f"{src}:{dst}:{key}")
    lex = lexicon_data.lookup(_lexicon_for(src, dst), word, src)
    offline = lexicon_data.result(lex)
    if offline:
        return offline  # Includes labelled reviewed defaults and source alternatives.
    if correction:
        return dict(correction)
    with _dictionary_lock:
        global _dictionary_cache
        if _dictionary_cache is None:
            _dictionary_cache = {}
            if DICTIONARY_FILE.exists():
                try:
                    with open(DICTIONARY_FILE, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        _dictionary_cache = {
                            k: v for k, v in data.items()
                            if isinstance(v, dict) and v.get("en")}
                except (json.JSONDecodeError, OSError) as e:
                    log.warning("could not read dictionary.json: %s", e)
        cached = _dictionary_cache.get(cache_key)
        provenance = cached.get("_lookup", {}) if cached else {}
        # Old fallback answers were produced by the broken parser/auto-language
        # retry and have no provenance. Re-check instead of serving them again.
        if (provenance.get("version") == 2 and provenance.get("src") == src
                and provenance.get("dst") == dst):
            return cached
        provider = "google"
        net = _dictionary_google(word, src, dst)
        if not net:
            provider = "local-llm"
            net = _dictionary_llm(word, src, dst)
        if not net:
            return None
        result = {"en": net["en"], "_lookup": {
            "version": 2, "provider": provider, "src": src, "dst": dst}}
        if net.get("pos"):
            result["pos"] = net["pos"]
        if net.get("inf"):
            result["inf"] = net["inf"]
        if lex:
            if not result.get("pos") and lex.get("p"):
                result["pos"] = lex["p"]
            if lex.get("i") and "inf" not in result:
                result["inf"] = lex["i"]
        if result:
            _dictionary_cache[cache_key] = result
            try:
                tmp = _tmp_path(DICTIONARY_FILE)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(_dictionary_cache, f, indent=1,
                              ensure_ascii=False)
                tmp.replace(DICTIONARY_FILE)
            except OSError as e:
                log.warning("could not save dictionary.json: %s", e)
        return result


# --- Offline lexicon (built by build_lexicon.py from Kaikki/Wiktionary) ----
#
# First lookup backend: bundled, instant, works offline, and exact about
# verb infinitives (conjugation tables). Entries look like
# {"e": "eat", "p": "verb", "i": "comer"} ("i" only on conjugated forms).
LEXICON_FILE = Path(__file__).parent / "lexicon-es.json"
_lexicon = None


def _lexicon_load():
    global _lexicon
    if _lexicon is None:
        _lexicon = {}
        if LEXICON_FILE.exists():
            t0 = time.time()
            try:
                with open(LEXICON_FILE, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    _lexicon = data
            except (json.JSONDecodeError, OSError) as e:
                log.warning("could not read %s: %s", LEXICON_FILE, e)
            log.info("lexicon: %d entries (%.1fs)",
                     len(_lexicon), time.time() - t0)
    return _lexicon


_lexicons = {}  # non-default languages: lang -> entries


def _lexicon_for(lang, target="en"):
    """Load a language pair, retaining legacy English dictionaries as fallback."""
    if lexicon_data.signature(lang, target) != "missing":
        return lexicon_data.load(lang, target)
    if target != "en":
        return {}
    if lang == "es":
        return _lexicon_load()
    if lang not in _lexicons:
        data = {}
        path = Path(__file__).parent / f"lexicon-{lang}.json"
        if path.exists():
            t0 = time.time()
            try:
                with open(path, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except (json.JSONDecodeError, OSError) as e:
                log.warning("could not read %s: %s", path, e)
            log.info("lexicon-%s: %d entries (%.1fs)",
                     lang, len(data), time.time() - t0)
        _lexicons[lang] = data
    return _lexicons[lang]


VTT_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_dict_jobs = {}
_dict_jobs_lock = threading.Lock()


def subtitle_words(vtt_path, preserve_case=False):
    """Unique words from a .vtt file; retain case for German noun/verb distinctions."""
    try:
        text = Path(vtt_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    words = set()
    for line in text.splitlines():
        line = line.strip()
        if (not line or "-->" in line
                or line.startswith(("WEBVTT", "NOTE", "Kind:", "Language:"))):
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line))
        for w in VTT_WORD_RE.findall(line):
            words.add(w if preserve_case else w.lower())
    return sorted(words)


def dict_path_for(vtt_path):
    """'Name [id].es.vtt' -> 'Name [id].es.dict.json' next to it."""
    p = Path(vtt_path)
    name = p.name[:-4] if p.name.lower().endswith(".vtt") else p.name
    return p.with_name(name + ".dict.json")


_SUBTITLE_LANG_RE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,16})*")


def subtitle_language(vtt_path):
    """Language code from 'Name [id].de.vtt'; 'es' when the name has none."""
    name = Path(vtt_path).name
    stem = name[:-4] if name.lower().endswith(".vtt") else name
    lang = stem.rsplit(".", 1)[-1] if "." in stem else ""
    return lang if _SUBTITLE_LANG_RE.fullmatch(lang) else "es"


def _save_dict_file(dict_path, mapping):
    tmp = _tmp_path(dict_path)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(mapping, f, indent=1, ensure_ascii=False)
    tmp.replace(dict_path)


def build_subtitle_dictionary(rel_vtt, download_dir):
    """Start building <subtitle>.dict.json in the background.

    Returns the existing job when running or already built with the current
    lexicon revision. All supported targets are assembled locally; no LLM calls.
    """
    vtt = resolve_download_rel(download_dir, rel_vtt)
    if vtt is None or vtt.suffix != ".vtt":
        return None
    try:
        subtitle_stat = vtt.stat()
    except OSError:
        return None
    revision = {"lexicons": lexicon_data.revision(subtitle_language(vtt)),
                "subtitle": f"{subtitle_stat.st_mtime_ns}:{subtitle_stat.st_size}"}
    with _dict_jobs_lock:
        job = _dict_jobs.get(rel_vtt)
        if job and job["status"] == "running":
            return job
        if job and job["status"] == "done" and job.get("revision") == revision and dict_path_for(vtt).is_file():
            return job
        # A saved word list remains valid across server restarts. Refresh only
        # when its source subtitle, lexicons, or payload format has changed.
        try:
            saved = json.loads(dict_path_for(vtt).read_text(encoding="utf-8"))
            meta = saved.get("_meta", {})
            if (meta.get("version") == 2 and meta.get("source") == lexicon_data.language(subtitle_language(vtt))
                    and meta.get("revision") == revision["lexicons"] and meta.get("subtitle") == revision["subtitle"]):
                total = meta.get("words", 0) * len(meta.get("coverage", {}))
                job = {"status": "done", "total": total, "done": total,
                       "revision": revision, "coverage": meta.get("coverage", {})}
                _dict_jobs[rel_vtt] = job
                return job
        except (OSError, ValueError, AttributeError):
            pass
        job = {"status": "running", "total": 0, "done": 0, "revision": revision}
        _dict_jobs[rel_vtt] = job
    threading.Thread(target=_run_dict_job,
                     args=(vtt, rel_vtt, job), daemon=True).start()
    return job


def _run_dict_job(vtt, rel_vtt, job):
    """Build every supported target from local lexicons, without network/LLM calls."""
    try:
        src = lexicon_data.language(subtitle_language(vtt))
        words = subtitle_words(vtt, preserve_case=src == "de")
        targets = lexicon_data.TARGETS.get(src, ("en",))
        job["total"] = len(words) * len(targets)
        subtitle_stat = Path(vtt).stat()
        out = {"_targets": {}, "_meta": {"version": 2, "source": src,
               "revision": lexicon_data.revision(src), "words": len(words), "coverage": {},
               "subtitle": f"{subtitle_stat.st_mtime_ns}:{subtitle_stat.st_size}"}}
        for dst in targets:
            lexicon = _lexicon_for(src, dst)
            translated = {}
            for word in words:
                result = (lexicon_data.result(lexicon_data.lookup(lexicon, word, src))
                          or DICTIONARY_CORRECTIONS.get(f"{src}:{dst}:{word}"))
                if result:
                    translated[word] = result
                job["done"] += 1
            # Retain the legacy English map at the top level for older pages.
            if dst == "en":
                out.update(translated)
            else:
                out["_targets"][dst] = translated
            out["_meta"]["coverage"][dst] = {"found": len(translated), "total": len(words)}
        _save_dict_file(dict_path_for(vtt), out)
        job["coverage"] = out["_meta"]["coverage"]
        job["status"] = "done"
        log.info("dict job done for %s: %s", rel_vtt, job["coverage"])
    except Exception as e:
        job["status"] = "failed"
        job["error"] = str(e)
        log.error("dict job failed for %s: %s", rel_vtt, e)


def start_dictionary_builds(video_path, download_dir):
    """Kick off dict builds for every subtitle sidecar of a video."""
    video_path = Path(video_path)
    root = Path(download_dir)
    try:
        rel_dir = video_path.parent.relative_to(root)
    except ValueError:
        return
    # YouTube filenames contain [id]; glob would treat those brackets as
    # a character class and silently miss the matching subtitle sidecars.
    for vtt in sorted(video_path.parent.iterdir()):
        if vtt.name.startswith(video_path.stem + ".") and vtt.suffix == ".vtt":
            build_subtitle_dictionary(str(rel_dir / vtt.name), str(root))


def fetch_recent_videos(channel_url, limit):
    """Return a list of {id, title, availability, duration, live_status,
    timestamp} for the channel's N most recent videos. duration is seconds
    (int) or None; timestamp is the upload time as a unix timestamp (int)
    or None.

    Both the channel's Videos tab and its Live tab are scanned and merged:
    some channels publish their main content as live streams, which only
    appear under /streams, never under /videos.
    """
    base = channel_url.rstrip("/")
    videos = []
    seen_ids = set()
    errors = []
    for tab in ("videos", "streams"):
        cmd = [
            YT_DLP,
            "--flat-playlist",
            "--playlist-end", str(limit),
            "--print", "%(id)s\t%(title)s\t%(availability)s\t%(duration)s\t%(live_status)s\t%(timestamp)s\t%(upload_date)s",
            f"{base}/{tab}",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except subprocess.TimeoutExpired as e:
            errors.append(f"{tab}: {e}")
            continue
        if result.returncode != 0:
            errors.append(f"{tab}: yt-dlp exited {result.returncode}: "
                          f"{result.stderr.strip()[:300]}")
            continue
        for video in parse_flat_playlist(result.stdout):
            if video["id"] not in seen_ids:
                seen_ids.add(video["id"])
                videos.append(video)
    if not videos and errors:
        raise RuntimeError("; ".join(errors))
    if errors:
        log.warning("partial channel listing for %s: %s", channel_url, "; ".join(errors))
    return videos


def parse_flat_playlist(stdout):
    """Parse yt-dlp --flat-playlist output into video dicts."""
    videos = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) > 7:
            # A title containing a literal tab would shift every field
            # after it. The five trailing fields (availability, duration,
            # live_status, timestamp, upload_date) never contain tabs, so
            # rejoin the middle as the title.
            parts = [parts[0], "\t".join(parts[1:-5])] + parts[-5:]
        vid = parts[0].strip()
        if not vid:
            continue
        duration = None
        if len(parts) > 3:
            try:
                duration = int(float(parts[3]))
            except ValueError:
                duration = None
        timestamp = None
        if len(parts) > 5:
            try:
                timestamp = int(float(parts[5]))
            except ValueError:
                timestamp = None
        if timestamp is None and len(parts) > 6:
            # Fall back to upload_date (YYYYMMDD) when no exact timestamp.
            try:
                timestamp = int(
                    datetime.strptime(parts[6].strip(), "%Y%m%d").timestamp()
                )
            except ValueError:
                timestamp = None
        videos.append({
            "id": vid,
            "title": parts[1].strip() if len(parts) > 1 else "",
            "availability": parts[2].strip() if len(parts) > 2 else "",
            "duration": duration,
            "live_status": parts[4].strip() if len(parts) > 4 else "",
            "timestamp": timestamp,
        })
    return videos


# yt-dlp availability values that mean "not watchable without membership"
MEMBERS_ONLY_AVAILABILITY = {"subscriber_only", "premium_only", "needs_auth"}

# stderr fragments yt-dlp prints when a video requires channel membership
MEMBERS_ONLY_ERROR_HINTS = ("member", "subscriber", "join this channel")

# stderr fragments that mean a download failed for auth reasons — the
# sign that cookies.txt is missing, empty, or expired.
AUTH_ERROR_HINTS = ("sign in", "not a bot", "netscape format cookies")

# yt-dlp live_status values that mean "stream hasn't ended yet" — wait and
# retry in a later round instead of marking the video as seen.
LIVE_PENDING_STATUSES = {"is_live", "is_upcoming"}

# stderr fragments yt-dlp prints when a download fails because the stream
# is still live (safety net for when flat-playlist lacks live_status)
LIVE_ERROR_HINTS = ("live event", "is currently live", "this live stream", "premieres in")


def is_members_only_error(stderr):
    text = stderr.lower()
    return any(hint in text for hint in MEMBERS_ONLY_ERROR_HINTS)


def is_live_error(stderr):
    text = stderr.lower()
    return any(hint in text for hint in LIVE_ERROR_HINTS)


_watchlist_cache = {}  # path -> (mtime, [(ticker, compiled regex)])


def load_watchlist_tickers(path):
    """Load match keywords from a watchlist file (one per line, '#'
    comments), each matched as a whole word — meant for stock tickers,
    where substring matching would false-positive (TER in "Wetter",
    MU in "music", ...). Cached by file mtime: the dynamic watchlist
    is re-read only when it changes.
    """
    try:
        mtime = os.path.getmtime(path)
    except OSError as e:
        log.warning("match_watchlist file not readable: %s (%s)", path, e)
        return []
    cached = _watchlist_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    tickers = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                ticker = line.strip()
                if not ticker or ticker.startswith("#"):
                    continue
                tickers.append(ticker.lstrip("^"))
    except OSError as e:
        log.warning("could not read match_watchlist %s: %s", path, e)
        return []
    compiled = [
        (t, re.compile(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])",
                       re.IGNORECASE))
        for t in tickers
    ]
    _watchlist_cache[path] = (mtime, compiled)
    log.info("loaded %d watchlist keyword(s) from %s", len(compiled), path)
    return compiled


def matches_keywords(sub, text, include_watchlist=True):
    """Return True if text contains any of the subscription's match keywords.

    A subscription with match: all (or no match list) matches everything.
    Keywords from match_watchlist files match as whole words; they are
    skipped when include_watchlist is False (description matching —
    descriptions carry social-media boilerplate that would match company
    aliases like "Facebook").
    """
    match = sub.get("match", "all")
    if match == "all":
        return True
    text_lower = text.lower()
    if any(kw.lower() in text_lower for kw in match):
        return True
    if not include_watchlist:
        return False
    watchlist = sub.get("match_watchlist")
    if isinstance(watchlist, str):
        watchlist = [watchlist]
    if watchlist:
        return any(
            rx.search(text)
            for path in watchlist
            for _, rx in load_watchlist_tickers(path)
        )
    return False


def matches(sub, title):
    title_lower = title.lower()
    if any(kw.lower() in title_lower for kw in sub.get("exclude", [])):
        return False
    return matches_keywords(sub, title)


SHORTS_TITLE_TAG = re.compile(
    r"[#＃](?:shortsfeed|shortvideo|shorts|short)(?![\w])", re.IGNORECASE
)


def is_short(video, sub):
    """Return True if the video looks like a YouTube Short.

    Explicit Shorts hashtags take precedence over duration: Shorts can
    exceed the subscription's shorts_max_duration. Otherwise use that
    threshold (default 60s); missing duration alone does not imply a Short.
    """
    if not sub.get("skip_shorts", False):
        return False
    if SHORTS_TITLE_TAG.search(video.get("title") or ""):
        return True
    duration = video.get("duration")
    if duration is None:
        return False
    return duration <= sub.get("shorts_max_duration", 60)


def is_too_long(video, sub):
    """Return True if the video exceeds the subscription's max_duration.

    max_duration is in seconds; when unset there is no upper limit.
    Unknown durations are not treated as too long, to avoid skipping
    videos on missing metadata.
    """
    max_duration = sub.get("max_duration")
    if not max_duration:
        return False
    duration = video.get("duration")
    if duration is None:
        return False
    return duration > max_duration


def is_video_file(path):
    """Return True for completed video/audio files under download_dir."""
    if not path.is_file():
        return False
    if path.name.startswith("."):
        return False
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False
    file_suffixes = {s.lower() for s in path.suffixes}
    if file_suffixes & SKIP_SUFFIXES:
        return False
    return True


def format_size(size):
    """Return a human-readable byte size."""
    if size < 1024:
        return f"{size} B"
    value = size / 1024
    for unit in ("KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024


def format_duration(seconds):
    """Return seconds as m:ss or h:mm:ss."""
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# Lazy one-time ctypes binding for the statx(2) syscall; built on first
# use instead of on every _file_creation_time call (which runs once per
# file per listing pass). None until initialized, False when unavailable.
_statx_binding = None


def _get_statx():
    global _statx_binding
    if _statx_binding is not None:
        return _statx_binding or None

    class StatxTimestamp(ctypes.Structure):
        _fields_ = [
            ("tv_sec", ctypes.c_int64),
            ("tv_nsec", ctypes.c_uint32),
            ("__reserved", ctypes.c_int32),
        ]

    class Statx(ctypes.Structure):
        _fields_ = [
            ("stx_mask", ctypes.c_uint32),
            ("stx_blksize", ctypes.c_uint32),
            ("stx_attributes", ctypes.c_uint64),
            ("stx_nlink", ctypes.c_uint32),
            ("stx_uid", ctypes.c_uint32),
            ("stx_gid", ctypes.c_uint32),
            ("stx_mode", ctypes.c_uint16),
            ("__spare0", ctypes.c_uint16 * 1),
            ("stx_ino", ctypes.c_uint64),
            ("stx_size", ctypes.c_uint64),
            ("stx_blocks", ctypes.c_uint64),
            ("stx_attributes_mask", ctypes.c_uint64),
            ("stx_atime", StatxTimestamp),
            ("stx_btime", StatxTimestamp),
            ("stx_ctime", StatxTimestamp),
            ("stx_mtime", StatxTimestamp),
            ("stx_rdev_major", ctypes.c_uint32),
            ("stx_rdev_minor", ctypes.c_uint32),
            ("stx_dev_major", ctypes.c_uint32),
            ("stx_dev_minor", ctypes.c_uint32),
            ("stx_mnt_id", ctypes.c_uint64),
            ("__spare2", ctypes.c_uint64),
            ("__spare3", ctypes.c_uint64 * 12),
        ]

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        statx = libc.statx
        statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                          ctypes.c_uint32, ctypes.POINTER(Statx)]
        statx.restype = ctypes.c_int
        _statx_binding = (statx, Statx)
    except Exception:
        _statx_binding = False
    return _statx_binding or None


def _file_creation_time(path):
    """Return the file's birth (creation) time as a float timestamp.

    Uses the Linux statx syscall when available so we get the real
    creation time even over NFS. Falls back to st_mtime if statx fails.
    """
    binding = _get_statx()
    if binding is not None:
        statx, Statx = binding
        AT_FDCWD = -100
        STATX_BTIME = 0x800
        buf = Statx()
        try:
            if statx(AT_FDCWD, os.fsencode(path), 0, STATX_BTIME,
                     ctypes.byref(buf)) == 0:
                if buf.stx_mask & STATX_BTIME:
                    return buf.stx_btime.tv_sec + buf.stx_btime.tv_nsec / 1e9
        except Exception:
            pass
    return Path(path).stat().st_mtime


def load_durations():
    """Return the file metadata cache: {rel path: {duration, has_video, size, mtime}}."""
    if DURATIONS_FILE.exists():
        try:
            with open(DURATIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError) as e:
            log.warning("Could not read durations.json (%s); starting fresh", e)
    return {}


_durations_lock = threading.Lock()


def save_durations(durations):
    tmp = _tmp_path(DURATIONS_FILE)
    with _durations_lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(durations.items())), f, indent=1)
        tmp.replace(DURATIONS_FILE)


def record_duration(download_dir, path, duration):
    """Cache a downloaded file's duration and video-stream presence for the index."""
    path = Path(path)
    try:
        rel = path.relative_to(download_dir).as_posix()
        stat = path.stat()
        ctime = _file_creation_time(path)
    except (ValueError, OSError):
        return
    has_video = _has_video_stream(path)
    durations = load_durations()
    entry = durations.setdefault(rel, {})
    entry.update({"size": stat.st_size, "mtime": ctime})
    if duration is not None:
        entry["duration"] = duration
    entry["has_video"] = has_video
    save_durations(durations)


def parse_duration_print(stdout):
    """Extract the duration from yt-dlp's after_move "filepath<TAB>duration"
    printout (seconds, int), or None if not found."""
    duration = None
    for line in stdout.splitlines():
        _, _, value = line.rpartition("\t")
        try:
            duration = int(float(value.strip()))
        except ValueError:
            pass
    return duration


def _has_video_stream(path):
    """Use ffprobe to tell whether a file contains a video stream.

    Audio-only downloads are often in a video container (.webm), so we
    inspect the streams instead of trusting the extension. Files with a
    known audio-only extension are skipped without probing.
    """
    suffix = path.suffix.lower()
    if suffix in (".m4a", ".mp3", ".opus", ".ogg", ".aac", ".wav", ".flac"):
        return False
    if suffix not in (".webm", ".mp4", ".mkv", ".mov", ".avi"):
        return False
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=codec_type", "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            return True  # be conservative: assume video if we can't tell
        data = json.loads(result.stdout)
        return bool(data.get("streams"))
    except Exception:
        return True


def scan_downloads(download_dir, files=None):
    """Scan download_dir recursively and group video files by top-level subfolder.

    Files under 'watched' subdirectories (legacy archives from before
    keep_watched became a log-only mark) are not listed. Returns an ordered dict mapping
    channel/subfolder name to a list of entries sorted newest-first by
    file creation time. Each entry is a dict with keys: rel, name, size,
    mtime, channel, duration (seconds, or None if not in the cache),
    has_video, subs.

    subs maps subtitle language -> download_dir-relative .vtt path for
    sidecar files next to the video ("Name [id].es.vtt" belongs to
    "Name [id].webm"); empty when there are none. The web player shows
    them as subtitle tracks.

    Durations come from durations.json (recorded at download time from
    yt-dlp's after_move printout), validated by size+mtime; files without
    a matching cache entry simply show no duration. mtime is actually the
    file's creation (birth) time so the index and "Latest" section reflect
    when the file first appeared on this filesystem, not when it was last
    touched. has_video is probed with ffprobe (audio-only files may live
    in a video container).

    files: optional precomputed list from walk_video_files, to avoid a
    second NFS tree walk per round. Files that vanished between the
    walk and the stat are skipped.
    """
    root = Path(download_dir)
    if not root.is_dir():
        return {}
    if files is None:
        files = walk_video_files(root)
    durations = load_durations()
    groups = {}
    # .vtt sidecar lookup, cached per directory: one readdir per folder
    # instead of one glob per video file (the tree lives on NFS).
    vtt_cache = {}
    for path in files:
        rel = path.relative_to(root)
        if "watched" in rel.parts[:-1]:
            continue
        if len(rel.parts) > 1:
            channel = rel.parts[0]
        else:
            channel = "(root)"
        try:
            stat = path.stat()
        except OSError:
            continue  # deleted between the walk and this scan
        ctime = _file_creation_time(path)
        rel_posix = rel.as_posix()
        cached = durations.get(rel_posix)
        duration = None
        has_video = None
        if (cached and cached.get("size") == stat.st_size
                and cached.get("mtime") == ctime):
            duration = cached.get("duration")
            has_video = cached.get("has_video")
        if has_video is None:
            has_video = _has_video_stream(path)
        if path.parent not in vtt_cache:
            try:
                vtt_cache[path.parent] = [
                    f for f in os.listdir(path.parent) if f.endswith(".vtt")
                ]
            except OSError:
                vtt_cache[path.parent] = []
        subs = {}
        for f in vtt_cache[path.parent]:
            if f.startswith(path.stem + "."):
                lang = f[len(path.stem) + 1:-len(".vtt")]
                subs[lang] = (rel.parent / f).as_posix()
        groups.setdefault(channel, []).append({
            "rel": rel_posix,
            "name": path.name,
            "size": stat.st_size,
            "mtime": ctime,
            "channel": channel,
            "duration": duration,
            "has_video": has_video,
            "subs": subs,
        })
    # Drop cache entries for files that no longer exist.
    seen_rels = {e["rel"] for entries in groups.values() for e in entries}
    pruned = {k: v for k, v in durations.items() if k in seen_rels}
    if pruned != durations:
        save_durations(pruned)
    for entries in groups.values():
        entries.sort(key=lambda e: e["mtime"], reverse=True)
    return dict(sorted(groups.items(), key=lambda kv: kv[0].casefold()))


# Bump when the index.html template changes: the fingerprint below only
# covers the file listing, so without this an existing index.html would
# keep the old template until some video is added or removed.
INDEX_TEMPLATE_VERSION = 136


def static_folder_url(item):
    folder = Path(item["path"])
    relative = (folder.relative_to("/srv/files/static").as_posix()
                if folder.is_relative_to("/srv/files/static") else folder.name)
    return (item.get("url") or "/ytwatcher/static/" + urllib.parse.quote(relative, safe="/")).rstrip("/") + "/"


def scan_static_media(items):
    """Read-only listing, independent of download state and cleanup."""
    groups = []
    for item in items:
        root = Path(item["path"])
        base = static_folder_url(item)
        entries = []
        visited = set()
        for directory, dirs, files in os.walk(root, followlinks=True):
            resolved = Path(directory).resolve()
            if resolved in visited:
                dirs[:] = []
                continue
            visited.add(resolved)
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                path = Path(directory) / name
                if name.startswith(".") or not is_video_file(path):
                    continue
                try:
                    stat = path.stat()
                    rel = path.relative_to(root).as_posix()
                    subs = {}
                    for candidate in files:
                        if candidate.startswith(path.stem + ".") and candidate.endswith(".vtt"):
                            lang = candidate[len(path.stem) + 1:-4]
                            sub = (path.parent / candidate).relative_to(root).as_posix()
                            subs[lang] = base + urllib.parse.quote(sub, safe="/")
                    entries.append({"name": rel, "href": base + urllib.parse.quote(rel, safe="/"),
                                    "size": stat.st_size, "mtime": stat.st_mtime_ns, "subs": subs})
                except OSError:
                    continue
        groups.append({**item, "media": entries})
    return groups


def channel_speeds(config):
    """Return {subscription name: playback speed} for subscriptions that set it."""
    speeds = {}
    for sub in config.get("subscriptions", []):
        if isinstance(sub, dict) and isinstance(sub.get("name"), str):
            speed = sub.get("playback_speed")
            if isinstance(speed, (int, float)) and speed > 0:
                speeds[sub["name"]] = float(speed)
    return speeds


def fingerprint(groups, site_title="", speeds=None, watched=None, static=None,
                latest_excluded=None, latest=None, keep_channels=None):
    """Return a stable hash of the current download listing and page title.

    The watched set is part of the hash so that marking a video as
    watched regenerates the page: the "Latest" section filters watched
    entries out even before their files are deleted or archived. The
    latest_excluded channel set is hashed for the same reason: toggling
    a subscription's exclude_from_latest must rebuild the page. Include the
    current Latest membership and old-file flags so age windows update even
    when no files or watched marks change.
    """
    data = []
    for channel, entries in groups.items():
        data.append({
            "channel": channel,
            "entries": [
                {"rel": e["rel"], "size": e["size"], "mtime": e["mtime"],
                 "duration": e.get("duration"),
                 "old": bool(e.get("old")),
                 # Subtitle sidecars influence the page (data-subs), so a
                 # newly added .vtt must also regenerate it.
                 "subs": sorted(e.get("subs", {}).values())}
                for e in entries
            ],
        })
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    speeds_json = json.dumps(speeds or {}, sort_keys=True, separators=(",", ":"))
    watched_json = json.dumps(sorted(watched or ()), separators=(",", ":"))
    static_json = json.dumps(static or [], sort_keys=True, separators=(",", ":"))
    excluded_json = json.dumps(sorted(latest_excluded or ()), separators=(",", ":"))
    latest_json = json.dumps([e["rel"] for e in (latest or ())], separators=(",", ":"))
    kept_json = json.dumps(sorted(keep_channels or ()), separators=(",", ":"))
    return hashlib.sha1(
        (f"{INDEX_TEMPLATE_VERSION}\n" + site_title + "\n" + canonical
         + "\n" + speeds_json + "\n" + watched_json + "\n" + static_json
         + "\n" + excluded_json + "\n" + latest_json + "\n" + kept_json).encode("utf-8")
    ).hexdigest()


def read_existing_fingerprint(index_path):
    """Read the fingerprint embedded in an existing index.html, if any."""
    if not index_path.exists():
        return None
    try:
        text = index_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = INDEX_FINGERPRINT_RE.search(text)
    return match.group(1) if match else None


def generate_index_html(groups, total, channels, now_str, fp, latest=None, api_port=DEFAULT_API_PORT, site_title=DEFAULT_SITE_TITLE, speeds=None, static=None, keep_channels=None):
    """Build the index.html page."""
    latest = latest or []
    keep_channels = set(keep_channels or ())
    escaped_title = html.escape(site_title)
    speeds_json = json.dumps(speeds or {}, ensure_ascii=False)
    # href (without ?v=) -> duration seconds, so the playlist can show
    # lengths even for items added before data-dur existed.
    durations_map = {}
    for entries in list(groups.values()) + [latest]:
        for e in entries:
            if e.get("duration"):
                href = urllib.parse.quote(e["rel"], safe="/")
                durations_map[href] = int(e["duration"])
    durations_json = json.dumps(durations_map, sort_keys=True, separators=(",", ":"))
    lines = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '  <meta charset="UTF-8">',
        '  <meta name="viewport" content="width=device-width, initial-scale=1.0">',
        '  <meta name="mobile-web-app-capable" content="yes">',
        '  <meta name="apple-mobile-web-app-capable" content="yes">',
        '  <meta name="apple-mobile-web-app-status-bar-style" content="black">',
        '  <link rel="manifest" href="manifest.json">',
        f"  <title>{escaped_title}</title>",
        "  <style>",
        "    :root { color-scheme: dark; }",
        "    body {",
        "      margin: 0;",
        '      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;',
        "      background: #121212;",
        "      color: #e0e0e0;",
        "      line-height: 1.5;",
        "    }",
        "    .container { max-width: 900px; margin: 0 auto; padding: 1rem; }",
        "    header { border-bottom: 1px solid #333; margin-bottom: 1.5rem; padding-bottom: 1rem; }",
        "    h1 { margin: 0; font-size: 1.5rem; color: #fff; }",
        "    header p { margin: .25rem 0 0; color: #aaa; font-size: .875rem; }",
        "    .channel { margin-bottom: 2rem; }",
        "    .latest h2 { color: #8ab4f8; }",
        "    h2 { margin: 0 0 .5rem; font-size: 1.15rem; color: #fff; }",
        "    ul { list-style: none; padding: 0; margin: 0; }",
        "    li { padding: .75rem; border-bottom: 1px solid #2a2a2a; }",
        "    li:last-child { border-bottom: none; }",
        "    .entry-row { display: flex; justify-content: space-between; align-items: flex-start; gap: .75rem; flex-wrap: wrap; }",
        "    .entry-row > a { color: #8ab4f8; text-decoration: none; word-break: break-word; flex: 1; min-width: 220px; }",
        "    .entry-col { display: flex; flex-direction: column; gap: .25rem; align-items: flex-end; flex-shrink: 0; }",
        "    .entry-actions { display: flex; gap: .35rem; flex-wrap: wrap; justify-content: flex-end; }",
        "    .entry-meta { color: #999; font-size: .85rem; white-space: nowrap; }",
        # Long titles are clamped to two lines; the full name stays in the
        # link's hover tooltip (title attribute).
        "    .entry-row > a {",
        "      display: -webkit-box;",
        "      -webkit-box-orient: vertical;",
        "      -webkit-line-clamp: 2;",
        "      line-clamp: 2;",
        "      overflow: hidden;",
        "    }",
        "    a:hover { text-decoration: underline; }",
        "    .watch-btn {",
        "      flex-shrink: 0;",
        "      padding: .15rem .55rem;",
        "      font-size: .8rem;",
        "      color: #bbb;",
        "      background: #2a2a2a;",
        "      border: 1px solid #444;",
        "      border-radius: 4px;",
        "      cursor: pointer;",
        "    }",
        "    .watch-btn:hover { background: #3a3a3a; color: #fff; }",
        "    .watch-btn:disabled { opacity: .5; cursor: default; }",
        "    .sec-actions { margin-left: .4rem; }",
        "    .sec-actions .watch-btn { font-size: .72rem; padding: .1rem .45rem; }",
        "    .subgroup h3 { margin: .9rem 0 .3rem; font-size: 1rem;"
        "      color: #cfd8dc; }",
        "    .sub-actions { margin-left: .4rem; }",
        "    .sub-actions .watch-btn { font-size: .72rem; padding: .1rem .45rem; }",
        "    .tools { margin-bottom: 2rem; }",
        "    .tools form { display: flex; gap: .5rem; flex-wrap: wrap; align-items: center; }",
        "    .tools input[type=url] {",
        "      flex: 1; min-width: 200px; padding: .4rem .6rem;",
        "      background: #1e1e1e; border: 1px solid #444; border-radius: 4px; color: #e0e0e0;",
        "    }",
        "    .tools select, .tools button {",
        "      padding: .4rem .8rem; background: #2a2a2a; border: 1px solid #444;",
        "      border-radius: 4px; color: #e0e0e0; cursor: pointer;",
        "    }",
        "    .tools button:hover { background: #3a3a3a; color: #fff; }",
        "    .tool-status { color: #999; font-size: .85rem; }",
        "    .tools details { margin-top: 1rem; }",
        "    .tools summary { cursor: pointer; color: #8ab4f8; }",
        "    #config-text, #cookies-text {",
        "      width: 100%; box-sizing: border-box; height: 20rem; margin: .5rem 0;",
        "      background: #1e1e1e; border: 1px solid #444; border-radius: 4px;",
        "      color: #e0e0e0; font-family: monospace; padding: .5rem;",
        "    }",
        "    #cookies-text { height: 8rem; }",
        "    #cookies-file { display: block; margin-top: .5rem; color: #999; }",
        "    .playlist { margin-bottom: 2rem; }",
        "    .playlist button {",
        "      padding: .4rem .8rem; background: #2a2a2a; border: 1px solid #444;",
        "      border-radius: 4px; color: #e0e0e0; cursor: pointer;",
        "    }",
        "    .playlist button:hover { background: #3a3a3a; color: #fff; }",
        "    #pl-subtitle-label { display: inline-flex; gap: .4rem; align-items: center; }",
        "    #pl-subtitle-label[hidden] { display: none; }",
        "    #pl-subtitle-language { font-size: 16px; max-width: 100%; padding: .4rem;",
        "      background: #2a2a2a; color: #e0e0e0; border: 1px solid #444; border-radius: 4px; }",
        "    .playlist button.active { background: #16351b;"
        "      border-color: #7bd88a; color: #7bd88a; }",
        "    .pl-controls { display: flex; gap: .75rem; align-items: center; margin-top: .5rem;",
        "      flex-wrap: wrap; }",
        "    .pl-controls button { white-space: nowrap; }",
        "    #pl-wifi-timer:not([hidden]) { display: inline-flex; gap: .45rem; align-items: center; flex-wrap: wrap; }",
        "    #pl-wifi-duration { white-space: nowrap; }",
        "    #pl-wifi-duration input { width: 3.6em; padding: .3rem; font-size: 16px; text-align: center;",
        "      color: inherit; background: #222; border: 1px solid #666; border-radius: .35rem; }",
        "    .pl-controls label { color: #bbb; font-size: .9rem; }",
        "    .pl-block { display: flex; gap: .75rem; align-items: center;",
        "      margin-left: auto; flex-wrap: nowrap;",
        "      border: 1px solid #3a3a3a; border-radius: 4px;",
        "      padding: .15rem .5rem; }",
        "    #pl-empty { color: #999; font-size: .9rem; }",
        "    #pl-video { width: 100%; max-height: 70vh; margin-top: .75rem; background: #000; }",
        "    #pl-video::cue { background: rgba(0, 0, 0, .75); text-shadow: 0 0 4px #000; }",
        # Custom subtitle line for audio-only playback: native cue
        # rendering misplaces and oversizes text on small/mobile players,
        # so audio-only items render subtitles in this div instead.
        "    #pl-video.audio-only { height: 5.5rem; }",
        "    #pl-subs { margin-top: .4rem; padding: .35rem .6rem; height: 3.9em;",
        "      text-align: center; font-size: 1.05rem; line-height: 1.3; color: #fff;",
        "      box-sizing: border-box; overflow: hidden;",
        "      background: #000; border-radius: 4px; white-space: pre-line;",
        "      user-select: text; -webkit-user-select: text; cursor: text; }",
        "    #pl-video.audio-only + #pl-subs { height: 6.5em; overflow-y: auto; scrollbar-gutter: stable; }",
        "    #pl-view-tools { margin-top: .5rem; }",
        "    body.pl-landscape-open { overflow: hidden; }",
        "    #pl-player.pl-landscape { position: fixed; z-index: 1000; inset: 0; background: #000; }",
        "    #pl-player.pl-landscape #pl-stage { position: fixed;",
        "      left: var(--pl-view-x, 50vw); top: var(--pl-view-y, 50vh);",
        "      width: var(--pl-view-width, 100vw); height: var(--pl-view-height, 100vh);",
        "      transform: translate(-50%, -50%) rotate(var(--pl-view-angle, 0deg));",
        "      box-sizing: border-box; padding: .4rem max(.6rem, env(safe-area-inset-left), env(safe-area-inset-top));",
        "      background: #000; overflow: hidden; overscroll-behavior: contain; }",
        "    #pl-player.pl-landscape:not([hidden]) #pl-stage { display: flex; flex-direction: column; gap: .25rem; }",
        "    #pl-player.pl-landscape::backdrop { background: #000; }",
        "    #pl-player.pl-landscape #pl-view-tools { margin: 0; flex-shrink: 0; }",
        "    #pl-player.pl-landscape #pl-video { flex: 1; min-height: 0; height: 0;",
        "      max-height: none; margin: 0; object-fit: contain; }",
        "    #pl-player.pl-landscape #pl-subs { flex-shrink: 0; margin: 0; }",
        "    #pl-player.pl-landscape #pl-sub-tools { flex-shrink: 0; }",
        "    #pl-player.pl-landscape #pl-sentence { flex-shrink: 0; height: 4em; margin: 0; }",
        "    #pl-player.pl-landscape #pl-now { margin: 0; flex-shrink: 0;",
        "      white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }",
        "    #pl-player.pl-landscape #pl-dict { position: absolute; z-index: 1;",
        "      left: .6rem; right: .6rem; bottom: 5rem; max-height: 45%; overflow: auto; }",
        "    .pl-sub-word { cursor: pointer; }",
        "    .pl-sub-word:hover { text-decoration: underline; }",
        "    .pl-copy-fallback { position: fixed; z-index: 10; left: .6rem; right: .6rem;",
        "      bottom: .6rem; padding: .5rem; background: #16213a; border: 1px solid #555; }",
        "    .pl-copy-fallback textarea { width: 100%; height: 6em; box-sizing: border-box;",
        "      background: #222; color: #eee; font-size: 1rem; }",
        "    #pl-sentence { height: 5.6em; box-sizing: border-box; overflow: auto;",
        "      scrollbar-gutter: stable; padding: .45rem .6rem; margin-top: .4rem;",
        "      background: #16213a; color: #eee; border-radius: 4px; white-space: pre-line; }",
        "    .pl-sentence-original { font-size: .85em; color: #bbb; margin-bottom: .35em; }",
        "    #study-dialog { width: min(44rem, 92vw); height: 80vh; max-height: 85vh;",
        "      box-sizing: border-box; overflow: auto; color: #eee; background: #181818;",
        "      border: 1px solid #555; border-radius: .6rem; padding: 1rem; }",
        "    #study-dialog::backdrop { background: rgba(0,0,0,.7); }",
        "    #study-dialog.study-fallback { display: block; position: fixed; z-index: 1001;",
        "      inset: 5vh 0 auto; margin: auto; }",
        "    #study-dialog h2 { margin-top: 0; }",
        "    #study-close { float: right; }",
        "    #study-dialog select, #study-dialog button { margin: .2rem; padding: .4rem .55rem; }",
        "    #study-question, #study-solution { white-space: pre-line; padding: .7rem;",
        "      border-radius: .3rem; background: #232323; overflow-wrap: anywhere; }",
        "    #study-solution { background: #16213a; }",
        "    #study-choices button { display: block; width: 100%; margin: .4rem 0;",
        "      min-height: 2.8rem; text-align: left; white-space: pre-wrap; overflow-wrap: anywhere; }",
        "    #study-choices button.study-correct { border: 2px solid #6c6; color: #bfb; }",
        "    #study-choices button.study-wrong { border: 2px solid #e88; color: #faa; }",
        "    #study-answer-input { width: 100%; box-sizing: border-box; margin: .5rem 0;",
        "      padding: .5rem; background: #222; color: #eee; border: 1px solid #555; }",
        "    .study-card { border-bottom: 1px solid #444; padding: .5rem 0; overflow-wrap: anywhere; }",
        "    #study-library { max-height: 18rem; overflow: auto; }",
        "    #study-status, #study-save-status { color: #aaa; font-size: .85rem; }",
        "    .study-shortcut { display: flex; align-items: center; gap: .5rem; }",
        "    #study-save-status { flex: 1; min-width: 0; height: 3em; overflow: auto; }",
        "    #pl-dict { margin-top: .4rem; padding: .45rem .6rem; position: relative;",
        "      background: #16213a; border: 1px solid #3a5a9a; border-radius: 4px;",
        "      max-width: 40rem; }",
        "    #pl-dict-close { position: absolute; top: .1rem; right: .3rem;",
        "      background: none; border: none; color: #bbb; cursor: pointer;",
        "      font-size: 1rem; }",
        "    .pl-dict-word { color: #8ab4f8; font-weight: bold; margin-right: .5rem; }",
        "    .pl-dict-sense + .pl-dict-sense { border-top: 1px solid #345; margin-top: .45rem; padding-top: .45rem; }",
        "    #pl-dict { max-height: 45vh; overflow: auto; }",
        "    .pl-dict-form, .pl-dict-source { color: #bbb; font-size: .82em; }",
        "    .pl-dict-pos { color: #bbb; font-size: .85em; margin-left: .4rem; }",
        "    .pl-dict-alt { color: #bbb; margin-left: .4rem; }",
        "    .pl-dict-inf { color: #7bd88a; margin-left: .4rem; }",
        "    #pl-now { color: #8ab4f8; margin-top: .5rem; font-size: .95rem; }",
        "    li.pl-current a { color: #7bd88a; }",
        "    li.pl-current-video .entry-row > a { color: #7bd88a; }",
        "    .pl-remove { flex-shrink: 0; }",
        "    #pl-items > li { display: block; }",
        "    #pl-items .entry-row { width: 100%; }",
        "    .playlist .entry-actions .watch-btn { padding: .15rem .55rem; font-size: .8rem; }",
        "    #pl-items li { cursor: grab; }",
        "    #pl-items li.pl-drop-target { border-top: 2px solid #8ab4f8; }",
        "    #pl-items .pl-dur { color: #999; font-size: .85rem; margin-left: .6rem; white-space: nowrap; }",
        # Queued-state cues: text/shape changes carry the meaning (color-
        # blind safe); the green tint is only a secondary hint.
        "    .watch-btn.pl-added { color: #7bd88a; border-color: #7bd88a; }",
        "    li.pl-queued .entry-row > a { font-weight: bold; }",
        "    li.pl-queued .entry-row > a::before { content: \"\\2261  \"; color: #7bd88a; }",
        "    li.watched { opacity: .45; }",
        "    .entry-title .pl-save-one { width: 8.5em; margin-right: .45rem; padding: .18rem 0;",
        "      font-variant-numeric: tabular-nums;",
        "      line-height: 1.3; font-family: inherit; font-size: .82rem; font-weight: 600;",
        "      border: 1px solid #34736c; border-radius: .35rem; background: #162a2b; color: #86f3db;",
        "      cursor: pointer; white-space: nowrap; vertical-align: middle; }",
        "    .pl-save-one:enabled:hover { background: #21514d; }",
        "    .pl-save-one:disabled { opacity: .5; cursor: default; }",
        "    li.pl-offline .pl-save-one { background: #103c39; border-color: transparent; opacity: 1; }",
        "    li.watched a { text-decoration: line-through; }",
        "    li.watched .watch-btn { color: #7bd88a; border-color: #7bd88a; }",
        "    footer { margin-top: 2rem; padding-top: 1rem; border-top: 1px solid #333; color: #888; font-size: .85rem; text-align: center; }",
        "    @media (max-width: 600px) {",
        "      li { flex-direction: column; gap: .25rem; align-items: flex-start; }",
        "      li > a { display: block; overflow: visible; }",
        "      .meta { text-align: left; white-space: normal; }",
        "    }",
        "  </style>",
        "</head>",
        "<body>",
        '  <div class="container">',
        "    <header>",
        f"      <h1>{escaped_title}</h1>",
        f'      <p id="library-status">Last updated: {html.escape(now_str)} &mdash; {total} video(s) across {channels} channel(s) '
        '<button class="watch-btn" type="button" id="rebuild-btn" '
        'title="Rescan the download folders and regenerate this page '
        '(takes a moment on large libraries)">Rebuild index</button> '
        '<span class="tool-status" id="rebuild-status"></span></p>',
        '      <p><label for="watch-old-days">Calendar days old</label> '
        '<select id="watch-old-days"><option value="1">1 day</option>'
        '<option value="2" selected>2 days</option></select> '
        '<button class="watch-btn" type="button" id="watch-old" '
        'title="Count calendar dates in this device’s time zone; exclude categories that keep watched files">'
        'Mark watched and remove from playlist</button> '
        '<span class="tool-status" id="watch-old-status" role="status"></span></p>',
        '      <p class="tool-status" id="watch-status"></p>',
        "    </header>",
    ]
    lines.append('    <div id="static-sections">')
    if static:
        lines.extend(['    <section class="static-links" aria-label="Static files">',
                      '      <h2>Static</h2>'])
        for item in static:
            url = static_folder_url(item)
            lines.append(f'      <div data-static-folder="{html.escape(url, quote=True)}">')
            lines.append(f'      <p><a href="{html.escape(url, quote=True)}">{html.escape(item["name"])}</a> '
                         '<button class="watch-btn static-fold" type="button" aria-expanded="true">Hide</button></p>')
            lines.append('      <ul>')
            for media in item.get("media", []):
                subs = html.escape(json.dumps(media["subs"]), quote=True)
                lines.extend([
                    f'        <li data-static="true" data-subs="{subs}">',
                    '          <div class="entry-row">',
                    f'            <a href="{html.escape(media["href"], quote=True)}">{html.escape(media["name"])}</a>',
                    '            <button class="watch-btn pl-add" type="button">+ Playlist</button>',
                    '          </div>',
                    '        </li>',
                ])
            lines.append('      </ul>')
            lines.append('      </div>')
        lines.append('    </section>')
    lines.append('    </div>')

    lines.extend([
        '    <section class="tools">',
        '      <form id="dl-form" autocomplete="off">',
        '        <input type="url" id="dl-url" autocomplete="off" '
        'placeholder="https://www.youtube.com/watch?v=&hellip;" required>',
        '        <select id="dl-quality">',
        '          <option value="720">720p</option>',
        '          <option value="best">Best</option>',
        '          <option value="audio" selected>Audio only</option>',
        '        </select>',
        '        <button type="submit">Download</button>',
        '        <span class="tool-status" id="dl-status"></span>',
        '      </form>',
        '      <details id="config-editor">',
        '        <summary>Edit subscriptions</summary>',
        '        <textarea id="config-text" spellcheck="false"></textarea>',
        '        <button type="button" id="config-save">Save</button>',
        '        <span class="tool-status" id="config-status"></span>',
        '      </details>',
        '      <details id="cookies-editor">',
        '        <summary>Cookies for yt-dlp</summary>',
        '        <p class="tool-status">Used automatically as a retry when a download '
        'fails without cookies. Paste a Netscape cookies.txt export (e.g. from a '
        'browser extension); saving replaces the current cookies, saving an empty '
        'box removes them. Saved cookies are never displayed here.</p>',
        '        <input type="file" id="cookies-file" accept=".txt,text/plain">',
        '        <textarea id="cookies-text" spellcheck="false" '
        'placeholder="# Netscape HTTP Cookie File"></textarea>',
        '        <button type="button" id="cookies-save">Save cookies</button>',
        '        <span class="tool-status" id="cookies-status"></span>',
        '      </details>',
        '    </section>',
    ])

    lines.extend([
        '    <section class="study-shortcut"><button type="button" class="study-open">Flashcards</button>',
        '      <span id="study-save-status" role="status">Lookups are saved automatically.</span></section>',
        *Path(__file__).with_name("learning_export_ui.html").read_text(encoding="utf-8").splitlines(),
        '    <dialog id="study-dialog" aria-labelledby="study-title">',
        '      <button type="button" id="study-close" aria-label="Close flashcards">×</button>',
        '      <h2 id="study-title">Vocabulary &amp; sentence flashcards</h2>',
        '      <p id="study-stats"></p>',
        '      <div><select id="study-kind" aria-label="Card type">',
        '        <option value="all">Words &amp; sentences</option><option value="word">Words</option>',
        '        <option value="sentence">Sentences</option></select>',
        '      <select id="study-target" aria-label="Translation language">',
        '        <option value="all">All languages</option><option value="en">English</option>',
        '        <option value="de">Deutsch</option><option value="es">Español</option>',
        '        <option value="fr">Français</option><option value="zh">中文</option>',
        '        <option value="it">Italiano</option><option value="pt">Português</option>',
        '        <option value="ja">日本語</option><option value="ru">Русский</option></select>',
        '      <select id="study-direction" aria-label="Quiz direction">',
        '        <option value="forward">Translate from original</option>',
        '        <option value="reverse">Recall original</option><option value="mixed">Mix directions</option></select>',
        '      <select id="study-mode" aria-label="Quiz mode">',
        '        <option value="choice">Multiple choice</option><option value="recall">Recall answer</option></select>',
        '      <select id="study-scoring" aria-label="Quiz scoring">',
        '        <option value="auto">Automatic scoring</option><option value="manual">Manual ratings</option></select>',
        '      <button type="button" id="study-next">Random quiz</button></div>',
        '      <section id="study-quiz" hidden><p id="study-prompt"></p>',
        '        <div id="study-question"></div>',
        '        <div id="study-choices" role="group" aria-label="Answer choices" hidden></div>',
        '        <textarea id="study-answer-input" rows="2" placeholder="Your answer (optional)" aria-label="Your answer"></textarea>',
        '        <button type="button" id="study-reveal">Show answer</button>',
        '        <div id="study-solution" hidden></div><p id="study-comparison" role="status"></p>',
        '        <p id="study-context" hidden></p>',
        '        <div id="study-ratings" hidden>',
        '          <button type="button" data-study-rating="again">Forgot</button>',
        '          <button type="button" data-study-rating="hard">Hard</button>',
        '          <button type="button" data-study-rating="good">Remembered</button>',
        '          <button type="button" data-study-rating="easy">Easy</button></div></section>',
        '      <p id="study-status" role="status"></p>',
        '      <details id="study-saved"><summary>Saved vocabulary &amp; sentences</summary>',
        '        <input id="study-search" type="search" placeholder="Search your cards" aria-label="Search cards">',
        '        <div id="study-library"></div></details>',
        '      <p><button type="button" id="study-sync">Copy sync link for another device</button></p>',
        '    </dialog>',
        '    <section class="playlist">',
        '      <h2>Playlist</h2>',
        '      <p id="pl-empty">Empty &mdash; add videos with the + Playlist buttons below.</p>',
        '      <div id="pl-player" hidden>',
        '        <div id="pl-stage">',
        '        <div id="pl-view-tools">',
        '          <button id="pl-landscape" type="button" aria-pressed="false" '
        'title="Landscape view with subtitles, copy, and word translation">Landscape</button>',
        '        </div>',
        '        <video id="pl-video" controls playsinline></video>',
        '        <div id="pl-subs" hidden></div>',
        '        <div id="pl-dict" hidden></div>',
        '        <div id="pl-sentence" role="status" aria-live="polite" hidden style="visibility:hidden"></div>',
        '        <div id="pl-sub-tools">',
        '        <label id="pl-subtitle-label" hidden><span data-i18n="Subtitle language">Subtitle language</span> '
        '<select id="pl-subtitle-language" aria-label="Subtitle language" data-i18n-aria-label="Subtitle language"></select></label>',
        '        <button id="pl-export-learning" type="button" hidden data-i18n="Export learning page">Export learning page</button>',
        '        <button id="pl-copy-subs" type="button" hidden>Copy subtitles</button>',
        '        <button id="pl-translate-sentence" type="button" hidden disabled>Translate sentence</button>',
        '        <button type="button" class="study-open">Flashcards</button>',
        '        <select id="pl-dict-to" title="Translation target language" hidden>',
        '          <option value="en">to English</option>',
        '          <option value="de">to Deutsch</option>',
        '          <option value="es">to Español</option>',
        '          <option value="fr">to Français</option>',
        '          <option value="zh">to 中文</option>',
        '          <option value="it">to Italiano</option>',
        '          <option value="pt">to Português</option>',
        '          <option value="ja">to 日本語</option>',
        '          <option value="ru">to Русский</option>',
        '        </select>',
        '        <span id="pl-copy-status" role="status"></span>',
        '        </div>',
        '        <div id="pl-now"></div>',
        '        </div>',
        '      </div>',
        '      <div class="pl-controls">',
        '        <button type="button" id="pl-play">Play</button>',
        '        <button type="button" id="pl-add-all" '
        'title="Shuffle the current playlist (keeps the playing item first)">Shuffle all</button>',
        '        <button type="button" id="pl-add-latest" '
        'title="Queue the Latest section in listed order (excluding watched)">Add latest</button>',
        '        <button type="button" id="pl-clear">Clear</button>',
        '        <button type="button" id="pl-preload" '
        'title="Cache all playlist files on this device for offline playback">Preload offline</button>',
        '        <button type="button" id="pl-pause-auto" hidden>Pause preload</button>',
        '        <span id="pl-wifi-timer"><span id="pl-wifi-duration" hidden>',
        '          <label><input id="pl-wifi-hours" aria-label="Wi-Fi timer hours" type="number" inputmode="numeric" min="0" value="5" required> h</label>',
        '          <label><input id="pl-wifi-minutes" aria-label="Wi-Fi timer minutes" type="number" inputmode="numeric" min="0" max="59" value="0" required> min</label>',
        '        </span><button type="button" id="pl-wifi-confirm" hidden aria-pressed="false">I’m on Wi-Fi</button></span>',
        '        <small id="pl-wifi-note"></small>',
        '        <label title="On the next manual preload, fetch fresh subtitles and word dictionaries for this playlist">'
        '<input type="checkbox" id="pl-refresh-extras" autocomplete="off"> Refresh subtitles &amp; dictionaries</label>',
        '        <button type="button" id="pl-clearcache" '
        'title="Remove all cached media and the offline page copy from this device">Clear cache</button>',
        '        <span id="pl-offline-status" role="status"></span>',
        '        <button type="button" id="pl-download" '
        'title="Download every playlist file to this device">Download playlist</button>',
        '        <span class="pl-block">',
        '        <button type="button" id="pl-spanish" '
        'title="On: play only the Spanish videos on repeat; Autowatch is '
        'suspended and Add latest / Auto-add latest pick up Spanish '
        'videos only">Spanish</button>',
        '        <label><input type="checkbox" id="pl-repeat"> Repeat</label>',
        '        <label><input type="checkbox" id="pl-autowatch" '
        'title="Mark playlist items as watched once they have played to the end, or when you switch to another item"> Autowatch</label>',
        '        <label><input type="checkbox" id="pl-autolatest" '
        'title="Queue new videos after the first item on Wi-Fi, or at the end otherwise"> Auto-add latest</label>',
        '        </span>',
        '      </div>',
        '      <ul id="pl-items"></ul>',
        '    </section>',
    ])

    def entry_lines(entry, show_channel=False):
        href = urllib.parse.quote(entry["rel"], safe="/") + "?v=" + str(int(entry["mtime"]))
        size = format_size(entry["size"])
        mtime_str = datetime.fromtimestamp(entry["mtime"]).strftime("%Y-%m-%d %H:%M")
        meta_parts = [mtime_str, size]
        if entry.get("duration"):
            meta_parts.insert(0, format_duration(entry["duration"]))
        if show_channel:
            meta_parts.insert(0, html.escape(entry.get("channel", "")))
        data_attr = f' data-id="{entry_id(entry)}"'
        data_attr += f' data-added="{entry["mtime"]}"'
        if entry.get("channel", entry["rel"].split("/")[0]) in keep_channels:
            data_attr += ' data-keep-watched="true"'
        # Latest entries carry their channel so collapsing a section can
        # also hide them there (see applyLatestVisibility in the page JS).
        if show_channel:
            data_attr += f' data-channel="{html.escape(entry.get("channel", ""))}"'
            # Latest must carry the same subfolder key used by the channel
            # subgroup controls so folding a subgroup can hide its duplicate
            # entry here without folding the whole channel.
            parts = entry["rel"].split("/")
            subfolder = "/".join(parts[1:-1]) if len(parts) > 2 else ""
            data_attr += f' data-sub="{html.escape(subfolder, quote=True)}"'
        # Entries older than settings.watchlist_max_age_days are tagged
        # "old" and start hidden; the section's "Show all" button (JS)
        # reveals them.
        old_attr = ' class="old" hidden' if entry.get("old") else ""
        # Subtitle sidecars (see scan_downloads): {lang: url} JSON for the
        # playlist player's <track> elements.
        subs_attr = ""
        if entry.get("subs"):
            subs_json = json.dumps({
                lang: urllib.parse.quote(rel, safe="/")
                for lang, rel in entry["subs"].items()
            })
            subs_attr = " data-subs='" + subs_json.replace("'", "&#39;") + "'"
        dur_attr = ""
        if entry.get("duration"):
            dur_attr = f' data-dur="{int(entry["duration"])}"'
        # "watch-toggle" is the unambiguous hook for the watched-mark JS:
        # both buttons carry "watch-btn" for styling, so a plain
        # querySelector(".watch-btn") would grab whichever comes first.
        watch_btn = (
            '          <button class="watch-btn watch-toggle" type="button">Mark watched</button>'
        )
        pl_add_btn = (
            '          <button class="watch-btn pl-add" type="button">+ Playlist</button>'
        )
        subtitle_btn = None
        if VIDEO_ID_RE.search(entry["name"]):
            subtitle_attrs = (
                'disabled title="Already has subtitles"' if entry.get("subs") else
                'title="Download subtitles, with auto-generated captions as fallback"'
            )
            subtitle_btn = (
                '          <button class="watch-btn subtitle-download" type="button" '
                'data-action="/subtitle-download" '
                f'{subtitle_attrs}>⇩ Subtitles</button>'
            )
        # One toggle button per entry: a file with a video stream can be
        # stripped to audio-only (local ffmpeg), an audio-only file with a
        # real YouTube ID can be upgraded by downloading the video stream.
        # Audio-only files without an ID offer neither.
        eid = entry_id(entry)
        if entry.get("has_video"):
            media_toggle_btn = (
                '          <button class="watch-btn media-toggle" type="button" '
                'data-action="/audio-convert" '
                'title="Strip the video stream, keep audio only (local ffmpeg)">⇩ Audio</button>'
            )
        elif eid.startswith("m"):
            media_toggle_btn = None
        else:
            media_toggle_btn = (
                '          <button class="watch-btn media-toggle" type="button" '
                'data-action="/video-upgrade" '
                'title="Download the video stream and merge it in">⇩ Video</button>'
            )
        return [line for line in [
            f"        <li{data_attr}{old_attr}{subs_attr}{dur_attr}>",
            '          <div class="entry-row">',
            (
                f'            <a href="{href}" title="{html.escape(entry["name"])}">'
                f"{html.escape(entry['name'])}</a>"
            ),
            '            <div class="entry-col">',
            '              <span class="entry-actions">',
            pl_add_btn,
            watch_btn,
            media_toggle_btn,
            subtitle_btn,
            '              </span>',
            f'              <span class="entry-meta">{" &middot; ".join(meta_parts)}</span>',
            '            </div>',
            '          </div>',
            "        </li>",
        ] if line]

    lines.append('    <div id="video-sections">')
    if latest:
        lines.append('    <section class="channel latest">')
        lines.append('      <h2>🆕 Latest <button class="watch-btn latest-toggle" type="button" aria-expanded="false">Show</button></h2>')
        lines.append('      <ul hidden>')
        for entry in latest:
            lines.extend(entry_lines(entry, show_channel=True))
        lines.append('      </ul>')
        lines.append('    </section>')

    for channel, entries in groups.items():
        lines.append(f'    <section class="channel" data-channel="{html.escape(channel)}">')
        # Per-section controls (wired up in JS): Hide/Show collapses the
        # whole list; Show all reveals entries tagged "old" (older than
        # settings.watchlist_max_age_days), rendered only when the
        # section actually has any.
        old_btn = (
            '<button class="watch-btn sec-old" type="button" '
            'title="Also list files older than the configured watchlist window">'
            'Show all</button>'
        ) if any(e.get("old") for e in entries) else ""
        lines.append(
            f'      <h2>{html.escape(channel)} '
            f'<span class="sec-actions">'
            f'<button class="watch-btn sec-fold" type="button">Hide</button>'
            f'{old_btn}</span></h2>'
        )
        # Channels whose files live in sub-folders are split into
        # sub-groups (one per folder, each with its own Hide/Show all
        # controls, wired up in JS); flat channels keep a single list.
        # The .chan-body wrapper is what the section's Hide collapses.
        subgroups = []
        sub_index = {}
        for entry in entries:
            parts = entry["rel"].split("/")
            key = "/".join(parts[1:-1]) if len(parts) > 2 else ""
            if key not in sub_index:
                sub_index[key] = len(subgroups)
                subgroups.append((key, []))
            subgroups[sub_index[key]][1].append(entry)
        lines.append('      <div class="chan-body">')
        if len(subgroups) > 1:
            for key, sub_entries in subgroups:
                title = key.replace("/", " / ") if key else "(top level)"
                sub_old_btn = (
                    '<button class="watch-btn sub-old" type="button" '
                    'title="Also list this folder\'s files older than the '
                    'watchlist window">Show all</button>'
                ) if any(e.get("old") for e in sub_entries) else ""
                lines.append(
                    f'      <div class="subgroup" data-sub="{html.escape(key)}">'
                )
                lines.append(
                    f'        <h3>{html.escape(title)} '
                    f'<span class="sub-actions">'
                    f'<button class="watch-btn sub-queue" type="button" '
                    f'title="Queue every video of this folder (including '
                    f'folded and old entries, excluding watched)">'
                    f'+ Playlist</button>'
                    f'<button class="watch-btn sub-fold" type="button">Hide</button>'
                    f'{sub_old_btn}</span></h3>'
                )
                lines.append("      <ul>")
                for entry in sub_entries:
                    lines.extend(entry_lines(entry))
                lines.append("      </ul>")
                lines.append("      </div>")
        else:
            lines.append("      <ul>")
            for entry in entries:
                lines.extend(entry_lines(entry))
            lines.append("      </ul>")
        lines.append("      </div>")
        lines.append("    </section>")
    lines.append("    </div>")
    lines.extend([
        "    <footer>Generated by ytwatcher</footer>",
        "  </div>",
        f"<!-- index-fingerprint: {fp} -->",
        "<script>",
        "(function () {",
        '  var API = "/ytwatcher/api";',
        f'  var currentFingerprint = "{fp}";',
        '  var KEY = "ytwatcher:watched";',
        "  function load() {",
        "    try { return new Set(JSON.parse(localStorage.getItem(KEY) || '[]')); }",
        "    catch (e) { return new Set(); }",
        "  }",
        "  function save(s) { localStorage.setItem(KEY, JSON.stringify(Array.from(s))); }",
        "  var watched = load();",
        *Path(__file__).with_name("watched_sync.js").read_text(encoding="utf-8").splitlines(),
        *Path(__file__).with_name("offline_cache_expiry.js").read_text(encoding="utf-8").splitlines(),
        "  // Per-section UI state (collapsed / show-old), keyed by channel",
        "  // name and persisted across reloads and library refreshes.",
        '  var SEC_KEY = "ytwatcher:section-state";',
        "  var secState = {};",
        "  try { secState = JSON.parse(localStorage.getItem(SEC_KEY) || '{}') || {}; }",
        "  catch (e) { secState = {}; }",
        "  function secStateSave() {",
        "    localStorage.setItem(SEC_KEY, JSON.stringify(secState));",
        "  }",
        "  // Per-subgroup UI state (collapsed / show-old) for channels with",
        "  // sub-folders, keyed by \"channel|folder\".",
        '  var SUB_KEY = "ytwatcher:subgroup-state";',
        "  var subState = {};",
        "  try { subState = JSON.parse(localStorage.getItem(SUB_KEY) || '{}') || {}; }",
        "  catch (e) { subState = {}; }",
        "  function subStateSave() {",
        "    localStorage.setItem(SUB_KEY, JSON.stringify(subState));",
        "  }",
        "  // Collapsing a section or one of its subfolders also hides its",
        "  // entries in Latest. Watched entries drop out immediately",
        "  // (the server omits them at the next index rebuild; this",
        "  // covers the time in between).",
        "  var latestVisible = false;",
        "  function applyLatestVisibility() {",
        '    document.querySelectorAll("section.latest li[data-channel]").forEach(function (li) {',
        "      var st = secState[li.dataset.channel] || {};",
        "      var subCollapsed = false;",
        '      document.querySelectorAll("#video-sections section[data-channel]").forEach(function (sec) {',
        "        if (sec.dataset.channel !== li.dataset.channel) return;",
        '        sec.querySelectorAll(".subgroup").forEach(function (sub) {',
        "          if ((sub.dataset.sub || \"\") !== (li.dataset.sub || \"\")) return;",
        '          var key = li.dataset.channel + "|" + (li.dataset.sub || "");',
        "          subCollapsed = !!(subState[key] || {}).collapsed;",
        "        });",
        "      });",
        "      li.hidden = !!st.collapsed || subCollapsed || watched.has(li.dataset.id);",
        "    });",
        "  }",
        '  var watchStatus = document.getElementById("watch-status");',
        "  var watchedSnapshotGeneration;",
        "  // Sync queued local changes first, then overlay any still pending",
        "  // intent on the server snapshot. Offline changes survive reloads.",
        "  plWatchedFlush().then(function () {",
        "    watchedSnapshotGeneration = plCacheExpiryGeneration;",
        '    return fetch(API + "/watched", {cache: "no-store"});',
        "  }).then(function (r) {",
        '    if (!r.ok) throw new Error("HTTP " + r.status);',
        "    return r.json();",
        "  }).then(function (d) {",
        "    if (watchedSnapshotGeneration !== plCacheExpiryGeneration) return;",
        "    plWatchedApplyRemote(d);",
        "    plCacheExpiryRefresh();",
        "    // Drop playlist entries whose files are gone: watched-marked",
        "    // files are deleted or moved to watched/ at the next scan",
        "    // round, leaving dead links in the stored playlist.",
        "    var serverWatched = watched;",
        "    var playing = plIndex >= 0 ? pl[plIndex] : null;",
        "    pl = pl.filter(function (item) {",
        "      var id = plItemId(item);",
        "      return !id || !serverWatched.has(id);",
        "    });",
        "    if (playing) {",
        "      plIndex = pl.indexOf(playing);",
        "      if (plIndex < 0) { plVideo.pause(); plPlayer.hidden = true; }",
        "    }",
        "    plSave();",
        "    plRender();",
        "    applyAll();",
        "  }).catch(function () {});",
        "  var dlForm = document.getElementById(\"dl-form\");",
        "  var dlStatus = document.getElementById(\"dl-status\");",
        "  function pollDownloads(jobId) {",
        "    fetch(API + \"/downloads\").then(function (r) { return r.json(); }).then(function (data) {",
        "      var job = null;",
        "      (data.jobs || []).forEach(function (j) { if (j.id === jobId) job = j; });",
        "      if (!job) { dlStatus.textContent = \"\"; return; }",
        "      if (job.status === \"running\") {",
        "        dlStatus.textContent = \"downloading\\u2026\";",
        "        setTimeout(function () { pollDownloads(jobId); }, 3000);",
        "      } else if (job.status === \"done\") {",
        "        dlStatus.textContent = \"done \\u2014 reloading\\u2026\";",
        "        // Queue the just-downloaded file right behind the currently",
        "        // playing item: the reload below restores the playlist and",
        "        // the marker is consumed after the page has loaded again.",
        "        localStorage.setItem(\"ytwatcher:pl-queue-next\", job.video_id || \"latest\");",
        "        setTimeout(function () { location.reload(); }, 1500);",
        "      } else {",
        "        dlStatus.textContent = \"failed: \" + (job.error || \"unknown error\");",
        "      }",
        "    }).catch(function () {",
        "      setTimeout(function () { pollDownloads(jobId); }, 5000);",
        "    });",
        "  }",
        "  function vuFail(btn, message) {",
        "    btn.textContent = \"failed\";",
        "    btn.title = message;",
        "    setTimeout(function () {",
        "      btn.disabled = false;",
        "      btn.textContent = btn.dataset.label || \"\\u21e9 Video\";",
        "    }, 5000);",
        "  }",
        "  function pollVideoUpgrade(btn, jobId) {",
        "    fetch(API + \"/downloads\").then(function (r) { return r.json(); }).then(function (data) {",
        "      var job = null;",
        "      (data.jobs || []).forEach(function (j) { if (j.id === jobId) job = j; });",
        "      if (!job || job.status === \"running\") {",
        "        setTimeout(function () { pollVideoUpgrade(btn, jobId); }, 3000);",
        "      } else if (job.status === \"done\") {",
        "        btn.disabled = false;",
        "        btn.textContent = btn.dataset.label || \"\\u21e9 Video\";",
        "        refreshAvailableVideos();",
        "      } else {",
        "        vuFail(btn, job.error || \"unknown error\");",
        "      }",
        "    }).catch(function () {",
        "      setTimeout(function () { pollVideoUpgrade(btn, jobId); }, 5000);",
        "    });",
        "  }",
        "  dlForm.addEventListener(\"submit\", function (ev) {",
        "    ev.preventDefault();",
        '    var urlInput = document.getElementById("dl-url");',
        "    var url = urlInput.value.trim();",
        "    var quality = document.getElementById(\"dl-quality\").value;",
        "    if (!url) return;",
        "    dlStatus.textContent = \"starting\\u2026\";",
        "    fetch(API + \"/download\", {",
        "      method: \"POST\",",
        "      headers: { \"Content-Type\": \"application/json\" },",
        "      body: JSON.stringify({ url: url, quality: quality }),",
        "    }).then(function (r) {",
        "      if (!r.ok) return r.json().then(function (d) { throw new Error(d.error || (\"HTTP \" + r.status)); });",
        "      return r.json();",
        "    }).then(function (d) {",
        '      if (urlInput.value.trim() === url) urlInput.value = "";',
        "      dlStatus.textContent = \"downloading\\u2026\";",
        "      pollDownloads(d.job_id);",
        "    }).catch(function (e) {",
        "      dlStatus.textContent = \"failed: \" + e.message;",
        "    });",
        "  });",
        "  document.getElementById(\"rebuild-btn\").addEventListener(\"click\", function () {",
        "    var btn = this;",
        "    var status = document.getElementById(\"rebuild-status\");",
        "    btn.disabled = true;",
        "    status.textContent = \"rebuilding\u2026\";",
        "    fetch(API + \"/rebuild-index\", { method: \"POST\" }).then(function (r) {",
        "      return r.json().then(function (d) {",
        "        if (!r.ok) throw new Error(d.error || (\"HTTP \" + r.status));",
        "        return d;",
        "      });",
        "    }).then(function (d) {",
        "      status.textContent = \"done: \" + d.videos + \" videos, \" + d.channels + \" channels\" + (d.changed ? \"\" : \" (unchanged)\");",
        "      refreshAvailableVideos();",
        "    }).catch(function (e) {",
        "      status.textContent = \"failed: \" + (e.message || e);",
        "    }).finally(function () {",
        "      btn.disabled = false;",
        "    });",
        "  });",
        "  var configEditor = document.getElementById(\"config-editor\");",
        "  var configText = document.getElementById(\"config-text\");",
        "  var configStatus = document.getElementById(\"config-status\");",
        "  var configLoaded = false;",
        "  configEditor.addEventListener(\"toggle\", function () {",
        "    if (!configEditor.open || configLoaded) return;",
        "    configStatus.textContent = \"loading\\u2026\";",
        "    fetch(API + \"/config\").then(function (r) { return r.text(); }).then(function (text) {",
        "      configText.value = text;",
        "      configLoaded = true;",
        "      configStatus.textContent = \"\";",
        "    }).catch(function () { configStatus.textContent = \"could not load config\"; });",
        "  });",
        "  document.getElementById(\"config-save\").addEventListener(\"click\", function () {",
        "    configStatus.textContent = \"saving\\u2026\";",
        "    fetch(API + \"/config\", {",
        "      method: \"POST\",",
        "      headers: { \"Content-Type\": \"text/plain\" },",
        "      body: configText.value,",
        "    }).then(function (r) {",
        "      if (r.ok) { configStatus.textContent = \"saved \\u2014 applies from the next scan round\"; return; }",
        "      return r.json().then(function (d) {",
        "        configStatus.textContent = \"not saved: \" + (d.problems || [d.error || (\"HTTP \" + r.status)]).join(\"; \");",
        "      });",
        "    }).catch(function () { configStatus.textContent = \"save failed (API unreachable)\"; });",
        "  });",
        "  document.getElementById(\"cookies-file\").addEventListener(\"change\", function () {",
        "    var f = this.files[0];",
        "    if (!f) return;",
        "    f.text().then(function (text) {",
        "      document.getElementById(\"cookies-text\").value = text;",
        "      cookiesStatus.textContent = \"loaded \" + f.name + \" \\u2014 click Save cookies\";",
        "    });",
        "  });",
        "  var cookiesEditor = document.getElementById(\"cookies-editor\");",
        "  var cookiesText = document.getElementById(\"cookies-text\");",
        "  var cookiesStatus = document.getElementById(\"cookies-status\");",
        "  var cookiesLoaded = false;",
        "  function showCookiesState(d) {",
        "    cookiesStatus.textContent = d.set ? (\"cookies set (\" + d.lines + \" cookies)\") : \"no cookies set\";",
        "  }",
        "  cookiesEditor.addEventListener(\"toggle\", function () {",
        "    if (!cookiesEditor.open || cookiesLoaded) return;",
        "    fetch(API + \"/cookies\").then(function (r) { return r.json(); }).then(function (d) {",
        "      cookiesLoaded = true;",
        "      showCookiesState(d);",
        "    }).catch(function () { cookiesStatus.textContent = \"could not query cookies state\"; });",
        "  });",
        "  document.getElementById(\"cookies-save\").addEventListener(\"click\", function () {",
        "    cookiesStatus.textContent = \"saving\\u2026\";",
        "    fetch(API + \"/cookies\", {",
        "      method: \"POST\",",
        "      headers: { \"Content-Type\": \"text/plain\" },",
        "      body: cookiesText.value,",
        "    }).then(function (r) {",
        "      return r.json().then(function (d) {",
        "        if (!r.ok) { cookiesStatus.textContent = \"not saved: \" + (d.error || (\"HTTP \" + r.status)); return; }",
        "        cookiesText.value = \"\";",
        "        showCookiesState(d);",
        "      });",
        "    }).catch(function () { cookiesStatus.textContent = \"save failed (API unreachable)\"; });",
        "  });",
        "  var PL_KEY = \"ytwatcher:playlist\";",
        "  var PL_REPEAT_KEY = \"ytwatcher:playlist-repeat\";",
        "  var PL_AUTOWATCH_KEY = \"ytwatcher:playlist-autowatch\";",
        "  var PL_AUTOLATEST_KEY = \"ytwatcher:playlist-autolatest\";",
        "  var PL_SPANISH_KEY = \"ytwatcher:playlist-spanish\";",
        "  var PL_SPANISH_PREV_KEY = \"ytwatcher:playlist-spanish-prev\";",
        "  function plLoad() {",
        "    try { return JSON.parse(localStorage.getItem(PL_KEY) || \"[]\"); }",
        "    catch (e) { return []; }",
        "  }",
        "  var pl = plLoad();",
        "  function plSave() { localStorage.setItem(PL_KEY, JSON.stringify(pl)); plWifiCheck(); }",
        "  var plItems = document.getElementById(\"pl-items\");",
        "  var plEmpty = document.getElementById(\"pl-empty\");",
        "  var plPlayer = document.getElementById(\"pl-player\");",
        "  var plVideo = document.getElementById(\"pl-video\");",
        "  var plNow = document.getElementById(\"pl-now\");",
        "  var plSubsEl = document.getElementById(\"pl-subs\");",
        '  var plCopySubs = document.getElementById("pl-copy-subs");',
        '  var plCopyStatus = document.getElementById("pl-copy-status");',
        "  var plDictEl = document.getElementById(\"pl-dict\");",
        '  var plDictToSel = document.getElementById("pl-dict-to");',
        '  var plSentenceEl = document.getElementById("pl-sentence");',
        '  var plSentenceBtn = document.getElementById("pl-translate-sentence");',
        *Path(__file__).with_name("flashcards_ui.js").read_text(encoding="utf-8").splitlines(),
        '  var study = initStudy(API, function () { plVideo.pause(); if (plLandscapeOn) plExitLandscape(); });',
        *r"""
  // Rotate the whole player when the viewport stays portrait (rotation
  // lock), retaining the actual caption nodes and all their tools.
  // Android can fullscreen this container; iPhone uses the page overlay.
  var plLandscapeBtn = document.getElementById("pl-landscape");
  var plStage = document.getElementById("pl-stage");
  var plLandscapeOn = false;
  var plLandscapeFullscreen = false;
  function plSizeLandscape() {
    if (!plLandscapeOn) return;
    var vp = window.visualViewport;
    var fullscreen = document.fullscreenElement === plPlayer;
    var w = !fullscreen && vp ? vp.width : window.innerWidth;
    var h = !fullscreen && vp ? vp.height : window.innerHeight;
    var x = !fullscreen && vp ? vp.offsetLeft : 0;
    var y = !fullscreen && vp ? vp.offsetTop : 0;
    var portrait = h > w;
    plStage.style.setProperty("--pl-view-x", (x + w / 2) + "px");
    plStage.style.setProperty("--pl-view-y", (y + h / 2) + "px");
    plStage.style.setProperty("--pl-view-width", (portrait ? h : w) + "px");
    plStage.style.setProperty("--pl-view-height", (portrait ? w : h) + "px");
    plStage.style.setProperty("--pl-view-angle", portrait ? "90deg" : "0deg");
  }
  function plExitLandscape() {
    plLandscapeOn = false;
    plLandscapeFullscreen = false;
    plPlayer.classList.remove("pl-landscape");
    document.body.classList.remove("pl-landscape-open");
    plLandscapeBtn.textContent = "Landscape";
    plLandscapeBtn.setAttribute("aria-pressed", "false");
    if (document.fullscreenElement === plPlayer && document.exitFullscreen) {
      document.exitFullscreen().catch(function () {});
    }
  }
  plLandscapeBtn.addEventListener("click", function () {
    if (plLandscapeOn) { plExitLandscape(); return; }
    plLandscapeOn = true;
    plPlayer.classList.add("pl-landscape");
    document.body.classList.add("pl-landscape-open");
    plLandscapeBtn.textContent = "Exit landscape";
    plLandscapeBtn.setAttribute("aria-pressed", "true");
    plSizeLandscape();
    // Fullscreen the container, so copy and translation remain available.
    // A denied/unsupported request still leaves a usable landscape overlay.
    if (plPlayer.requestFullscreen && !document.fullscreenElement) {
      try {
        plPlayer.requestFullscreen().then(function () {
          if (!plLandscapeOn) { plExitLandscape(); return; }
          plLandscapeFullscreen = document.fullscreenElement === plPlayer;
          plSizeLandscape();
        }).catch(function () { plSizeLandscape(); });
      } catch (e) { plSizeLandscape(); }
    }
  });
  document.addEventListener("fullscreenchange", function () {
    if (document.fullscreenElement === plPlayer) {
      plLandscapeFullscreen = true;
      plSizeLandscape();
    } else if (plLandscapeFullscreen) {
      plExitLandscape();
    }
  });
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && plLandscapeOn) plExitLandscape();
  });
  window.addEventListener("resize", plSizeLandscape);
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", plSizeLandscape);
    window.visualViewport.addEventListener("scroll", plSizeLandscape);
  }
  // Empty/stopped playlists hide the player: also restore the page view.
  new MutationObserver(function () {
    if (plPlayer.hidden && plLandscapeOn) plExitLandscape();
    if (plPlayer.hidden) plSentenceClear();
  }).observe(plPlayer, { attributes: true, attributeFilter: ["hidden"] });
""".strip().splitlines(),
        *r"""
  var plSentenceRequest = 0;
  var plSentenceWanted = "";
  var plSentenceFrom = "";
  var plSentenceTimeline = null;
  var plSentenceCueSource = null;
  var plSentenceCueLanguage = "";
  var plSentenceCueCount = 0;
  function plSentenceClear() {
    ++plSentenceRequest;
    plSentenceWanted = "";
    plSentenceFrom = "";
    plSentenceEl.textContent = "";
    plSentenceEl.style.visibility = "hidden";
  }
  function plSentenceShow(original, translation, from, to) {
    var source = document.createElement("div");
    source.className = "pl-sentence-original";
    source.textContent = original;
    var target = document.createElement("div");
    target.textContent = translation;
    plSentenceEl.replaceChildren(source, target);
    if (from && navigator.onLine !== false) {
      var google = document.createElement("a");
      var sourceLanguage = from.split("-")[0], targetLanguage = (to || "en").split("-")[0];
      google.href = "https://translate.google.com/?" + new URLSearchParams({
        sl: sourceLanguage === "zh" ? "zh-CN" : sourceLanguage,
        tl: targetLanguage === "zh" ? "zh-CN" : targetLanguage, text: original, op: "translate"
      });
      google.target = "_blank"; google.rel = "noopener noreferrer";
      google.addEventListener("click", function () { plVideo.pause(); });
      if (window.YtLessonI18n) window.YtLessonI18n.text(google, "Open Google Translate");
      else google.textContent = "Open Google Translate";
      plSentenceEl.appendChild(google);
    }
    plSentenceEl.scrollTop = 0;
    plSentenceEl.style.visibility = "visible";
  }
  function plSentenceData() {
    var language = plSubLang || "es", cues = plSubCues;
    if (!plVideo.classList.contains("audio-only")) {
      cues = null;
      Array.from(plVideo.textTracks).some(function (track) {
        if (track.mode !== "showing" || !track.cues) return false;
        language = track.language || language;
        cues = track.cues;
        return true;
      });
    }
    if (!cues || !cues.length) return null;
    if (cues === plSentenceCueSource && language === plSentenceCueLanguage && cues.length === plSentenceCueCount) return plSentenceTimeline;
    var text = "", ranges = [], cueList = Array.from(cues);
    // Rolling tracks also contain brief transition cues without inline timestamps.
    var rollingTrack = cueList.some(function (cue) {
      return cue.rolling || /<\d{2}:\d{2}(?::\d{2})?\.\d{3}>/.test(cue.text || "");
    });
    cueList.forEach(function (cue) {
      var raw = cue.text || "";
      var line = plDecodeEntities(raw.replace(/<[^>]+>/g, "").replace(/(^|\n)>+\s*/g, "$1"));
      line = line.replace(/\s+/g, " ").trim();
      if (!line) return;
      var next = line.split(" "), overlap = 0;
      if (rollingTrack && text) {
        var previous = text.split(" ");
        for (var count = Math.min(previous.length, next.length); count > 0; --count) {
          if (previous.slice(-count).join(" ") === next.slice(0, count).join(" ")) {
            overlap = next.slice(0, count).join(" ").length;
            break;
          }
        }
      }
      var start = overlap ? text.length - overlap : text.length + (text ? 1 : 0);
      var addition = overlap ? line.slice(overlap).trim() : line;
      if (addition) text += (text ? " " : "") + addition;
      ranges.push({start: start, end: text.length,
        from: cue.start === undefined ? cue.startTime : cue.start,
        to: cue.end === undefined ? cue.endTime : cue.end});
    });
    var sentences = [];
    if (window.Intl && Intl.Segmenter) {
      try {
        Array.from(new Intl.Segmenter(language.split("-")[0], {granularity: "sentence"}).segment(text)).forEach(function (part) {
          sentences.push({start: part.index, end: part.index + part.segment.length, text: part.segment.trim()});
        });
      } catch (e) { /* unsupported language: use punctuation below */ }
    }
    if (!sentences.length) {
      var pattern = /[^.!?。！？]+(?:[.!?。！？]+["'»”]*\s*|$)/g, match;
      while ((match = pattern.exec(text))) {
        sentences.push({start: match.index, end: pattern.lastIndex, text: match[0].trim()});
      }
    }
    plSentenceCueSource = cues;
    plSentenceCueLanguage = language;
    plSentenceCueCount = cues.length;
    plSentenceTimeline = {ranges: ranges, sentences: sentences};
    return plSentenceTimeline;
  }
  function plCurrentSentence() {
    var data = plSentenceData(), now = plVideo.currentTime;
    if (!data) return plSubsEl.textContent.trim();
    var active = data.ranges.filter(function (r) { return r.from <= now && now < r.to; });
    // Audio captions display the last active cue; video mirrors all active cues.
    if (plVideo.classList.contains("audio-only")) active = active.slice(-1);
    if (!active.length) return plSubsEl.textContent.trim();
    // Include every sentence touched by the displayed subtitle, expanding
    // fragments backward/forward to punctuation across surrounding cues.
    var sentences = data.sentences.filter(function (sentence) {
      return active.some(function (range) { return sentence.start < range.end && range.start < sentence.end; });
    });
    return sentences.length ? sentences.map(function (sentence) { return sentence.text; }).join(" ") :
      plSubsEl.textContent.trim();
  }
  async function plTranslateSentence(text, from) {
    if (!text) return;
    plVideo.pause();
    var request = ++plSentenceRequest;
    plSentenceWanted = text;
    plSentenceFrom = from;
    var to = plDictToSel.value || "en";
    plSentenceShow(text, "Translating…", from, to);
    try {
      var response = await fetch(API + "/translate-sentence", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({text: text, from: from, to: to})
      });
      var job = await response.json();
      if (!response.ok) throw new Error(job.error || "Translation unavailable");
      var deadline = Date.now() + 390000;
      while (request === plSentenceRequest && (job.status === "queued" || job.status === "translating")) {
        if (Date.now() > deadline) throw new Error("Translation timed out. Try again.");
        await new Promise(function (resolve) { setTimeout(resolve, 1000); });
        if (request !== plSentenceRequest) return;
        response = await fetch(API + "/sentence-translation?id=" + encodeURIComponent(job.id), {cache: "no-store"});
        job = await response.json();
        if (!response.ok) throw new Error(job.error || "Translation unavailable");
      }
      if (request !== plSentenceRequest) return;
      if (job.status !== "done") throw new Error(job.error || "Translation failed. Try again.");
      plSentenceShow(text, job.translation);
      study.record({kind: "sentence", source: text, translation: job.translation,
        src: from, dst: plDictToSel.value || "en", context: text,
        video_title: plIndex >= 0 && pl[plIndex] ? pl[plIndex].name : "",
        video_href: plIndex >= 0 && pl[plIndex] ? pl[plIndex].href : ""});
    } catch (e) {
      if (request === plSentenceRequest) plSentenceShow(text, e.message || "Translation unavailable", from, to);
    }
  }
  plSentenceBtn.addEventListener("click", function () {
    plTranslateSentence(plCurrentSentence(), plSubLang || "es");
  });
""".strip().splitlines(),
        '  try {',
        '    var savedDictTo = localStorage.getItem("ytwatcher:dict-to");',
        '    if (savedDictTo) plDictToSel.value = savedDictTo;',
        '  } catch (e) {}',
        '  plDictToSel.addEventListener("change", function () {',
        '    try { localStorage.setItem("ytwatcher:dict-to", plDictToSel.value); } catch (e) {}',
        '    if (plDictWord && !plDictEl.hidden) plDictLookup(plDictWord, plDictFrom);',
        '    if (plSentenceWanted) plTranslateSentence(plSentenceWanted, plSentenceFrom);',
        "  });",
        "  function plSetSubtitleText(text) {",
        "    // Keep the DOM intact between cue changes so selection survives.",
        "    if (plSubsEl.textContent !== text) {",
        "      plSubsEl.textContent = \"\";",
        "      if (text) {",
        "        text.split(/(\\s+)/).forEach(function (part) {",
        "          if (!part) return;",
        "          if (/^\\s+$/.test(part)) {",
        "            plSubsEl.appendChild(document.createTextNode(part));",
        "            return;",
        "          }",
        "          var span = document.createElement(\"span\");",
        "          span.className = \"pl-sub-word\";",
        "          span.textContent = part;",
        "          plSubsEl.appendChild(span);",
        "        });",
        "      }",
        "      plSubsEl.scrollTop = 0;",
        '      plCopyStatus.textContent = "";',
        "    }",
        '    plSubsEl.style.visibility = text ? "visible" : "hidden";',
        '    plSentenceBtn.disabled = !text;',
        '    if (plSentenceWanted && (!text || plCurrentSentence() !== plSentenceWanted)) plSentenceClear();',
        "    if (!text) plDictClear();",
        "  }",
        '  var plDictWord = "";',
        '  var plDictFrom = "";',
        '  var plDictRequest = 0;',
        '  function plDictClear() {',
        '    plDictWord = "";',
        '    plDictFrom = "";',
        '    ++plDictRequest;',
        '    plDictEl.hidden = true;',
        '  }',
        "  function plDictShow(word, html) {",
        "    plDictEl.innerHTML = \"<button id=\\\"pl-dict-close\\\" type=\\\"button\\\">\\u00d7</button>\" +",
        "      \"<span class=\\\"pl-dict-word\\\"></span><span class=\\\"pl-dict-body\\\"></span>\";",
        "    plDictEl.querySelector(\".pl-dict-word\").textContent = word;",
        "    plDictEl.querySelector(\".pl-dict-body\").innerHTML = html;",
        "    plDictEl.hidden = false;",
        "    plDictEl.querySelector(\"#pl-dict-close\").addEventListener(\"click\", function () {",
        "      plDictClear();",
        "    });",
        "  }",
        "  var plDictCache = {}; // item href -> {word: {en, pos, inf}} (offline dict)",
        '  var plLiveDict = {}; // "from:to:word" -> lookup result (this session)',
        '  var plSubLang = "es"; // language of the subtitle currently shown',
        *Path(__file__).with_name("offline_dictionary_ui.js").read_text(encoding="utf-8").splitlines(),
        f'  var plDictionaryCorrections = {json.dumps(DICTIONARY_CORRECTIONS, ensure_ascii=False)};',
        "  function plDictRender(word, d) {",
        '    if (!d.senses || !d.senses.length) d = plDictionaryCorrections[plBaseLanguage(plDictFrom || plSubLang || "es") + ":" +',
        '      plBaseLanguage(plDictToSel.value || "en") + ":" + word.toLowerCase()] || d;',
        "    var body = plDictionaryBody(d);",
        "    plDictShow(word, body);",
        '    study.record({kind: "word", source: word, translation: d.en,',
        '      src: plDictFrom || plSubLang || "es", dst: plDictToSel.value || "en",',
        '      pos: d.pos || "", inf: d.inf || "", meanings: Array.isArray(d.meanings) ? d.meanings.slice(0, 10) : [],',
        '      context: plSubsEl.textContent, video_title: plIndex >= 0 && pl[plIndex] ? pl[plIndex].name : "",',
        '      video_href: plIndex >= 0 && pl[plIndex] ? pl[plIndex].href : ""});',
        "  }",
        "  async function plDictLookup(word, source) {",
        "    if (!word) return;",
        "    var from = plBaseLanguage(source || plSubLang || \"es\");",
        "    var to = plDictToSel.value || \"en\";",
        '    plDictWord = word;',
        '    plDictFrom = from;',
        '    var request = ++plDictRequest;',
        "    var item = plIndex >= 0 ? pl[plIndex] : null;",
        "    var local = plLocalDictionary(item, from, to);",
        '    if (!local) {',
        '      try { await plEnsureDictionary(item, from); } catch (e) {}',
        '      if (request !== plDictRequest) return;',
        '      local = plLocalDictionary(item, from, to);',
        '    }',
        '    var entry = plLocalEntry(local, from, word);',
        '    if (entry) {',
        "      plDictRender(word, entry);",
        "      return;",
        "    }",
        '    var ck = from + ":" + to + ":" + plWordKey(from, word);',
        "    if (plLiveDict[ck]) { plDictRender(word, plLiveDict[ck]); return; }",
        "    plDictShow(word, \"looking up\\u2026 (first call after idle can take a minute)\");",
        '    fetch(API + "/dictionary?word=" + encodeURIComponent(word)',
        '          + "&from=" + encodeURIComponent(from)',
        '          + "&to=" + encodeURIComponent(to))',
        "      .then(function (r) {",
        "        return r.json().then(function (d) {",
        "          if (!r.ok) throw new Error(d.error || (\"HTTP \" + r.status));",
        "          plLiveDict[ck] = d;",
        "          if (request === plDictRequest) plDictRender(d.word || word, d);",
        "        });",
        "      })",
        "      .catch(function (e) {",
        "        if (request === plDictRequest) plDictShow(word, \"\\u26a0 \" + (e.message || e));",
        "      });",
        "  }",
        "  plSubsEl.addEventListener(\"click\", function (ev) {",
        "    var span = ev.target && ev.target.closest ? ev.target.closest(\".pl-sub-word\") : null;",
        "    if (!span) return;",
        "    var word = span.textContent.replace(/[^\\p{L}\\p{M}'\\u2019-]/gu, \"\");",
        "    plDictLookup(word);",
        "  });",
        '  plSubsEl.addEventListener("pointerdown", function () { plVideo.pause(); });',
        *r"""
  var plCopyFallback = null;
  function plClearCopyFallback() {
    if (plCopyFallback) plCopyFallback.remove();
    plCopyFallback = null;
  }
  // One copy button: caption "Copy subtitles", behaviour "copy the
  // current sentence" (with the pre-selected textarea fallback when the
  // async clipboard API is unavailable).
  plCopySubs.addEventListener("click", function () {
    plVideo.pause();
    var text = plCurrentSentence();
    if (!text) return;
    plClearCopyFallback();
    function selectText() {
      plClearCopyFallback();
      var panel = document.createElement("div");
      panel.className = "pl-copy-fallback";
      var close = document.createElement("button");
      close.type = "button";
      close.textContent = "Close";
      close.setAttribute("aria-label", "Close copy selection");
      close.addEventListener("click", plClearCopyFallback);
      var field = document.createElement("textarea");
      field.readOnly = true;
      field.value = text;
      field.setAttribute("aria-label", "Subtitle sentence to copy");
      panel.append(close, field);
      plStage.appendChild(panel);
      plCopyFallback = panel;
      field.focus({preventScroll: true});
      field.select();
      field.setSelectionRange(0, text.length);
      plCopyStatus.textContent = "Text selected — use Copy from your browser menu.";
    }
    if (!navigator.clipboard || !navigator.clipboard.writeText) { selectText(); return; }
    navigator.clipboard.writeText(text).then(function () {
      plCopyStatus.textContent = "Copied";
    }).catch(selectText);
  });
""".strip().splitlines(),
        "  var plRepeat = document.getElementById(\"pl-repeat\");",
        "  var plAutowatch = document.getElementById(\"pl-autowatch\");",
        "  var plAutolatest = document.getElementById(\"pl-autolatest\");",
        "  // Attach subtitle tracks stored on the playlist item",
        "  // (data-subs on the source li, see scan_downloads).",
        *Path(__file__).with_name("subtitle_selector.js").read_text(encoding="utf-8").splitlines(),
        "  function plApplyTracks(item) {",
        '    plClearCopyFallback();',
        '    plSentenceClear();',
        '    plSentenceCueSource = null;',
        '    plSentenceTimeline = null;',
        '    plSentenceEl.hidden = !item.subs;',
        '    plSentenceBtn.hidden = !item.subs;',
        "    ++plSubRequest;",
        "    plSubCues = null;",
        "    plSubForHref = null;",
        '    plSetSubtitleText("");',
        '    plSubsEl.hidden = !item.subs;',
        '    plSubsEl.style.visibility = "hidden";',
        '    plCopySubs.hidden = !item.subs;',
        '    document.getElementById("pl-export-learning").hidden = !item.subs;',
        '    plDictToSel.hidden = !item.subs;',
        "    // Keep audio mode during subtitle/library refreshes; metadata",
        "    // selects the mode when a different media file is loaded.",
        '    plVideo.querySelectorAll("track").forEach(function (t) { t.remove(); });',
        '    plSubtitleLabel.hidden = true;',
        "    if (!item.subs) return;",
        "    var subs;",
        "    try { subs = JSON.parse(item.subs); } catch (e) { subs = null; }",
        "    if (!subs) return;",
        "    var selected = plFillSubtitleSelector(item, subs);",
        "    Object.keys(subs).forEach(function (lang) {",
        '      var tr = document.createElement("track");',
        '      tr.kind = "subtitles";',
        "      tr.srclang = lang;",
        "      tr.label = lang;",
        "      tr.src = subs[lang];",
        "      tr.default = lang === selected;",
        "      plVideo.appendChild(tr);",
        '      tr.track.addEventListener("cuechange", plUpdateSubs);',
        "    });",
        "    plActivateSubtitle(selected);",
        "  }",
        "  // Custom subtitle overlay for audio-only playback (native cues",
        "  // break on small/mobile players). Preserve complete normal cues;",
        "  // only rolling auto-captions need the newest context line.",
        "  var plSubCues = null;",
        "  var plSubForHref = null;",
        # VTT cue payloads carry HTML entities (&amp;, &#39;, ...). Decode
        # them at parse time: undecoded, the parsed text never equals the
        # rendered DOM textContent, and the subtitle box would be torn
        # down and rebuilt on every timeupdate while such a cue is
        # active — visible as screen flicker on mobile.
        "  var plDecodeTa = document.createElement(\"textarea\");",
        "  function plDecodeEntities(s) { plDecodeTa.innerHTML = s; return plDecodeTa.value; }",
        "  function plParseVtt(text) {",
        "    var cues = [];",
        "    var rolling = /<\\d{2}:\\d{2}(?::\\d{2})?\\.\\d{3}>/.test(text);",
        "    text.split(/\\r?\\n\\r?\\n/).forEach(function (block) {",
        "      var blines = block.split(/\\r?\\n/);",
        "      var ti = -1;",
        "      for (var i = 0; i < blines.length; i++) {",
        '        if (blines[i].indexOf("-->") >= 0) { ti = i; break; }',
        "      }",
        "      if (ti < 0) return;",
        "      var m = blines[ti].match(",
        "        /(?:(\\d+):)?(\\d+):(\\d+)\\.(\\d+)\\s+-->\\s+(?:(\\d+):)?(\\d+):(\\d+)\\.(\\d+)/);",
        "      if (!m) return;",
        "      var start = (+(m[1] || 0)) * 3600 + (+m[2]) * 60 + (+m[3]) + (+m[4]) / 1000;",
        "      var end = (+(m[5] || 0)) * 3600 + (+m[6]) * 60 + (+m[7]) + (+m[8]) / 1000;",
        "      var lines = [];",
        "      var marked = [];",
        "      for (var j = ti + 1; j < blines.length; j++) {",
        '        var l = plDecodeEntities(blines[j].replace(/<[^>]+>/g, "").replace(/^>+\\s*/, "")).trim();',
        "        if (l) {",
        "          lines.push(l);",
        "          if (/^\\s*>>/.test(blines[j])) marked.push(l);",
        "        }",
        "      }",
        "      var caption = marked.length ? marked.join(\"\\n\") :",
        "        (rolling ? lines[lines.length - 1] : lines.join(\"\\n\"));",
        "      if (caption) cues.push({ start: start, end: end, text: caption, rolling: rolling || marked.length > 0 });",
        "    });",
        "    return cues;",
        "  }",
        "  function plLoadSubs(item) {",
        "    var request = ++plSubRequest;",
        "    plSubCues = null;",
        "    plSubForHref = null;",
        '    plSetSubtitleText("");',
        "    if (!item || !item.subs) return;",
        "    var subs;",
        "    try { subs = JSON.parse(item.subs); } catch (e) { subs = null; }",
        "    if (!subs) return;",
        "    var lang = plSelectedSubtitle(item, subs);",
        "    if (!lang) return;",
        "    plSubLang = lang;",
        "    fetch(subs[lang]).then(function (r) {",
        '      if (!r.ok) throw new Error("HTTP " + r.status);',
        "      return r.text();",
        "    }).then(function (text) {",
        "      if (request !== plSubRequest || plIndex < 0 || pl[plIndex] !== item) return;",
        "      plSubCues = plParseVtt(text);",
        "      plSubForHref = item.href;",
        "      plSubsEl.hidden = false;",
        "      plUpdateSubs();",
        "      // Per-subtitle dictionary (built server-side): loads through",
        "      // the service worker, so this also warms the offline cache.",
        '      plLoadDictionary(item, lang, subs[lang]).catch(function () {});',
        "    }).catch(function () {});",
        "  }",
        "  function plUpdateSubs() {",
        '    if (!plVideo.classList.contains("audio-only")) {',
        "      // Mirror video cues for copy and word lookup, but keep the caption",
        "      // panel's height reserved between cues to avoid mobile reflow.",
        "      var lines = [];",
        '      plSubLang = "";',
        "      Array.from(plVideo.textTracks).forEach(function (track) {",
        '        if (track.mode !== "showing") return;',
        '        if (!plSubLang) plSubLang = track.language || "";',
        "        Array.from(track.activeCues || []).forEach(function (cue) {",
        "          lines.push(cue.getCueAsHTML ? cue.getCueAsHTML().textContent : cue.text);",
        "        });",
        "      });",
        '      plSetSubtitleText(lines.join("\\n"));',
        "      return;",
        "    }",
        "    if (!plSubCues || plIndex < 0 || !pl[plIndex]",
        "        || plSubForHref !== pl[plIndex].href) return;",
        "    var t = plVideo.currentTime;",
        '    var text = "";',
        "    for (var i = 0; i < plSubCues.length; i++) {",
        "      if (plSubCues[i].start <= t && t < plSubCues[i].end) text = plSubCues[i].text;",
        "    }",
        "    plSetSubtitleText(text);",
        "  }",
        "  var plSubRequest = 0;",
        '  plVideo.textTracks.addEventListener("change", plNativeSubtitleChange);',
        "  var plIndex = -1;",
        *Path(__file__).with_name("learning_i18n.js").read_text(encoding="utf-8").splitlines(),
        *Path(__file__).with_name("learning_share_ui.js").read_text(encoding="utf-8").splitlines(),
        "  var learnDefaultTargets = " + json.dumps(learning_export.DEFAULT_TARGETS) + ";",
        *Path(__file__).with_name("learning_export_ui.js").read_text(encoding="utf-8").splitlines(),
        "  var plDragIndex = -1;",
        "  function plItemId(item) {",
        "    if (item.static) return null; // Static media never receives watched marks.",
        "    // Items store the entry ID (a real YouTube ID, or a pseudo-ID",
        "    // for files without one in the name). Items stored by older",
        "    // versions only have the name, from which a real YouTube ID",
        "    // can still be extracted.",
        "    if (item.id) return item.id;",
        "    var m = item.name.match(/\\[([A-Za-z0-9_-]{11})\\]/);",
        "    return m ? m[1] : null;",
        "  }",
        *r"""
  // Only explicit removals exclude items. Playback and watched sync also
  // shorten the queue, but should not change automatic selection preferences.
  var plExcludedKey = "ytwatcher:playlist-auto-excluded";
  function plAutoExcluded() {
    try { return new Set(JSON.parse(localStorage.getItem(plExcludedKey) || "[]")); }
    catch (e) { return new Set(); }
  }
  function plExcludeRemoved(items) {
    var excluded = plAutoExcluded();
    items.forEach(function (item) {
      var id = plItemId(item);
      if (id) excluded.add(id);
    });
    localStorage.setItem(plExcludedKey, JSON.stringify(Array.from(excluded)));
  }
""".splitlines(),
        "  function plRemoveAt(i, markWatched) {",
        "    plExcludeRemoved([pl[i]]);",
        "    var removed = pl[i];",
        "    var removedCurrent = plIndex === i;",
        "    var nextIndex = -1;",
        "    pl.splice(i, 1);",
        "    if (removedCurrent) {",
        "      // The old next item shifts into the removed item's index.",
        "      if (i < pl.length) nextIndex = i;",
        "      else if (pl.length && plRepeat.checked) nextIndex = 0;",
        "      plIndex = -1;",
        "      plVideo.pause();",
        "      if (nextIndex < 0) plPlayer.hidden = true;",
        "    }",
        "    else if (plIndex > i) { plIndex--; }",
        "    plSave();",
        "    if (nextIndex >= 0) plPlayAt(nextIndex);",
        "    else { plSavePos(); plRender(); }",
        "    // Removing via the ✕ button means \"done with it\": mark the video",
        "    // watched (it will be deleted at the next scan round). Clearing",
        "    // the whole playlist or untoggling + Playlist does not mark.",
        "    if (markWatched && removed) {",
        "      var removedId = plItemId(removed);",
        "      if (removedId && !watched.has(removedId)) {",
        "        watched.add(removedId);",
        "        save(watched);",
        "        report(removedId, true);",
        "        applyAll();",
        "      }",
        "    }",
        "  }",
        "  // A full new one-cycle pass: clear the played markers so",
        "  // Repeat-off stops after every item has played again. Used by",
        "  // the Play button after the queue stopped - item clicks just",
        "  // continue the current cycle from the clicked entry.",
        "  function plNewCycle() {",
        "    pl.forEach(function (it) { delete it.cyclePlayed; });",
        "    plSave();",
        "  }",
        "  function plMoveTo(from, to) {",
        "    if (from < 0 || from >= pl.length || from === to) return;",
        "    if (from === plIndex) return; // the playing item stays first",
        "    // Keep the playing item at the head: dropping a later item on",
        "    // or before it inserts right behind the playing item instead.",
        "    if (plIndex >= 0 && from > plIndex && to <= plIndex) to = plIndex + 1;",
        "    var moved = pl.splice(from, 1)[0];",
        "    pl.splice(to, 0, moved);",
        "    // Keep plIndex on the playing item through the move.",
        "    if (plIndex === from) { plIndex = to; }",
        "    else {",
        "      if (plIndex > from) plIndex--;",
        "      if (plIndex >= to) plIndex++;",
        "    }",
        "    plSave();",
        "    plRender();",
        "  }",
        "  function plFmtDur(s) {",
        "    s = Math.max(0, Math.floor(+s || 0));",
        "    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);",
        '    return (h ? h + ":" + ("0" + m).slice(-2) : m) + ":" + ("0" + (s % 60)).slice(-2);',
        "  }",
        *r"""
  function bindMediaActions(li) {
    li.querySelectorAll('.media-toggle, .subtitle-download').forEach(function (btn) {
      btn.dataset.label = btn.textContent;
      btn.addEventListener('click', function () {
        var rel = decodeURIComponent(li.querySelector('a').getAttribute('href').split(/[?#]/)[0]);
        btn.disabled = true; btn.textContent = '\u2026';
        fetch(API + btn.dataset.action, {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({rel: rel})
        }).then(function (r) {
          if (!r.ok) return r.json().then(function (d) { throw new Error(d.error || ('HTTP ' + r.status)); });
          return r.json();
        }).then(function (d) { pollVideoUpgrade(btn, d.job_id); })
          .catch(function (e) { vuFail(btn, e.message); });
      });
    });
  }
""".splitlines(),
        "  function plRender() {",
        "    plItems.innerHTML = \"\";",
        "    plEmpty.style.display = pl.length ? \"none\" : \"\";",
        "    if (plIndex >= 0 && pl[plIndex]) {",
        "      plNow.textContent = (plIndex + 1) + \"/\" + pl.length + \" \\u2014 \" + pl[plIndex].name;",
        "    }",
        '    var available = Array.from(document.querySelectorAll("#video-sections li[data-id], #static-sections li[data-static]"));',
        "    pl.forEach(function (item, i) {",
        "      var li = document.createElement(\"li\");",
        "      if (i === plIndex) li.className = \"pl-current\";",
        "      // Drag-and-drop reordering with the mouse.",
        "      li.draggable = true;",
        "      li.addEventListener(\"dragstart\", function (ev) {",
        "        plDragIndex = i;",
        "        ev.dataTransfer.effectAllowed = \"move\";",
        "        // setData is required for the drag to start in Firefox.",
        "        ev.dataTransfer.setData(\"text/plain\", String(i));",
        "      });",
        "      li.addEventListener(\"dragover\", function (ev) {",
        "        ev.preventDefault();",
        "        ev.dataTransfer.dropEffect = \"move\";",
        "        li.classList.add(\"pl-drop-target\");",
        "      });",
        "      li.addEventListener(\"dragleave\", function () {",
        "        li.classList.remove(\"pl-drop-target\");",
        "      });",
        "      li.addEventListener(\"drop\", function (ev) {",
        "        ev.preventDefault();",
        "        li.classList.remove(\"pl-drop-target\");",
        "        plMoveTo(plDragIndex, i);",
        "      });",
        "      li.addEventListener(\"dragend\", function () {",
        "        plDragIndex = -1;",
        "        plItems.querySelectorAll(\".pl-drop-target\").forEach(function (x) {",
        "          x.classList.remove(\"pl-drop-target\");",
        "        });",
        "      });",
        *r"""
      var source = available.find(function (entry) {
        var link = entry.querySelector('a');
        return (item.id && entry.dataset.id === item.id) || (link && link.getAttribute('href') === item.href);
      });
      var originalRow = source && source.querySelector('.entry-row');
      var row = originalRow ? originalRow.cloneNode(true) : document.createElement('div');
      row.className = 'entry-row';
      var a = row.querySelector('a');
      if (!a) { a = document.createElement('a'); row.appendChild(a); }
      a.href = item.href; a.textContent = item.name; a.title = item.name;
      a.addEventListener('click', function (ev) { ev.preventDefault(); plPlayAt(i); });
      var column = row.querySelector('.entry-col');
      if (!column) { column = document.createElement('div'); column.className = 'entry-col'; row.appendChild(column); }
      var actions = column.querySelector('.entry-actions');
      if (!actions) { actions = document.createElement('span'); actions.className = 'entry-actions'; column.prepend(actions); }
      row.querySelectorAll('.pl-add').forEach(function (button) { button.remove(); });
      var metadata = column.querySelector('.entry-meta');
      if (!metadata) { metadata = document.createElement('span'); metadata.className = 'entry-meta'; column.appendChild(metadata); }
      if (source) {
        var channel = source.dataset.channel || source.closest('section[data-channel]')?.dataset.channel;
        if (channel && !source.closest('section.latest')) metadata.textContent = channel + (metadata.textContent ? ' · ' + metadata.textContent : '');
        item.meta = metadata.textContent;
      } else {
        var dur = item.dur || DURATIONS[item.href.split(/[?#]/)[0]];
        metadata.textContent = item.meta || (dur ? plFmtDur(dur) : '');
      }
      var id = plItemId(item), mark = row.querySelector('.watch-toggle');
      li.classList.toggle('watched', !!id && watched.has(id));
      if (mark) {
        mark.textContent = watched.has(id) ? '\u2713 Watched' : 'Mark watched';
        mark.onclick = function () {
          var isWatched = !watched.has(id);
          if (isWatched) watched.add(id); else watched.delete(id);
          save(watched); report(id, isWatched); applyAll();
        };
      }
      var learn = row.querySelector('.learning-export-row');
      if (!learn && item.subs && item.subs !== '{}') {
        learn = document.createElement('button'); learn.type = 'button';
        learn.className = 'watch-btn learning-export-row'; actions.appendChild(learn);
      }
      if (learn) {
        learn.textContent = learnI.t('Learn');
        learn.onclick = function () { learnShow(item, 0, Number(item.dur || source?.dataset.dur)); };
      }
      li.appendChild(row); bindMediaActions(li);
      var rm = document.createElement('button'); rm.className = 'watch-btn pl-remove'; rm.type = 'button';
      rm.textContent = '\u2715';
      rm.title = item.static ? 'Remove from playlist' : 'Remove and mark watched';
      rm.setAttribute('aria-label', rm.title);
      rm.addEventListener('click', function () { plRemoveAt(i, true); });
      actions.prepend(rm);
""".splitlines(),
        "      plItems.appendChild(li);",
        "    });",
        "    plUpdateButtons();",
        "  }",
        "  function plPlayAt(i) {",
        "    if (i < 0 || i >= pl.length) return;",
        "    // Switching to another item with Autowatch on marks the one",
        "    // that is playing as watched (exactly like playing it to the",
        "    // end) and drops it from the queue. Clicking the playing item",
        "    // itself (i == 0) changes nothing, and plAdvance already did",
        "    // its own marking before it calls plPlayAt(0).",
        "    if (i > 0 && plAutowatch.checked && plIndex >= 0 && pl[plIndex]) {",
        "      var swId = plItemId(pl[plIndex]);",
        "      if (swId && !watched.has(swId)) {",
        "        watched.add(swId);",
        "        save(watched);",
        "        report(swId, true);",
        "        applyAll();",
        "      }",
        "      pl.splice(plIndex, 1);",
        "      if (plIndex < i) i--;",
        "      plIndex = -1;",
        "      plSave();",
        "    }",
        "    // Rotate the queue so the playing item is always the first",
        "    // entry: finished items move to the end (or get removed when",
        "    // watched), so the next one to play is always at index 0.",
        "    if (i > 0) {",
        "      pl = pl.slice(i).concat(pl.slice(0, i));",
        "      plSave();",
        "      i = 0;",
        "    }",
        "    plIndex = i;",
        "    plPlayer.hidden = false;",
        "    plNow.textContent = (i + 1) + \"/\" + pl.length + \" \\u2014 \" + pl[i].name;",
        "    plVideo.src = pl[i].href;",
        "    plApplyTracks(pl[i]);",
        "    // Do not carry the previous item's speed into a new video.",
        "    plVideo.playbackRate = 1;",
        "    plVideo.play().catch(function () {});",
        "    // Tell the OS what is playing: Android keeps background audio",
        "    // (and screen-off track changes) alive only for an element with",
        "    // an active media session; without it the 'ended' -> play()",
        "    // transition is blocked once the screen sleeps.",
        "    if (\"mediaSession\" in navigator) {",
        "      navigator.mediaSession.metadata = new MediaMetadata({",
        "        title: pl[i].name, artist: \"ytwatcher\",",
        "      });",
        "    }",
        "    plRender();",
        "  }",
        "  if (\"mediaSession\" in navigator) {",
        "    navigator.mediaSession.setActionHandler(\"nexttrack\", function () {",
        "      if (plIndex + 1 < pl.length) plPlayAt(plIndex + 1);",
        "    });",
        "    navigator.mediaSession.setActionHandler(\"previoustrack\", function () {",
        "      if (plIndex > 0) plPlayAt(plIndex - 1);",
        "    });",
        "  }",
        "  var plLastAdvance = 0;",
        "  function plAdvance() {",
        "    var now = Date.now();",
        "    // Debounce: mobile browsers sometimes fire ended/error twice during",
        "    // the transition to the next item, which would skip over it.",
        "    if (now - plLastAdvance < 800) return;",
        "    plLastAdvance = now;",
        "    // Autowatch: an item that played to the end is marked watched,",
        "    // exactly like the watch-toggle button (server record + UI).",
        "    if (plAutowatch.checked && plIndex >= 0 && pl[plIndex]) {",
        "      var awId = plItemId(pl[plIndex]);",
        "      if (awId && !watched.has(awId)) {",
        "        watched.add(awId);",
        "        save(watched);",
        "        report(awId, true);",
        "        applyAll();",
        "      }",
        "    }",
        "    // The played item leaves the head of the queue: watched",
        "    // items drop out entirely, everything else recycles to the",
        "    // end. With Autowatch on the queue drains; otherwise it",
        "    // keeps cycling.",
        "    var played = pl[plIndex];",
        "    if (played) played.cyclePlayed = true;",
        "    pl.splice(plIndex, 1);",
        "    var playedId = played ? plItemId(played) : null;",
        "    if (played && (!playedId || !watched.has(playedId))) pl.push(played);",
        "    plSave();",
        "    if (!pl.length) {",
        "      plIndex = -1;",
        "      plSavePos();",
        "      plPlayer.hidden = true;",
        "      plRender();",
        "      return;",
        "    }",
        "    // Without Repeat the queue runs exactly one cycle: once every",
        "    // item has played, stop instead of recycling forever. Clicking",
        "    // an item (or Play after a stop) starts a new cycle.",
        "    if (!plRepeat.checked && pl.every(function (it) { return it.cyclePlayed; })) {",
        "      plIndex = -1;",
        "      plSavePos();",
        "      plPlayer.hidden = true;",
        "      plRender();",
        "      return;",
        "    }",
        "    plPlayAt(plIndex >= pl.length ? 0 : plIndex);",
        "  }",
        "  plVideo.addEventListener(\"ended\", plAdvance);",
        "  // A dead link (file deleted or moved to watched/ since the page",
        "  // loaded) fires \"error\"; skip it like a finished video. Ignore",
        "  // the error fired when the src was just cleared: there is no",
        "  // current item to advance from. Also ignore abort errors caused",
        "  // by changing src during normal next/previous transitions.",
        "  plVideo.addEventListener(\"error\", function () {",
        "    if (!plVideo.error || !plVideo.currentSrc) return;",
        "    if (plVideo.error.code === MediaError.MEDIA_ERR_ABORTED) return;",
        "    plAdvance();",
        "  });",
        "  // Persist the play position so a page refresh can resume.",
        "  var PL_POS_KEY = \"ytwatcher:playlist-pos\";",
        "  function plSavePos() {",
        "    if (plIndex < 0 || !pl[plIndex]) {",
        "      localStorage.removeItem(PL_POS_KEY);",
        "      return;",
        "    }",
        "    localStorage.setItem(PL_POS_KEY, JSON.stringify({",
        "      href: pl[plIndex].href, time: plVideo.currentTime,",
        "      rate: plVideo.playbackRate,",
        "    }));",
        "  }",
        "  var plPosSavedAt = 0;",
        "  plVideo.addEventListener(\"timeupdate\", function () {",
        "    var now = Date.now();",
        "    if (now - plPosSavedAt < 5000) return;",
        "    plPosSavedAt = now;",
        "    plSavePos();",
        "  });",
        "  plVideo.addEventListener(\"pause\", plSavePos);",
        '  plVideo.addEventListener("timeupdate", plUpdateSubs);',
        '  plVideo.addEventListener("seeked", plUpdateSubs);',
        "  window.addEventListener(\"beforeunload\", plSavePos);",
        "  // Playback speed comes from each subscription's playback_speed",
        "  // in subscriptions.yaml (SPEED_BY_CHANNEL). Channels without a",
        "  // setting (e.g. manual downloads) fall back to a heuristic:",
        "  // audio-only Chinese 2x, other audio 1.5x, real videos 1x.",
        f"  var SPEED_BY_CHANNEL = {speeds_json};",
        f"  var DURATIONS = {durations_json};",
        "  plVideo.addEventListener(\"loadedmetadata\", function () {",
        "    if (plIndex < 0 || !pl[plIndex]) return;",
        "    var href = pl[plIndex].href.split(/[?#]/)[0];",
        "    var channel = decodeURIComponent(href.split(\"/\")[0] || \"\");",
        "    var audioExtension = /\\.(m4a|mp3|opus|ogg|aac|wav|flac)$/i.test(href);",
        "    var isAudio = audioExtension || plVideo.videoWidth === 0;",
        "    plVideo.classList.toggle(\"audio-only\", isAudio);",
        '    plVideo.setAttribute("controls", "");',
        "    var cur = pl[plIndex];",
        "    if (cur && !cur.dur && isFinite(plVideo.duration) && plVideo.duration > 0) {",
        "      cur.dur = Math.round(plVideo.duration);",
        "      DURATIONS[cur.href.split(/[?#]/)[0]] = cur.dur;",
        "      plSave();",
        "    }",
        "    if (isAudio) {",
        "      // Custom overlay instead of native <track> cues (those break",
        "      // on small/mobile players); the native control bar stays.",
        '      plVideo.querySelectorAll("track").forEach(function (t) { t.remove(); });',
        "      plLoadSubs(pl[plIndex]);",
        "    } else {",
        "      plSubCues = null;",
        "      plUpdateSubs();",
        "    }",
        "    if (SPEED_BY_CHANNEL[channel]) {",
        "      plVideo.playbackRate = SPEED_BY_CHANNEL[channel];",
        "      return;",
        "    }",
        "    if (!isAudio) { plVideo.playbackRate = 1; return; }",
        "    plVideo.playbackRate = /[\\u3400-\\u4dbf\\u4e00-\\u9fff]/.test(pl[plIndex].name) ? 2 : 1.5;",
        "  });",
        "  // Resume after a refresh: restore the item (by href, robust",
        "  // against reordering) and position. If autoplay is blocked the",
        "  // video simply stays paused at the saved position.",
        "  function plTryResume() {",
        "    var saved;",
        "    try { saved = JSON.parse(localStorage.getItem(PL_POS_KEY) || \"null\"); }",
        "    catch (e) { saved = null; }",
        "    if (!saved || !saved.href) return;",
        "    var idx = pl.findIndex(function (item) { return item.href === saved.href; });",
        "    if (idx < 0) { localStorage.removeItem(PL_POS_KEY); return; }",
        "    if (idx > 0) { pl = pl.slice(idx).concat(pl.slice(0, idx)); plSave(); }",
        "    idx = 0; // the saved item is now at the head of the rotated queue",
        "    plIndex = 0;",
        "    plPlayer.hidden = false;",
        "    plNow.textContent = (idx + 1) + \"/\" + pl.length + \" \\u2014 \" + pl[idx].name;",
        "    plVideo.src = pl[idx].href;",
        "    plApplyTracks(pl[idx]);",
        "    plVideo.playbackRate = 1;",
        "    plVideo.addEventListener(\"loadedmetadata\", function seek() {",
        "      plVideo.removeEventListener(\"loadedmetadata\", seek);",
        "      if (saved.time > 0) plVideo.currentTime = saved.time;",
        "      // Runs after the channel-speed listener (registered earlier),",
        "      // so the speed the user had before the refresh wins.",
        "      if (saved.rate > 0) plVideo.playbackRate = saved.rate;",
        "    });",
        "    plVideo.play().catch(function () {});",
        "    plRender();",
        "  }",
        "  plRepeat.checked = localStorage.getItem(PL_REPEAT_KEY) === \"1\";",
        "  plRepeat.addEventListener(\"change\", function () {",
        "    localStorage.setItem(PL_REPEAT_KEY, plRepeat.checked ? \"1\" : \"0\");",
        "    // Mutually exclusive: recycling (Autowatch on) already loops,",
        "    // so Repeat has no effect while Autowatch is active.",
        "    if (plRepeat.checked && plAutowatch.checked) {",
        "      plAutowatch.checked = false;",
        "      localStorage.setItem(PL_AUTOWATCH_KEY, \"0\");",
        "    }",
        "  });",
        "  plAutowatch.checked = localStorage.getItem(PL_AUTOWATCH_KEY) === \"1\";",
        "  plAutowatch.addEventListener(\"change\", function () {",
        "    localStorage.setItem(PL_AUTOWATCH_KEY, plAutowatch.checked ? \"1\" : \"0\");",
        "    if (plAutowatch.checked && plRepeat.checked) {",
        "      plRepeat.checked = false;",
        "      localStorage.setItem(PL_REPEAT_KEY, \"0\");",
        "    }",
        "  });",
        "  plAutolatest.checked = localStorage.getItem(PL_AUTOLATEST_KEY) === \"1\";",
        "  plAutolatest.addEventListener(\"change\", function () {",
        "    localStorage.setItem(PL_AUTOLATEST_KEY, plAutolatest.checked ? \"1\" : \"0\");",
        "    if (plAutolatest.checked) plAutoAddLatest();",
        "    else { plPendingLatest = []; plWifiCheck(); }",
        "  });",
        "  document.getElementById(\"pl-play\").addEventListener(\"click\", function () {",
        "    if (plIndex < 0) plNewCycle();",
        "    plPlayAt(plIndex >= 0 ? plIndex : 0);",
        "  });",
        "  function plQueueFrom(selector, shuffle, autoplay, includeHidden) {",
        "    // Auto-add never starts playback. Manual adds can restore excluded IDs.",
        "    var skipIds = autoplay === false ? plAutoExcluded() : new Set();",
        "    // Queue every matching listed video that isn't queued yet.",
        "    // Hidden entries are skipped: 'old' files, entries of a",
        "    // collapsed section, and watched/hidden Latest items.",
        "    // The Latest disclosure hides presentation only, not its queue source.",
        "    // includeHidden bypasses only the section-collapse check (Spanish mode must",
        "    // queue the Espanol videos even when the section is folded);",
        "    // 'old' entries stay excluded.",
        "    var have = {};",
        "    pl.forEach(function (item) { have[item.href] = true; skipIds.add(plItemId(item)); });",
        "    var fresh = [];",
        "    document.querySelectorAll(selector).forEach(function (li) {",
        "      if (li.hidden || skipIds.has(li.dataset.id)) return;",
        "      if (!includeHidden) {",
        '        var ul = li.closest("ul");',
        '        var body = li.closest(".chan-body");',
        '        if ((ul && ul.hidden && !li.closest("section.latest")) || (body && body.hidden)) return;',
        "      }",
        "      var a = li.querySelector(\"a\");",
        "      var href = a.getAttribute(\"href\");",
        "      if (!have[href]) {",
        "        have[href] = true;",
        "        skipIds.add(li.dataset.id);",
        "        fresh.push({ href: href, name: a.textContent, id: li.dataset.id, subs: li.dataset.subs || \"\", dur: li.dataset.dur || \"\" });",
        "      }",
        "    });",
        "    if (shuffle) {",
        "      // Fisher-Yates shuffle.",
        "      for (var i = fresh.length - 1; i > 0; i--) {",
        "        var j = Math.floor(Math.random() * (i + 1));",
        "        var t = fresh[i]; fresh[i] = fresh[j]; fresh[j] = t;",
        "      }",
        "    }",
        *r"""
    if (autoplay === false && (plWifiReady() || plPendingLatest.length)) {
      plStageLatest(fresh);
      return;
    }
    plQueueItems(fresh, autoplay);
""".splitlines(),
        "  }",
        "  function plQueueItems(fresh, autoplay) {",
        "    // Only Auto-add latest passes autoplay=false. Preserve the batch order.",
        "    if (autoplay === false && pl.length && plOnWifi()) {",
        "      pl.splice(1, 0, ...fresh);",
        "    } else {",
        "      pl = pl.concat(fresh);",
        "    }",
        "    plSave();",
        "    // Queue was empty: start playing right away (manual bulk",
        "    // buttons only; the automatic pass never starts playback).",
        "    if (autoplay !== false && plIndex < 0 && pl.length === fresh.length && pl.length) {",
        "      plPlayAt(0);",
        "      return;",
        "    }",
        "    plRender();",
        "  }",
        "  document.getElementById(\"pl-add-all\").addEventListener(\"click\", function () {",
        "    if (pl.length < 2) return;",
        "    var current = plIndex >= 0 ? pl.splice(plIndex, 1)[0] : null;",
        "    for (var i = pl.length - 1; i > 0; i--) {",
        "      var j = Math.floor(Math.random() * (i + 1));",
        "      var t = pl[i]; pl[i] = pl[j]; pl[j] = t;",
        "    }",
        "    if (current) { pl.unshift(current); plIndex = 0; }",
        "    plSave();",
        "    plRender();",
        "  });",
        "  document.getElementById(\"pl-add-latest\").addEventListener(\"click\", function () {",
        "    // Spanish mode: \"latest\" means the Espanol section — newly",
        "    // downloaded Spanish videos — not the global Latest list.",
        "    if (plSpanish.classList.contains(\"active\")) {",
        "      plQueueFrom(\"section[data-channel='Espanol'] li[data-id]:not(.watched)\", false, undefined, true);",
        "      return;",
        "    }",
        "    // :not(.watched) — the watched class is kept current by applyAll().",
        "    plQueueFrom(\"section.latest li[data-id]:not(.watched)\", false);",
        "  });",
        "  // Spanish mode (on/off): the queue is replaced with the",
        "  // Espanol section's videos and keeps looping. Autowatch is",
        "  // suspended (unchecked + disabled) so nothing marks the rotation",
        "  // as watched. Auto-add latest stays enabled, but Add latest and",
        "  // Auto-add latest pick up only Spanish videos while the mode is",
        "  // on. The previous Autowatch/Repeat choices are saved and",
        "  // restored when the mode is switched off again.",
        "  var plSpanish = document.getElementById(\"pl-spanish\");",
        "  function plSetSpanish(on, skipQueue) {",
        "    localStorage.setItem(PL_SPANISH_KEY, on ? \"1\" : \"0\");",
        "    plSpanish.classList.toggle(\"active\", on);",
        "    plAutowatch.disabled = on;",
        "    if (on) {",
        "      localStorage.setItem(PL_SPANISH_PREV_KEY, JSON.stringify({",
        "        aw: plAutowatch.checked, rp: plRepeat.checked }));",
        "      plAutowatch.checked = false;",
        "      localStorage.setItem(PL_AUTOWATCH_KEY, \"0\");",
        "      plRepeat.checked = true;",
        "      localStorage.setItem(PL_REPEAT_KEY, \"1\");",
        "      if (!skipQueue) {",
        "        pl = [];",
        "        plIndex = -1;",
        "        plQueueFrom(\"section[data-channel='Espanol'] li[data-id]:not(.watched)\", false, undefined, true);",
        "      }",
        "    } else {",
        "      var prev = null;",
        "      try { prev = JSON.parse(localStorage.getItem(PL_SPANISH_PREV_KEY) || \"null\"); } catch (e) {}",
        "      if (prev) {",
        "        plAutowatch.checked = !!prev.aw;",
        "        localStorage.setItem(PL_AUTOWATCH_KEY, prev.aw ? \"1\" : \"0\");",
        "        plRepeat.checked = !!prev.rp;",
        "        localStorage.setItem(PL_REPEAT_KEY, prev.rp ? \"1\" : \"0\");",
        "      }",
        "    }",
        "  }",
        "  plSpanish.addEventListener(\"click\", function () {",
        "    plPendingLatest = [];",
        "    plSetSpanish(!plSpanish.classList.contains(\"active\"));",
        "  });",
        "  if (localStorage.getItem(PL_SPANISH_KEY) === \"1\") plSetSpanish(true, true);",
        "  document.getElementById(\"pl-clear\").addEventListener(\"click\", function () {",
        "    plExcludeRemoved(pl.concat(plPendingLatest));",
        "    plPendingLatest = [];",
        "    pl = [];",
        "    plIndex = -1;",
        "    plSavePos();",
        "    plVideo.pause();",
        "    plPlayer.hidden = true;",
        "    plSave();",
        "    plRender();",
        "  });",
        "  // Desktop: trigger one <a download> per file. iOS Safari blocks",
        "  // the synthetic multi-click approach, so there we fetch every",
        "  // file and hand them to the native share sheet as individual",
        "  // files ('Save to Files') - no zip, no unzip.",
        "  function plDownloadClicks() {",
        "    var base = location.href.replace(/\\?.*$/, \"\").replace(/\\/$/, \"\");",
        "    pl.forEach(function (item, i) {",
        "      setTimeout(function () {",
        "        var a = document.createElement(\"a\");",
        "        a.href = base + \"/\" + item.href;",
        "        a.download = item.name;",
        "        a.style.display = \"none\";",
        "        document.body.appendChild(a);",
        "        a.click();",
        "        document.body.removeChild(a);",
        "      }, i * 300);",
        "    });",
        "  }",
        "  function plDownloadShare(btn) {",
        "    var types = { mp4: \"video/mp4\", webm: \"video/webm\", mkv: \"video/x-matroska\",",
        "      m4a: \"audio/mp4\", mp3: \"audio/mpeg\", opus: \"audio/ogg\", ogg: \"audio/ogg\",",
        "      aac: \"audio/aac\", wav: \"audio/wav\", flac: \"audio/flac\" };",
        "    var files = [];",
        "    // Sequential fetch: only one file in flight at a time (phones).",
        "    var chain = Promise.resolve();",
        "    pl.forEach(function (item) {",
        "      chain = chain.then(function () {",
        "        return fetch(item.href).then(function (r) {",
        "          if (!r.ok) throw new Error(\"HTTP \" + r.status);",
        "          return r.blob();",
        "        }).then(function (blob) {",
        "          var ext = (item.name.split(\".\").pop() || \"\").toLowerCase();",
        "          files.push(new File([blob], item.name,",
        "            { type: types[ext] || blob.type || \"application/octet-stream\" }));",
        "        });",
        "      });",
        "    });",
        "    chain.then(function () {",
        "      if (navigator.canShare && !navigator.canShare({ files: files })) {",
        "        throw new Error(\"these file types cannot be shared on this device\");",
        "      }",
        "      return navigator.share({ files: files, title: \"ytwatcher playlist\" });",
        "    }).catch(function (e) {",
        "      if (e && e.name === \"AbortError\") return; // user cancelled",
        "      window.alert(\"Playlist download failed: \" + (e.message || e));",
        "    }).finally(function () {",
        "      btn.disabled = false;",
        "    });",
        "  }",
        "  document.getElementById(\"pl-download\").addEventListener(\"click\", function () {",
        "    if (!pl.length) return;",
        "    var ua = navigator.userAgent || \"\";",
        "    var isIos = /iP(hone|ad)/.test(ua)",
        "      || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);",
        "    if (isIos && navigator.share && window.File && window.fetch) {",
        "      this.disabled = true;",
        "      plDownloadShare(this);",
        "    } else {",
        "      plDownloadClicks();",
        "    }",
        "  });",
        "  // Offline support: the service worker (sw.js, served next to",
        "  // index.html) serves cached media and the page itself when the",
        "  // network is gone. Registration needs a secure context (HTTPS).",
        "  if (\"serviceWorker\" in navigator && location.protocol === \"https:\") {",
        "    navigator.serviceWorker.register(\"sw.js\").catch(function () {});",
        "  }",
        *Path(__file__).with_name("offline_preload.js").read_text(encoding="utf-8").splitlines(),
        "  // Drop everything the preload button / the service worker",
        "  // cached on this device (media and the offline page copy).",
        "  document.getElementById(\"pl-clearcache\").addEventListener(\"click\", async function () {",
        "    if (!(\"caches\" in window)) return;",
        "    if (!window.confirm(\"Clear all cached media and the offline page copy on this device?\")) return;",
        "    clearTimeout(plWifiTimer);",
        "    plStopPreload(plPreloadPaused);",
        "    var btn = this;",
        "    var label = btn.textContent;",
        "    btn.disabled = true;",
        "    try {",
        "      for (var name of await caches.keys()) if (name.startsWith(plPartialPrefix)) await caches.delete(name);",
        "      await caches.delete(\"ytwatcher-media-v1\");",
        "      plOfflineRefresh();",
        "      await caches.delete(\"ytwatcher-page-v1\");",
        "      btn.textContent = \"✓ cache cleared\";",
        "    } catch (e) {",
        "      btn.textContent = label;",
        "    }",
        "    setTimeout(function () { btn.disabled = false; btn.textContent = label; }, 2000);",
        "  });",
        "  // Auto-add latest: queue whatever the Latest section lists and",
        "  // is not queued yet. In Spanish mode only the Espanol section is",
        "  // scanned, so newly downloaded Spanish videos join the queue.",
        "  // Runs on startup and after every library refresh; never starts",
        "  // playback by itself.",
        "  function plAutoAddLatest() {",
        "    if (!plAutolatest.checked) return;",
        "    // On startup Safari may still be checking the router. Re-read the",
        "    // current list when that check ends, without moving existing items.",
        "    if (pl.length > 1 && plRouterCheck && !plOnWifi()) {",
        "      plRouterPromise.then(plAutoAddLatest);",
        "      return;",
        "    }",
        *r"""
    var spanish = plSpanish.classList.contains("active");
    var selector = spanish ? "section[data-channel='Espanol'] li[data-id]:not(.watched)" :
      "section.latest li[data-id]:not(.watched)";
    plQueueFrom(selector, false, false, spanish);

    // A timer may start after the page already appended Latest while offline.
    // Apply this once per confirmation so reloads never undo a later drag or skip.
    var key = "ytwatcher:playlist-prioritized-until";
    if (!plWifiConfirmed() || !plOnWifi() || localStorage.getItem(key) === String(plWifiUntil)) return;
    localStorage.setItem(key, String(plWifiUntil));
    var queued = new Map(pl.slice(1).map(function (item) { return [plItemId(item), item]; }));
    var next = new Set();
    document.querySelectorAll(selector).forEach(function (li) {
      var item = queued.get(li.dataset.id);
      if (item && !li.hidden && !item.cyclePlayed) next.add(item);
    });
    if (!next.size) return;
    var rest = pl.slice(1).filter(function (item) { return !next.has(item); });
    pl = [pl[0], ...next, ...rest];
    plSave();
    plRender();
  }
  // The timer's own handler restores its deadline before this listener runs.
  if (plWifiConfirm) plWifiConfirm.addEventListener("click", function () {
    if (plWifiConfirmed()) plAutoAddLatest();
  });
  window.addEventListener("storage", function (event) {
    if (event.key === plWifiUntilKey && plWifiConfirmed()) plAutoAddLatest();
  });
""".splitlines(),
        "  function plUpdateButtons() {",
        "    plOfflinePaint();",
        "    var playingHref = plIndex >= 0 && pl[plIndex] ? pl[plIndex].href : null;",
        "    document.querySelectorAll(\".pl-add\").forEach(function (btn) {",
        "      var li = btn.closest(\"li\");",
        "      var href = li.querySelector(\"a\").getAttribute(\"href\");",
        "      var queued = pl.some(function (item) { return item.href === href; });",
        '      li.classList.toggle("pl-current-video", href === playingHref);',
        "      li.classList.toggle(\"pl-queued\", queued);",
        "      btn.classList.toggle(\"pl-added\", queued);",
        "      btn.textContent = queued ? \"\\u2713 In playlist\" : \"+ Playlist\";",
        "    });",
        "  }",
        "  plRender();",
        "  plTryResume();",
        "  var applyFns = [];",
        '  function applyStaticVisibility() {',
        '    document.querySelectorAll("[data-static-folder]").forEach(function (folder) {',
        '      var hidden = false;',
        '      try { hidden = localStorage.getItem("ytwatcher:static-hidden:" + folder.dataset.staticFolder) === "1"; } catch (e) {}',
        '      folder.querySelector("ul").hidden = hidden;',
        '      var button = folder.querySelector(".static-fold");',
        '      button.textContent = hidden ? "Show" : "Hide";',
        '      button.setAttribute("aria-expanded", String(!hidden));',
        '    });',
        '  }',
        '  applyStaticVisibility();',
        '  document.getElementById("static-sections").addEventListener("click", function (ev) {',
        '    var fold = ev.target.closest(".static-fold");',
        '    if (fold) {',
        '      var folder = fold.closest("[data-static-folder]");',
        '      var list = folder.querySelector("ul");',
        '      list.hidden = !list.hidden;',
        '      fold.textContent = list.hidden ? "Show" : "Hide";',
        '      fold.setAttribute("aria-expanded", String(!list.hidden));',
        '      try { localStorage.setItem("ytwatcher:static-hidden:" + folder.dataset.staticFolder, list.hidden ? "1" : "0"); } catch (e) {}',
        '      return;',
        '    }',
        '    var btn = ev.target.closest(".pl-add");',
        '    if (!btn) return;',
        '    var li = btn.closest("li[data-static]");',
        '    if (!li) return;',
        '    var a = li.querySelector("a");',
        '    var href = a.getAttribute("href");',
        '    var idx = pl.findIndex(function (item) { return item.href === href; });',
        '    if (idx >= 0) { plRemoveAt(idx, false); return; }',
        '    var insertAt = plIndex >= 0 ? plIndex + 1 : pl.length;',
        '    pl.splice(insertAt, 0, {href: href, name: a.textContent, static: true, subs: li.dataset.subs || ""});',
        '    plSave();',
        '    if (pl.length === 1) plPlayAt(0);',
        '    else plRender();',
        '  });',
        "  function applyAll() { applyFns.forEach(function (fn) { fn(); }); plRender(); }",
        "  function bindAvailableVideos() {",
        *r"""
    var latest = document.querySelector('section.latest');
    if (latest) {
      var latestButton = latest.querySelector('.latest-toggle'), latestList = latest.querySelector('ul');
      function updateLatestDisclosure() {
        latestList.hidden = !latestVisible;
        latestButton.textContent = latestVisible ? 'Hide' : 'Show';
        latestButton.setAttribute('aria-expanded', String(latestVisible));
      }
      latestButton.onclick = function () { latestVisible = !latestVisible; updateLatestDisclosure(); };
      updateLatestDisclosure();
    }
""".splitlines(),
        "    applyFns = [];",
        '    document.querySelectorAll("#video-sections ul").forEach(function (ul) {',
        '    var items = Array.prototype.slice.call(ul.querySelectorAll("li[data-id]"));',
        "    if (!items.length) return;",
        "    var original = items.slice();",
        "    function apply() {",
        "      original.forEach(function (li) {",
        "        var isWatched = watched.has(li.dataset.id);",
        '        li.classList.toggle("watched", isWatched);',
        '        li.querySelector(".watch-toggle").textContent = isWatched ? "\\u2713 Watched" : "Mark watched";',
        "      });",
        "      original.filter(function (li) { return !watched.has(li.dataset.id); })",
        "        .concat(original.filter(function (li) { return watched.has(li.dataset.id); }))",
        "        .forEach(function (li) { ul.appendChild(li); });",
        "    }",
        "    applyFns.push(apply);",
        "    items.forEach(function (li) {",
        '      li.querySelector(".pl-add").addEventListener("click", function () {',
        '        var a = li.querySelector("a");',
        '        var href = a.getAttribute("href");',
        "        var idx = pl.findIndex(function (item) { return item.href === href; });",
        "        if (idx >= 0) { plRemoveAt(idx, false); return; }",
        "        // Insert right behind the currently playing item so it",
        "        // plays next; with nothing playing, append at the end.",
        "        var insertAt = plIndex >= 0 ? plIndex + 1 : pl.length;",
        "        pl.splice(insertAt, 0, { href: href, name: a.textContent, id: li.dataset.id, subs: li.dataset.subs || \"\", dur: li.dataset.dur || \"\" });",
        "        plSave();",
        "        // First item added to an empty playlist: start playing it.",
        "        if (pl.length === 1) { plPlayAt(0); return; }",
        "        plRender();",
        "      });",
        '      li.querySelector(".watch-toggle").addEventListener("click", function () {',
        "        var id = li.dataset.id;",
        "        var isWatched = !watched.has(id);",
        "        if (isWatched) { watched.add(id); } else { watched.delete(id); }",
        "        save(watched);",
        "        report(id, isWatched);",
        "        applyAll();",
        "      });",
        "      bindMediaActions(li);",
        "    });",
        "    });",
        "    // Per-section controls: Hide/Show collapses the list,",
        "    // Show all reveals files older than the watchlist window",
        "    // (rendered hidden with class 'old'). Channels with sub-",
        "    // folders additionally get per-subgroup Hide/Show all; the",
        "    // section's Show all overrides every subgroup. State persists",
        "    // in localStorage and is re-applied after every library",
        "    // refresh.",
        '    document.querySelectorAll("#video-sections section[data-channel]").forEach(function (sec) {',
        "      var channel = sec.dataset.channel;",
        '      var foldBtn = sec.querySelector(".sec-fold");',
        '      var oldBtn = sec.querySelector(".sec-old");',
        "      function applySub(sub) {",
        '        var key = channel + "|" + (sub.dataset.sub || "");',
        "        var st = subState[key] || {};",
        '        sub.querySelector("ul").hidden = !!st.collapsed;',
        '        var fb = sub.querySelector(".sub-fold");',
        '        if (fb) fb.textContent = st.collapsed ? "Show" : "Hide";',
        "        var showAll = !!st.showAll || !!(secState[channel] || {}).showAll;",
        '        sub.querySelectorAll("li.old").forEach(function (li) { li.hidden = !showAll; });',
        '        var ob = sub.querySelector(".sub-old");',
        '        if (ob) ob.textContent = showAll ? "Hide old" : "Show all";',
        "      }",
        "      function applySec() {",
        "        var st = secState[channel] || {};",
        '        var body = sec.querySelector(".chan-body");',
        "        if (body) body.hidden = !!st.collapsed;",
        '        if (foldBtn) foldBtn.textContent = st.collapsed ? "Show" : "Hide";',
        '        var subs = sec.querySelectorAll(".subgroup");',
        "        if (subs.length) {",
        "          subs.forEach(applySub);",
        "        } else {",
        '          sec.querySelectorAll("li.old").forEach(function (li) { li.hidden = !st.showAll; });',
        "        }",
        '        if (oldBtn) oldBtn.textContent = st.showAll ? "Hide old" : "Show all";',
        "        applyLatestVisibility();",
        "      }",
        "      if (foldBtn) foldBtn.addEventListener(\"click\", function () {",
        "        var st = secState[channel] || {};",
        "        st.collapsed = !st.collapsed;",
        "        secState[channel] = st;",
        "        secStateSave();",
        "        applySec();",
        "      });",
        "      if (oldBtn) oldBtn.addEventListener(\"click\", function () {",
        "        var st = secState[channel] || {};",
        "        st.showAll = !st.showAll;",
        "        secState[channel] = st;",
        "        secStateSave();",
        "        applySec();",
        "      });",
        '      sec.querySelectorAll(".subgroup").forEach(function (sub) {',
        '        var key = channel + "|" + (sub.dataset.sub || "");',
        '        var qb = sub.querySelector(".sub-queue");',
        '        var fb = sub.querySelector(".sub-fold");',
        '        var ob = sub.querySelector(".sub-old");',
        '        if (qb) qb.addEventListener("click", function () {',
        "          // Queue every non-watched video of this folder — unlike",
        "          // the section bulk buttons this includes folded and",
        "          // 'old' entries (course folders are mostly old).",
        "          var have = {};",
        "          pl.forEach(function (item) { have[item.href] = true; });",
        "          var fresh = [];",
        '          sub.querySelectorAll("li[data-id]:not(.watched)").forEach(function (li) {',
        '            var a = li.querySelector("a");',
        '            var href = a.getAttribute("href");',
        "            if (!have[href]) {",
        "              have[href] = true;",
        '              fresh.push({ href: href, name: a.textContent, id: li.dataset.id, subs: li.dataset.subs || "", dur: li.dataset.dur || "" });',
        "            }",
        "          });",
        "          plQueueItems(fresh);",
        "        });",
        '        if (fb) fb.addEventListener("click", function () {',
        "          var st = subState[key] || {};",
        "          st.collapsed = !st.collapsed;",
        "          subState[key] = st;",
        "          subStateSave();",
        "          applySub(sub);",
        "          applyLatestVisibility();",
        "        });",
        '        if (ob) ob.addEventListener("click", function () {',
        "          var st = subState[key] || {};",
        "          st.showAll = !st.showAll;",
        "          subState[key] = st;",
        "          subStateSave();",
        "          applySub(sub);",
        "        });",
        "      });",
        "      applySec();",
        "    });",
        "    // Watched toggles run through applyAll(), so hook Latest",
        "    // visibility into it (drops watched entries immediately).",
        "    applyFns.push(applyLatestVisibility);",
        "    applyAll();",
        "    plUpdateButtons();",
        "  }",
        "  var libraryRefreshBusy = false;",
        "  function refreshAvailableVideos() {",
        "    if (libraryRefreshBusy || document.hidden) return;",
        "    libraryRefreshBusy = true;",
        '    fetch(location.pathname + "?_library=" + Date.now(), { cache: "no-store" })',
        "      .then(function (r) { if (!r.ok) throw new Error(\"HTTP \" + r.status); return r.text(); })",
        "      .then(function (text) {",
        "        // Compare the embedded listing fingerprints instead of the",
        "        // DOM: applyAll() reorders and re-marks the live DOM, so an",
        "        // innerHTML comparison would never match.",
        "        var fpMatch = text.match(/<!--\\s*index-fingerprint:\\s*([a-f0-9]{40})\\s*-->/);",
        "        var incomingFp = fpMatch && fpMatch[1];",
        "        if (incomingFp && incomingFp === currentFingerprint) return;",
        '        var fresh = new DOMParser().parseFromString(text, "text/html");',
        '        var incoming = fresh.getElementById("video-sections");',
        '        var current = document.getElementById("video-sections");',
        "        if (!incoming || !current) return;",
        "        current.innerHTML = incoming.innerHTML;",
        '        var freshStatic = fresh.getElementById("static-sections");',
        '        if (freshStatic) document.getElementById("static-sections").innerHTML = freshStatic.innerHTML;',
        '        applyStaticVisibility();',
        '        plUpdateButtons();',
        "        if (incomingFp) currentFingerprint = incomingFp;",
        '        var incomingStatus = fresh.getElementById("library-status");',
        '        if (incomingStatus) document.getElementById("library-status").innerHTML = incomingStatus.innerHTML;',
        "        bindAvailableVideos();",
        "        plAutoAddLatest();",
        "        // Reconcile stored playlist hrefs with the refreshed library:",
        "        // a video upgrade can change the file extension, so keep the",
        "        // playlist pointing at the current file by matching data-id.",
        "        var hrefById = {};",
        "        var subsById = {};",
        '        document.querySelectorAll("#video-sections li[data-id]").forEach(function (li) {',
        '          var a = li.querySelector("a");',
        '          if (a) hrefById[li.dataset.id] = a.getAttribute("href");',
        '          subsById[li.dataset.id] = li.dataset.subs || "";',
        "        });",
        "        var plChanged = false;",
        "        pl.forEach(function (item) {",
        "          var newHref = hrefById[item.id];",
        "          if (newHref && newHref !== item.href) { item.href = newHref; plChanged = true; }",
        "          var newSubs = subsById[item.id];",
        "          if (newSubs !== undefined && newSubs !== (item.subs || \"\")) {",
        "            item.subs = newSubs; plChanged = true;",
        "            if (pl[plIndex] === item) { plApplyTracks(item); plLoadSubs(item); }",
        "          }",
        "        });",
        "        if (plChanged) plSave();",
        "        plRender();",
        "      })",
        "      .catch(function () {})",
        "      .then(function () { libraryRefreshBusy = false; });",
        "  }",
        "  bindAvailableVideos();",
        "  plAutoAddLatest();",
        "  // A manual download just finished (marker set before the reload):",
        "  // insert the new file right behind the currently playing item",
        "  // so it plays next. With nothing playing, it lands at the end.",
        "  (function plQueueJustDownloaded() {",
        "    var marker = localStorage.getItem(\"ytwatcher:pl-queue-next\");",
        "    if (!marker) return;",
        "    localStorage.removeItem(\"ytwatcher:pl-queue-next\");",
        "    var li = null;",
        "    if (marker !== \"latest\") {",
        "      li = document.querySelector('#video-sections li[data-id=\"' + marker + '\"]');",
        "    }",
        "    if (!li) {",
        "      li = document.querySelector(\"section[data-channel='manually'] li[data-id]\");",
        "    }",
        "    if (!li) return;",
        "    var a = li.querySelector(\"a\");",
        "    var href = a.getAttribute(\"href\");",
        "    if (pl.some(function (item) { return item.href === href; })) return;",
        "    var insertAt = plIndex >= 0 ? plIndex + 1 : pl.length;",
        "    pl.splice(insertAt, 0, { href: href, name: a.textContent, id: li.dataset.id, subs: li.dataset.subs || \"\" });",
        "    plSave();",
        "    plRender();",
        "  })();",
        "  setInterval(refreshAvailableVideos, 60000);",
        '  document.addEventListener("visibilitychange", function () {',
        "    if (!document.hidden) refreshAvailableVideos();",
        "  });",
        "})();",
        "</script>",
        "</body>",
        "</html>",
    ])
    return "\n".join(lines)


# Serializes index.html rebuilds: the watcher loop and manual download
# jobs (API or CLI) can trigger one concurrently.
_index_lock = threading.Lock()


# Service worker for offline playback, served by nginx next to index.html.
# The "Preload offline" button fills MEDIA_CACHE via the Cache Storage
# API; the fetch handler serves cached media when the network is gone
# and answers Range requests on cached entries with a proper 206 so
# seeking keeps working offline. Needs HTTPS (secure context).
SERVICE_WORKER_JS = r"""
var PAGE_CACHE = "ytwatcher-page-v1";
var MEDIA_CACHE = "ytwatcher-media-v1";
var MEDIA_RE = /\.(webm|mp4|m4a|mp3|opus|ogg|aac|wav|flac|mkv|vtt|dict\.json)(\?|$)/i;
var DICT_REVISION = 2;

self.addEventListener("install", function (e) { e.waitUntil(self.skipWaiting()); });
self.addEventListener("activate", function (e) { e.waitUntil(self.clients.claim()); });

self.addEventListener("fetch", function (event) {
  var req = event.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // A tapped media link is also a navigation. It must use the media cache,
  // never receive library HTML or overwrite the offline library page.
  var isMedia = MEDIA_RE.test(url.pathname);
  var scope = new URL(self.registration.scope);
  var isLibrary = url.pathname === scope.pathname || url.pathname === scope.pathname + "index.html";
  if (!isMedia && req.mode === "navigate" && isLibrary) {
    event.respondWith((async function () {
      var pages = await caches.open(PAGE_CACHE);
      try {
        var page = await fetch(req);
        if (page.ok && /text\/html/i.test(page.headers.get("Content-Type") || "")) {
          try { await pages.put(self.registration.scope, page.clone()); } catch (e) {}
        }
        return page;
      } catch (e) {
        var hit = await pages.match(self.registration.scope);
        return hit && /text\/html/i.test(hit.headers.get("Content-Type") || "") ? hit : Response.error();
      }
    })());
    return;
  }
  // Explicit preload owns its abortable fetch and cache write. A cloned
  // response here would keep downloading after the page cancels its copy.
  if (!isMedia || req.headers.has("X-YTWatcher-Preload")) return;
  event.respondWith((async function () {
    var cache = await caches.open(MEDIA_CACHE);
    // Word dictionaries are small and rebuildable. Refresh online; retain
    // the last copy offline instead of pinning an outdated lexicon forever.
    if (/\.dict\.json$/i.test(url.pathname)) {
      try {
        var fresh = await fetch(req);
        if (fresh.ok) {
          await cache.put(req, fresh.clone());
          return fresh;
        }
      } catch (e) {}
      var saved = await cache.match(req, {ignoreSearch: true});
      return saved || new Response("Offline dictionary unavailable", {status: 503});
    }
    var cached = await cache.match(req, { ignoreSearch: true });
    if (cached) {
      var range = req.headers.get("range");
      var m = range && /^bytes=(\d*)-(\d*)$/.exec(range);
      if (m) {
        var buf = await cached.arrayBuffer();
        var size = buf.byteLength;
        var start = m[1] ? Number(m[1]) : Math.max(0, size - Number(m[2]));
        var end = m[1] && m[2] ? Math.min(Number(m[2]), size - 1) : size - 1;
        if ((!m[1] && (!m[2] || Number(m[2]) === 0)) || !Number.isSafeInteger(start) ||
            !Number.isSafeInteger(end) || start >= size || start > end) {
          return new Response(null, {status: 416, headers: {"Content-Range": "bytes */" + size}});
        }
        return new Response(buf.slice(start, end + 1), {
          status: 206,
          headers: {
            "Content-Range": "bytes " + start + "-" + end + "/" + size,
            "Content-Length": String(end - start + 1),
            "Accept-Ranges": "bytes",
            "Content-Type": cached.headers.get("Content-Type") || "application/octet-stream",
          },
        });
      }
      return cached;
    }
    var resp = await fetch(req);
    // Cache Storage rejects partial 206 responses. Only complete files
    // belong here; range misses may still stream directly when online.
    if (resp.status === 200) {
      try {
        await cache.put(req, resp.clone());
        if (!/\.vtt$/i.test(url.pathname)) {
          var client = event.clientId && await self.clients.get(event.clientId);
          if (client) client.postMessage("ytwatcher-media-cached");
        }
      } catch (e) {}
    }
    return resp;
  })());
});
""".lstrip()

# Minimal PWA manifest so "Add to Home Screen" installs the page as a
# standalone app (better offline behavior and cache quota on iOS).
PWA_MANIFEST = r"""
{
  "name": "ytwatcher",
  "short_name": "ytwatcher",
  "start_url": "./",
  "scope": "./",
  "display": "standalone",
  "background_color": "#000000",
  "theme_color": "#000000"
}
""".lstrip()


def update_index_html(download_dir, api_port=DEFAULT_API_PORT,
                      site_title=DEFAULT_SITE_TITLE, max_age_days=None,
                      latest_max_age_days=None, speeds=None, files=None):
    """Regenerate download_dir/index.html if the file listing has changed.

    The page is always built from a full recursive scan of download_dir, so
    deleted files disappear automatically. When max_age_days is set, files
    whose mtime is older than that many days stay on the page but are
    tagged "old" and hidden by default; each section gets a "show all"
    button that reveals them (they stay on disk either way); the
    "manually" folder is exempt. Watched files are deleted from disk
    once their mark is older than settings.watched_grace_minutes,
    except for keep_watched subscriptions, whose files stay in place
    and are listed dimmed (watched.json is the log).

    latest_max_age_days filters the "Latest" section to the most recent N
    days (creation time); videos marked as watched never appear in it,
    and neither do channels of subscriptions with exclude_from_latest:
    true.
    speeds maps channel folder -> playback speed
    (from subscriptions.yaml); when omitted it is derived from the current
    config, falling back to empty if the config cannot be read. files is an
    optional precomputed walk_video_files list (NFS walk dedup).
    """
    with _index_lock:
        try:
            config = load_config()
        except Exception:
            config = {}
        static = scan_static_media(config.get("static", []))
        if speeds is None:
            try:
                speeds = channel_speeds(config)
            except Exception:
                speeds = {}
        groups = scan_downloads(download_dir, files=files)
        # Subscriptions with exclude_from_latest: true keep their channel
        # out of the "Latest" section (their section listing is
        # unaffected).
        latest_excluded = {s["name"] for s in config.get("subscriptions", [])
                           if isinstance(s, dict) and s.get("exclude_from_latest")
                           and "name" in s}
        if max_age_days:
            cutoff = time.time() - max_age_days * 86400
            # Don't drop old files from the page — tag them so the
            # template can hide them by default and the per-section
            # "show all" button can reveal them. "manually" is exempt:
            # those downloads are deliberate one-offs, and an old upload
            # would otherwise be hidden the moment it is downloaded.
            for channel, entries in groups.items():
                if channel == "manually":
                    continue
                for e in entries:
                    if e["mtime"] < cutoff:
                        e["old"] = True
        # The displayed count covers only the files visible by default.
        total = sum(
            1 for entries in groups.values() for e in entries if not e.get("old")
        )
        channels = len(groups)
        watched = load_watched()
        keep_channels = {s["name"] for s in config.get("subscriptions", [])
                         if isinstance(s, dict) and s.get("keep_watched") and "name" in s}
        index_path = Path(download_dir) / "index.html"
        for name, content in (("sw.js", SERVICE_WORKER_JS),
                              ("manifest.json", PWA_MANIFEST)):
            sidecar = Path(download_dir) / name
            try:
                stale = sidecar.read_text(encoding="utf-8") != content
            except OSError:
                stale = True
            if stale:
                tmp = _tmp_path(sidecar)
                tmp.write_text(content, encoding="utf-8")
                tmp.replace(sidecar)
        # Newest videos across all channels; the window is controlled by
        # settings.latest_max_age_days (24h in the shipped config), not by
        # a fixed entry count. Watched videos are excluded even before the
        # next round deletes their files, and channels of subscriptions
        # with exclude_from_latest: true never appear here.
        latest = sorted(
            (entry for entries in groups.values() for entry in entries),
            key=lambda e: e["mtime"],
            reverse=True,
        )
        if latest_excluded:
            latest = [e for e in latest if e.get("channel") not in latest_excluded]
        if watched:
            latest = [e for e in latest if entry_id(e) not in watched]
        if latest_max_age_days:
            cutoff = time.time() - latest_max_age_days * 86400
            latest = [e for e in latest if e["mtime"] >= cutoff]
        fp = fingerprint(groups, site_title, speeds, watched, static,
                         latest_excluded=latest_excluded, latest=latest, keep_channels=keep_channels)
        if read_existing_fingerprint(index_path) == fp:
            return False, total, channels
        now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        html_content = generate_index_html(groups, total, channels, now_str, fp, latest=latest, api_port=api_port, site_title=site_title, speeds=speeds, static=static, keep_channels=keep_channels)
        tmp = _tmp_path(index_path)
        tmp.write_text(html_content, encoding="utf-8")
        tmp.replace(index_path)
        log.info("index.html updated (%d videos across %d channels)", total, channels)
        return True, total, channels


# ---------------------------------------------------------------------------
# HTTP API: watched marks, config editing, manual downloads (+ deletion)
# ---------------------------------------------------------------------------


def delete_watched_videos(download_dir, watched_ids, keep_channels=(), files=None):
    """Delete downloaded files whose video ID is in watched_ids.

    Files under a channel named in keep_channels are left untouched:
    those subscriptions treat the watched mark as a log entry only
    (watched.json), keeping the file in place so its folder structure
    survives; the index shows the entry dimmed. Returns the list of
    deleted paths; the index page is rebuilt from a full scan, so they
    disappear from it automatically.

    files: optional precomputed list from walk_video_files, to avoid a
    second NFS tree walk per round.
    """
    if not watched_ids:
        return []
    root = Path(download_dir)
    if not root.is_dir():
        return []
    if files is None:
        files = walk_video_files(root)
    removed = []
    for path in files:
        rel = path.relative_to(root)
        if "watched" in rel.parts[:-1]:
            # Already archived in a 'watched' subdirectory.
            continue
        id_match = VIDEO_ID_RE.search(path.name)
        if id_match:
            candidate_ids = (id_match.group(1),)
        else:
            # Files without a YouTube ID in the name are marked on the
            # index page with a path-derived pseudo-ID (see entry_id);
            # check both the current "m_" and the legacy "m" format so
            # older marks in watched.json still apply.
            digest = hashlib.sha1(rel.as_posix().encode("utf-8")).hexdigest()[:10]
            candidate_ids = ("m_" + digest, "m" + digest)
        if not any(vid in watched_ids for vid in candidate_ids):
            continue
        channel = rel.parts[0] if len(rel.parts) > 1 else None
        if channel in keep_channels:
            # keep_watched subscriptions keep their files: the watched
            # mark is only a log entry (watched.json); the file stays in
            # its folder and shows dimmed on the index page.
            continue
        try:
            # Subtitle sidecars ("Name [id].es.vtt") and their
            # dictionaries ("Name [id].es.dict.json") follow the video.
            try:
                sidecars = [
                    p for p in path.parent.iterdir()
                    if p.name.startswith(path.stem + ".")
                    and (p.suffix == ".vtt" or p.name.endswith(".dict.json"))
                ]
            except OSError:
                sidecars = []
            path.unlink()
            for sidecar in sidecars:
                sidecar.unlink(missing_ok=True)
            removed.append(path)
            log.info("deleted watched video: %s", path.name)
        except OSError as e:
            log.error("failed to remove %s: %s", path, e)
    return removed


def walk_video_files(download_dir):
    """One recursive walk of download_dir, returning only video files.

    The download dir is on NFS, where a full tree enumeration is slow;
    callers doing several listing passes per round should share one walk.
    """
    root = Path(download_dir)
    if not root.is_dir():
        return []
    return [p for p in root.rglob("*") if is_video_file(p)]


def prune_watched_marks(download_dir, watched_ids, files=None):
    """Drop path-derived pseudo-IDs whose file no longer exists.

    Pseudo-IDs (see entry_id) die when their file is deleted, renamed, or
    moved, and would accumulate in watched.json forever. Real YouTube IDs
    are kept even with no matching file: the ID namespace is global, so
    the mark may still be wanted for a file that reappears elsewhere
    under download_dir. Legacy "m"+10hex pseudo-IDs stay live when the
    same path hash exists under the new "m_" format.

    files: optional precomputed list from walk_video_files, to avoid a
    second NFS tree walk per round.
    """
    pseudo_ids = {vid for vid in watched_ids if is_pseudo_id(vid)}
    if not pseudo_ids:
        return watched_ids
    root = Path(download_dir)
    if files is None:
        files = walk_video_files(root)
    live_hashes = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        live_hashes.add(hashlib.sha1(rel.encode("utf-8")).hexdigest()[:10])
    live = set()
    for vid in pseudo_ids:
        digest = vid[2:] if vid.startswith("m_") else vid[1:]
        if digest in live_hashes:
            live.add(vid)
    return (watched_ids - pseudo_ids) | live


class ApiHandler(BaseHTTPRequestHandler):
    """HTTP API backing the index page.

    GET  /watched   returns {"ids": [...]} — the server's watched set.
    POST /watched   {"id": "<video id>", "watched": true} adds or removes
                    the ID in watched.json. Nothing here deletes files;
                    deletion happens at the start of the next scan round,
                    so an accidental mark can be undone before it runs.
    GET  /config    returns the raw subscriptions.yaml text.
    POST /config    replaces subscriptions.yaml (raw YAML body) after
                    validation; 400 with {"problems": [...]} if invalid.
    POST /download  {"url": "...", "quality": "720"|"best"|"audio"} starts
                    a manual download job; 202 with {"job_id": "..."}.
    GET  /downloads returns the status of recent manual download jobs.
    POST /video-upgrade {"rel": "<path relative to download_dir>"} starts
                    a job that downloads the video stream for an audio-only
                    file and merges it in; 202 with {"job_id": "..."}.
    POST /subtitle-download {"rel": "<path relative to download_dir>"}
                    fetches published/automatic subtitles as VTT sidecars.
    POST /audio-convert {"rel": "<path relative to download_dir>"} starts
                    a job that strips the video stream of a file, keeping
                    audio only (local ffmpeg); 202 with {"job_id": "..."}.
    POST /rebuild-index rescans the download folders and regenerates
                    index.html synchronously; 200 with {"changed": bool,
                    "videos": int, "channels": int}.
    GET  /cookies   returns whether cookies.txt is set (never its content).
    POST /cookies   replaces cookies.txt (raw Netscape export body); an
                    empty body removes it.
    """

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Study-Deck")

    def _json(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith(("/flashcards", "/learning-share")):
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Vary", "X-Study-Deck")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    # Hostnames the API answers for (compared against the Host header):
    # exact names, 'prefix*' wildcards, or CIDR networks (see
    # host_allowed). start_api replaces this with the server's own
    # addresses plus settings.api_allowed_hosts.
    allowed_hosts = frozenset({"127.0.0.1", "::1", "localhost"})

    def _origin_allowed(self):
        """True when the Host header names this server and the request has
        no Origin header (curl, server-side clients) or the Origin's
        hostname matches the Host header's.

        The Host allowlist blocks DNS-rebinding: a foreign site whose DNS
        starts pointing at this server would otherwise pass the
        Origin==Host comparison. Ports are ignored: the index page is
        served by nginx on :443 while the API runs on :8791, so same-host
        browser requests are cross-origin only by port.
        """
        host = urllib.parse.urlsplit("//" + self.headers.get("Host", "")).hostname or ""
        if not host_allowed(host, self.allowed_hosts):
            return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        origin_host = urllib.parse.urlsplit(origin).hostname or ""
        return origin_host.lower() == host.lower()

    def _read_body(self):
        """Read the request body, or None after sending 4xx if unusable."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._json(400, {"error": "bad Content-Length"})
            return None
        if length > MAX_REQUEST_BODY:
            self._json(413, {"error": "request body too large"})
            return None
        # Bound the time a client can trickle a body (slow-loris).
        self.connection.settimeout(REQUEST_BODY_TIMEOUT)
        return self.rfile.read(length)

    def do_OPTIONS(self):
        if not self._origin_allowed():
            self._json(403, {"error": "cross-origin request forbidden"})
            return
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if not self._origin_allowed():
            self._json(403, {"error": "cross-origin request forbidden"})
            return
        if urllib.parse.urlsplit(self.path).path == "/learning-share":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            try:
                self._json(200, learning_share.status((query.get("id") or [""])[0]))
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
        elif urllib.parse.urlsplit(self.path).path == "/learning-export":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            result = learning_export.status((query.get("id") or [""])[0])
            self._json(200 if result else 404, result or {"error": "Export status expired. Open All exported learning clips, or export again."})
        elif self.path == "/learning-exports":
            self._json(200, {"jobs": learning_export.jobs()})
        elif self.path.startswith("/dictionary"):
            self._get_dictionary()
        elif urllib.parse.urlsplit(self.path).path == "/sentence-translation":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            job_id = (query.get("id") or [""])[0]
            with _sentence_lock:
                job = _sentence_jobs.get(job_id)
                result = {k: v for k, v in job.items() if k != "key"} if job else None
            self._json(200 if result else 404, result or {"error": "Translation expired. Try again."})
        elif self.path == "/flashcards":
            self._study_api("list")
        elif self.path == "/watched":
            # The page merges this into its localStorage watched set, so
            # marks sync across browsers and the server stays the source
            # of truth.
            with _watched_lock:
                marks = load_watched_marks()
                self._json(200, {"ids": sorted(marks), "marks": marks})
        elif self.path == "/config":
            try:
                body = CONFIG_FILE.read_bytes()
            except OSError as e:
                self._json(500, {"error": str(e)})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/cookies":
            # Report only whether cookies are set — never the content:
            # this API is unauthenticated, and cookies are a session secret.
            lines = 0
            if COOKIES_FILE.exists():
                try:
                    lines = sum(
                        1 for line in
                        COOKIES_FILE.read_text(encoding="utf-8").splitlines()
                        if line.strip() and not line.startswith("#")
                    )
                except OSError:
                    pass
            self._json(200, {"set": COOKIES_FILE.exists(), "lines": lines})
        elif self.path == "/downloads":
            with _download_jobs_lock:
                jobs = sorted(_download_jobs.values(),
                              key=lambda j: j["created"], reverse=True)
            self._json(200, {"jobs": jobs})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._origin_allowed():
            self._json(403, {"error": "cross-origin request forbidden"})
            return
        if self.path in ("/learning-share", "/learning-share/revoke"):
            self._post_learning_share()
        elif self.path == "/learning-export":
            self._post_learning_export()
        elif self.path == "/watched":
            self._post_watched()
        elif self.path == "/config":
            self._post_config()
        elif self.path == "/download":
            self._post_download()
        elif self.path == "/video-upgrade":
            self._post_video_upgrade()
        elif self.path == "/subtitle-download":
            self._post_video_upgrade(subtitles=True)
        elif self.path == "/audio-convert":
            self._post_audio_convert()
        elif self.path == "/rebuild-index":
            self._post_rebuild_index()
        elif self.path == "/build-dict":
            self._post_build_dict()
        elif self.path == "/translate-sentence":
            self._post_sentence_translation()
        elif self.path in ("/flashcards/record", "/flashcards/quiz", "/flashcards/review"):
            self._study_api(self.path.rsplit("/", 1)[-1])
        elif self.path == "/cookies":
            self._post_cookies()
        else:
            self._json(404, {"error": "not found"})

    def _post_learning_share(self):
        body = self._read_body()
        if body is None:
            return
        try:
            result = learning_share.start(json.loads(body or b"{}"), revoke=self.path.endswith("/revoke"))
            self._json(202 if result["status"] in ("uploading", "revoking") else 200, result)
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception:
            log.exception("Could not start learning share")
            self._json(503, {"error": "Could not start sharing. Try again."})

    def _post_learning_export(self):
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            config = load_config()
            settings = config.get("settings", {})
            result = learning_export.start(data, settings.get("download_dir", "/srv/files"),
                                           [item["path"] for item in config.get("static", [])],
                                           LLM_URL, _sentence_gate)
            self._json(200 if result["status"] == "done" else 202, result)
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception:
            log.exception("Could not start learning export")
            self._json(503, {"error": "Could not start the learning export. Try again."})

    def _study_api(self, action):
        try:
            keys = self.headers.get_all("X-Study-Deck") or []
            deck = flashcards.check_deck(keys[0] if len(keys) == 1 else None)
            data = {}
            if action != "list":
                body = self._read_body()
                if body is None:
                    return
                data = json.loads(body or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("Expected an object")
            if action == "list":
                result = flashcards.list_cards(deck)
            elif action == "record":
                result = flashcards.record(deck, data.get("events"))
            elif action == "quiz":
                result = flashcards.next_card(deck, data.get("kind", "all"),
                                             data.get("target", "all"), data.get("exclude", []))
            else:
                result = flashcards.review(deck, data.get("card"), data.get("rating"), data.get("id"),
                                           data.get("assessment"))
            self._json(200, result)
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except LookupError as exc:
            self._json(404, {"error": str(exc)})
        except Exception as exc:
            log.warning("flashcard storage failed: %s", type(exc).__name__)
            self._json(503, {"error": "Could not save or load flashcards. Please try again."})

    def _post_sentence_translation(self):
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Expected an object")
            text = data.get("text", "")
            src, dst = data.get("from", "es"), data.get("to", "en")
            src = src.strip().lower() if isinstance(src, str) else src
            dst = dst.strip().lower() if isinstance(dst, str) else dst
            if not isinstance(text, str) or not text.strip() or len(text) > 2000:
                raise ValueError("Sentence must contain 1–2000 characters")
            if not all(isinstance(code, str) and _LANGUAGE_RE.fullmatch(code) for code in (src, dst)):
                raise ValueError("Invalid language code")
            text = " ".join(text.split())
            text.encode("utf-8")
        except (ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        if src == dst:
            self._json(200, {"status": "done", "translation": text})
            return
        result = request_sentence_translation(text, src, dst)
        if result is None:
            self._json(503, {"error": "Translator is busy. Please try again shortly."})
            return
        self._json(200 if result["status"] == "done" else 202, result)

    def _get_dictionary(self):
        """Translate one word (GET /dictionary?word=x&from=es&to=en).

        'from' defaults to the historical Spanish source, 'to' to
        English. Cached in dictionary.json; results look like
        {"en": "...", "pos": "verb", "inf": "comer"} ("en" is the gloss
        field regardless of the target language).
        """
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        word = (qs.get("word") or [""])[0].strip()
        src = (qs.get("from") or ["es"])[0].strip().lower()
        dst = (qs.get("to") or ["en"])[0].strip().lower()
        if not DICTIONARY_WORD_RE.fullmatch(word):
            self._json(400, {"error": "bad word"})
            return
        if not (_LANGUAGE_RE.match(src) and _LANGUAGE_RE.match(dst)):
            self._json(400, {"error": "bad language code"})
            return
        try:
            result = dictionary_lookup(word, src=src, dst=dst)
        except Exception as e:
            log.warning("dictionary lookup failed for %r (%s->%s): %s",
                        word, src, dst, e)
            self._json(502, {"error": "lookup failed (LLM unavailable?)"})
            return
        if not result:
            self._json(404, {"error": "no translation"})
            return
        self._json(200, {"word": word, "from": src, "to": dst, **result})

    def _post_build_dict(self):
        """Start (or report) the per-subtitle dictionary build.

        Body: {"path": "Chan/File.es.vtt"} (download_dir-relative). The
        dict file appears next to the subtitle as File.es.dict.json.
        """
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError as e:
            self._json(400, {"error": str(e)})
            return
        if not isinstance(data, dict):
            self._json(400, {"error": "Expected an object"})
            return
        rel = data.get("path", "")
        if not isinstance(rel, str) or not rel.endswith(".vtt"):
            self._json(400, {"error": "path must be a .vtt file"})
            return
        settings = load_config().get("settings", {})
        download_dir = settings.get("download_dir", "/srv/files")
        job = build_subtitle_dictionary(rel, download_dir)
        if job is None:
            self._json(400, {"error": "path not allowed"})
            return
        self._json(202, {"status": job["status"],
                         "done": job["done"], "total": job["total"],
                         "coverage": job.get("coverage", {}), "error": job.get("error", "")})

    def _post_watched(self):
        try:
            body = self._read_body()
            if body is None:
                return
            data = json.loads(body or b"{}")
            video_id = data.get("id", "")
            if not VIDEO_ID_API_RE.fullmatch(video_id):
                raise ValueError(f"bad video id: {video_id!r}")
            with _watched_lock:
                marks = load_watched_marks()
                if data.get("watched"):
                    stamp = data.get("marked_at", time.time())
                    if (not isinstance(stamp, (int, float)) or isinstance(stamp, bool)
                            or not math.isfinite(stamp) or stamp < 0):
                        raise ValueError("marked_at must be a non-negative timestamp")
                    marks[video_id] = min(float(stamp), time.time())
                else:
                    marks.pop(video_id, None)
                save_watched_marks(marks)
            log.info(
                "marked %s: %s",
                "watched" if data.get("watched") else "unwatched", video_id,
            )
            self._json(200, {"ok": True, "marked_at": marks.get(video_id)})
        except (ValueError, json.JSONDecodeError) as e:
            log.warning("bad /watched request: %s", e)
            self._json(400, {"error": str(e)})

    def _post_config(self):
        body = self._read_body()
        if body is None:
            return
        text = body.decode("utf-8", errors="replace")
        problems = save_config_text(text)
        if problems:
            for problem in problems:
                log.warning("rejected config edit: %s", problem)
            self._json(400, {"problems": problems})
            return
        log.info("subscriptions.yaml updated via API")
        self._json(200, {"ok": True})

    def _post_cookies(self):
        body = self._read_body()
        if body is None:
            return
        text = body.decode("utf-8", errors="replace")
        if not text.strip():
            try:
                COOKIES_FILE.unlink(missing_ok=True)
            except OSError as e:
                self._json(500, {"error": str(e)})
                return
            log.info("cookies.txt removed via API")
            self._json(200, {"ok": True, "set": False})
            return
        # Netscape cookies.txt format: 7 tab-separated fields per line.
        # "#HttpOnly_" lines are cookie lines too (the prefix marks the
        # HttpOnly flag), not comments.
        cookie_lines = [
            line for line in text.splitlines()
            if line.strip()
            and (not line.startswith("#") or line.startswith("#HttpOnly_"))
        ]
        if not cookie_lines or any(line.count("\t") < 6 for line in cookie_lines):
            self._json(400, {
                "error": "not a Netscape cookies.txt export "
                         "(each cookie line needs 7 tab-separated fields)",
            })
            return
        try:
            COOKIES_FILE.write_text(text, encoding="utf-8")
            COOKIES_FILE.chmod(0o600)
        except OSError as e:
            self._json(500, {"error": str(e)})
            return
        log.info("cookies.txt updated via API (%d cookie lines)", len(cookie_lines))
        self._json(200, {"ok": True, "set": True, "lines": len(cookie_lines)})

    def _post_download(self):
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError as e:
            self._json(400, {"error": str(e)})
            return
        url = str(data.get("url", "")).strip()
        quality = data.get("quality", "audio")
        if not url.startswith(("http://", "https://")):
            self._json(400, {"error": "url must start with http:// or https://"})
            return
        if quality not in MANUAL_QUALITY_PRESETS:
            self._json(400, {
                "error": "quality must be one of " + ", ".join(sorted(MANUAL_QUALITY_PRESETS)),
            })
            return
        job_id = uuid.uuid4().hex[:8]
        with _download_jobs_lock:
            running = sum(
                1 for job in _download_jobs.values()
                if job["status"] == "running"
            )
            if running >= MAX_CONCURRENT_DOWNLOADS:
                self._json(429, {
                    "error": "too many downloads in progress, try again later",
                })
                return
            _download_jobs[job_id] = {
                "id": job_id, "kind": "download", "url": url,
                "quality": quality,
                "status": "running", "error": None, "created": time.time(),
            }
            # Cap the job history; never evict a still-running job.
            while len(_download_jobs) > MAX_DOWNLOAD_JOBS:
                oldest = min(_download_jobs,
                             key=lambda k: _download_jobs[k]["created"])
                if _download_jobs[oldest]["status"] == "running":
                    break
                del _download_jobs[oldest]
        try:
            settings = load_config().get("settings", {})
        except Exception as e:
            log.error("manual download job %s: could not load config: %s",
                      job_id, e)
            with _download_jobs_lock:
                job = _download_jobs.get(job_id)
                if job is not None:
                    job["status"] = "failed"
                    job["error"] = "server configuration error"
            self._json(500, {"error": "could not load server configuration"})
            return
        thread = threading.Thread(
            target=run_download_job, args=(job_id, url, quality, settings),
            daemon=True,
        )
        thread.start()
        log.info("manual download job %s started: %s (%s)", job_id, url, quality)
        self._json(202, {"job_id": job_id})

    def _post_video_upgrade(self, subtitles=False):
        kind = "subtitle-download" if subtitles else "video-upgrade"
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("request must be a JSON object")
        except ValueError as e:
            self._json(400, {"error": str(e)})
            return
        try:
            config = load_config()
            settings = config.get("settings", {})
        except Exception as e:
            log.error("video-upgrade: could not load config: %s", e)
            self._json(500, {"error": "could not load server configuration"})
            return
        download_dir = settings.get("download_dir", "/srv/files")
        path = resolve_download_rel(download_dir, str(data.get("rel", "")))
        if (path is None or not path.is_file()
                or Path(download_dir).resolve() not in path.resolve().parents
                or not is_video_file(path)):
            self._json(400, {"error": "path is not a file under download_dir"})
            return
        match = VIDEO_ID_RE.search(path.name)
        if not match:
            self._json(400, {"error": "no YouTube ID in filename"})
            return
        if not subtitles:
            try:
                codecs = probe_codecs(path)
            except Exception as e:
                self._json(400, {"error": f"could not probe file: {e}"})
                return
            if codecs["video"]:
                self._json(400, {"error": "file already has a video stream"})
                return
        langs = None
        if subtitles:
            channel = path.relative_to(download_dir).parts[0]
            for sub in config.get("subscriptions", []):
                if sub.get("name") == channel and sub.get("subtitles"):
                    langs = sub["subtitles"]
                    if isinstance(langs, list):
                        langs = ",".join(langs)
                    break
        job_id = uuid.uuid4().hex[:8]
        with _download_jobs_lock:
            if any(j.get("kind") == kind and j.get("source") == str(path)
                   and j["status"] == "running" for j in _download_jobs.values()):
                self._json(409, {"error": "this download is already in progress"})
                return
            running = sum(
                1 for job in _download_jobs.values()
                if job["status"] == "running"
            )
            if running >= MAX_CONCURRENT_DOWNLOADS:
                self._json(429, {
                    "error": "too many downloads in progress, try again later",
                })
                return
            _download_jobs[job_id] = {
                "id": job_id, "kind": kind, "rel": path.name, "source": str(path),
                "status": "running", "error": None, "created": time.time(),
            }
            # Cap the job history; never evict a still-running job.
            while len(_download_jobs) > MAX_DOWNLOAD_JOBS:
                oldest = min(_download_jobs,
                             key=lambda k: _download_jobs[k]["created"])
                if _download_jobs[oldest]["status"] == "running":
                    break
                del _download_jobs[oldest]
        thread = threading.Thread(
            target=run_subtitle_download_job if subtitles else run_video_upgrade_job,
            args=(job_id, path, match.group(1), settings, langs) if subtitles else
                 (job_id, path, match.group(1), settings),
            daemon=True,
        )
        thread.start()
        log.info("video-upgrade job %s started: %s (%s)",
                 job_id, match.group(1), path.name)
        self._json(202, {"job_id": job_id})

    def _post_audio_convert(self):
        body = self._read_body()
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("request must be a JSON object")
        except ValueError as e:
            self._json(400, {"error": str(e)})
            return
        try:
            config = load_config()
            settings = config.get("settings", {})
        except Exception as e:
            log.error("audio-convert: could not load config: %s", e)
            self._json(500, {"error": "could not load server configuration"})
            return
        download_dir = settings.get("download_dir", "/srv/files")
        path = resolve_download_rel(download_dir, str(data.get("rel", "")))
        if (path is None or not path.is_file()
                or Path(download_dir).resolve() not in path.resolve().parents
                or not is_video_file(path)):
            self._json(400, {"error": "path is not a file under download_dir"})
            return
        # Local ffmpeg conversion — no YouTube ID needed, unlike the
        # video-upgrade/subtitle endpoints.
        try:
            codecs = probe_codecs(path)
        except Exception as e:
            self._json(400, {"error": f"could not probe file: {e}"})
            return
        if not codecs["video"]:
            self._json(400, {"error": "file is already audio-only"})
            return
        if not codecs["audio"]:
            self._json(400, {"error": "file has no audio stream"})
            return
        job_id = uuid.uuid4().hex[:8]
        with _download_jobs_lock:
            if any(j.get("kind") == "audio-convert" and j.get("source") == str(path)
                   and j["status"] == "running" for j in _download_jobs.values()):
                self._json(409, {"error": "this conversion is already in progress"})
                return
            running = sum(
                1 for job in _download_jobs.values()
                if job["status"] == "running"
            )
            if running >= MAX_CONCURRENT_DOWNLOADS:
                self._json(429, {
                    "error": "too many downloads in progress, try again later",
                })
                return
            _download_jobs[job_id] = {
                "id": job_id, "kind": "audio-convert", "rel": path.name,
                "source": str(path),
                "status": "running", "error": None, "created": time.time(),
            }
            # Cap the job history; never evict a still-running job.
            while len(_download_jobs) > MAX_DOWNLOAD_JOBS:
                oldest = min(_download_jobs,
                             key=lambda k: _download_jobs[k]["created"])
                if _download_jobs[oldest]["status"] == "running":
                    break
                del _download_jobs[oldest]
        thread = threading.Thread(
            target=run_audio_convert_job,
            args=(job_id, path, settings),
            daemon=True,
        )
        thread.start()
        log.info("audio-convert job %s started: %s", job_id, path.name)
        self._json(202, {"job_id": job_id})

    def _post_rebuild_index(self):
        try:
            config = load_config()
            settings = config.get("settings", {})
        except Exception as e:
            log.error("rebuild-index: could not load config: %s", e)
            self._json(500, {"error": "could not load server configuration"})
            return
        try:
            changed, total, channels = update_index_html(
                settings.get("download_dir", "/srv/files"),
                api_port=settings.get("api_port", DEFAULT_API_PORT),
                site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
                max_age_days=settings.get("watchlist_max_age_days"),
                latest_max_age_days=settings.get("latest_max_age_days"),
            )
        except Exception as e:
            log.error("rebuild-index failed: %s", e)
            self._json(500, {"error": str(e)})
            return
        log.info("rebuild-index via api: changed=%s videos=%d channels=%d",
                 changed, total, channels)
        self._json(200, {"changed": changed, "videos": total,
                         "channels": channels})

    def log_message(self, fmt, *args):
        log.debug("api: " + fmt, *args)


def host_allowed(host, patterns):
    """True when host matches any allowlist entry.

    Entry forms: exact hostname/IP, CIDR network ("100.64.0.0/10"), or an
    IP-prefix wildcard ("192.168.0.*"). The wildcard only matches when
    host is an IP literal — otherwise "192.168.0.*" would also match a
    hostname like "192.168.0.5.evil.com", reopening the DNS-rebinding
    path this check exists to close. A bare "*" and hostname wildcards
    are ignored.
    """
    host = host.lower()
    for pattern in patterns:
        pattern = pattern.lower()
        if pattern == host:
            return True
        if "/" in pattern:
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(
                    pattern, strict=False
                ):
                    return True
            except ValueError:
                continue
        elif pattern.endswith("*"):
            stem = pattern[:-1]
            if not stem or not all(c in "0123456789abcdef:." for c in stem):
                continue  # bare "*" or hostname wildcard: not supported
            try:
                ipaddress.ip_address(host)
            except ValueError:
                continue  # hostname, not an IP literal: never wildcard-match
            if host.startswith(stem):
                return True
    return False


def local_host_names():
    """Names and IPs that identify this machine in a Host header.

    Best-effort: loopback plus every address getaddrinfo returns for the
    hostname, plus the primary outbound interface address (the UDP
    connect sends no traffic).
    """
    names = {"127.0.0.1", "::1", "localhost"}
    hostname = socket.gethostname()
    # The mDNS name (<hostname>.local) is a common way to reach the
    # server from laptops/phones; it never shows up in getaddrinfo.
    names.add(hostname)
    names.add(hostname + ".local")
    try:
        for info in socket.getaddrinfo(hostname, None):
            names.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))  # TEST-NET-1; no packet is sent
            names.add(s.getsockname()[0])
    except OSError:
        pass
    return names


def start_api(host, port, allowed_hosts=()):
    """Start the HTTP API in a daemon thread."""
    ApiHandler.allowed_hosts = frozenset(
        h.lower() for h in local_host_names() | set(allowed_hosts)
    )
    server = ThreadingHTTPServer((host, port), ApiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    log.info("API listening on %s:%d (allowed hosts: %s)",
             host, port, ", ".join(sorted(ApiHandler.allowed_hosts)))
    return server


# ---------------------------------------------------------------------------
# Telegram notifications
# ---------------------------------------------------------------------------

TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"


def load_telegram_config():
    """Load Telegram credentials from .env; warn once if anything is missing."""
    load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning(
            "Telegram notifications disabled: TELEGRAM_BOT_TOKEN and/or "
            "TELEGRAM_CHAT_ID not set in .env"
        )
        return None, None
    return token, chat_id


_cookie_alert_lock = threading.Lock()
_cookie_alert_last = 0.0
# At most one cookie-problem alert per this many seconds.
COOKIE_ALERT_INTERVAL = 12 * 3600


def notify_cookie_problem(stderr, context):
    """Telegram alert when a download fails for auth-type reasons.

    context says whether the failure happened with or without usable
    cookies. Throttled: repeated failures every scan round must not spam.
    """
    if not any(hint in stderr.lower() for hint in AUTH_ERROR_HINTS):
        return
    global _cookie_alert_last
    with _cookie_alert_lock:
        now = time.time()
        if now - _cookie_alert_last < COOKIE_ALERT_INTERVAL:
            return
        _cookie_alert_last = now
    token, chat_id = load_telegram_config()
    if not token or not chat_id:
        return
    send_telegram_message(
        token, chat_id,
        "⚠️ ytwatcher: download failed (" + context + "):\n"
        + stderr.strip()[:200]
        + "\nRefresh cookies.txt if it is missing or expired.",
    )


def send_telegram_message(token, chat_id, text):
    """Send a message; failures are logged but never raised."""
    url = TELEGRAM_API_URL.format(token=token)
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        response = requests.post(url, json=payload, timeout=30)
        response.raise_for_status()
        return True
    except Exception as e:
        # The exception message embeds the request URL, which contains the
        # bot token; mask it before writing to the log/journal.
        safe = str(e).replace(token, "***")
        log.error("failed to send Telegram message: %s", safe)
        return False


def format_download_notification(item):
    return f"{item['channel']}\n{item['title']}\n({format_size(item['size'])})"


def notify_completed_downloads(token, chat_id, completed):
    """Send a single summary message for all videos completed in a round."""
    if not completed or not token or not chat_id:
        return
    if len(completed) == 1:
        header = "📥 New video downloaded"
    else:
        header = f"📥 {len(completed)} new videos downloaded"
    body = "\n\n".join(format_download_notification(item) for item in completed)
    send_telegram_message(token, chat_id, f"{header}\n{body}")


def set_mtime(path, timestamp):
    """Set a file's modification time to the given unix timestamp."""
    try:
        os.utime(path, (time.time(), timestamp))
    except OSError as e:
        log.warning("could not set mtime on %s: %s", path, e)


def fetch_upload_timestamp(video_id):
    """Return the video's YouTube upload time as a unix timestamp, or None.

    The flat-playlist listing doesn't include upload times, so this does
    one extra metadata query per downloaded video.
    """
    cmd = [
        YT_DLP,
        "--skip-download",
        "--print", "%(timestamp)s\t%(upload_date)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as e:
        log.warning("could not fetch upload time for %s: %s", video_id, e)
        return None
    if result.returncode != 0:
        log.warning(
            "could not fetch upload time for %s: %s",
            video_id, result.stderr.strip()[:200],
        )
        return None
    parts = result.stdout.strip().split("\t")
    try:
        return int(float(parts[0]))
    except (ValueError, IndexError):
        pass
    if len(parts) > 1:
        # Fall back to upload_date (YYYYMMDD) when no exact timestamp.
        try:
            return int(datetime.strptime(parts[1].strip(), "%Y%m%d").timestamp())
        except ValueError:
            pass
    return None


def run_yt_dlp(cmd, context="download"):
    """Run a yt-dlp download command; retry once with cookies.txt on failure.

    Some videos (members-only, age-restricted, bot-checked) only download
    with a logged-in session. Returns the CompletedProcess of the last
    attempt. Raises subprocess.TimeoutExpired like subprocess.run.
    """
    started = time.monotonic()
    log.info("%s: yt-dlp attempt started (without cookies)", context)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    log.info("%s: yt-dlp attempt finished rc=%d elapsed=%.1fs",
             context, result.returncode, time.monotonic() - started)
    if result.returncode == 0:
        return result
    # Log the real error before any retry: the retry's stderr replaces it
    # in the returned result and would otherwise hide it.
    log.warning("%s: yt-dlp first attempt failed:\n%s",
                context, result.stderr.strip()[-4000:])
    # Skip the retry when cookies.txt is empty: yt-dlp rejects it ("does
    # not look like a Netscape format cookies file"), masking the
    # original failure.
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0:
        retry_started = time.monotonic()
        log.info("%s: retrying with %s", context, COOKIES_FILE.name)
        result = subprocess.run(
            cmd + ["--cookies", str(COOKIES_FILE)],
            capture_output=True, text=True, timeout=3600,
        )
        log.info("%s: cookie retry finished rc=%d elapsed=%.1fs",
                 context, result.returncode, time.monotonic() - retry_started)
        if result.returncode != 0:
            log.error("%s: yt-dlp cookie retry failed:\n%s",
                      context, result.stderr.strip()[-4000:])
            notify_cookie_problem(result.stderr, "even with cookies.txt")
    else:
        notify_cookie_problem(result.stderr,
                              "cookies.txt is missing or empty")
    return result


def channel_subdir_name(url):
    """Derive a filesystem-safe subdirectory name from a channel URL.

    Subscriptions with several URLs download each channel into its own
    subdirectory of the subscription folder. The name is the last URL
    path segment, percent-decoded and without a leading '@'
    ('https://www.youtube.com/@SpanishTalksCafe' -> 'SpanishTalksCafe').
    Returns None when nothing safe can be derived (flat layout then).
    """
    segment = urllib.parse.unquote(
        urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    ).strip().lstrip("@").strip()
    if not segment or segment in (".", "..") or "/" in segment or "\\" in segment:
        return None
    return segment


def download_video(sub, video, download_dir, subdir=None):
    """Download a subscription video.

    subdir: optional extra folder between the subscription folder and the
    file (per-channel split for multi-URL subscriptions). When the
    subscription sets 'subtitles' (language codes, yt-dlp --sub-langs
    syntax like "es.*"), sidecar subtitles are downloaded too: real subs
    first, auto-generated ones for languages without them
    (--write-auto-subs), normalized to .vtt. A subtitle download failure
    (e.g. HTTP 429) normally retries once without subtitles. With
    require_subtitles, fetch usable captions first and never fall back to
    media only. Returns (status, file path, duration). status is "ok",
    "failed", "members_only", "live", or "subtitles_unavailable";
    path and duration are None unless "ok".
    """
    out_dir = Path(download_dir) / sub["name"]
    if subdir:
        out_dir = out_dir / subdir
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        YT_DLP,
        "-f", sub["quality"],
        # Truncate the title to 200 BYTES: CJK titles are 3 bytes/char and
        # would otherwise exceed the 255-byte filename limit (Errno 36).
        "-o", str(out_dir / "%(title).150B [%(id)s].%(ext)s"),
        "--no-playlist",
        "--print", "after_move:%(filepath)s\t%(duration)s",
    ]
    sub_langs = sub.get("subtitles")
    sub_flags = []
    if sub_langs:
        if isinstance(sub_langs, str):
            sub_langs = [sub_langs]
        sub_flags = [
            "--write-subs",
            # Auto-generated captions fill in for languages that have no
            # real subtitles (yt-dlp skips auto subs that duplicate real
            # ones).
            "--write-auto-subs",
            "--sub-langs", restricted_subtitle_languages(",".join(sub_langs)),
            # The web player needs WebVTT; YouTube also serves srv*/json3.
            "--convert-subs", "vtt",
        ]
    url = f"https://www.youtube.com/watch?v={video['id']}"
    required_sidecars = []
    speech_options = sub.get("speech_filter") or {}
    filter_speech = bool(speech_options.get("enabled")) and (
        video.get("duration") is None or video["duration"] > speech_options.get("min_duration", 1200))
    if sub.get("require_subtitles") or filter_speech:
        if not sub_flags:
            if sub.get("require_subtitles"):
                raise ValueError("require_subtitles needs configured subtitle languages")
            sub_flags = ["--write-subs", "--write-auto-subs", "--sub-langs", "en.*", "--convert-subs", "vtt"]
        # Fetch caption files before requesting any media bytes. A metadata
        # listing alone cannot guarantee the timedtext endpoint is usable.
        with tempfile.TemporaryDirectory(prefix="ytwatcher-required-subs-") as folder:
            try:
                caption_result = run_yt_dlp([
                    YT_DLP, "--skip-download", "--no-playlist", "--ignore-errors",
                    *sub_flags, "--sub-format", "vtt/best",
                    "-o", str(Path(folder) / (video["id"] + ".%(ext)s")), url,
                ], context=f"[{sub['name']}] required subtitles {video['id']}")
            except subprocess.TimeoutExpired:
                log.warning("[%s] %s: subtitle prefetch timed out",
                            sub["name"], video["id"])
                if sub.get("require_subtitles"):
                    return "subtitles_unavailable", None, None
                caption_result = None
            for sidecar in Path(folder).iterdir():
                if (not sidecar.name.startswith(video["id"] + ".")
                        or sidecar.suffix != ".vtt"):
                    continue
                text = sidecar.read_text(encoding="utf-8-sig", errors="replace")
                if (text.startswith("WEBVTT")
                        and re.search(r"(?m)^\d{2}(?::\d{2})?:\d{2}[.,]\d{3}\s+-->", text)
                        and subtitle_words(sidecar)):
                    required_sidecars.append((sidecar.name[len(video["id"]):], sidecar.read_bytes()))
            if not required_sidecars and sub.get("require_subtitles"):
                if is_members_only_error(caption_result.stderr):
                    return "members_only", None, None
                if is_live_error(caption_result.stderr):
                    return "live", None, None
                log.info("[%s] %s: no usable required subtitles for %s; no media downloaded",
                         sub["name"], video["id"], ",".join(sub_langs))
                return "subtitles_unavailable", None, None
        # Reuse prefetched captions. If optional captions failed, the speech
        # filter falls back to CPU VAD rather than requesting captions again.
        sub_flags = []
    result = run_yt_dlp(cmd + sub_flags + [url])
    if result.returncode != 0 and sub_flags:
        # A failed subtitle download (e.g. HTTP 429 on the timedtext API)
        # makes yt-dlp exit 1 BEFORE the media is downloaded. The media is
        # what matters: retry once without subtitle flags and accept a
        # sub-less file. Sidecar subs from earlier attempts stay valid.
        log.warning("[%s] %s: retrying without subtitles (media only)",
                    sub["name"], video["id"])
        result = run_yt_dlp(cmd + [url])
    if result.returncode != 0:
        if is_members_only_error(result.stderr):
            return "members_only", None, None
        if is_live_error(result.stderr):
            return "live", None, None
        log.error(
            "[%s] download FAILED for %s: %s",
            sub["name"], video["id"], result.stderr.strip()[:300],
        )
        return "failed", None, None
    # Locate the finished file by the video id embedded in its name.
    downloaded = None
    for f in out_dir.iterdir():
        if video["id"] in f.name and is_video_file(f):
            downloaded = f
            break
    if downloaded is None:
        # yt-dlp exited 0 but the file isn't there — treat as a failed
        # download so the next round retries it.
        log.warning(
            "[%s] could not locate downloaded file for %s, will retry",
            sub["name"], video["id"],
        )
        return "failed", None, None
    for suffix, content in required_sidecars:
        target = downloaded.parent / (downloaded.stem + suffix)
        temporary = _tmp_path(target)
        try:
            temporary.write_bytes(content)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    duration = parse_duration_print(result.stdout)
    if filter_speech:
        try:
            from speech_filter import process
            tracks = [p for p in downloaded.parent.iterdir()
                      if p.name.startswith(downloaded.stem + ".") and p.suffix == ".vtt"]
            original_duration = duration
            downloaded, duration = process(downloaded, tracks, speech_options)
            log.info("[%s] %s: speech filter completed; duration %s -> %.1fs",
                     sub["name"], video["id"], original_duration, duration)
        except Exception:
            log.exception("[%s] %s: speech filtering failed; retaining original media",
                          sub["name"], video["id"])
    return "ok", downloaded, duration


def download_manually(url, out_dir, fmt=None, sort=None, job_id=None):
    """Download url into out_dir via yt-dlp.

    Returns (video_id, file path) on success, else None. The finished
    file's path is taken from yt-dlp's after_move printout — a plain
    "--print id" can't be used here because it implies --skip-download.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        YT_DLP,
        "--no-playlist",
        "--print", "after_move:%(filepath)s\t%(duration)s",
        "-o", str(out_dir / "%(title).150B [%(id)s].%(ext)s"),
    ]
    if fmt:
        cmd += ["-f", fmt]
    if sort:
        cmd += ["-S", sort]
    cmd.append(url)
    context = f"manual job {job_id}" if job_id else "manual download"
    log.info("%s: url=%s format=%s output=%s",
             context, url, fmt or "default", out_dir)
    try:
        result = run_yt_dlp(cmd, context=context)
    except subprocess.TimeoutExpired:
        log.error("%s: timed out after 3600s: %s", context, url)
        return None
    if result.returncode != 0:
        log.error("%s: failed for %s (final stderr above)", context, url)
        return None
    downloaded = None
    for line in result.stdout.splitlines():
        path_str, _, _ = line.rpartition("\t")
        path = Path(path_str.strip())
        if path.is_file() and path.parent == out_dir and is_video_file(path):
            downloaded = path
    if downloaded is None:
        log.error("%s: yt-dlp exited 0 but the file was not found", context)
        return None
    match = VIDEO_ID_RE.search(downloaded.name)
    if not match:
        log.warning("downloaded %s but the filename has no video ID", url)
        return None
    # Like watcher downloads, the file's date should reflect the YouTube
    # upload time, not the download time.
    timestamp = fetch_upload_timestamp(match.group(1))
    if timestamp:
        set_mtime(downloaded, timestamp)
    # out_dir is download_dir/manually, so its parent is the index root.
    record_duration(out_dir.parent, downloaded,
                    parse_duration_print(result.stdout))
    log.info("%s: downloaded id=%s file=%s bytes=%d",
             context, match.group(1), downloaded, downloaded.stat().st_size)
    return match.group(1), downloaded


def record_manual_download(video_id, settings):
    """Record a manually downloaded video: mark it seen and rebuild the index.

    The ID goes into state.json so the watcher never re-downloads the
    video, even after the file is deleted via a watched mark. Any watched
    mark is removed as well: manually (re-)downloading a video is an
    explicit request to have it back — a stale mark would hide it and
    let it be deleted again as watched.
    """
    with _state_lock, state_file_lock():
        seen = load_state()
        seen.add(video_id)
        save_state(seen)
    with _watched_lock:
        marks = load_watched_marks()
        if video_id in marks:
            marks.pop(video_id)
            save_watched_marks(marks)
            log.info("manual download: removed watched mark for %s", video_id)
    update_index_html(
        settings.get("download_dir", "/srv/files"),
        api_port=settings.get("api_port", DEFAULT_API_PORT),
        site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
        max_age_days=settings.get("watchlist_max_age_days"),
        latest_max_age_days=settings.get("latest_max_age_days"),
    )


def run_download_job(job_id, url, quality, settings):
    """Run a manual download job from the API in a background thread."""
    fmt = MANUAL_QUALITY_PRESETS[quality]
    out_dir = Path(settings.get("download_dir", "/srv/files")) / "manually"
    error = None
    log.info("manual job %s: started quality=%s url=%s", job_id, quality, url)
    try:
        result = download_manually(url, out_dir, fmt=fmt, job_id=job_id)
    except Exception as e:
        result = None
        error = str(e)
        log.error("manual download job %s errored: %s", job_id, e)
    if result is not None:
        try:
            # Record (state + index rebuild) BEFORE flipping the job to
            # done: the web UI reloads as soon as it sees done, and the
            # reloaded page must already list the new file — otherwise
            # its queue-next lookup misses and the fallback queues the
            # first file in the manually section instead.
            record_manual_download(result[0], settings)
        except Exception as e:
            # Only the state.json record and index rebuild failed.
            log.error("manual download job %s: could not record %s: %s",
                      job_id, result[0], e)
        log.info("manual download job %s done: %s", job_id, result[0])
    with _download_jobs_lock:
        job = _download_jobs.get(job_id)
        if job is not None:
            if result is None:
                job["status"] = "failed"
                job["error"] = error or "download failed (see service log)"
                log.error("manual job %s: failed", job_id)
            else:
                job["status"] = "done"
                job["video_id"] = result[0]


def resolve_download_rel(download_dir, rel):
    """Resolve a download_dir-relative path, rejecting escapes.

    Returns the Path strictly under download_dir, or None when rel is
    empty, absolute, or contains ".." that would leave download_dir.
    """
    root = Path(os.path.normpath(str(download_dir)))
    if not rel or os.path.isabs(rel):
        return None
    normalized = os.path.normpath(rel)
    if normalized in (".", "..") or normalized.startswith(".." + os.sep):
        return None
    path = root / normalized
    if root not in path.parents:
        return None
    return path


def probe_codecs(path):
    """Return {"video": codec or None, "audio": codec or None} via ffprobe."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed for {Path(path).name}: "
            + result.stderr.strip()[:200]
        )
    codecs = {"video": None, "audio": None}
    for stream in json.loads(result.stdout).get("streams", []):
        kind = stream.get("codec_type")
        if kind in codecs and codecs[kind] is None:
            codecs[kind] = stream.get("codec_name")
    return codecs


def merged_container(audio_codec, video_codec):
    """Pick the output container for a video-only + audio-only merge.

    webm/mp4 only accept their native codec families; mkv takes anything.
    """
    if audio_codec in ("opus", "vorbis") and video_codec in ("vp8", "vp9", "av1"):
        return ".webm"
    if audio_codec in ("aac", "mp3", "mp4a") and video_codec in ("h264", "avc1"):
        return ".mp4"
    return ".mkv"


# ffmpeg muxer names for the containers merged_container can return; needed
# because the merge target is a ".tmp" file, so ffmpeg can't guess.
CONTAINER_FORMATS = {".webm": "webm", ".mp4": "mp4", ".mkv": "matroska"}

# Plain audio containers per codec for extract_audio_only: stream-copy
# when the audio codec fits one of them, otherwise re-encode to AAC/m4a.
AUDIO_COPY_CONTAINERS = {
    "aac": (".m4a", "ipod"),
    "mp3": (".mp3", "mp3"),
    "opus": (".webm", "webm"),
    "vorbis": (".webm", "webm"),
    "flac": (".flac", "flac"),
}


def merge_video_audio(video_file, audio_path):
    """Mux a video-only file with an audio-only file (-c copy).

    The merged file atomically replaces audio_path, keeping its base name
    (title + [ID]) and taking the extension of the chosen container; when
    the extension changed, the old audio-only file is deleted. Returns the
    merged path. On failure the original audio file is left untouched.
    """
    audio_codec = probe_codecs(audio_path)["audio"]
    video_codec = probe_codecs(video_file)["video"]
    if not video_codec:
        raise RuntimeError(f"{Path(video_file).name} has no video stream")
    ext = merged_container(audio_codec, video_codec)
    final_path = audio_path.with_suffix(ext)
    merged_tmp = _tmp_path(final_path)
    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_file), "-i", str(audio_path),
             "-c", "copy", "-map", "0:v:0", "-map", "1:a:0",
             "-f", CONTAINER_FORMATS[ext], str(merged_tmp)],
            capture_output=True, text=True, timeout=3600,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "ffmpeg merge failed: " + result.stderr.strip()[-300:])
        # Keep the original mtime (the YouTube upload time) so the merged
        # file keeps its place in the index listing.
        stat = audio_path.stat()
        merged_tmp.replace(final_path)
        os.utime(final_path, (stat.st_atime, stat.st_mtime))
    finally:
        merged_tmp.unlink(missing_ok=True)
    if final_path != audio_path:
        audio_path.unlink()
    return final_path


def extract_audio_only(path):
    """Strip the video stream, returning the new audio-only file path.

    The audio stream is stream-copied into a matching plain audio
    container when one exists (aac->m4a, opus/vorbis->webm, ...),
    otherwise re-encoded to AAC (.m4a). The new file takes
    <stem>.<new-ext> and keeps the original mtime (the YouTube upload
    time), so it keeps its place in the index listing; the original
    file is deleted only after a successful conversion. Subtitle
    sidecars keep matching since only the extension changes.
    """
    path = Path(path)
    audio_codec = probe_codecs(path)["audio"]
    if not audio_codec:
        raise RuntimeError(f"{path.name} has no audio stream")
    target = AUDIO_COPY_CONTAINERS.get(audio_codec)
    ext, muxer = target if target else (".m4a", "ipod")
    final_path = path.with_suffix(ext)
    tmp = _tmp_path(final_path)
    args = ["ffmpeg", "-y", "-i", str(path), "-vn", "-sn", "-dn"]
    if target:
        args += ["-acodec", "copy"]
    else:
        args += ["-acodec", "aac", "-b:a", "128k"]
    args += ["-f", muxer, str(tmp)]
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(
                "ffmpeg audio extraction failed: "
                + result.stderr.strip()[-300:])
        stat = path.stat()
        tmp.replace(final_path)
        os.utime(final_path, (stat.st_atime, stat.st_mtime))
    finally:
        tmp.unlink(missing_ok=True)
    if final_path != path:
        path.unlink()
    return final_path


ALLOWED_SUBTITLE_LANGUAGES = ("zh", "en", "de", "fr", "es", "nl")


def allowed_subtitle_language(code):
    return code.split("-", 1)[0].lower() in ALLOWED_SUBTITLE_LANGUAGES


def restricted_subtitle_languages(langs):
    """Intersect yt-dlp selectors (including 'all') with our allowed languages."""
    allowed = "|".join(ALLOWED_SUBTITLE_LANGUAGES)
    return langs + ",-(?!(?:" + allowed + r")(?:-|$)).*"


def original_subtitle_language(info):
    """Prefer the original language, with published captions before auto."""
    published = {k: v for k, v in (info.get("subtitles") or {}).items()
                 if allowed_subtitle_language(k) and v}
    automatic = {k: v for k, v in (info.get("automatic_captions") or {}).items()
                 if allowed_subtitle_language(k) and v}
    available = {**automatic, **published}
    originals = [lang[:-5] for lang in automatic if lang.endswith("-orig")]
    language = info.get("language")
    # Dubbed audio can have its own "-orig" captions too. The first such
    # track is not necessarily the video's language (often it is Arabic).
    # Trust the video's language first, and only infer from -orig when unique.
    candidates = ([language] if language else [])
    if len(originals) == 1:
        candidates += originals
    for lang in candidates:
        base = lang.split("-")[0].lower()
        # Prefer published captions within the language family, even if
        # the audio uses a regional code (en-US) and captions use en.
        def same_language(code):
            return code != "live_chat" and code.split("-")[0].lower() == base
        for code in [lang, base, *published]:
            if same_language(code) and published.get(code):
                return code
        for code in [lang + "-orig", base + "-orig", lang, base, *automatic]:
            if same_language(code) and automatic.get(code):
                return code
    # No original-language signal: prefer an available published track,
    # then English auto captions, then any available non-live auto track.
    for lang in [*published, "en", *automatic]:
        if lang != "live_chat" and available.get(lang):
            return lang
    raise RuntimeError("No published or auto-generated subtitles available in "
                       "Chinese, English, German, French, Spanish, or Dutch")


def run_subtitle_download_job(job_id, path, video_id, settings, langs):
    """Fetch sidecars only; yt-dlp prefers manual captions per language."""
    error = None
    try:
        if not langs:
            metadata = run_yt_dlp([
                YT_DLP, "--skip-download", "--no-playlist", "--dump-single-json",
                f"https://www.youtube.com/watch?v={video_id}",
            ], context=f"subtitle language job {job_id}")
            if metadata.returncode:
                raise RuntimeError("Could not determine subtitle language (see service log)")
            language = original_subtitle_language(json.loads(metadata.stdout))
            langs = re.escape(language)
            log.info("subtitle-download job %s: selected language %s", job_id, language)
        with tempfile.TemporaryDirectory(prefix="ytwatcher-subs-") as folder:
            result = run_yt_dlp([
                YT_DLP, "--skip-download", "--no-playlist",
                # A failing translated/regional track must not prevent
                # downloading the remaining matching caption tracks.
                "--ignore-errors",
                "--write-subs", "--write-auto-subs", "--sub-langs", restricted_subtitle_languages(langs),
                "--sub-format", "vtt/best", "--convert-subs", "vtt",
                "-o", str(Path(folder) / (video_id + ".%(ext)s")),
                f"https://www.youtube.com/watch?v={video_id}",
            ], context=f"subtitle-download job {job_id}")
            sidecars = [p for p in Path(folder).iterdir()
                        if p.name.startswith(video_id + ".")
                        and p.suffix == ".vtt" and p.stat().st_size > 0
                        and p.read_text(encoding="utf-8-sig").startswith("WEBVTT")]
            if not sidecars:
                if "429" in getattr(result, "stderr", ""):
                    raise RuntimeError("YouTube rate-limited subtitle downloads (HTTP 429); try again later")
                if "Unable to download video subtitles" in getattr(result, "stderr", ""):
                    raise RuntimeError("YouTube subtitle tracks could not be downloaded (see service log)")
                if result.returncode:
                    raise RuntimeError("Subtitle download failed (see service log)")
                raise RuntimeError(f"No published or auto-generated subtitles available for {langs}")
            if not path.is_file():
                raise RuntimeError("The original media file is no longer available")
            for sidecar in sidecars:
                target = path.parent / (path.stem + sidecar.name[len(video_id):])
                temporary = _tmp_path(target)
                try:
                    shutil.copyfile(sidecar, temporary)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
            if result.returncode:
                log.warning("subtitle-download job %s: some caption tracks failed", job_id)
        # Publish the refreshed page before signalling completion to the browser.
        update_index_html(
            settings.get("download_dir", "/srv/files"),
            api_port=settings.get("api_port", DEFAULT_API_PORT),
            site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
            max_age_days=settings.get("watchlist_max_age_days"),
            latest_max_age_days=settings.get("latest_max_age_days"),
        )
    except Exception as exc:
        error = str(exc)
        log.error("subtitle-download job %s failed: %s", job_id, exc)
    with _download_jobs_lock:
        job = _download_jobs.get(job_id)
        if job is not None:
            job["status"] = "failed" if error else "done"
            job["error"] = error
            if not error:
                job["video_id"] = video_id


def run_video_upgrade_job(job_id, audio_path, video_id, settings):
    """Run a video-upgrade job from the API in a background thread."""
    error = None
    merged = None
    tmp_dir = None
    log.info("video-upgrade job %s: started id=%s file=%s",
             job_id, video_id, audio_path)
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix="ytwatcher-upgrade-"))
        cmd = [
            YT_DLP,
            "-f", "bestvideo[height<=720]",
            "-o", str(tmp_dir / f"{video_id}.%(ext)s"),
            "--no-playlist",
            f"https://youtu.be/{video_id}",
        ]
        result = run_yt_dlp(cmd, context=f"video-upgrade job {job_id}")
        if result.returncode != 0:
            raise RuntimeError("video download failed (see service log)")
        videos = [f for f in tmp_dir.iterdir() if is_video_file(f)]
        if not videos:
            raise RuntimeError("video download produced no file")
        merged = merge_video_audio(videos[0], audio_path)
    except Exception as e:
        error = str(e)
        log.error("video-upgrade job %s errored: %s", job_id, e)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    with _download_jobs_lock:
        job = _download_jobs.get(job_id)
        if job is not None:
            if error is None:
                job["status"] = "done"
                job["video_id"] = video_id
            else:
                job["status"] = "failed"
                job["error"] = error
    if error is None:
        try:
            update_index_html(
                settings.get("download_dir", "/srv/files"),
                api_port=settings.get("api_port", DEFAULT_API_PORT),
                site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
                max_age_days=settings.get("watchlist_max_age_days"),
                latest_max_age_days=settings.get("latest_max_age_days"),
            )
        except Exception as e:
            # The job is already marked done; only the index rebuild failed.
            log.error("video-upgrade job %s: index rebuild failed: %s",
                      job_id, e)
        log.info("video-upgrade job %s done: %s -> %s",
                 job_id, video_id, merged.name)


def run_audio_convert_job(job_id, path, settings):
    """Run an audio-convert job from the API in a background thread."""
    error = None
    new_path = None
    log.info("audio-convert job %s: started file=%s", job_id, path)
    try:
        new_path = extract_audio_only(path)
    except Exception as e:
        error = str(e)
        log.error("audio-convert job %s errored: %s", job_id, e)
    with _download_jobs_lock:
        job = _download_jobs.get(job_id)
        if job is not None:
            if error is None:
                job["status"] = "done"
            else:
                job["status"] = "failed"
                job["error"] = error
    if error is None:
        try:
            # The extension may have changed: carry the cached duration
            # over to the new rel path; record_duration refreshes
            # size/mtime and re-probes has_video.
            download_dir = Path(settings.get("download_dir", "/srv/files"))
            durations = load_durations()
            entry = durations.pop(path.relative_to(download_dir).as_posix(), None)
            save_durations(durations)
            record_duration(download_dir, new_path,
                            entry.get("duration") if entry else None)
            update_index_html(
                str(download_dir),
                api_port=settings.get("api_port", DEFAULT_API_PORT),
                site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
                max_age_days=settings.get("watchlist_max_age_days"),
                latest_max_age_days=settings.get("latest_max_age_days"),
            )
        except Exception as e:
            # The job is already marked done; only the index rebuild failed.
            log.error("audio-convert job %s: index rebuild failed: %s",
                      job_id, e)
        log.info("audio-convert job %s done: %s -> %s",
                 job_id, path.name, new_path.name)


def save_config_text(text):
    """Validate raw YAML text and atomically replace subscriptions.yaml.

    Returns a list of problems found; empty means the config was saved.
    """
    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as e:
        return [f"invalid YAML: {e}"]
    problems = validate_config(config)
    if problems:
        return problems
    tmp = _tmp_path(CONFIG_FILE)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    tmp.replace(CONFIG_FILE)
    return []


def fetch_description(video_id):
    """Return the video's description text, or None on failure.

    The flat-playlist listing doesn't include descriptions, so this does
    one extra metadata query. Used to give videos whose title doesn't
    match a second chance via their description.
    """
    cmd = [
        YT_DLP,
        "--skip-download",
        "--print", "%(description)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as e:
        log.warning("could not fetch description for %s: %s", video_id, e)
        return None
    if result.returncode != 0:
        log.warning(
            "could not fetch description for %s: %s",
            video_id, result.stderr.strip()[:200],
        )
        return None
    return result.stdout


def fetch_original_title(video_id):
    """Return the video's original-language title, or None on failure.

    Channel listings sometimes serve a translated title (YouTube
    localizes metadata per client language), which original-language
    match/exclude keywords can't match. The single-video metadata query
    returns the original title — the same one the download uses for the
    filename. One extra metadata query per call.
    """
    cmd = [
        YT_DLP,
        "--skip-download",
        "--no-playlist",
        "--ignore-no-formats-error",
        "--print", "%(title)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except Exception as e:
        log.warning("could not fetch title for %s: %s", video_id, e)
        return None
    if result.returncode != 0:
        log.warning(
            "could not fetch title for %s: %s",
            video_id, result.stderr.strip()[:200],
        )
        return None
    title = result.stdout.strip()
    return title if title and title != "NA" else None


def is_too_old(video, settings, now):
    """Return True if the video is older than settings.max_video_age_days.

    Videos with unknown upload times are not treated as old, to avoid
    skipping new videos on missing metadata.
    """
    max_age_days = settings.get("max_video_age_days")
    if not max_age_days:
        return False
    timestamp = video.get("timestamp")
    if timestamp is None:
        return False
    return now - timestamp > max_age_days * 86400


def process_subscription(sub, settings, seen, failed, scan_only=False):
    name = sub["name"]
    completed = []
    limit = sub.get("recent_videos_to_scan",
                   settings.get("recent_videos_to_scan", 10))
    now = time.time()
    # Per-subscription override for the video-age filter: SanTi-style
    # back catalogs need a much wider window than the global default.
    eff_settings = settings
    if "max_video_age_days" in sub:
        eff_settings = dict(settings)
        eff_settings["max_video_age_days"] = sub["max_video_age_days"]
    urls = sub["url"]
    if isinstance(urls, str):
        urls = [urls]
    # Normalize entries: a plain string uses the handle-derived subdir;
    # a mapping {url, dir} uses the explicit subdir. Entries sharing the
    # same dir download into the same folder. Subdirs only apply to
    # multi-URL subscriptions (see channel_subdir_name).
    url_entries = []
    for entry in urls:
        if isinstance(entry, dict):
            url_entries.append((entry["url"], entry.get("dir")))
        else:
            url_entries.append((entry, None))
    split_by_url = len(url_entries) > 1
    videos = []
    seen_ids = set()
    video_subdirs = {}
    for url, subdir in url_entries:
        try:
            for video in fetch_recent_videos(url, limit):
                if video["id"] not in seen_ids:
                    seen_ids.add(video["id"])
                    videos.append(video)
                    if split_by_url:
                        video_subdirs[video["id"]] = (
                            subdir or channel_subdir_name(url)
                        )
        except Exception as e:
            log.error("[%s] failed to list videos from %s: %s", name, url, e)

    log.info("[%s] scanned %d recent videos", name, len(videos))
    episode_history = None
    if sub.get("deduplicate_episodes"):
        from episode_history import EpisodeHistory
        episode_root = Path(settings["download_dir"]) / name
        episode_history = EpisodeHistory(episode_root, walk_video_files(episode_root))
        if not scan_only:
            episode_history.save()
    for video in videos:
        if video["id"] in seen:
            log.info("[%s] skipped (already seen): %s", name, video["title"])
            continue
        if video.get("live_status") in LIVE_PENDING_STATUSES:
            # Stream hasn't ended yet. Don't mark as seen so the next
            # round retries until the VOD becomes downloadable. Checked
            # before everything else: for live/upcoming streams the flat
            # listing reports bogus metadata (e.g. tiny durations) that
            # would otherwise trigger the shorts or age filters and skip
            # the video permanently.
            log.info("[%s] still live, will retry: %s", name, video["title"])
            continue
        if video.get("availability") in MEMBERS_ONLY_AVAILABILITY:
            # Channel membership often only means early access — the
            # video may become public later (e.g. Sabine Hossenfelder,
            # bilibili donghua). Don't mark as seen: retry every round.
            # In practice bounded by the recent-videos scan window,
            # which the video eventually ages out of. Checked before the
            # upload-time fetch below, which fails for members-only
            # videos and would waste a metadata query per round.
            log.info("[%s] members only (for now), will retry: %s",
                     name, video["title"])
            continue
        # Flat-playlist entries carry no upload time (yt-dlp prints NA), so
        # fetch it lazily for unseen videos; otherwise max_video_age_days
        # would silently never apply.
        if video["timestamp"] is None and eff_settings.get("max_video_age_days"):
            video["timestamp"] = fetch_upload_timestamp(video["id"])
        if is_too_old(video, eff_settings, now):
            log.info("[%s] skipped (older than %s days): %s",
                     name, eff_settings.get("max_video_age_days"), video["title"])
            if not scan_only:
                seen.add(video["id"])
            continue
        if is_short(video, sub):
            log.info("[%s] skipped (short): %s", name, video["title"])
            if not scan_only:
                seen.add(video["id"])
            continue
        if is_too_long(video, sub):
            log.info("[%s] skipped (longer than %ss): %s",
                     name, sub.get("max_duration"), video["title"])
            if not scan_only:
                seen.add(video["id"])
            continue
        original_title = None
        if any(kw.lower() in video["title"].lower() for kw in sub.get("exclude", [])):
            log.info("[%s] excluded by listing title: %s", name, video["title"])
            if not scan_only:
                seen.add(video["id"])
            continue
        title_matched = matches(sub, video["title"])
        if not title_matched:
            # YouTube can translate the listing title. Check single-video
            # metadata before permanently rejecting original-language keywords.
            original_title = fetch_original_title(video["id"])
            if original_title is None:
                log.info("[%s] original title unavailable, will retry: %s", name, video["title"])
                continue
            if any(kw.lower() in original_title.lower() for kw in sub.get("exclude", [])):
                log.info("[%s] excluded by original title: %s (%s)", name,
                         video["title"], original_title)
                if not scan_only:
                    seen.add(video["id"])
                continue
            title_matched = matches(sub, original_title)
            if title_matched:
                log.info("[%s] matched original title: %s (listing: %s)", name,
                         original_title, video["title"])
        if not title_matched:
            # Title didn't match. Keyword-based subscriptions can get a
            # second chance via the video description (one extra metadata
            # query); enable per subscription with match_description: true.
            # Only the fixed match keywords count here — watchlist
            # tickers/company names are title-only (see matches_keywords).
            description_matched = False
            if (sub.get("match_description", False)
                    and sub.get("match", "all") != "all"):
                description = fetch_description(video["id"])
                if description and matches_keywords(sub, description,
                                                    include_watchlist=False):
                    description_matched = True
                    log.info("[%s] matched in description: %s", name, video["title"])
            if not description_matched:
                log.info("[%s] new, no match: %s", name, video["title"])
                if not scan_only:
                    seen.add(video["id"])
                continue
        if sub.get("exclude"):
            # The listing may serve a translated title that original-
            # language exclude keywords can't match; re-check candidates
            # against the video's original title (one extra metadata
            # query, only for subscriptions with exclude rules).
            if original_title is None:
                original_title = fetch_original_title(video["id"])
            if original_title and original_title != video["title"] and any(
                    kw.lower() in original_title.lower()
                    for kw in sub["exclude"]):
                log.info("[%s] excluded by original title: %s (%s)",
                         name, video["title"], original_title)
                if not scan_only:
                    seen.add(video["id"])
                continue
        if original_title and is_short({**video, "title": original_title}, sub):
            log.info("[%s] skipped (short, original title): %s (%s)",
                     name, video["title"], original_title)
            if not scan_only:
                seen.add(video["id"])
            continue
        episode_title = original_title or video["title"]
        episode_source = video_subdirs.get(video["id"], "")
        previous_episode = episode_history.find(episode_source, episode_title) if episode_history else None
        if previous_episode and previous_episode["video_id"] != video["id"]:
            log.info("[%s] skipped duplicate episode: %s (already downloaded as %s: %s)",
                     name, video["title"], previous_episode["video_id"], previous_episode["title"])
            if not scan_only:
                seen.add(video["id"])
            continue
        if scan_only:
            log.info("[%s] new, MATCHED (would download): %s", name, video["title"])
            continue
        # Mark as seen regardless of download outcome so we never
        # re-evaluate this video. Failures are un-marked below so the
        # next round retries them (up to MAX_DOWNLOAD_ATTEMPTS times;
        # live streams and members-only videos retry without a cap).
        seen.add(video["id"])
        log.info("[%s] matched: %s", name, video["title"])
        log.info("[%s] downloading: %s", name, video["title"])
        try:
            status, downloaded, duration = download_video(
                sub, video, settings["download_dir"],
                subdir=video_subdirs.get(video["id"]))
            if status == "ok":
                if episode_history:
                    episode_history.remember(episode_source, episode_title, video["id"])
                    episode_history.save()
                failed.pop(video["id"], None)
                if downloaded:
                    # File date/time should reflect the YouTube upload
                    # time, not the download time.
                    timestamp = video.get("timestamp") or fetch_upload_timestamp(video["id"])
                    if timestamp:
                        set_mtime(downloaded, timestamp)
                    record_duration(settings["download_dir"], downloaded, duration)
                    if sub.get("subtitles"):
                        start_dictionary_builds(
                            downloaded, settings["download_dir"])
                size = downloaded.stat().st_size if downloaded else 0
                completed.append({
                    "channel": name,
                    "title": video["title"],
                    "size": size,
                })
                log.info("[%s] done: %s", name, video["title"])
            elif status == "members_only":
                # Channel membership often only means early access — the
                # video may become public later (e.g. bilibili donghua).
                # Keep retrying; in practice bounded by the recent-videos
                # scan window, which the video eventually ages out of.
                seen.discard(video["id"])
                log.info("[%s] members only (for now), will retry: %s",
                         name, video["title"])
            elif status == "live":
                # Still live despite the listing; retry next round.
                # Live retries are uncapped: a stream can legitimately
                # run for hours before its VOD becomes downloadable.
                seen.discard(video["id"])
                log.info("[%s] still live, will retry: %s", name, video["title"])
            elif status == "subtitles_unavailable":
                # Captions may be published later, or recover from rate limits.
                # This is a subscription condition, not a media download failure.
                seen.discard(video["id"])
                log.info("[%s] required subtitles unavailable, will retry: %s",
                         name, video["title"])
            elif status == "failed":
                note_download_failure(name, video, failed, seen)
        except Exception as e:
            note_download_failure(name, video, failed, seen)
            log.error("[%s] download error for %s: %s", name, video["id"], e)
    return completed


def run_round(config, seen, scan_only=False, telegram_token=None, telegram_chat_id=None):
    settings = config.get("settings", {})
    subs = config.get("subscriptions", [])
    mode = "scan-only" if scan_only else "scan"
    log.info("=== %s round started: %d subscriptions ===", mode, len(subs))
    completed = []
    failed = load_failed()
    if not scan_only:
        # Delete files the user marked as watched at least
        # watched_grace_minutes ago (keep_watched subscriptions keep
        # theirs; the mark is a log entry only). Fresh marks stay on
        # disk for the grace period so playback can continue. One NFS
        # tree walk is shared by the deletion, the index rebuild, and
        # the watched mark pruning below (the walk is slow on NFS).
        download_dir = settings.get("download_dir", "/srv/files")
        files = walk_video_files(download_dir)
        keep_channels = {s["name"] for s in subs
                         if s.get("keep_watched") and "name" in s}
        grace = settings.get("watched_grace_minutes",
                             DEFAULT_WATCHED_GRACE_MINUTES)
        with _watched_lock:
            due = watched_marks_due(load_watched_marks(), grace)
        removed = delete_watched_videos(
            download_dir, due, keep_channels, files=files)
        if removed:
            log.info("removed %d watched video(s)", len(removed))
            removed_set = set(removed)
            files = [f for f in files if f not in removed_set]
            try:
                update_index_html(
                    download_dir,
                    api_port=settings.get("api_port", DEFAULT_API_PORT),
                    site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
                    max_age_days=settings.get("watchlist_max_age_days"),
                    latest_max_age_days=settings.get("latest_max_age_days"),
                    files=files,
                )
            except Exception as e:
                log.error("failed to update index.html: %s", e)
        # Drop dead pseudo-ID marks (see prune_watched_marks); runs after
        # the deletion above (on the post-deletion file list) so marks
        # consumed by it are pruned too.
        with _watched_lock:
            marks = load_watched_marks()
            pruned = prune_watched_marks(download_dir, set(marks), files=files)
            if pruned != set(marks):
                save_watched_marks({vid: ts for vid, ts in marks.items()
                                    if vid in pruned})
                log.info("pruned %d dead watched mark(s)",
                         len(marks) - len(pruned))
    for sub in subs:
        try:
            completed.extend(
                process_subscription(sub, settings, seen, failed, scan_only=scan_only)
            )
        except Exception as e:
            log.error("[%s] unexpected error: %s", sub.get("name", "?"), e)
    if not scan_only:
        with _state_lock, state_file_lock():
            # Merge in IDs recorded by manual downloads that finished while
            # this round was running, so they aren't lost from state.json.
            seen |= load_state()
            save_state(seen)
        save_failed(failed)
        if completed:
            try:
                update_index_html(
                    settings.get("download_dir", "/srv/files"),
                    api_port=settings.get("api_port", DEFAULT_API_PORT),
                    site_title=settings.get("site_title", DEFAULT_SITE_TITLE),
                    max_age_days=settings.get("watchlist_max_age_days"),
                    latest_max_age_days=settings.get("latest_max_age_days"),
                )
            except Exception as e:
                log.error("failed to update index.html: %s", e)
            try:
                notify_completed_downloads(telegram_token, telegram_chat_id, completed)
            except Exception as e:
                log.error("failed to send Telegram notification: %s", e)
    log.info("=== %s round finished ===", mode)
    return completed


def main():
    parser = argparse.ArgumentParser(description="YouTube subscription watcher")
    parser.add_argument(
        "--once", action="store_true",
        help="run a single scan round and exit",
    )
    parser.add_argument(
        "--scan", action="store_true",
        help="dry run: list new videos and match decisions without "
             "downloading or updating state.json",
    )
    parser.add_argument(
        "--generate-index", action="store_true",
        help="regenerate download_dir/index.html from existing files and exit",
    )
    parser.add_argument(
        "--test-notify", action="store_true",
        help="send a test Telegram message and exit",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="validate subscriptions.yaml and exit",
    )
    args = parser.parse_args()

    if args.check:
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f)
        except (OSError, yaml.YAMLError) as e:
            log.error("%s: %s", CONFIG_FILE.name, e)
            return 1
        problems = validate_config(config)
        for problem in problems:
            log.error("%s: %s", CONFIG_FILE.name, problem)
        if problems:
            return 1
        log.info("%s: OK", CONFIG_FILE.name)
        return 0

    config = load_config()
    settings = config.get("settings", {})
    interval = settings.get("check_interval_minutes", 30)
    download_dir = settings.get("download_dir", "/srv/files")
    # Loopback by default: the only legitimate client path is the nginx
    # proxy on the same host, so the API has no reason to listen on LAN.
    api_host = settings.get("api_host", "127.0.0.1")
    api_port = settings.get("api_port", DEFAULT_API_PORT)
    site_title = settings.get("site_title", DEFAULT_SITE_TITLE)
    telegram_token, telegram_chat_id = load_telegram_config()

    if args.scan:
        run_round(config, load_state(), scan_only=True)
        return 0

    if args.generate_index:
        update_index_html(download_dir, api_port=api_port, site_title=site_title,
                          max_age_days=settings.get("watchlist_max_age_days"),
                          latest_max_age_days=settings.get("latest_max_age_days"))
        return 0

    if args.test_notify:
        if not telegram_token or not telegram_chat_id:
            log.warning("cannot send test notification: Telegram credentials missing")
            return 1
        text = "📥 Test notification from ytwatcher\nYour notification setup is working."
        if send_telegram_message(telegram_token, telegram_chat_id, text):
            log.info("test notification sent")
            return 0
        return 1

    if args.once:
        run_round(config, load_state(), telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
        return 0

    # Start the HTTP API backing the index page (watched marks, config
    # editing, manual downloads).
    try:
        start_api(api_host, api_port,
                  allowed_hosts=settings.get("api_allowed_hosts") or ())
    except Exception as e:
        log.error("API failed to start: %s", e)

    # Generate the initial index once at startup so an existing library is
    # browseable before the first new download completes.
    try:
        update_index_html(download_dir, api_port=api_port, site_title=site_title,
                          max_age_days=settings.get("watchlist_max_age_days"),
                          latest_max_age_days=settings.get("latest_max_age_days"))
    except Exception as e:
        log.error("failed to generate initial index.html: %s", e)

    log.info("starting watcher loop (every %d minutes)", interval)
    while True:
        try:
            # Re-read subscriptions.yaml every round so edits take effect
            # without restarting the service.
            config = load_config()
            interval = config.get("settings", {}).get("check_interval_minutes", 30)
            run_round(config, load_state(), telegram_token=telegram_token, telegram_chat_id=telegram_chat_id)
        except Exception as e:
            log.error("scan round failed: %s", e)
        time.sleep(interval * 60)


if __name__ == "__main__":
    sys.exit(main() or 0)
