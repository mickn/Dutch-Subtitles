import argparse
import concurrent.futures
import contextlib
import errno
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from ftplib import FTP, error_temp
from urllib.parse import quote, urlparse

try:
    import fcntl  # type: ignore[attr-defined]
except ImportError:
    fcntl = None

try:
    import msvcrt  # type: ignore[attr-defined]
except ImportError:
    msvcrt = None

from dotenv import load_dotenv

# Ensure torio can locate the Homebrew-provided FFmpeg libraries on macOS.
# torio's extension looks for versioned libav* dylibs that live in keg-only
# prefixes like /opt/homebrew/opt/ffmpeg@6/lib, so we prepend those locations
# to the dynamic loader search path before the extension is imported.
def _prepend_env_path(var_name, candidates):
    existing = os.environ.get(var_name, "")
    existing_parts = [entry for entry in existing.split(":") if entry]
    paths = [path for path in candidates if path and os.path.isdir(path)]
    if not paths:
        return
    combined = paths + existing_parts
    deduped = []
    seen = set()
    for path in combined:
        if path in seen:
            continue
        seen.add(path)
        deduped.append(path)
    os.environ[var_name] = ":".join(deduped)


_prepend_env_path(
    "DYLD_LIBRARY_PATH",
    [
        "/opt/homebrew/opt/ffmpeg@6/lib",
        "/opt/homebrew/opt/ffmpeg@5/lib",
        "/opt/homebrew/opt/ffmpeg/lib",
    ],
)
_prepend_env_path(
    "DYLD_FALLBACK_LIBRARY_PATH",
    [
        "/opt/homebrew/opt/ffmpeg@6/lib",
        "/opt/homebrew/opt/ffmpeg@5/lib",
        "/opt/homebrew/opt/ffmpeg/lib",
    ],
)
os.environ.setdefault("TORIO_USE_FFMPEG_VERSION", "6")

# Set up logging
log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, log_level_name, logging.INFO)
logging.basicConfig(
    level=log_level,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

RUN_LOCK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "subtitle_manager.lock")

HEARTBEAT_URL = os.getenv(
    "HEARTBEAT_URL",
    "https://ping.checklyhq.com/c82bbed4-b5bd-4a7f-bff9-4d7532d3825d",
)


def _ping_heartbeat():
    """Ping the uptime/heartbeat URL to signal a successful run."""
    if not HEARTBEAT_URL:
        return
    try:
        import urllib.request
        with urllib.request.urlopen(HEARTBEAT_URL, timeout=10) as resp:
            logger.info("Heartbeat pinged (status %s): %s", resp.status, HEARTBEAT_URL)
    except Exception as exc:
        logger.warning("Heartbeat ping failed: %s", exc)

LANGUAGE_CODE_ALIASES = {
    "eng": "en",
    "english": "en",
    "deu": "de",
    "ger": "de",
    "fra": "fr",
    "fre": "fr",
    "spa": "es",
    "ita": "it",
    "por": "pt",
    "dut": "nl",
    "nld": "nl",
    "dutch": "nl",
    "pol": "pl",
    "ces": "cs",
    "cze": "cs",
    "slk": "sk",
    "slo": "sk",
    "slv": "sl",
    "hrv": "hr",
    "srp": "sr",
    "bul": "bg",
    "rus": "ru",
    "ukr": "uk",
    "bel": "be",
    "kaz": "kk",
    "lit": "lt",
    "lav": "lv",
    "est": "et",
    "alb": "sq",
    "sqi": "sq",
    "hun": "hu",
    "ron": "ro",
    "rum": "ro",
    "mkd": "mk",
    "mac": "mk",
    "kor": "ko",
    "korean": "ko",
    "jpn": "ja",
    "japanese": "ja",
}

BATCH_PENDING_STATUSES = {"validating", "in_progress", "finalizing", "cancelling"}
BATCH_TERMINAL_FAILURE_STATUSES = {"failed", "expired", "cancelled"}
BATCH_ACTIVE_LOCAL_STATES = {"submitted", "completed"}
BATCH_FINAL_LOCAL_STATES = {"failed", "finalized"}
BATCH_AUDIO_URL_EXTENSIONS = {
    ".flac",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpga",
    ".m4a",
    ".ogg",
    ".wav",
    ".webm",
}


class RunAlreadyActiveError(RuntimeError):
    """Raised when a previous subtitle_manager run is still holding the lock."""


def _acquire_file_lock(lock_handle):
    if fcntl is not None:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    if msvcrt is not None:
        try:
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc
        return
    raise RuntimeError("No file locking support available on this platform")


def _release_file_lock(lock_handle):
    if fcntl is not None:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def single_run_lock(lock_path=RUN_LOCK_PATH):
    if fcntl is None and msvcrt is None:
        logger.warning("File locking is unavailable, running without single-run protection")
        yield
        return

    lock_file = open(lock_path, "a+")
    try:
        _acquire_file_lock(lock_file)
    except BlockingIOError:
        lock_file.close()
        raise RunAlreadyActiveError("subtitle_manager is already running; skipping this invocation.")

    try:
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        yield
    finally:
        try:
            _release_file_lock(lock_file)
        finally:
            lock_file.close()


class TooManyBrokenPipesError(RuntimeError):
    """Raised when the FTP server closes the data channel too often."""


class ResilientFTP:
    """Thin wrapper around ftplib.FTP that auto-reconnects on broken pipes."""

    BROKEN_PIPE_ERRNOS = {
        errno.EPIPE,
        getattr(errno, "ESHUTDOWN", errno.EPIPE),
        getattr(errno, "ECONNRESET", errno.EPIPE),
    }

    def __init__(
        self,
        host,
        user,
        password,
        *,
        keepalive_interval=60,
        max_broken_pipes=3,
        per_command_retries=2,
        timeout=None,
    ):
        self.host = host
        self.user = user
        self.password = password
        self.timeout = timeout
        self.keepalive_interval = max(5, keepalive_interval)
        self.max_broken_pipes = max(1, max_broken_pipes)
        self.per_command_retries = max(1, per_command_retries)
        self._ftp = None
        self._last_activity = 0.0
        self._broken_pipe_count = 0
        self._connect()

    def _connect(self):
        if self._ftp:
            try:
                self._ftp.close()
            except Exception:
                pass
        ftp = FTP()
        if self.timeout:
            ftp.timeout = self.timeout
        ftp.connect(self.host)
        ftp.login(self.user, self.password)
        ftp.encoding = "utf-8"
        ftp.set_pasv(True)
        self._ftp = ftp
        self._last_activity = time.monotonic()
        logger.info("Connected to FTP server: %s", self.host)

    def _ensure_connection(self):
        if self._ftp is None:
            self._connect()
            return
        idle_time = time.monotonic() - self._last_activity
        if idle_time < self.keepalive_interval:
            return
        try:
            self._ftp.voidcmd("NOOP")
            self._last_activity = time.monotonic()
        except Exception as exc:
            logger.debug("FTP keepalive failed (%s), reconnecting", exc)
            self._connect()

    def _handle_broken_pipe(self, exc):
        self._broken_pipe_count += 1
        logger.warning(
            "Broken pipe #%d/%d from FTP server (%s)",
            self._broken_pipe_count,
            self.max_broken_pipes,
            exc,
        )
        if self._broken_pipe_count >= self.max_broken_pipes:
            raise TooManyBrokenPipesError(
                "Exceeded maximum broken pipe threshold; aborting run"
            ) from exc

    def _is_broken_pipe(self, exc):
        if isinstance(exc, TooManyBrokenPipesError):
            return True
        if isinstance(exc, BrokenPipeError):
            return True
        if isinstance(exc, ConnectionResetError):
            return True
        if isinstance(exc, OSError) and getattr(exc, "errno", None) in self.BROKEN_PIPE_ERRNOS:
            return True
        if isinstance(exc, error_temp):
            # 421: timeout, 425: can't open data connection, etc.
            message = str(exc)
            if message.startswith("421") or message.startswith("425"):
                return True
        return False

    def _call(self, method_name, *args, **kwargs):
        attempts = 0
        while True:
            self._ensure_connection()
            try:
                method = getattr(self._ftp, method_name)
                result = method(*args, **kwargs)
                self._last_activity = time.monotonic()
                return result
            except TooManyBrokenPipesError:
                raise
            except Exception as exc:
                if not self._is_broken_pipe(exc):
                    raise
                attempts += 1
                self._handle_broken_pipe(exc)
                if attempts > self.per_command_retries:
                    raise
                logger.info("Reconnecting FTP after broken pipe...")
                self._connect()

    def dir(self, *args, **kwargs):
        return self._call("dir", *args, **kwargs)

    def retrbinary(self, *args, **kwargs):
        return self._call("retrbinary", *args, **kwargs)

    def storbinary(self, *args, **kwargs):
        return self._call("storbinary", *args, **kwargs)

    def size(self, *args, **kwargs):
        return self._call("size", *args, **kwargs)

    def quit(self):
        if self._ftp is None:
            return
        try:
            self._ftp.quit()
        finally:
            self._ftp = None


# Function to parse SRT file
def parse_srt(srt_content):
    pattern = r'(\d+)\n(\d{2}:\d{2}:\d{2},\d{3}) --> (\d{2}:\d{2}:\d{2},\d{3})\n((?:.*\n)+?)(?:\n|$)'
    matches = re.findall(pattern, srt_content, re.MULTILINE)
    subtitles = []
    for match in matches:
        index, start_time, end_time, text = match
        subtitles.append({
            'index': int(index),
            'start': start_time,
            'end': end_time,
            'text': text.strip()
        })
    return subtitles

# Function to format SRT file
def format_srt(subtitles):
    srt_content = ""
    for subtitle in subtitles:
        srt_content += f"{subtitle['index']}\n"
        srt_content += f"{subtitle['start']} --> {subtitle['end']}\n"
        srt_content += f"{subtitle['text']}\n\n"
    return srt_content


def str_to_bool(value, default=False):
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def utc_now_iso():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def should_use_batch_pipeline():
    return str_to_bool(os.getenv("GROQ_USE_BATCH"), True)


def should_use_batch_translation():
    default_value = os.getenv("GROQ_USE_BATCH")
    default_enabled = str_to_bool(default_value, True) if default_value is not None else True
    return str_to_bool(os.getenv("GROQ_USE_BATCH_TRANSLATION"), default_enabled)


def should_use_batch_transcription():
    default_value = os.getenv("GROQ_USE_BATCH")
    default_enabled = str_to_bool(default_value, True) if default_value is not None else True
    return str_to_bool(os.getenv("GROQ_USE_BATCH_TRANSCRIPTION"), default_enabled)


def should_fallback_to_sync_when_batch_fails():
    return str_to_bool(os.getenv("GROQ_BATCH_FALLBACK_TO_SYNC"), True)


def get_batch_state_path():
    configured_path = (os.getenv("GROQ_BATCH_STATE_PATH") or "").strip()
    if configured_path:
        return os.path.expanduser(configured_path)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(script_dir, "subgen-data", "groq_batch_state.json")


def _default_batch_state():
    return {"version": 1, "jobs": []}


def load_batch_state():
    path = get_batch_state_path()
    if not os.path.exists(path):
        return _default_batch_state()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("batch state root is not an object")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            payload["jobs"] = []
        payload.setdefault("version", 1)
        return payload
    except Exception as exc:
        logger.warning("Batch state is unreadable (%s). Reinitializing state file.", exc)
        return _default_batch_state()


def save_batch_state(batch_state):
    path = get_batch_state_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(batch_state, handle, indent=2, ensure_ascii=False)
    os.replace(temp_path, path)


def prune_finished_batch_jobs(batch_state, keep_last=500):
    jobs = batch_state.get("jobs", [])
    if len(jobs) <= keep_last:
        return False

    finished = []
    active = []
    for job in jobs:
        if job.get("state") in BATCH_FINAL_LOCAL_STATES:
            finished.append(job)
        else:
            active.append(job)

    if len(finished) <= keep_last:
        return False

    finished.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
    batch_state["jobs"] = active + finished[:keep_last]
    return True


def _batch_job_is_active(job):
    return job.get("state") in BATCH_ACTIVE_LOCAL_STATES


def find_active_batch_job_for_target(batch_state, target_nl_srt):
    normalized_target = re.sub(r'//+', '/', target_nl_srt or "")
    for job in batch_state.get("jobs", []):
        if not _batch_job_is_active(job):
            continue
        if re.sub(r'//+', '/', job.get("target_nl_srt", "")) == normalized_target:
            return job
    return None


def _ensure_groq_client(api_key):
    try:
        from groq import Groq
    except ImportError:
        logger.error("groq package is not installed. Install it with `pip install groq`.")
        return None
    return Groq(api_key=api_key)


def _write_requests_jsonl_file(requests_payload, prefix):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".jsonl", delete=False, prefix=prefix) as temp_jsonl:
        for payload in requests_payload:
            temp_jsonl.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return temp_jsonl.name


def _parse_jsonl_lines(text_payload):
    rows = []
    for line_number, line in enumerate((text_payload or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            rows.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            logger.warning("Skipping malformed JSONL line %d (%s)", line_number, exc)
    return rows


def _batch_status_from_payload(batch_payload):
    if isinstance(batch_payload, dict):
        return (batch_payload.get("status") or "").strip().lower()
    return ""


def _submit_groq_batch_job(client, *, requests_payload, endpoint, completion_window, metadata, file_prefix):
    jsonl_path = _write_requests_jsonl_file(requests_payload, prefix=file_prefix)
    try:
        try:
            with open(jsonl_path, "rb") as batch_file:
                file_response = client.files.create(file=batch_file, purpose="batch")
            file_payload = _response_to_dict(file_response)
            input_file_id = file_payload.get("id")
            if not input_file_id:
                logger.error("Groq file upload did not return an input file id.")
                return None

            batch_response = client.batches.create(
                completion_window=completion_window,
                endpoint=endpoint,
                input_file_id=input_file_id,
                metadata=metadata,
            )
            batch_payload = _response_to_dict(batch_response)
            batch_id = batch_payload.get("id")
            if not batch_id:
                logger.error("Groq batch create response is missing a batch id.")
                return None
        except Exception as exc:
            logger.warning(
                "Groq batch submission failed for endpoint %s (window=%s): %s",
                endpoint,
                completion_window,
                exc,
            )
            return None

        return {
            "input_file_id": input_file_id,
            "batch_id": batch_id,
            "batch_status": _batch_status_from_payload(batch_payload) or "validating",
            "batch_payload": batch_payload,
        }
    finally:
        if os.path.exists(jsonl_path):
            os.unlink(jsonl_path)


def _download_batch_file_text(client, file_id):
    if not file_id:
        return ""
    response = client.files.content(file_id)
    payload = response.read()
    if isinstance(payload, bytes):
        return payload.decode("utf-8", errors="replace")
    return str(payload)


def build_batch_media_url(media_path):
    template = (os.getenv("GROQ_BATCH_MEDIA_URL_TEMPLATE") or "").strip()
    if not template:
        return None
    normalized_path = re.sub(r'//+', '/', media_path or "")
    encoded_path = quote(normalized_path, safe="/")
    raw_path = normalized_path.lstrip("/")
    return template.format(path=encoded_path, raw_path=raw_path)


def media_url_is_supported_for_batch_asr(media_url):
    try:
        parsed = urlparse(media_url)
        ext = os.path.splitext(parsed.path.lower())[1]
    except Exception:
        return False
    return ext in BATCH_AUDIO_URL_EXTENSIONS


def normalize_language_code(language):
    if not language:
        return ""
    normalized = language.strip().lower()
    if not normalized:
        return ""
    if normalized in LANGUAGE_CODE_ALIASES:
        return LANGUAGE_CODE_ALIASES[normalized]
    # ISO-639-1 uses two-letter codes; keep unknown values only when they are already short.
    if len(normalized) == 2:
        return normalized
    return normalized


def get_media_duration_seconds(video_path):
    """Return media duration in seconds, or None when unavailable."""
    try:
        command = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        raw_value = (result.stdout or "").strip()
        if not raw_value:
            return None
        duration = float(raw_value)
        if duration <= 0:
            return None
        return duration
    except Exception as exc:
        logger.debug("Could not determine media duration for %s (%s)", video_path, exc)
        return None


def get_audio_language_codes(video_path):
    """Return normalized language codes from audio stream tags."""
    try:
        command = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream_tags=language",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        languages = []
        for line in (result.stdout or "").splitlines():
            normalized = normalize_language_code(line)
            if normalized:
                languages.append(normalized)
        return sorted(set(languages))
    except Exception as exc:
        logger.debug("Could not read audio language tags for %s (%s)", video_path, exc)
        return []


def assess_transcript_density(subtitles, duration_seconds, *, min_entries, min_entries_per_minute):
    """Return (is_usable, reason)."""
    subtitle_count = len(subtitles or [])
    if subtitle_count == 0:
        return False, "no subtitle entries were produced"

    if min_entries > 0 and subtitle_count < min_entries:
        return False, f"only {subtitle_count} entries (< min {min_entries})"

    if duration_seconds and duration_seconds > 0 and min_entries_per_minute > 0:
        entries_per_minute = subtitle_count / (duration_seconds / 60.0)
        if entries_per_minute < min_entries_per_minute:
            return (
                False,
                f"subtitle density is too low ({entries_per_minute:.2f} entries/min < min {min_entries_per_minute})",
            )

    return True, "transcript density looks healthy"


def maybe_sync_subtitle_with_ffsubsync(video_path, subtitle_path):
    """Best-effort subtitle timing sync against local media using ffsubsync."""
    if not str_to_bool(os.getenv("ENABLE_FFSUBSYNC"), True):
        return subtitle_path

    if not video_path or not os.path.exists(video_path):
        logger.warning("ffsubsync skipped: local video path unavailable (%s)", video_path)
        return subtitle_path

    if not subtitle_path or not os.path.exists(subtitle_path):
        logger.warning("ffsubsync skipped: subtitle file unavailable (%s)", subtitle_path)
        return subtitle_path

    ffsubsync_cmd = os.getenv("FFSUBSYNC_EXECUTABLE", "ffsubsync")
    with tempfile.NamedTemporaryFile(mode='w', suffix='.srt', delete=False) as temp_synced:
        synced_path = temp_synced.name

    try:
        command = [ffsubsync_cmd, video_path, "-i", subtitle_path, "-o", synced_path]
        logger.info("Running ffsubsync pre-translation sync for %s", os.path.basename(subtitle_path))
        subprocess.run(command, check=True, capture_output=True, text=True)

        with open(synced_path, 'r', encoding='utf-8-sig') as f:
            synced_content = f.read()

        if not parse_srt(synced_content):
            logger.warning("ffsubsync output is empty or unparsable. Keeping original timings.")
            return subtitle_path

        os.replace(synced_path, subtitle_path)
        logger.info("ffsubsync completed successfully; using synced subtitle timings")
        return subtitle_path
    except FileNotFoundError:
        logger.warning(
            "ffsubsync executable not found (%s). Install ffsubsync or set FFSUBSYNC_EXECUTABLE.",
            ffsubsync_cmd,
        )
        return subtitle_path
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() if exc.stderr else str(exc)
        logger.warning("ffsubsync failed (%s). Keeping original subtitle timings.", stderr)
        return subtitle_path
    except Exception as exc:
        logger.warning("Unexpected ffsubsync error (%s). Keeping original subtitle timings.", exc)
        return subtitle_path
    finally:
        if os.path.exists(synced_path):
            try:
                os.unlink(synced_path)
            except OSError:
                pass


def _extract_json_array_from_response(content):
    if not content:
        return None

    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()

    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None

    try:
        parsed = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None

    if not isinstance(parsed, list):
        return None
    return [str(item).strip() for item in parsed]


def _build_translation_user_message(input_segments):
    expected_count = len(input_segments)
    input_json = json.dumps(input_segments, ensure_ascii=False)
    return f"""Translate each subtitle segment in the input JSON array to Dutch.

Rules:
1. Output must be a JSON array of strings only.
2. Output array length must be exactly {expected_count}.
3. Keep subtitle meaning and tone natural.
4. Preserve line breaks where helpful for subtitle readability.
5. Preserve names and proper nouns.
6. If a segment is already Dutch, keep it Dutch.
7. No explanations, no markdown, no code fences.

Input JSON:
{input_json}
"""


def _build_translation_chat_request_body(input_segments, model_name):
    body = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": "You are a precise subtitle translator from multilingual input to Dutch. Return only JSON arrays.",
            },
            {"role": "user", "content": _build_translation_user_message(input_segments)},
        ],
        "temperature": 0,
        "max_completion_tokens": int(os.getenv("GROQ_TRANSLATION_MAX_TOKENS", "8192")),
        "top_p": 1,
    }
    if "gpt-oss" in model_name:
        body["reasoning_effort"] = os.getenv("GROQ_REASONING_EFFORT", "low")
    return body


# Function to translate a single batch of subtitles using the Groq API
def translate_batch(batch, api_key, model_name="openai/gpt-oss-120b"):
    try:
        from groq import Groq
    except ImportError:
        logger.error("groq package is not installed. Install it with `pip install groq`.")
        return batch

    input_segments = [subtitle["text"] for subtitle in batch]
    expected_count = len(input_segments)
    max_attempts = max(1, int(os.getenv("GROQ_TRANSLATION_MAX_RETRIES", "3")))

    client = Groq(api_key=api_key)
    for attempt in range(1, max_attempts + 1):
        try:
            completion = client.chat.completions.create(
                **_build_translation_chat_request_body(input_segments, model_name)
            )
            message_content = completion.choices[0].message.content or ""
            translations = _extract_json_array_from_response(message_content)

            if not translations or len(translations) != expected_count:
                logger.warning(
                    "Translation batch parse/count mismatch (attempt %d/%d, expected=%d, got=%s).",
                    attempt,
                    max_attempts,
                    expected_count,
                    len(translations) if translations is not None else "unparseable",
                )
                continue

            result = []
            for subtitle, translated_text in zip(batch, translations):
                new_subtitle = subtitle.copy()
                new_subtitle["text"] = translated_text
                result.append(new_subtitle)
            return result
        except Exception as e:
            logger.warning(
                "Groq translation attempt %d/%d failed: %s",
                attempt,
                max_attempts,
                e,
            )

    logger.error("Falling back to source text after failed translation retries for %d subtitles.", expected_count)
    return batch


# Function to translate subtitles using Groq with parallel processing
def translate_with_groq(subtitles, api_key, model_name=None, add_sign_off=True):
    groq_model = model_name or os.getenv("GROQ_TRANSLATION_MODEL", "openai/gpt-oss-120b")

    translated_subtitles = []

    # Process in batches to avoid token limits
    batch_size = max(1, int(os.getenv("GROQ_TRANSLATION_BATCH_SIZE", "25")))
    batches = []

    # Prepare batches
    for i in range(0, len(subtitles), batch_size):
        batches.append(subtitles[i:i+batch_size])

    # Use ThreadPoolExecutor to process batches in parallel
    max_workers = max(1, int(os.getenv("GROQ_TRANSLATION_MAX_WORKERS", "6")))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit all batch translation tasks, passing API details
        future_to_batch_index = {
            executor.submit(translate_batch, batch, api_key, groq_model): i
            for i, batch in enumerate(batches)
        }

        # Process results as they complete
        batch_results = [None] * len(batches)
        for future in concurrent.futures.as_completed(future_to_batch_index):
            batch_index = future_to_batch_index[future]
            try:
                batch_results[batch_index] = future.result()
                logger.info(f"Completed batch {batch_index + 1}/{len(batches)}")
            except Exception as e:
                logger.error(f"Batch {batch_index + 1} generated an exception: {e}")
                # Add untranslated batch as fallback
                batch_results[batch_index] = batches[batch_index]

    # Flatten the results in correct order
    for batch_result in batch_results:
        translated_subtitles.extend(batch_result)

    # Add the sign-off if enabled and we have any subtitles
    if add_sign_off and translated_subtitles:
        last_subtitle = translated_subtitles[-1]
        sign_off = create_sign_off_subtitle(last_subtitle['index'], last_subtitle['end'])
        if sign_off:
            translated_subtitles.append(sign_off)

    return translated_subtitles


def upload_srt_content(ftp, srt_path, srt_content):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False) as temp_srt:
        temp_srt_path = temp_srt.name
        temp_srt.write(srt_content)

    try:
        with open(temp_srt_path, 'rb') as handle:
            ftp.storbinary(f"STOR {srt_path}", handle)
    finally:
        if os.path.exists(temp_srt_path):
            os.unlink(temp_srt_path)


def enqueue_translation_batch_job(
    batch_state,
    subtitles,
    target_nl_srt_path,
    *,
    source_video_path,
    groq_api_key,
    add_sign_off=True,
):
    if not subtitles:
        logger.warning("Skipping batch translation for %s because no subtitles were provided.", target_nl_srt_path)
        return False

    existing_job = find_active_batch_job_for_target(batch_state, target_nl_srt_path)
    if existing_job:
        logger.info(
            "Batch job already exists for %s (job_id=%s, batch_id=%s, state=%s)",
            target_nl_srt_path,
            existing_job.get("job_id"),
            existing_job.get("batch_id"),
            existing_job.get("state"),
        )
        return True

    client = _ensure_groq_client(groq_api_key)
    if client is None:
        return False

    model_name = os.getenv("GROQ_TRANSLATION_MODEL", "openai/gpt-oss-120b")
    batch_size = max(1, int(os.getenv("GROQ_TRANSLATION_BATCH_SIZE", "25")))
    completion_window = os.getenv("GROQ_BATCH_COMPLETION_WINDOW", "24h")
    job_id = f"translation_{uuid.uuid4().hex}"

    requests_payload = []
    request_ids = []
    ranges = []
    for index in range(0, len(subtitles), batch_size):
        batch_subtitles = subtitles[index:index + batch_size]
        input_segments = [entry.get("text", "") for entry in batch_subtitles]
        request_id = f"{job_id}:{len(request_ids)}"
        request_ids.append(request_id)
        ranges.append([index, index + len(batch_subtitles)])
        requests_payload.append(
            {
                "custom_id": request_id,
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": _build_translation_chat_request_body(input_segments, model_name),
            }
        )

    metadata = {
        "job_type": "translation",
        "job_id": job_id,
        "target_file": os.path.basename(target_nl_srt_path),
    }
    submitted = _submit_groq_batch_job(
        client,
        requests_payload=requests_payload,
        endpoint="/v1/chat/completions",
        completion_window=completion_window,
        metadata=metadata,
        file_prefix="groq_translate_batch_",
    )
    if not submitted:
        return False

    now = utc_now_iso()
    batch_state.setdefault("jobs", []).append(
        {
            "job_id": job_id,
            "type": "translation",
            "state": "submitted",
            "target_nl_srt": re.sub(r'//+', '/', target_nl_srt_path),
            "source_video_path": source_video_path,
            "model_name": model_name,
            "batch_size": batch_size,
            "request_ids": request_ids,
            "ranges": ranges,
            "source_subtitles": subtitles,
            "add_sign_off": bool(add_sign_off),
            "input_file_id": submitted["input_file_id"],
            "batch_id": submitted["batch_id"],
            "batch_status": submitted["batch_status"],
            "completion_window": completion_window,
            "created_at": now,
            "updated_at": now,
        }
    )
    prune_finished_batch_jobs(batch_state)
    save_batch_state(batch_state)
    logger.info(
        "Submitted Groq translation batch %s for %s (%d subtitle entries).",
        submitted["batch_id"],
        target_nl_srt_path,
        len(subtitles),
    )
    return True


def _extract_translation_rows_from_batch_output(rows):
    translations_by_request = {}
    for row in rows:
        custom_id = row.get("custom_id")
        if not custom_id:
            continue

        response = row.get("response") or {}
        status_code = response.get("status_code")
        if status_code != 200:
            logger.warning(
                "Batch request %s did not complete successfully (status_code=%s).",
                custom_id,
                status_code,
            )
            continue

        body = response.get("body") or {}
        choices = body.get("choices") or []
        if not choices:
            logger.warning("Batch request %s returned no choices.", custom_id)
            continue

        message = choices[0].get("message") or {}
        content = message.get("content") or ""
        parsed_array = _extract_json_array_from_response(content)
        if parsed_array is None:
            logger.warning("Batch request %s returned non-JSON translation output.", custom_id)
            continue

        translations_by_request[custom_id] = parsed_array

    return translations_by_request


def _build_translated_subtitles_from_batch_job(job, translations_by_request):
    source_subtitles = job.get("source_subtitles") or []
    request_ids = job.get("request_ids") or []
    ranges = job.get("ranges") or []
    if len(request_ids) != len(ranges):
        logger.error("Batch job %s has invalid range metadata.", job.get("job_id"))
        return None

    translated_subtitles = [subtitle.copy() for subtitle in source_subtitles]
    for request_id, range_pair in zip(request_ids, ranges):
        if not isinstance(range_pair, list) or len(range_pair) != 2:
            logger.error("Batch job %s has malformed range for request %s.", job.get("job_id"), request_id)
            return None

        start, end = range_pair
        if not isinstance(start, int) or not isinstance(end, int) or start < 0 or end < start or end > len(translated_subtitles):
            logger.error("Batch job %s has out-of-bounds range for request %s.", job.get("job_id"), request_id)
            return None

        expected_count = end - start
        translated_slice = translations_by_request.get(request_id)
        if not translated_slice or len(translated_slice) != expected_count:
            logger.warning(
                "Batch request %s translation mismatch (expected=%d, got=%s). Falling back to source text.",
                request_id,
                expected_count,
                len(translated_slice) if translated_slice is not None else "missing",
            )
            continue

        for offset, translated_text in enumerate(translated_slice):
            translated_subtitles[start + offset]["text"] = translated_text

    if job.get("add_sign_off") and translated_subtitles:
        last_subtitle = translated_subtitles[-1]
        sign_off = create_sign_off_subtitle(last_subtitle['index'], last_subtitle['end'])
        if sign_off:
            translated_subtitles.append(sign_off)

    for index, subtitle in enumerate(translated_subtitles, start=1):
        subtitle["index"] = index

    return translated_subtitles


def _mark_batch_job_failed(job, reason):
    job["state"] = "failed"
    job["last_error"] = str(reason)
    job["updated_at"] = utc_now_iso()


def process_pending_translation_batch_jobs(ftp, groq_api_key, batch_state):
    jobs = batch_state.get("jobs", [])
    pending_jobs = [
        job
        for job in jobs
        if job.get("type") == "translation" and _batch_job_is_active(job)
    ]
    if not pending_jobs:
        return

    client = _ensure_groq_client(groq_api_key)
    if client is None:
        return

    dirty = False
    for job in pending_jobs:
        target_nl_srt = job.get("target_nl_srt")
        if not target_nl_srt:
            _mark_batch_job_failed(job, "missing target_nl_srt")
            dirty = True
            continue
        if target_nl_srt and file_exists(ftp, target_nl_srt):
            job["state"] = "finalized"
            job["updated_at"] = utc_now_iso()
            dirty = True
            logger.info("Target subtitle already exists, finalizing batch job %s.", job.get("job_id"))
            continue

        batch_id = job.get("batch_id")
        if not batch_id:
            _mark_batch_job_failed(job, "missing batch_id")
            dirty = True
            continue

        try:
            batch_response = client.batches.retrieve(batch_id)
            batch_payload = _response_to_dict(batch_response)
        except Exception as exc:
            logger.warning("Could not retrieve batch %s yet (%s).", batch_id, exc)
            continue

        batch_status = _batch_status_from_payload(batch_payload)
        job["batch_status"] = batch_status
        if batch_payload.get("output_file_id"):
            job["output_file_id"] = batch_payload.get("output_file_id")
        if batch_payload.get("error_file_id"):
            job["error_file_id"] = batch_payload.get("error_file_id")
        job["updated_at"] = utc_now_iso()
        dirty = True

        if batch_status in BATCH_PENDING_STATUSES:
            continue

        if batch_status in BATCH_TERMINAL_FAILURE_STATUSES:
            _mark_batch_job_failed(job, f"Groq batch status: {batch_status}")
            continue

        if batch_status != "completed":
            continue

        output_file_id = job.get("output_file_id")
        if not output_file_id:
            _mark_batch_job_failed(job, "completed batch has no output_file_id")
            continue

        try:
            output_text = _download_batch_file_text(client, output_file_id)
            output_rows = _parse_jsonl_lines(output_text)
        except Exception as exc:
            logger.error("Failed to download batch output for %s (%s). Will retry next run.", batch_id, exc)
            continue

        translations_by_request = _extract_translation_rows_from_batch_output(output_rows)
        translated_subtitles = _build_translated_subtitles_from_batch_job(job, translations_by_request)
        if not translated_subtitles:
            _mark_batch_job_failed(job, "could not reconstruct translated subtitles from batch output")
            continue

        translated_srt = format_srt(translated_subtitles)
        try:
            upload_srt_content(ftp, target_nl_srt, translated_srt)
        except TooManyBrokenPipesError:
            raise
        except Exception as exc:
            logger.error(
                "Failed to upload translated subtitle for batch %s (%s). Will retry next run.",
                batch_id,
                exc,
            )
            job["last_error"] = str(exc)
            continue

        job["state"] = "finalized"
        job["finalized_at"] = utc_now_iso()
        job["updated_at"] = utc_now_iso()
        logger.info("Uploaded Dutch subtitle %s from batch job %s.", target_nl_srt, batch_id)

    if dirty:
        prune_finished_batch_jobs(batch_state)
        save_batch_state(batch_state)


def translate_subtitles_to_dutch(
    ftp,
    subtitles,
    nl_srt_path,
    groq_api_key,
    *,
    source_video_path,
    add_sign_off,
    batch_state=None,
):
    if should_use_batch_translation() and batch_state is not None:
        batch_submitted = enqueue_translation_batch_job(
            batch_state,
            subtitles,
            nl_srt_path,
            source_video_path=source_video_path,
            groq_api_key=groq_api_key,
            add_sign_off=add_sign_off,
        )
        if batch_submitted:
            return True
        if not should_fallback_to_sync_when_batch_fails():
            return False
        logger.warning("Falling back to synchronous translation for %s.", nl_srt_path)

    translated_subtitles = translate_with_groq(
        subtitles,
        groq_api_key,
        add_sign_off=add_sign_off,
    )
    translated_srt = format_srt(translated_subtitles)
    upload_srt_content(ftp, nl_srt_path, translated_srt)
    return True

# Function to get subtitle tracks from a video file
def get_subtitle_tracks(video_path):
    """Get all subtitle tracks from a video file."""
    try:
        command = [
            'ffprobe',
            '-v', 'error',
            '-select_streams', 's',  # Select subtitle streams
            '-show_entries', 'stream=index:stream_tags=language,title',
            '-of', 'json',
            video_path
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)
    except Exception as e:
        logger.error(f"Error getting subtitle tracks: {e}")
        return None

# Function to extract subtitle from video file
def extract_subtitle(video_path, stream_index, output_path):
    """Extract subtitle from video file by stream index."""
    try:
        command = [
            'ffmpeg',
            '-i', video_path,
            '-map', f'0:{stream_index}',
            '-c:s', 'srt',  # Convert to SRT format
            output_path,
            '-y'  # Overwrite if exists
        ]
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return True
    except Exception as e:
        logger.error(f"Error extracting subtitle: {e}")
        return False

def _format_srt_timestamp(seconds):
    milliseconds = int(round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _coerce_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _safe_temp_media_name(base_name):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", base_name or "audio")
    if not safe:
        return "audio"
    return safe


def _get_ffmpeg_audio_codec(audio_format):
    normalized = (audio_format or "m4a").strip().lower()
    if normalized in {"m4a", "mp4"}:
        return "aac"
    if normalized in {"mp3", "mpga", "mpeg"}:
        return "libmp3lame"
    if normalized == "ogg":
        return "libvorbis"
    if normalized == "wav":
        return "pcm_s16le"
    if normalized == "flac":
        return "flac"
    if normalized == "webm":
        return "libopus"
    return "aac"


def _build_ffmpeg_audio_args(audio_format, bitrate_kbps):
    codec = _get_ffmpeg_audio_codec(audio_format)
    args = ["-c:a", codec]
    if codec in {"aac", "libmp3lame", "libvorbis", "libopus"} and bitrate_kbps:
        args.extend(["-b:a", f"{int(bitrate_kbps)}k"])
    return args


def extract_audio_for_groq(media_path, output_audio_path, *, audio_format, sample_rate_hz, channels, bitrate_kbps):
    """Extract audio from media into a Groq-supported format."""
    try:
        command = [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            media_path,
            "-vn",
            "-ac",
            str(int(channels)),
            "-ar",
            str(int(sample_rate_hz)),
        ]
        command.extend(_build_ffmpeg_audio_args(audio_format, bitrate_kbps))
        command.extend([output_audio_path, "-y"])
        subprocess.run(command, check=True, capture_output=True, text=True)
        return True
    except Exception as exc:
        logger.error("Failed to extract audio for Groq ASR: %s", exc)
        return False


def extract_audio_chunk_for_groq(
    source_audio_path,
    chunk_path,
    *,
    start_seconds,
    duration_seconds,
    audio_format,
    sample_rate_hz,
    channels,
    bitrate_kbps,
):
    """Create one chunk from extracted audio."""
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-ss",
        f"{max(start_seconds, 0):.3f}",
        "-t",
        f"{max(duration_seconds, 1):.3f}",
        "-i",
        source_audio_path,
        "-ac",
        str(int(channels)),
        "-ar",
        str(int(sample_rate_hz)),
    ]
    command.extend(_build_ffmpeg_audio_args(audio_format, bitrate_kbps))
    command.extend([chunk_path, "-y"])
    subprocess.run(command, check=True, capture_output=True, text=True)


def _response_to_dict(value):
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        try:
            dumped = value.model_dump()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            return {}
    try:
        return dict(value)
    except Exception:
        return {}


def _extract_groq_segments(transcription_response):
    payload = _response_to_dict(transcription_response)
    if not payload and hasattr(transcription_response, "__dict__"):
        payload = dict(transcription_response.__dict__)

    raw_segments = payload.get("segments")
    if raw_segments is None and hasattr(transcription_response, "segments"):
        raw_segments = getattr(transcription_response, "segments")

    segments = []
    if raw_segments:
        for raw_segment in raw_segments:
            segment_payload = _response_to_dict(raw_segment)
            if not segment_payload and hasattr(raw_segment, "__dict__"):
                segment_payload = dict(raw_segment.__dict__)

            start_value = segment_payload.get("start")
            if start_value is None:
                start_value = getattr(raw_segment, "start", 0.0)

            end_value = segment_payload.get("end")
            if end_value is None:
                end_value = getattr(raw_segment, "end", start_value)

            text_value = segment_payload.get("text")
            if text_value is None:
                text_value = getattr(raw_segment, "text", "")

            text = (text_value or "").strip()
            if not text:
                continue

            start = max(_coerce_float(start_value, 0.0), 0.0)
            end = max(_coerce_float(end_value, start), start)
            segments.append(
                {
                    "start": start,
                    "end": end,
                    "text": text,
                }
            )

    full_text = payload.get("text")
    if full_text is None and hasattr(transcription_response, "text"):
        full_text = getattr(transcription_response, "text")

    return segments, (full_text or "").strip()


def _merge_overlapping_segments(segments):
    if not segments:
        return []

    ordered = sorted(segments, key=lambda seg: (seg["start"], seg["end"]))
    merged = []
    for segment in ordered:
        text = segment["text"].strip()
        if not text:
            continue
        current = {
            "start": max(_coerce_float(segment["start"], 0.0), 0.0),
            "end": max(_coerce_float(segment["end"], 0.0), 0.0),
            "text": text,
        }
        current["end"] = max(current["end"], current["start"])
        if not merged:
            merged.append(current)
            continue

        previous = merged[-1]
        if (
            current["text"].lower() == previous["text"].lower()
            and current["start"] <= previous["end"] + 1.0
        ):
            previous["end"] = max(previous["end"], current["end"])
            continue

        if current["start"] < previous["end"] and current["end"] <= previous["end"]:
            continue

        merged.append(current)

    return merged


def groq_segments_to_srt(segments):
    """Convert Groq transcript segments into an SRT string."""
    if not segments:
        return ""

    lines = []
    entry_index = 1
    for segment in segments:
        text = (segment.get("text", "") or "").strip()
        if not text:
            continue

        start = max(_coerce_float(segment.get("start", 0.0), 0.0), 0.0)
        end = max(_coerce_float(segment.get("end", start), start), start)
        if end - start < 0.2:
            end = start + 0.2

        lines.append(str(entry_index))
        lines.append(f"{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}")
        lines.append(text)
        lines.append("")
        entry_index += 1

    return "\n".join(lines)


def transcribe_audio_chunk_with_groq(client, chunk_path, *, model_name, language=None, temperature=0):
    """Transcribe one audio chunk using Groq's audio transcription API."""
    with open(chunk_path, "rb") as audio_file:
        request = {
            "file": (os.path.basename(chunk_path), audio_file.read()),
            "model": model_name,
            "temperature": temperature,
            "response_format": "verbose_json",
        }
        if language:
            request["language"] = language
        return client.audio.transcriptions.create(**request)


def generate_subtitles_with_groq_asr(
    media_path,
    *,
    api_key,
    model_name,
    language=None,
    audio_format="m4a",
    chunk_seconds=600,
    chunk_overlap_seconds=0,
    max_upload_mb=19.5,
    sample_rate_hz=16000,
    channels=1,
    bitrate_kbps=48,
):
    """Transcribe media audio with Groq and return an SRT string."""
    try:
        from groq import Groq
    except ImportError:
        logger.error("groq package is not installed. Install it with `pip install groq`.")
        return None

    audio_format = (audio_format or "m4a").strip().lower().lstrip(".")
    requested_chunk_seconds = max(int(chunk_seconds), 60)
    overlap_seconds = max(int(chunk_overlap_seconds), 0)
    if overlap_seconds >= requested_chunk_seconds:
        overlap_seconds = max(0, requested_chunk_seconds // 4)

    max_upload_bytes = int(float(max_upload_mb) * 1024 * 1024)

    logger.info(
        "Starting Groq ASR for %s (model=%s, format=%s, chunk=%ss, overlap=%ss, max_upload=%.2fMB)",
        os.path.basename(media_path),
        model_name,
        audio_format,
        requested_chunk_seconds,
        overlap_seconds,
        float(max_upload_mb),
    )

    with tempfile.TemporaryDirectory(prefix="groq_asr_") as temp_dir:
        source_audio_path = os.path.join(
            temp_dir,
            f"{_safe_temp_media_name(os.path.basename(media_path))}.source.{audio_format}",
        )
        extracted = extract_audio_for_groq(
            media_path,
            source_audio_path,
            audio_format=audio_format,
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            bitrate_kbps=bitrate_kbps,
        )
        if not extracted:
            return None

        total_duration = get_media_duration_seconds(source_audio_path)
        if not total_duration:
            total_duration = get_media_duration_seconds(media_path)
        if not total_duration or total_duration <= 0:
            total_duration = float(requested_chunk_seconds)
            logger.warning("Could not determine media duration precisely; using single chunk fallback")

        client = Groq(api_key=api_key)
        all_segments = []
        chunk_index = 0
        start_seconds = 0.0
        hard_stop = total_duration + 0.01

        while start_seconds < hard_stop:
            chunk_index += 1
            remaining = max(total_duration - start_seconds, 0.0)
            if remaining <= 0:
                break

            current_chunk_seconds = min(float(requested_chunk_seconds), remaining)
            if current_chunk_seconds <= 0:
                break

            chunk_path = os.path.join(temp_dir, f"chunk_{chunk_index:04d}.{audio_format}")
            resized = False
            while True:
                extract_audio_chunk_for_groq(
                    source_audio_path,
                    chunk_path,
                    start_seconds=start_seconds,
                    duration_seconds=current_chunk_seconds,
                    audio_format=audio_format,
                    sample_rate_hz=sample_rate_hz,
                    channels=channels,
                    bitrate_kbps=bitrate_kbps,
                )

                chunk_size = os.path.getsize(chunk_path)
                if chunk_size <= max_upload_bytes:
                    break

                if current_chunk_seconds <= 60:
                    logger.error(
                        "Groq chunk still exceeds upload limit (size=%.2fMB, limit=%.2fMB). "
                        "Decrease bitrate or reduce GROQ_AUDIO_CHUNK_SECONDS.",
                        chunk_size / (1024 * 1024),
                        float(max_upload_mb),
                    )
                    return None

                current_chunk_seconds = max(60.0, current_chunk_seconds * 0.65)
                resized = True
                logger.warning(
                    "Chunk %d exceeded Groq upload limit (%.2fMB > %.2fMB). Retrying with shorter chunk: %.1fs",
                    chunk_index,
                    chunk_size / (1024 * 1024),
                    float(max_upload_mb),
                    current_chunk_seconds,
                )

            if resized:
                logger.info("Chunk %d reduced duration to %.1fs to respect upload limits", chunk_index, current_chunk_seconds)

            try:
                transcription = transcribe_audio_chunk_with_groq(
                    client,
                    chunk_path,
                    model_name=model_name,
                    language=language,
                    temperature=0,
                )
            except Exception as exc:
                logger.error("Groq ASR failed for chunk %d: %s", chunk_index, exc)
                return None

            chunk_segments, chunk_text = _extract_groq_segments(transcription)
            if not chunk_segments and chunk_text:
                chunk_segments = [
                    {
                        "start": 0.0,
                        "end": max(current_chunk_seconds, 1.0),
                        "text": chunk_text,
                    }
                ]

            for segment in chunk_segments:
                all_segments.append(
                    {
                        "start": max(segment["start"] + start_seconds, 0.0),
                        "end": max(segment["end"] + start_seconds, segment["start"] + start_seconds),
                        "text": segment["text"],
                    }
                )

            logger.info(
                "Groq ASR chunk %d complete (%d segments, start=%.1fs, duration=%.1fs)",
                chunk_index,
                len(chunk_segments),
                start_seconds,
                current_chunk_seconds,
            )

            if start_seconds + current_chunk_seconds >= total_duration:
                break

            next_start = start_seconds + current_chunk_seconds - overlap_seconds
            if next_start <= start_seconds:
                next_start = start_seconds + current_chunk_seconds
            start_seconds = next_start

        merged_segments = _merge_overlapping_segments(all_segments)
        srt_content = groq_segments_to_srt(merged_segments)
        subtitle_count = len(parse_srt(srt_content)) if srt_content else 0
        logger.info("Groq ASR transcription complete (%d subtitle entries)", subtitle_count)
        return srt_content


def enqueue_asr_transcription_batch_job(
    batch_state,
    video_path,
    target_nl_srt_path,
    groq_api_key,
    asr_config,
):
    if not should_use_batch_transcription():
        return False

    existing_job = find_active_batch_job_for_target(batch_state, target_nl_srt_path)
    if existing_job:
        logger.info(
            "Batch job already exists for %s (job_id=%s, batch_id=%s, state=%s)",
            target_nl_srt_path,
            existing_job.get("job_id"),
            existing_job.get("batch_id"),
            existing_job.get("state"),
        )
        return True

    media_url = build_batch_media_url(video_path)
    if not media_url:
        logger.info(
            "Batch ASR skipped for %s because GROQ_BATCH_MEDIA_URL_TEMPLATE is not configured.",
            video_path,
        )
        return False

    if not media_url_is_supported_for_batch_asr(media_url):
        logger.info(
            "Batch ASR skipped for %s because URL extension is unsupported by Groq audio transcription (%s).",
            video_path,
            media_url,
        )
        return False

    client = _ensure_groq_client(groq_api_key)
    if client is None:
        return False

    model_name = asr_config.get("model_name", "whisper-large-v3-turbo")
    language = asr_config.get("language")
    completion_window = os.getenv("GROQ_BATCH_COMPLETION_WINDOW", "24h")
    job_id = f"asr_{uuid.uuid4().hex}"
    request_id = f"{job_id}:0"
    request_body = {
        "model": model_name,
        "url": media_url,
        "response_format": "verbose_json",
        "timestamp_granularities": ["segment"],
        "temperature": 0,
    }
    if language:
        request_body["language"] = language

    requests_payload = [
        {
            "custom_id": request_id,
            "method": "POST",
            "url": "/v1/audio/transcriptions",
            "body": request_body,
        }
    ]
    metadata = {
        "job_type": "asr_transcription",
        "job_id": job_id,
        "target_file": os.path.basename(target_nl_srt_path),
    }
    submitted = _submit_groq_batch_job(
        client,
        requests_payload=requests_payload,
        endpoint="/v1/audio/transcriptions",
        completion_window=completion_window,
        metadata=metadata,
        file_prefix="groq_asr_batch_",
    )
    if not submitted:
        return False

    now = utc_now_iso()
    batch_state.setdefault("jobs", []).append(
        {
            "job_id": job_id,
            "type": "asr_transcription",
            "state": "submitted",
            "target_nl_srt": re.sub(r'//+', '/', target_nl_srt_path),
            "source_video_path": video_path,
            "source_media_url": media_url,
            "asr_request_id": request_id,
            "model_name": model_name,
            "language": language,
            "min_subtitle_entries": asr_config.get("min_subtitle_entries", 25),
            "min_entries_per_minute": asr_config.get("min_entries_per_minute", 0.5),
            "add_sign_off": asr_config.get("add_sign_off", True),
            "input_file_id": submitted["input_file_id"],
            "batch_id": submitted["batch_id"],
            "batch_status": submitted["batch_status"],
            "completion_window": completion_window,
            "created_at": now,
            "updated_at": now,
        }
    )
    prune_finished_batch_jobs(batch_state)
    save_batch_state(batch_state)
    logger.info(
        "Submitted Groq ASR batch %s for %s (%s).",
        submitted["batch_id"],
        target_nl_srt_path,
        media_url,
    )
    return True


def _extract_asr_response_body_from_batch_rows(rows, request_id):
    for row in rows:
        if row.get("custom_id") != request_id:
            continue
        response = row.get("response") or {}
        if response.get("status_code") != 200:
            return None
        body = response.get("body") or {}
        if isinstance(body, dict):
            return body
        return None
    return None


def process_pending_asr_batch_jobs(ftp, groq_api_key, batch_state):
    jobs = batch_state.get("jobs", [])
    pending_jobs = [
        job
        for job in jobs
        if job.get("type") == "asr_transcription" and _batch_job_is_active(job)
    ]
    if not pending_jobs:
        return

    client = _ensure_groq_client(groq_api_key)
    if client is None:
        return

    dirty = False
    for job in pending_jobs:
        target_nl_srt = job.get("target_nl_srt")
        if not target_nl_srt:
            _mark_batch_job_failed(job, "missing target_nl_srt")
            dirty = True
            continue
        if target_nl_srt and file_exists(ftp, target_nl_srt):
            job["state"] = "finalized"
            job["updated_at"] = utc_now_iso()
            dirty = True
            continue

        batch_id = job.get("batch_id")
        if not batch_id:
            _mark_batch_job_failed(job, "missing batch_id")
            dirty = True
            continue

        try:
            batch_response = client.batches.retrieve(batch_id)
            batch_payload = _response_to_dict(batch_response)
        except Exception as exc:
            logger.warning("Could not retrieve ASR batch %s yet (%s).", batch_id, exc)
            continue

        batch_status = _batch_status_from_payload(batch_payload)
        job["batch_status"] = batch_status
        if batch_payload.get("output_file_id"):
            job["output_file_id"] = batch_payload.get("output_file_id")
        if batch_payload.get("error_file_id"):
            job["error_file_id"] = batch_payload.get("error_file_id")
        job["updated_at"] = utc_now_iso()
        dirty = True

        if batch_status in BATCH_PENDING_STATUSES:
            continue

        if batch_status in BATCH_TERMINAL_FAILURE_STATUSES:
            _mark_batch_job_failed(job, f"Groq batch status: {batch_status}")
            continue

        if batch_status != "completed":
            continue

        output_file_id = job.get("output_file_id")
        if not output_file_id:
            _mark_batch_job_failed(job, "completed batch has no output_file_id")
            continue

        try:
            output_text = _download_batch_file_text(client, output_file_id)
            output_rows = _parse_jsonl_lines(output_text)
        except Exception as exc:
            logger.error("Failed to download ASR batch output for %s (%s). Will retry next run.", batch_id, exc)
            continue

        response_body = _extract_asr_response_body_from_batch_rows(output_rows, job.get("asr_request_id"))
        if not response_body:
            _mark_batch_job_failed(job, "ASR batch output missing successful response body")
            continue

        segments, transcript_text = _extract_groq_segments(response_body)
        if not segments and transcript_text:
            segments = [
                {
                    "start": 0.0,
                    "end": max(_coerce_float(response_body.get("duration"), 1.0), 1.0),
                    "text": transcript_text,
                }
            ]

        srt_content = groq_segments_to_srt(_merge_overlapping_segments(segments))
        subtitles = parse_srt(srt_content) if srt_content else []

        duration_seconds = _coerce_float(response_body.get("duration"), 0.0)
        if duration_seconds <= 0 and segments:
            duration_seconds = max(_coerce_float(segment.get("end"), 0.0) for segment in segments)
        if duration_seconds <= 0:
            duration_seconds = None

        is_usable, usability_reason = assess_transcript_density(
            subtitles,
            duration_seconds,
            min_entries=job.get("min_subtitle_entries", 25),
            min_entries_per_minute=job.get("min_entries_per_minute", 0.5),
        )
        if not is_usable:
            _mark_batch_job_failed(job, f"ASR transcript quality check failed: {usability_reason}")
            continue

        translation_started = translate_subtitles_to_dutch(
            ftp,
            subtitles,
            target_nl_srt,
            groq_api_key,
            source_video_path=job.get("source_video_path"),
            add_sign_off=job.get("add_sign_off", True),
            batch_state=batch_state,
        )
        if not translation_started:
            logger.error(
                "Could not start translation for completed ASR batch %s. Will retry next run.",
                batch_id,
            )
            continue

        job["state"] = "finalized"
        job["finalized_at"] = utc_now_iso()
        job["updated_at"] = utc_now_iso()
        logger.info("ASR batch %s finalized for %s.", batch_id, target_nl_srt)

    if dirty:
        prune_finished_batch_jobs(batch_state)
        save_batch_state(batch_state)


def process_pending_batch_jobs(ftp, groq_api_key, batch_state):
    process_pending_asr_batch_jobs(ftp, groq_api_key, batch_state)
    process_pending_translation_batch_jobs(ftp, groq_api_key, batch_state)

# Function to process external English subtitles
def process_external_english_subtitle(
    ftp,
    en_srt_path,
    nl_srt_path,
    groq_api_key,
    local_video_path=None,
    *,
    add_sign_off=True,
    batch_state=None,
):
    """Process external English subtitle file and upload translated Dutch subtitle."""
    try:
        logger.info(f"Processing external English subtitle: {en_srt_path}")

        # Create temporary file for English SRT
        with tempfile.NamedTemporaryFile(mode='wb', delete=False) as temp_en_srt:
            temp_en_path = temp_en_srt.name

        # Download the English SRT file
        with open(temp_en_path, 'wb') as f:
            ftp.retrbinary(f"RETR {en_srt_path}", f.write)

        if local_video_path:
            maybe_sync_subtitle_with_ffsubsync(local_video_path, temp_en_path)
        elif str_to_bool(os.getenv("ENABLE_FFSUBSYNC"), True):
            logger.info("ffsubsync enabled but no local video available; skipping pre-translation sync")

        # Read and parse the SRT file
        with open(temp_en_path, 'r', encoding='utf-8-sig') as f:
            srt_content = f.read()

        subtitles = parse_srt(srt_content)
        translated = translate_subtitles_to_dutch(
            ftp,
            subtitles,
            nl_srt_path,
            groq_api_key,
            source_video_path=local_video_path or en_srt_path,
            add_sign_off=add_sign_off,
            batch_state=batch_state,
        )
        if not translated:
            logger.error("Failed to create Dutch subtitle from %s", en_srt_path)
            os.unlink(temp_en_path)
            return False

        if should_use_batch_translation() and batch_state is not None:
            logger.info("Queued Dutch subtitle translation batch for %s", en_srt_path)
        else:
            logger.info("Successfully created Dutch subtitle via translation")

        # Clean up temporary files
        os.unlink(temp_en_path)
        return True

    except TooManyBrokenPipesError:
        raise
    except Exception as e:
        logger.error(f"Error processing external English subtitle: {e}")
        return False

def process_with_groq_asr_and_upload(
    video_path,
    ftp,
    nl_srt_path,
    groq_api_key,
    asr_config,
    batch_state=None,
):
    """Transcribe a video, translate to Dutch, and upload the subtitle."""
    try:
        logger.info("Processing video with Groq ASR: %s", video_path)

        duration_seconds = get_media_duration_seconds(video_path)
        audio_languages = get_audio_language_codes(video_path)
        if audio_languages:
            logger.info("Detected audio language tags: %s", ", ".join(audio_languages))

        srt_content = generate_subtitles_with_groq_asr(
            video_path,
            api_key=groq_api_key,
            model_name=asr_config.get("model_name", "whisper-large-v3-turbo"),
            language=asr_config.get("language"),
            audio_format=asr_config.get("audio_format", "m4a"),
            chunk_seconds=asr_config.get("chunk_seconds", 600),
            chunk_overlap_seconds=asr_config.get("chunk_overlap_seconds", 0),
            max_upload_mb=asr_config.get("max_upload_mb", 19.5),
            sample_rate_hz=asr_config.get("sample_rate_hz", 16000),
            channels=asr_config.get("channels", 1),
            bitrate_kbps=asr_config.get("bitrate_kbps", 48),
        )

        subtitles = parse_srt(srt_content) if srt_content else []
        is_usable, usability_reason = assess_transcript_density(
            subtitles,
            duration_seconds,
            min_entries=asr_config.get("min_subtitle_entries", 25),
            min_entries_per_minute=asr_config.get("min_entries_per_minute", 0.5),
        )
        if not is_usable:
            logger.warning("Groq ASR transcript quality check failed: %s", usability_reason)
            return False

        logger.info("Translating autogenerated subtitles to Dutch")
        translated = translate_subtitles_to_dutch(
            ftp,
            subtitles,
            nl_srt_path,
            groq_api_key,
            source_video_path=video_path,
            add_sign_off=asr_config.get("add_sign_off", True),
            batch_state=batch_state,
        )
        if not translated:
            logger.error("Translation step failed; skipping upload.")
            return False

        if should_use_batch_translation() and batch_state is not None:
            logger.info("Queued Dutch subtitle translation batch for %s", nl_srt_path)
        else:
            logger.info("Successfully uploaded Dutch subtitle generated from ASR output")
        return True

    except TooManyBrokenPipesError:
        raise
    except Exception as e:
        logger.error("Error processing video with Groq ASR: %s", e)
        return False


# Function to list all files in a directory recursively via FTP
def list_files_recursive(ftp, directory):
    file_list = []

    try:
        # List all items in the current directory
        items = []
        ftp.dir(directory, items.append)

        for item in items:
            # Parse the FTP list output (the format may vary depending on FTP server)
            parts = item.split()
            is_directory = item.startswith('d')
            # The filename might have spaces, so we join the remaining parts
            file_name = ' '.join(parts[8:])

            # Skip . and .. directories
            if file_name in ['.', '..']:
                continue

            path = f"{directory}/{file_name}"

            if is_directory:
                # Recursively get files from subdirectory
                subdir_files = list_files_recursive(ftp, path)
                file_list.extend(subdir_files)
            else:
                # Add file to the list
                file_list.append(path)

    except TooManyBrokenPipesError:
        raise
    except Exception as e:
        logger.error(f"Error listing directory {directory}: {e}")

    return file_list

# Function to check if a file exists on the FTP server
def file_exists(ftp, path):
    try:
        ftp.size(path)
        return True
    except TooManyBrokenPipesError:
        raise
    except:
        return False

def create_sign_off_subtitle(last_subtitle_index, end_time):
    """Create a fun sign-off subtitle with the provided index and timing."""
    # Parse the last end time to create a reasonable duration for our sign-off
    time_parts = re.match(r'(\d{2}):(\d{2}):(\d{2}),(\d{3})', end_time)
    if time_parts:
        h, m, s, ms = map(int, time_parts.groups())
        seconds = h * 3600 + m * 60 + s + ms / 1000

        # Add 2 seconds for sign-off start time
        start_seconds = seconds
        # Sign-off will display for 5 seconds
        end_seconds = seconds + 5

        # Format times back to SRT format
        sign_off_start = f"{int(start_seconds // 3600):02d}:{int((start_seconds % 3600) // 60):02d}:{int(start_seconds % 60):02d},{int((start_seconds % 1) * 1000):03d}"
        sign_off_end = f"{int(end_seconds // 3600):02d}:{int((end_seconds % 3600) // 60):02d}:{int((end_seconds % 60)):02d},{int((end_seconds % 1) * 1000):03d}"

        # Create the sign-off text with ASCII art
        sign_off_text = '<font color="#FF9BD7">\n ,_,\n(ˆᴥˆ)\n /|\\ \n  || Nu is het tijd om met Mollie te spelen! \n / \\\nWoef woef! Tot ziens!\n</font>'

        # Return the complete subtitle entry
        return {
            'index': last_subtitle_index + 1,
            'start': sign_off_start,
            'end': sign_off_end,
            'text': sign_off_text
        }
    return None

# Function to download video file safely with retry logic
def download_video_file(ftp, video_path, output_path, max_retries=3):
    """Download a video file with retry logic and better error handling."""
    retries = 0
    while retries < max_retries:
        try:
            with open(output_path, 'wb') as f:
                ftp.retrbinary(f"RETR {video_path}", f.write)
            logger.info(f"Successfully downloaded {video_path}")
            return True
        except TooManyBrokenPipesError:
            raise
        except Exception as e:
            retries += 1
            error_msg = str(e)
            if "550 Could not get file size" in error_msg:
                logger.warning(f"FTP server couldn't get file size for {video_path}. Trying alternative method...")
                try:
                    # Try alternative download method without relying on file size
                    with open(output_path, 'wb') as f:
                        ftp.retrbinary(f"RETR {video_path}", f.write, blocksize=8192)
                    logger.info(f"Successfully downloaded {video_path} with alternative method")
                    return True
                except Exception as alt_e:
                    logger.error(f"Alternative download method failed: {alt_e}")

            if retries < max_retries:
                wait_time = 2 ** retries  # Exponential backoff: 1s, 2s, 4s...
                logger.warning(f"Download attempt {retries} failed: {e}. Retrying in {wait_time}s...")
                time.sleep(wait_time)
            else:
                logger.error(f"Failed to download {video_path} after {max_retries} attempts: {e}")
                return False
    return False

# Process video file
def process_video_file(ftp, video_path, groq_api_key, args, asr_config, batch_state=None):
    temp_video_path = None  # Track the temporary video file
    try:
        logger.info(f"Processing: {video_path}")

        # Normalize the path to remove double slashes
        normalized_path = re.sub(r'//+', '/', video_path)

        # Get the base path without extension
        base_path = os.path.splitext(normalized_path)[0]
        nl_srt_path = f"{base_path}.nl.srt"

        # Check if Dutch SRT already exists
        if file_exists(ftp, nl_srt_path):
            logger.info(f"Dutch subtitle already exists for {video_path}")
            return

        if batch_state is not None:
            active_job = find_active_batch_job_for_target(batch_state, nl_srt_path)
            if active_job:
                logger.info(
                    "Batch job already pending for %s (job_id=%s, batch_id=%s, state=%s). Skipping duplicate work.",
                    nl_srt_path,
                    active_job.get("job_id"),
                    active_job.get("batch_id"),
                    active_job.get("state"),
                )
                return

        # Load the tracking database
        tracking_db = load_subtitle_tracking_db()

        # Check if we already know this video has no embedded subtitles
        if is_video_in_tracking_db(tracking_db, normalized_path):
            logger.info(f"Video is in tracking database as having no embedded subtitles: {normalized_path}")

            # Only check external SRT files or use Whisper - skip downloading for embedded subtitle check
            # Let's look for an external English SRT first

            # Define SRT paths for different possible English subtitle patterns
            standard_en_srt_path = f"{base_path}.en.srt"
            additional_en_patterns = [
                f"{base_path}.en.hi.srt",  # Hearing impaired
                f"{base_path}.en.forced.srt",  # Forced subtitles
                f"{base_path}.eng.srt",  # Alternative English extension
                f"{base_path}.english.srt"  # Full language name
            ]

            # Check for external English SRT
            en_srt_path = None
            if file_exists(ftp, standard_en_srt_path):
                en_srt_path = standard_en_srt_path
            else:
                for pattern in additional_en_patterns:
                    if file_exists(ftp, pattern):
                        en_srt_path = pattern
                        logger.info(f"Found English subtitle with pattern: {os.path.basename(en_srt_path)}")
                        break

            if en_srt_path:
                # Process external English subtitle
                local_video_for_sync = None
                try:
                    if str_to_bool(os.getenv("ENABLE_FFSUBSYNC"), True):
                        with tempfile.NamedTemporaryFile(
                            delete=False,
                            suffix=os.path.splitext(video_path)[1],
                        ) as temp_sync_video:
                            local_video_for_sync = temp_sync_video.name
                            temp_sync_video.close()

                        logger.info("Downloading video file for ffsubsync pre-translation sync...")
                        download_success = download_video_file(ftp, video_path, local_video_for_sync)
                        if not download_success:
                            logger.warning(
                                "Could not download %s for ffsubsync. Continuing without sync.",
                                video_path,
                            )
                            if os.path.exists(local_video_for_sync):
                                os.unlink(local_video_for_sync)
                            local_video_for_sync = None

                    process_external_english_subtitle(
                        ftp,
                        en_srt_path,
                        nl_srt_path,
                        groq_api_key,
                        local_video_path=local_video_for_sync,
                        add_sign_off=asr_config.get("add_sign_off", True),
                        batch_state=batch_state,
                    )
                finally:
                    if local_video_for_sync and os.path.exists(local_video_for_sync):
                        os.unlink(local_video_for_sync)
                return
            elif args.disable_asr:
                logger.info(
                    "No subtitles found and ASR is disabled. Skipping Groq ASR processing for %s",
                    video_path,
                )
                return
            else:
                if batch_state is not None and should_use_batch_transcription():
                    queued_asr_batch = enqueue_asr_transcription_batch_job(
                        batch_state,
                        video_path,
                        nl_srt_path,
                        groq_api_key,
                        asr_config,
                    )
                    if queued_asr_batch:
                        logger.info("Queued Groq ASR batch for %s", video_path)
                        return

                # We need to download the video for ASR processing
                with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(video_path)[1]) as temp_video:
                    temp_video_path = temp_video.name
                    temp_video.close()  # Close file handle before writing to it

                logger.info("Downloading video file for ASR processing...")
                download_success = download_video_file(ftp, video_path, temp_video_path)

                if not download_success:
                    logger.error(f"Could not download {video_path}, skipping processing")
                    if os.path.exists(temp_video_path):
                        os.unlink(temp_video_path)
                    return

                process_with_groq_asr_and_upload(
                    temp_video_path,
                    ftp,
                    nl_srt_path,
                    groq_api_key,
                    asr_config,
                    batch_state=batch_state,
                )
                return

        # If not in tracking DB, download to check for embedded subtitles
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(video_path)[1]) as temp_video:
            temp_video_path = temp_video.name
            temp_video.close()  # Close file handle before writing to it

        logger.info(f"Downloading video file to check for embedded subtitles...")
        download_success = download_video_file(ftp, video_path, temp_video_path)

        if not download_success:
            logger.error(f"Could not download {video_path}, skipping processing")
            if os.path.exists(temp_video_path):
                os.unlink(temp_video_path)
            return

        # Check for embedded subtitles
        subtitle_info = get_subtitle_tracks(temp_video_path)

        if subtitle_info and 'streams' in subtitle_info:
            logger.info(f"Found {len(subtitle_info['streams'])} subtitle tracks")

            # Look for Dutch subtitles first
            dutch_track = None
            english_track = None

            for stream in subtitle_info['streams']:
                lang = stream.get('tags', {}).get('language', '').lower()
                if lang in ['nl', 'dut', 'dutch']:
                    dutch_track = stream['index']
                    break
                elif lang in ['en', 'eng', 'english']:
                    english_track = stream['index']

            if dutch_track is not None:
                # Extract Dutch subtitles
                logger.info(f"Found embedded Dutch subtitles (stream {dutch_track})")
                with tempfile.NamedTemporaryFile(mode='w', suffix='.srt', delete=False) as temp_srt:
                    temp_srt_path = temp_srt.name

                if extract_subtitle(temp_video_path, dutch_track, temp_srt_path):
                    # Upload the Dutch SRT
                    with open(temp_srt_path, 'rb') as f:
                        ftp.storbinary(f"STOR {nl_srt_path}", f)
                    logger.info(f"Successfully extracted and uploaded Dutch subtitles")
                    os.unlink(temp_srt_path)
                    os.unlink(temp_video_path)
                    return

            elif english_track is not None:
                # Extract and translate English subtitles
                logger.info(f"Found embedded English subtitles (stream {english_track})")
                with tempfile.NamedTemporaryFile(mode='w', suffix='.srt', delete=False) as temp_en_srt:
                    temp_en_path = temp_en_srt.name

                if extract_subtitle(temp_video_path, english_track, temp_en_path):
                    maybe_sync_subtitle_with_ffsubsync(temp_video_path, temp_en_path)

                    # Read and parse the SRT file
                    with open(temp_en_path, 'r', encoding='utf-8-sig') as f:
                        srt_content = f.read()

                    subtitles = parse_srt(srt_content)
                    translated = translate_subtitles_to_dutch(
                        ftp,
                        subtitles,
                        nl_srt_path,
                        groq_api_key,
                        source_video_path=video_path,
                        add_sign_off=asr_config.get("add_sign_off", True),
                        batch_state=batch_state,
                    )
                    if translated:
                        if should_use_batch_translation() and batch_state is not None:
                            logger.info("Queued Dutch subtitle translation batch from embedded English subtitles")
                        else:
                            logger.info("Successfully created Dutch subtitle from embedded English subtitles")

                    # Clean up temporary files
                    os.unlink(temp_en_path)
                    os.unlink(temp_video_path)
                    return
            else:
                # No embedded subtitles found, add to tracking database
                add_video_to_tracking_db(tracking_db, normalized_path)

        else:
            # No subtitle info found, add to tracking database
            add_video_to_tracking_db(tracking_db, normalized_path)

        # If no embedded subtitles found, check for external SRT files
        logger.info("No usable embedded subtitles found, checking for external SRT files")

        # Define SRT paths for different possible English subtitle patterns
        standard_en_srt_path = f"{base_path}.en.srt"
        additional_en_patterns = [
            f"{base_path}.en.hi.srt",  # Hearing impaired
            f"{base_path}.en.forced.srt",  # Forced subtitles
            f"{base_path}.eng.srt",  # Alternative English extension
            f"{base_path}.english.srt"  # Full language name
        ]

        # Check for external English SRT
        en_srt_path = None
        if file_exists(ftp, standard_en_srt_path):
            en_srt_path = standard_en_srt_path
        else:
            for pattern in additional_en_patterns:
                if file_exists(ftp, pattern):
                    en_srt_path = pattern
                    logger.info(f"Found English subtitle with pattern: {os.path.basename(en_srt_path)}")
                    break

        if en_srt_path:
            # Process the external English subtitle
            process_external_english_subtitle(
                ftp,
                en_srt_path,
                nl_srt_path,
                groq_api_key,
                local_video_path=temp_video_path,
                add_sign_off=asr_config.get("add_sign_off", True),
                batch_state=batch_state,
            )
            # Clean up the temporary video file
            if os.path.exists(temp_video_path):
                os.unlink(temp_video_path)
        else:
            # No subtitles exist, generate with Groq ASR if enabled
            if args.disable_asr:
                logger.info(
                    "No subtitles found and ASR is disabled. Skipping Groq ASR processing for %s",
                    video_path,
                )
                if os.path.exists(temp_video_path):
                    os.unlink(temp_video_path)
                return

            if batch_state is not None and should_use_batch_transcription():
                queued_asr_batch = enqueue_asr_transcription_batch_job(
                    batch_state,
                    video_path,
                    nl_srt_path,
                    groq_api_key,
                    asr_config,
                )
                if queued_asr_batch:
                    logger.info("Queued Groq ASR batch for %s", video_path)
                    if os.path.exists(temp_video_path):
                        os.unlink(temp_video_path)
                    return

            logger.info("No subtitles found, generating Dutch subtitle with Groq ASR")

            # Video file is already downloaded from earlier, use it for ASR processing
            process_with_groq_asr_and_upload(
                temp_video_path,
                ftp,
                nl_srt_path,
                groq_api_key,
                asr_config,
                batch_state=batch_state,
            )

            # Clean up the temporary video file
            if os.path.exists(temp_video_path):
                os.unlink(temp_video_path)

    except TooManyBrokenPipesError:
        raise
    except Exception as e:
        logger.error(f"Error processing {video_path}: {e}")
    finally:
        # Clean up the temporary video file if it exists
        if temp_video_path and os.path.exists(temp_video_path):
            try:
                os.unlink(temp_video_path)
            except Exception as cleanup_err:
                logger.error(f"Error cleaning up temporary video file: {cleanup_err}")

def main():
    parser = argparse.ArgumentParser(description="Generate Dutch subtitles for media files")
    parser.add_argument("--env", help="Path to .env file", default=".env")
    parser.add_argument(
        "--disable-asr",
        "--disable-whisper",
        dest="disable_asr",
        action='store_true',
        help="Disable Groq ASR processing (only translate existing English subtitles)",
    )
    args = parser.parse_args()

    # Load shared secrets first, then local overrides.
    load_dotenv(os.path.expanduser("~/.env"))
    load_dotenv(args.env, override=True)

    # Get FTP credentials from environment
    ftp_host = os.getenv("FTP_HOST")
    ftp_user = os.getenv("FTP_USER")
    ftp_pass = os.getenv("FTP_PASS")
    groq_api_key = os.getenv("GROQ_API_KEY")

    # Get optional environment variables
    media_dirs = os.getenv("MEDIA_DIRS", "/mnt/user/data/media/tv/,/mnt/user/data/media/movies/")

    # Validate required environment variables
    if not all([ftp_host, ftp_user, ftp_pass, groq_api_key]):
        logger.error("Missing required environment variables. Please check your .env file.")
        logger.error("Required: FTP_HOST, FTP_USER, FTP_PASS, GROQ_API_KEY")
        return

    # Split media directories
    directories = [dir.strip() for dir in media_dirs.split(",")]

    def _safe_int(env_key, default):
        try:
            return int(os.getenv(env_key, default))
        except (TypeError, ValueError):
            logger.warning(f"Invalid {env_key} value. Using default {default}.")
            return int(default)

    def _safe_float(env_key, default):
        try:
            return float(os.getenv(env_key, default))
        except (TypeError, ValueError):
            logger.warning(f"Invalid {env_key} value. Using default {default}.")
            return float(default)

    keepalive_seconds = _safe_int("FTP_KEEPALIVE_SECONDS", 60)
    max_broken_pipes = _safe_int("MAX_BROKEN_PIPE_ERRORS", 3)
    per_command_retries = _safe_int("FTP_COMMAND_RETRIES", 2)

    asr_config = {
        "model_name": os.getenv("GROQ_TRANSCRIPTION_MODEL", "whisper-large-v3-turbo"),
        "language": normalize_language_code(os.getenv("GROQ_TRANSCRIPTION_LANGUAGE", "")) or None,
        "audio_format": os.getenv("GROQ_AUDIO_FORMAT", "m4a"),
        "chunk_seconds": _safe_int("GROQ_AUDIO_CHUNK_SECONDS", 600),
        "chunk_overlap_seconds": _safe_int("GROQ_AUDIO_CHUNK_OVERLAP_SECONDS", 0),
        "max_upload_mb": _safe_float("GROQ_AUDIO_MAX_UPLOAD_MB", "19.5"),
        "sample_rate_hz": _safe_int("GROQ_AUDIO_SAMPLE_RATE_HZ", 16000),
        "channels": _safe_int("GROQ_AUDIO_CHANNELS", 1),
        "bitrate_kbps": _safe_int("GROQ_AUDIO_BITRATE_KBPS", 48),
        "add_sign_off": str_to_bool(os.getenv("ASR_ADD_SIGN_OFF"), True),
        "min_subtitle_entries": _safe_int("ASR_MIN_SUBTITLE_ENTRIES", 25),
        "min_entries_per_minute": _safe_float("ASR_MIN_ENTRIES_PER_MINUTE", "0.5"),
    }

    if not args.disable_asr:
        logger.info(
            "Groq ASR enabled (model=%s, format=%s, chunk=%ss)",
            asr_config["model_name"],
            asr_config["audio_format"],
            asr_config["chunk_seconds"],
        )

    batch_state = load_batch_state() if should_use_batch_pipeline() else None
    if batch_state is not None:
        logger.info(
            "Groq Batch pipeline enabled (translation=%s, transcription=%s, state=%s)",
            should_use_batch_translation(),
            should_use_batch_transcription(),
            get_batch_state_path(),
        )

    ftp = None
    try:
        ftp = ResilientFTP(
            ftp_host,
            ftp_user,
            ftp_pass,
            keepalive_interval=keepalive_seconds,
            max_broken_pipes=max_broken_pipes,
            per_command_retries=per_command_retries,
        )

        if batch_state is not None:
            process_pending_batch_jobs(ftp, groq_api_key, batch_state)

        # Video file extensions
        video_extensions = ('.mp4', '.mkv', '.avi', '.mov', '.wmv')

        # Process each directory
        for directory in directories:
            if not directory:
                continue
            logger.info(f"Scanning directory: {directory}")

            # Get all files recursively
            all_files = list_files_recursive(ftp, directory)

            # Filter video files
            video_files = [f for f in all_files if f.lower().endswith(video_extensions)]
            logger.info(f"Found {len(video_files)} video files")

            # Process each video file
            for video_file in video_files:
                process_video_file(
                    ftp,
                    video_file,
                    groq_api_key,
                    args,
                    asr_config,
                    batch_state=batch_state,
                )

        logger.info("Processing completed")
        _ping_heartbeat()

    except TooManyBrokenPipesError as exc:
        logger.error("Aborting run after repeated FTP broken pipes: %s", exc)
        raise SystemExit(1) from exc
    finally:
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                pass

# Functions for tracking videos without subtitles
def get_subtitle_tracking_db_path():
    """Returns the path to the subtitle tracking database."""
    # Store in the same directory as the script
    script_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(script_dir, "no_subtitle_videos.json")

def load_subtitle_tracking_db():
    """Loads the tracking database of videos without subtitles."""
    db_path = get_subtitle_tracking_db_path()
    if os.path.exists(db_path):
        try:
            with open(db_path, 'r') as f:
                return json.load(f)
        except json.JSONDecodeError:
            logger.warning("Subtitle tracking database is corrupted. Creating a new one.")
            return {"videos": []}
    return {"videos": []}

def save_subtitle_tracking_db(db):
    """Saves the tracking database of videos without subtitles."""
    db_path = get_subtitle_tracking_db_path()
    with open(db_path, 'w') as f:
        json.dump(db, f, indent=2)

def is_video_in_tracking_db(db, video_path):
    """Checks if a video path is in the tracking database."""
    # Normalize path for consistency
    normalized_path = re.sub(r'//+', '/', video_path)
    return any(entry["path"] == normalized_path for entry in db["videos"])

def add_video_to_tracking_db(db, video_path):
    """Adds a video to the tracking database with timestamp."""
    # Normalize path for consistency
    normalized_path = re.sub(r'//+', '/', video_path)
    if not is_video_in_tracking_db(db, normalized_path):
        db["videos"].append({
            "path": normalized_path,
            "checked_at": datetime.now().isoformat(),
            "has_embedded_subtitles": False
        })
        save_subtitle_tracking_db(db)
        logger.info(f"Added video to tracking database: {normalized_path}")

if __name__ == "__main__":
    try:
        with single_run_lock():
            main()
    except RunAlreadyActiveError as lock_error:
        logger.info(str(lock_error))
