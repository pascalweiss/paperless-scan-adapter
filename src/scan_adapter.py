#!/usr/bin/env python3
"""
Paperless Scan Adapter - Monitors Samba scan folder and uploads PDFs to Paperless-NGX
"""

import os
import sys
import json
import time
import logging
import threading
import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional, List, Dict

# Configuration from environment variables
VALIDATION_RETRY_COUNT = int(os.getenv('VALIDATION_RETRY_COUNT', '5'))
VALIDATION_RETRY_BASE_WAIT_SECONDS = int(os.getenv('VALIDATION_RETRY_BASE_WAIT_SECONDS', '10'))
UPLOAD_RETRY_COUNT = int(os.getenv('UPLOAD_RETRY_COUNT', '3'))
UPLOAD_RETRY_BASE_WAIT_SECONDS = int(os.getenv('UPLOAD_RETRY_BASE_WAIT_SECONDS', '5'))
SCAN_INTERVAL_SECONDS = int(os.getenv('SCAN_INTERVAL_SECONDS', '15'))
# A file this fresh may still be an open write handle on the scanner's side. Opening
# it here for validation forces Samba to send an SMB2 oplock break to that handle,
# which the scanner's SMB2 client (see the credit-flow-control quirk documented for
# the Brother ADS-2600W) can fail to handle mid-transfer. Skipping fresh files avoids
# ever touching a file the scanner might still be writing.
MIN_FILE_AGE_SECONDS = int(os.getenv('MIN_FILE_AGE_SECONDS', '15'))
PAPERLESS_API_URL = os.getenv('PAPERLESS_API_URL', 'http://paperless-ngx.paperless-ngx.svc.cluster.local:8000')
SCAN_FOLDER_PATH = Path(os.getenv('SCAN_FOLDER_PATH', '/mnt/scan/scan'))
ARCHIVE_FOLDER_PATH = Path(os.getenv('ARCHIVE_FOLDER_PATH', '/mnt/scan/scan/archive'))
# Uploaded scans, kept for PROCESSED_RETENTION_DAYS. Paperless accepting an upload only means
# that a consume task was queued, and that task can still lose the document.
PROCESSED_FOLDER_PATH = Path(os.getenv('PROCESSED_FOLDER_PATH', '/mnt/scan/scan/processed'))
PROCESSED_RETENTION_DAYS = int(os.getenv('PROCESSED_RETENTION_DAYS', '14'))
# Scans that never became a valid PDF, kept until someone handles them.
FAILED_FOLDER_PATH = Path(os.getenv('FAILED_FOLDER_PATH', '/mnt/scan/scan/failed'))
# On the share, so it survives a pod restart, but outside SCAN_FOLDER_PATH, which holds
# scans only.
RETRY_STATE_PATH = Path(os.getenv('RETRY_STATE_PATH', '/mnt/scan/.paperless-scan-adapter-state.json'))
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO')
# A static API token. When it is set, user and password are never used. Stripped, because a
# trailing newline from the Secret would make it an invalid header value.
PAPERLESS_API_TOKEN = os.getenv('PAPERLESS_API_TOKEN', '').strip()
PAPERLESS_ADMIN_USER = os.getenv('PAPERLESS_ADMIN_USER', 'admin')
PAPERLESS_ADMIN_PASSWORD = os.getenv('PAPERLESS_ADMIN_PASSWORD', '')
# Paperless versions its REST API through the Accept header (DRF
# AcceptHeaderVersioning). A request without a version gets the server's
# DEFAULT_VERSION, which moved from 9 to 10 in Paperless 3.0, so an unpinned
# client silently changes behaviour the moment the server is upgraded.
# Raise this deliberately after checking the changes for the calls below.
PAPERLESS_API_VERSION = os.getenv('PAPERLESS_API_VERSION', '9')
PAPERLESS_ACCEPT_HEADER = f'application/json; version={PAPERLESS_API_VERSION}'

# Health endpoint. The heartbeat must outlive any single blocking call the worker
# makes; the upload request timeout of 60s is the longest one, hence the default of
# 120s. Deliberate waits keep beating, see sleep_with_heartbeat.
HEALTH_PORT = int(os.getenv('HEALTH_PORT', '8080'))
HEALTH_STALE_AFTER_SECONDS = int(os.getenv('HEALTH_STALE_AFTER_SECONDS', '120'))
HEARTBEAT_SLICE_SECONDS = int(os.getenv('HEARTBEAT_SLICE_SECONDS', '5'))

# Startup waits for things that may simply not be up yet (the SMB mount, Paperless).
STARTUP_RETRY_BASE_WAIT_SECONDS = int(os.getenv('STARTUP_RETRY_BASE_WAIT_SECONDS', '5'))
STARTUP_RETRY_MAX_WAIT_SECONDS = int(os.getenv('STARTUP_RETRY_MAX_WAIT_SECONDS', '60'))

PRUNE_INTERVAL_SECONDS = 3600

# Global retry state to track validation attempts for invalid files, persisted in
# RETRY_STATE_PATH. Size and mtime identify the content the attempts were made on: a
# file whose retries are used up leaves the scan folder, so a count must never carry over to a
# different file that arrived under the same name while the adapter was down.
# Structure: {file_path: {"retry_count": int, "next_retry_time": float, "size": int, "mtime": float}}
# plus "failure_recorded" once the final failure is counted. Loading drops that key on purpose:
# the counter restarts at 0 with the process, so the failure has to be counted again.
retry_state: Dict[str, Dict] = {}

# Serialized form of what RETRY_STATE_PATH holds, so an unchanged state is not rewritten.
persisted_retry_state: Optional[str] = None

# Token fetched with user and password, reused until Paperless answers 401. Unused with
# PAPERLESS_API_TOKEN.
cached_token: Optional[str] = None

# Files that Paperless accepted but that could not be moved out of the scan folder. In memory
# only: after a restart such a file is uploaded once more.
# Structure: {file_path: {"size": int, "mtime": float}}
uploaded_files: Dict[str, Dict] = {}

# Observed (size, mtime) per file path so we only open a file once its size and
# mtime have been completely stationary across polls for MIN_FILE_AGE_SECONDS.
# Structure: {file_path: {"size": int, "mtime": float, "stable_since": float}}
file_observations: Dict[str, Dict[str, float]] = {}

# Setup logging
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)


class NoUsableToken(Exception):
    """Paperless rejected the token or the login, so repeating the upload is pointless."""


class HealthState:
    """Liveness and readiness state, shared between the worker and the HTTP thread.

    The worker calls beat() whenever it reaches a line of code. A wedged worker (a
    blocking read on a stale SMB handle, a deadlock) stops beating while the HTTP
    thread keeps answering, which is exactly the condition a liveness probe has to
    catch. Slow work is not a wedge, so every deliberate wait beats as well.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._last_beat_at = time.time()
        self._startup_complete = False
        self._last_auth_ok_at: Optional[float] = None
        self._uploads = 0
        self._upload_failures = 0
        self._validation_failures = 0

    def beat(self) -> None:
        with self._lock:
            self._last_beat_at = time.time()

    def startup_completed(self) -> None:
        with self._lock:
            self._startup_complete = True

    def auth_succeeded(self) -> None:
        with self._lock:
            self._last_auth_ok_at = time.time()

    def upload_recorded(self, *, success: bool) -> None:
        with self._lock:
            if success:
                self._uploads += 1
            else:
                self._upload_failures += 1

    def validation_failure_recorded(self) -> None:
        with self._lock:
            self._validation_failures += 1

    def snapshot(self) -> Dict:
        """Current state plus the derived verdicts, as one consistent reading."""
        with self._lock:
            now = time.time()
            beat_age = now - self._last_beat_at
            # While starting up we are deliberately retrying, which is alive but not
            # ready. Killing the pod here would only restart the same wait.
            alive = (not self._startup_complete) or beat_age <= HEALTH_STALE_AFTER_SECONDS
            ready = self._startup_complete and beat_age <= HEALTH_STALE_AFTER_SECONDS
            return {
                "alive": alive,
                "ready": ready,
                "startup_complete": self._startup_complete,
                "seconds_since_last_beat": round(beat_age, 1),
                "stale_after_seconds": HEALTH_STALE_AFTER_SECONDS,
                "uptime_seconds": round(now - self._started_at, 1),
                "last_auth_ok_age_seconds": (
                    round(now - self._last_auth_ok_at, 1) if self._last_auth_ok_at else None
                ),
                "uploads": self._uploads,
                "upload_failures": self._upload_failures,
                "validation_failures": self._validation_failures,
                "scan_folder": str(SCAN_FOLDER_PATH),
            }


health = HealthState()


def sleep_with_heartbeat(seconds: float) -> None:
    """Sleep in slices so a deliberate wait never looks like a wedge."""
    deadline = time.monotonic() + seconds
    while True:
        health.beat()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(HEARTBEAT_SLICE_SECONDS, remaining))


METRIC_PREFIX = 'paperless_scan_adapter'

# name -> (type, help, key in the health snapshot)
METRICS = (
    ('alive', 'gauge', 'Whether the worker is not wedged (1) or its heartbeat went stale (0).', 'alive'),
    ('ready', 'gauge', 'Whether startup finished and the worker heartbeat is fresh.', 'ready'),
    ('seconds_since_last_beat', 'gauge', 'Age of the worker heartbeat in seconds.', 'seconds_since_last_beat'),
    ('uptime_seconds', 'gauge', 'Seconds since the process started.', 'uptime_seconds'),
    ('uploads_total', 'counter', 'Documents successfully handed to Paperless.', 'uploads'),
    ('upload_failures_total', 'counter', 'Documents archived after the upload failed.', 'upload_failures'),
    ('validation_failures_total', 'counter', 'Files that failed PDF validation for good.', 'validation_failures'),
)


def render_metrics(state: Dict) -> str:
    """Render the health snapshot in the Prometheus text exposition format."""
    lines = []
    for name, kind, description, key in METRICS:
        full = f"{METRIC_PREFIX}_{name}"
        value = state[key]
        if isinstance(value, bool):
            value = int(value)
        lines.append(f"# HELP {full} {description}")
        lines.append(f"# TYPE {full} {kind}")
        lines.append(f"{full} {value}")
    return "\n".join(lines) + "\n"


class HealthHandler(BaseHTTPRequestHandler):
    """Serves /healthz (liveness), /readyz (readiness) and /metrics."""

    protocol_version = 'HTTP/1.1'

    def do_GET(self) -> None:  # noqa: N802 - name mandated by BaseHTTPRequestHandler
        path = self.path.split('?', 1)[0].rstrip('/') or '/'
        state = health.snapshot()

        if path in ('/healthz', '/'):
            self._respond(200 if state["alive"] else 503, state)
        elif path == '/readyz':
            self._respond(200 if state["ready"] else 503, state)
        elif path == '/metrics':
            self._respond_text(200, render_metrics(state))
        else:
            self._respond(404, {"error": "not found", "paths": ["/healthz", "/readyz", "/metrics"]})

    def _respond(self, status: int, payload: Dict) -> None:
        body = json.dumps(payload, indent=2).encode() + b"\n"
        self._write(status, 'application/json', body)

    def _respond_text(self, status: int, text: str) -> None:
        self._write(status, 'text/plain; version=0.0.4; charset=utf-8', text.encode())

    def _write(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        # The default implementation writes every request to stderr, which would
        # drown the application log once a probe runs every few seconds.
        logger.debug("health: %s", format % args)


def start_health_server() -> None:
    """Start the health endpoint in a daemon thread, before anything can block."""
    server = ThreadingHTTPServer(('0.0.0.0', HEALTH_PORT), HealthHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name='health', daemon=True)
    thread.start()
    logger.info(f"Health endpoint listening on :{HEALTH_PORT} (/healthz, /readyz)")


def load_retry_state() -> None:
    """Load the persisted retry state; an unusable file means starting empty."""
    try:
        loaded = json.loads(RETRY_STATE_PATH.read_text(encoding='utf-8'))
        entries = {
            str(key): {
                "retry_count": int(entry["retry_count"]),
                "next_retry_time": float(entry["next_retry_time"]),
                "size": int(entry["size"]),
                "mtime": float(entry["mtime"]),
            }
            for key, entry in loaded.items()
        }
    except FileNotFoundError:
        logger.info(f"No persisted retry state at {RETRY_STATE_PATH}, starting empty")
        return
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        logger.warning(f"Ignoring unusable retry state {RETRY_STATE_PATH}: {e!r}")
        return

    retry_state.clear()
    retry_state.update(entries)
    logger.info(f"Loaded retry state for {len(retry_state)} file(s) from {RETRY_STATE_PATH}")


def save_retry_state() -> None:
    """Write the retry state atomically if it changed since the last write.

    A failed write is logged and tried again on the next call. The adapter keeps
    working from memory, because losing a retry count is not worth stopping for.
    """
    global persisted_retry_state
    serialized = json.dumps(retry_state, indent=2, sort_keys=True)
    if serialized == persisted_retry_state:
        return

    temporary = RETRY_STATE_PATH.with_name(RETRY_STATE_PATH.name + '.tmp')
    try:
        with open(temporary, 'w', encoding='utf-8') as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, RETRY_STATE_PATH)
        persisted_retry_state = serialized
    except OSError as e:
        logger.warning(f"Could not persist retry state to {RETRY_STATE_PATH}: {e}")


def forget_retry_state_if_changed(file_key: str, st: os.stat_result) -> None:
    """Drop the retry state of a file that is no longer the one that was validated."""
    state = retry_state.get(file_key)
    if state and (state["size"], state["mtime"]) != (st.st_size, st.st_mtime):
        del retry_state[file_key]


def get_pdf_files(folder: Path) -> List[Path]:
    """Get all PDF files in the folder, sorted by name.

    Raises OSError when the folder cannot be listed. An empty result would read as "all
    files are gone" and erase their retry state. That rules out glob() on the folder,
    which reports a missing one as empty.
    """
    return sorted(path for path in folder.iterdir() if path.match('*.pdf'))


def is_pdf_valid(filepath: Path) -> bool:
    """Check whether the PDF file ends with an EOF marker.

    The PDF spec requires the final non-whitespace characters to be ``%%EOF``. Many
    scanners use Windows style ``\r\n`` endings or add trailing whitespace, so we
    trim trailing whitespace before checking for the marker.

    Raises OSError when the file cannot be read, which says nothing about its content
    and must not count as a failed validation: those end in the failed folder.
    """

    with open(filepath, 'rb') as f:
        f.seek(0, os.SEEK_END)
        file_size = f.tell()

        if file_size == 0:
            logger.debug(f"PDF invalid (empty file): {filepath.name}")
            return False

        chunk_size = min(1024, file_size)
        f.seek(-chunk_size, os.SEEK_END)
        tail = f.read()

    trimmed_tail = tail.rstrip(b"\x00\t\n\r \f")
    is_valid = trimmed_tail.endswith(b'%%EOF')

    if is_valid:
        logger.debug(f"PDF valid: {filepath.name}")
    else:
        logger.debug(f"PDF invalid (missing EOF): {filepath.name}")

    return is_valid


def retry_validation_with_backoff(filepath: Path) -> bool:
    """Retry validation with exponential backoff."""
    logger.info(f"Starting validation retry for: {filepath.name}")

    for attempt in range(VALIDATION_RETRY_COUNT):
        if is_pdf_valid(filepath):
            logger.info(f"PDF became valid after {attempt + 1} attempts: {filepath.name}")
            return True

        if attempt < VALIDATION_RETRY_COUNT - 1:
            wait_time = VALIDATION_RETRY_BASE_WAIT_SECONDS * (2 ** attempt)
            logger.info(f"Validation retry {attempt + 1}/{VALIDATION_RETRY_COUNT} failed, waiting {wait_time}s")
            sleep_with_heartbeat(wait_time)

    logger.warning(f"PDF validation failed after {VALIDATION_RETRY_COUNT} retries: {filepath.name}")
    return False


def authenticate_paperless() -> Optional[str]:
    """Authenticate with Paperless API and return token.

    Returns None when Paperless cannot answer right now, which is worth a retry. Raises
    NoUsableToken when it rejects user and password, which is not.
    """
    try:
        url = f"{PAPERLESS_API_URL}/api/token/"
        response = requests.post(
            url,
            json={
                "username": PAPERLESS_ADMIN_USER,
                "password": PAPERLESS_ADMIN_PASSWORD
            },
            headers={'Accept': PAPERLESS_ACCEPT_HEADER},
            timeout=10
        )

        if response.status_code == 200:
            token = response.json().get('token')
            logger.debug("Authentication successful")
            health.auth_succeeded()
            return token
        else:
            logger.error(f"Authentication failed: {response.status_code} - {response.text}")
            if response.status_code in (400, 401, 403):
                raise NoUsableToken()
            return None
    except NoUsableToken:
        raise
    except Exception as e:
        logger.error(f"Authentication error: {e}")
        return None


def paperless_token() -> Optional[str]:
    """The token to upload with, logging in only when there is none yet.

    Returns None and raises NoUsableToken like authenticate_paperless.
    """
    global cached_token
    if PAPERLESS_API_TOKEN:
        return PAPERLESS_API_TOKEN
    if cached_token is None:
        cached_token = authenticate_paperless()
    return cached_token


def log_static_token_rejected() -> None:
    logger.error(
        "PAPERLESS_API_TOKEN was rejected by Paperless (401): the token is invalid or revoked. "
        "Replace it in its Secret and restart the pod"
    )


def static_token_accepted() -> bool:
    """Check that Paperless is up and knows PAPERLESS_API_TOKEN.

    A 403 passes: the token is valid, and its user may be allowed to add documents only.
    """
    try:
        response = requests.get(
            f"{PAPERLESS_API_URL}/api/statistics/",
            headers={
                'Authorization': f'Token {PAPERLESS_API_TOKEN}',
                'Accept': PAPERLESS_ACCEPT_HEADER,
            },
            timeout=10
        )
    except requests.RequestException as e:
        logger.error(f"Cannot reach Paperless to check PAPERLESS_API_TOKEN: {e}")
        return False

    if response.status_code == 401:
        log_static_token_rejected()
        return False
    if response.status_code not in (200, 403):
        logger.error(f"Checking PAPERLESS_API_TOKEN failed: {response.status_code}")
        return False
    health.auth_succeeded()
    return True


def paperless_ready() -> bool:
    """Whether Paperless is reachable and accepts the configured credentials."""
    if PAPERLESS_API_TOKEN:
        return static_token_accepted()
    try:
        return paperless_token() is not None
    except NoUsableToken:
        return False


def upload_file_to_paperless(filepath: Path, token: str) -> bool:
    """Upload a single file to Paperless. Raises NoUsableToken on a 401."""
    try:
        url = f"{PAPERLESS_API_URL}/api/documents/post_document/"

        with open(filepath, 'rb') as f:
            files = {'document': (filepath.name, f, 'application/pdf')}
            headers = {
                'Authorization': f'Token {token}',
                'Accept': PAPERLESS_ACCEPT_HEADER,
            }

            response = requests.post(
                url,
                files=files,
                headers=headers,
                timeout=60
            )

        if response.status_code == 200:
            task_id = response.json() if isinstance(response.json(), str) else response.text
            logger.info(f"Upload successful: {filepath.name} (task_id: {task_id})")
            health.auth_succeeded()
            return True
        elif response.status_code == 401:
            raise NoUsableToken()
        else:
            logger.error(f"Upload failed: {response.status_code} - {response.text}")
            return False
    except NoUsableToken:
        raise
    except Exception as e:
        logger.error(f"Upload error for {filepath.name}: {e}")
        return False


def upload_with_fresh_login(filepath: Path) -> bool:
    """Upload once, logging in again and repeating the upload if the cached token expired.

    Returns False when another attempt may help, an unreachable Paperless included. Raises
    NoUsableToken when the credentials are rejected, which no waiting fixes.
    """
    global cached_token
    token = paperless_token()
    if not token:
        return False
    try:
        return upload_file_to_paperless(filepath, token)
    except NoUsableToken:
        if PAPERLESS_API_TOKEN:
            log_static_token_rejected()
            raise

    logger.info("Paperless rejected the cached token (401), logging in again")
    cached_token = None
    # Two uploads and a login in a row could outlast HEALTH_STALE_AFTER_SECONDS.
    health.beat()
    token = paperless_token()
    if not token:
        return False
    health.beat()
    try:
        return upload_file_to_paperless(filepath, token)
    except NoUsableToken:
        cached_token = None
        logger.error("Paperless rejected a token it has just issued (401)")
        return False


def upload_to_paperless_with_retry(filepath: Path) -> bool:
    """Upload file to Paperless with retry logic."""
    logger.info(f"Starting upload: {filepath.name}")

    # Try upload with exponential backoff
    for attempt in range(UPLOAD_RETRY_COUNT):
        try:
            if upload_with_fresh_login(filepath):
                return True
        except NoUsableToken:
            logger.error(f"No valid Paperless credentials, giving up on the upload: {filepath.name}")
            return False

        if attempt < UPLOAD_RETRY_COUNT - 1:
            wait_time = UPLOAD_RETRY_BASE_WAIT_SECONDS * (2 ** attempt)
            logger.info(f"Upload retry {attempt + 1}/{UPLOAD_RETRY_COUNT} failed, waiting {wait_time}s")
            sleep_with_heartbeat(wait_time)

    logger.error(f"Upload failed after {UPLOAD_RETRY_COUNT} retries: {filepath.name}")
    return False


def delete_file(filepath: Path) -> bool:
    """Delete a file."""
    try:
        filepath.unlink()
        logger.info(f"Deleted file: {filepath.name}")
        return True
    except Exception as e:
        logger.error(f"Error deleting file {filepath.name}: {e}")
        return False


def move_to_folder(filepath: Path, folder: Path) -> bool:
    """Move a file into a folder on the share, never replacing one that is already there.

    Returns False when the move failed and the file is where it was.
    """
    try:
        folder.mkdir(parents=True, exist_ok=True)

        destination = folder / filepath.name

        # If the name is already taken, add a timestamp, and a number if that is taken too
        timestamp = time.strftime('%Y%m%d_%H%M%S')
        attempt = 0
        while destination.exists():
            attempt += 1
            number = f"_{attempt}" if attempt > 1 else ""
            destination = folder / f"{filepath.stem}_{timestamp}{number}{filepath.suffix}"

        filepath.rename(destination)
        logger.info(f"Moved to {folder.name}: {filepath.name} -> {destination.name}")
        return True
    except Exception as e:
        logger.error(f"Error moving file to {folder}, {filepath.name}: {e}")
        return False


def retain_uploaded_file(filepath: Path, st: os.stat_result) -> bool:
    """Move an uploaded scan to the retention folder, where prune_processed_files ends it.

    st is the stat result of the content that was uploaded. When the move fails the file
    stays in the scan folder and is remembered as uploaded, so the next poll repeats the
    move and not the upload.
    """
    file_key = str(filepath)
    try:
        current = filepath.stat()
        if (current.st_size, current.st_mtime) != (st.st_size, st.st_mtime):
            # An upload can take minutes, and the scanner may reuse the name meanwhile.
            logger.warning(f"File changed while it was uploaded, treating it as a new scan: {filepath.name}")
            uploaded_files.pop(file_key, None)
            return False
        # The retention period starts now, or a scan that waited out a long Paperless outage
        # would be pruned right after its upload. Before the move, which keeps the mtime, so
        # that no file ever lies in the retention folder with its old age.
        os.utime(filepath)
        st = filepath.stat()
        moved = move_to_folder(filepath, PROCESSED_FOLDER_PATH)
    except OSError as e:
        logger.error(f"Cannot prepare {filepath.name} for the move to {PROCESSED_FOLDER_PATH}: {e}")
        moved = False

    if moved:
        uploaded_files.pop(file_key, None)
    else:
        uploaded_files[file_key] = {"size": st.st_size, "mtime": st.st_mtime}
    return moved


def prune_processed_files() -> None:
    """Delete the scans whose retention period is over.

    Touches PDFs directly in PROCESSED_FOLDER_PATH only. The archive and the failed folder
    hold scans that never reached Paperless, so nothing is ever deleted there.
    """
    cutoff = time.time() - PROCESSED_RETENTION_DAYS * 86400
    try:
        files = get_pdf_files(PROCESSED_FOLDER_PATH)
    except FileNotFoundError:
        return
    except OSError as e:
        logger.error(f"Cannot list {PROCESSED_FOLDER_PATH} for pruning: {e}")
        return

    for path in files:
        health.beat()
        try:
            expired = path.is_file() and path.stat().st_mtime < cutoff
        except OSError as e:
            logger.error(f"Cannot read the age of {path.name}: {e}")
            continue
        if expired:
            delete_file(path)


def configuration_errors() -> List[str]:
    """Settings under which the adapter would lose scans, upload them twice or leak the token."""
    errors = []
    # requests quotes an invalid header value in its exception, which would log the token.
    if not (PAPERLESS_API_TOKEN.isascii() and PAPERLESS_API_TOKEN.isprintable()) or ' ' in PAPERLESS_API_TOKEN:
        errors.append("PAPERLESS_API_TOKEN contains characters that no API token has")
    if PROCESSED_RETENTION_DAYS < 1:
        errors.append(f"PROCESSED_RETENTION_DAYS must be at least 1, not {PROCESSED_RETENTION_DAYS}")

    seen: Dict[str, str] = {}
    for name, path in (
        ('SCAN_FOLDER_PATH', SCAN_FOLDER_PATH),
        ('ARCHIVE_FOLDER_PATH', ARCHIVE_FOLDER_PATH),
        ('PROCESSED_FOLDER_PATH', PROCESSED_FOLDER_PATH),
        ('FAILED_FOLDER_PATH', FAILED_FOLDER_PATH),
    ):
        other = seen.setdefault(os.path.normpath(path), name)
        if other != name:
            errors.append(f"{name} and {other} are the same folder: {path}")
    return errors


def process_pdf_file(filepath: Path, st: os.stat_result) -> bool:
    """Process a single PDF file, st being its current stat result.

    Returns True if the file was handled and has left the scan folder. Raises OSError when the
    file cannot be read; its retry state is then unchanged.
    """
    file_key = str(filepath)
    current_time = time.time()

    uploaded = uploaded_files.get(file_key)
    if uploaded:
        if (uploaded["size"], uploaded["mtime"]) == (st.st_size, st.st_mtime):
            return retain_uploaded_file(filepath, st)
        del uploaded_files[file_key]

    if file_key in retry_state:
        state = retry_state[file_key]
        if current_time < state["next_retry_time"]:
            wait_remaining = int(state["next_retry_time"] - current_time)
            logger.debug(f"File in retry waiting period ({wait_remaining}s remaining): {filepath.name}")
            return False

        retry_count = state["retry_count"]
        exhausted = retry_count >= VALIDATION_RETRY_COUNT
        if not exhausted:
            logger.info(f"Attempting validation retry {retry_count + 1}/{VALIDATION_RETRY_COUNT} for: {filepath.name}")
        if is_pdf_valid(filepath):
            logger.info(f"File became valid after {retry_count + 1} attempts: {filepath.name}")
            del retry_state[file_key]
        elif exhausted:
            # Only after the check above: the count may come from before a restart, and
            # this process would otherwise give up on a file it never opened.
            logger.warning(
                f"File exceeded {VALIDATION_RETRY_COUNT} validation retries, "
                f"moving to the failed folder: {filepath.name}"
            )
            # Counted once per file, although a failed move brings it back here.
            if not state.get("failure_recorded"):
                health.validation_failure_recorded()
                state["failure_recorded"] = True
            if not move_to_folder(filepath, FAILED_FOLDER_PATH):
                return False
            del retry_state[file_key]
            return True
        else:
            wait_time = VALIDATION_RETRY_BASE_WAIT_SECONDS * (2 ** retry_count)
            state["retry_count"] = retry_count + 1
            state["next_retry_time"] = current_time + wait_time
            logger.info(
                f"File still invalid, will retry in {wait_time}s "
                f"(attempt {retry_count + 1}/{VALIDATION_RETRY_COUNT}): {filepath.name}"
            )
            return False
    else:
        logger.info(f"Processing: {filepath.name}")
        if not is_pdf_valid(filepath):
            wait_time = VALIDATION_RETRY_BASE_WAIT_SECONDS
            retry_state[file_key] = {
                "retry_count": 1,
                "next_retry_time": current_time + wait_time,
                "size": st.st_size,
                "mtime": st.st_mtime,
            }
            logger.info(
                f"File still invalid, will retry in {wait_time}s "
                f"(attempt 1/{VALIDATION_RETRY_COUNT}): {filepath.name}"
            )
            return False

    # Attempt upload
    if upload_to_paperless_with_retry(filepath):
        health.upload_recorded(success=True)
        return retain_uploaded_file(filepath, st)
    else:
        # Upload failed after retries, move to archive
        health.upload_recorded(success=False)
        logger.warning(f"Archiving file after upload failure: {filepath.name}")
        return move_to_folder(filepath, ARCHIVE_FOLDER_PATH)


def wait_until(condition, description: str) -> None:
    """Block until condition() is true, with capped exponential backoff.

    Used for startup dependencies that are expected to arrive on their own. The wait
    is unbounded on purpose: there is no useful number of attempts after which giving
    up beats keeping the pod alive and ready to work the moment the dependency shows.
    """
    attempt = 0
    while not condition():
        wait_time = min(
            STARTUP_RETRY_BASE_WAIT_SECONDS * (2 ** attempt),
            STARTUP_RETRY_MAX_WAIT_SECONDS,
        )
        logger.warning(
            f"Waiting for {description}, not available yet "
            f"(attempt {attempt + 1}, retrying in {wait_time}s)"
        )
        sleep_with_heartbeat(wait_time)
        attempt += 1

    if attempt:
        logger.info(f"{description} became available after {attempt + 1} attempts")
    else:
        logger.info(f"{description} available")


def main():
    """Main loop."""
    logger.info("=" * 60)
    logger.info("Paperless Scan Adapter Starting")
    logger.info("=" * 60)
    logger.info(f"Scan folder: {SCAN_FOLDER_PATH}")
    logger.info(f"Archive folder: {ARCHIVE_FOLDER_PATH}")
    logger.info(f"Processed folder: {PROCESSED_FOLDER_PATH} (kept for {PROCESSED_RETENTION_DAYS} days)")
    logger.info(f"Failed folder: {FAILED_FOLDER_PATH}")
    logger.info(f"Retry state file: {RETRY_STATE_PATH}")
    logger.info(f"Paperless API: {PAPERLESS_API_URL}")
    logger.info(f"Paperless login: {'static API token' if PAPERLESS_API_TOKEN else 'user and password'}")
    logger.info(f"Scan interval: {SCAN_INTERVAL_SECONDS}s")
    logger.info(f"Minimum file age before validation: {MIN_FILE_AGE_SECONDS}s")
    logger.info(f"Validation retries: {VALIDATION_RETRY_COUNT} (base wait: {VALIDATION_RETRY_BASE_WAIT_SECONDS}s)")
    logger.info(f"Upload retries: {UPLOAD_RETRY_COUNT} (base wait: {UPLOAD_RETRY_BASE_WAIT_SECONDS}s)")
    logger.info("=" * 60)

    # The health endpoint comes up before any check that can block or wait, so a
    # probe gets an answer while we are still waiting for our dependencies.
    start_health_server()

    # Missing credentials are a configuration error. No amount of retrying fixes it,
    # and neither does it fix the folder settings below, so these still exit.
    if not PAPERLESS_API_TOKEN and not PAPERLESS_ADMIN_PASSWORD:
        logger.error(
            "Neither PAPERLESS_API_TOKEN nor PAPERLESS_ADMIN_PASSWORD is set, "
            "this is a configuration error"
        )
        sys.exit(1)

    errors = configuration_errors()
    if errors:
        for error in errors:
            logger.error(f"Configuration error: {error}")
        sys.exit(1)

    # The mount and Paperless may simply not be up yet. Waiting for them is the job,
    # not a failure: exiting here would only hand the same wait back to Kubernetes,
    # inflate the restart counter and delay the start by the CrashLoopBackOff.
    wait_until(
        lambda: SCAN_FOLDER_PATH.exists(),
        description=f"scan folder {SCAN_FOLDER_PATH}",
    )
    wait_until(
        paperless_ready,
        description=f"Paperless at {PAPERLESS_API_URL}",
    )
    load_retry_state()
    logger.info("All dependencies reachable, entering processing loop")
    health.startup_completed()

    next_prune_at = time.monotonic()

    # Main processing loop
    while True:
        try:
            health.beat()
            if time.monotonic() >= next_prune_at:
                next_prune_at = time.monotonic() + PRUNE_INTERVAL_SECONDS
                prune_processed_files()

            try:
                pdf_files = get_pdf_files(SCAN_FOLDER_PATH)
            except OSError as e:
                logger.error(f"Error scanning folder {SCAN_FOLDER_PATH}: {e}")
                sleep_with_heartbeat(SCAN_INTERVAL_SECONDS)
                continue

            # Cleanup retry and observation state for files that no longer exist
            current_file_keys = {str(f) for f in pdf_files}
            for state_dict in (retry_state, file_observations, uploaded_files):
                keys_to_remove = [k for k in state_dict.keys() if k not in current_file_keys]
                for key in keys_to_remove:
                    del state_dict[key]
                    logger.debug(f"Removed state for deleted file: {key}")
            save_retry_state()

            if pdf_files:
                logger.info(f"Found {len(pdf_files)} PDF file(s) to process")

                # Process files sequentially
                for pdf_file in pdf_files:
                    # Check if file still exists (might have been deleted/moved)
                    if not pdf_file.exists():
                        continue

                    try:
                        st = pdf_file.stat()
                    except OSError:
                        continue

                    now = time.time()
                    file_key = str(pdf_file)

                    if st.st_size == 0:
                        file_observations[file_key] = {
                            "size": 0,
                            "mtime": st.st_mtime,
                            "stable_since": now,
                        }
                        logger.debug(f"Skipping {pdf_file.name}, file is still empty (0 bytes)")
                        continue

                    obs = file_observations.get(file_key)
                    if obs is None or obs["size"] != st.st_size or obs["mtime"] != st.st_mtime:
                        file_observations[file_key] = {
                            "size": st.st_size,
                            "mtime": st.st_mtime,
                            "stable_since": now,
                        }
                        # The first sighting after a restart lands here too, so the
                        # state goes only if the content really is different.
                        forget_retry_state_if_changed(file_key, st)
                        logger.debug(
                            f"Skipping {pdf_file.name}, size/mtime still changing "
                            f"(size={st.st_size}, waiting {MIN_FILE_AGE_SECONDS}s of stability)"
                        )
                        continue

                    stable_age = now - obs["stable_since"]
                    mtime_age = now - st.st_mtime
                    file_age = min(stable_age, mtime_age)
                    if file_age < MIN_FILE_AGE_SECONDS:
                        logger.debug(
                            f"Skipping {pdf_file.name}, only {file_age:.1f}s stable "
                            f"(minimum {MIN_FILE_AGE_SECONDS}s)"
                        )
                        continue

                    try:
                        process_pdf_file(pdf_file, st)
                    except OSError as e:
                        logger.error(f"Cannot read {pdf_file.name}, trying again on the next scan: {e}")
                        continue
                    # Per file, because the next one may spend minutes in upload retries.
                    save_retry_state()
            else:
                logger.debug("No PDF files found")

            # Wait before next scan
            logger.debug(f"Waiting {SCAN_INTERVAL_SECONDS}s until next scan...")
            sleep_with_heartbeat(SCAN_INTERVAL_SECONDS)

        except KeyboardInterrupt:
            logger.info("Received shutdown signal, exiting...")
            break
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {e}", exc_info=True)
            sleep_with_heartbeat(SCAN_INTERVAL_SECONDS)


if __name__ == '__main__':
    main()
