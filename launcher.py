"""
SafiyoLaundry launcher: the one and only application executable.
Installed as <install>\\backend\\launcher.exe (PyInstaller --onefile --noconsole).

Supervises MariaDB, the Django backend (in-process, waitress) and nginx, shows
the loading window, handles activation/renewal, opens the browser, and shuts
everything down cleanly.

    launcher.exe            start the application
    launcher.exe debug      same, with DEBUG logging and tracebacks exposed
    launcher.exe activate   enter an activation/renewal key for a running app
    launcher.exe stop       ask a running instance to shut down (used by the installer)
"""
import ctypes
import logging
import msvcrt
import os
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
from ctypes import wintypes
from datetime import date
from pathlib import Path
from tkinter import messagebox, ttk

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")

# ============================================================
# CONFIGURATION
# ============================================================

APP_NAME = "SafiyoLaundry"

# launcher.exe lives in <install>\backend, everything else is one level up.
APP_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
ROOT = Path(os.environ.get("SAFIYOLAUNDRY_ROOT", APP_DIR.parent))

DATA = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / APP_NAME

DB_BIN = ROOT / "mariadb" / "bin"
DATADIR = DATA / "mysql-data"

NGINX = ROOT / "nginx" / "nginx.exe"
NGINX_TEMPLATE = ROOT / "nginx" / "conf" / "nginx.conf.template"
NGINX_MIME = ROOT / "nginx" / "conf" / "mime.types"
NGINX_PREFIX = DATA / "nginx"
FRONTEND_DIR = ROOT / "frontend"

DB_HOST = "127.0.0.1"
DB_PORT = 38421
API_PORT = 38423
WEB_PORT = 38424

APP_URL = f"http://127.0.0.1:{WEB_PORT}"

DB_USER = "root"
DB_PASSWORD = "lDTXbiQpKb8wNFf8"
DB_NAME = "laundry"

SUPERADMIN_DEFAULT_PASSWORD = "k4pgyciEZD5x4yf5"

NOWIN = subprocess.CREATE_NO_WINDOW

LOG_DIR = DATA / "logs"
LAUNCHER_LOG = LOG_DIR / "launcher.log"
DB_LOG = LOG_DIR / "mariadb.log"
NGINX_LOG = LOG_DIR / "nginx-launcher.log"

LOCK_FILE = DATA / "launcher.lock"
ACTIVATION_LOCK_FILE = DATA / "activation.lock"
READY_FILE = DATA / "launcher.ready"
STOP_FLAG = DATA / "stop.flag"
STOP_WAIT_SECONDS = 180

# Licensing: key files are looked up in these folders, in this order.
# The installer wizard drops them in DATA (writable by normal users).
ACTIVATION_FILE = "license.txt"  # used only when there is no license yet
RENEWAL_FILE = "renewal.txt"  # used only when the license has expired
KEY_DIRS = (DATA, APP_DIR)
LICENSE_RECHECK_SECONDS = 60

HEALTH_CHECK_EVERY = 10  # monitor ticks (3 s each) between health checks
HEALTH_MAX_FAILURES = 3

UI_BG = "#032E4E"
UI_FG = "#DCE8F0"

DEBUG = False
LOCK_HANDLE = None
ACTIVATION_LOCK_HANDLE = None
JOB_HANDLE = None
READY_ENABLED = False  # Enabled only after services start with a valid licence.
LICENSE_UI_QUEUE = None  # Tkinter messages are handled only by the UI thread.

STOP_EVENT = threading.Event()
_applied_tokens = set()  # Avoid re-applying a key that could not be renamed.
_failed_keys = {}  # File path -> (mtime_ns, attempted_at).
KEY_RETRY_SECONDS = 600
startup_notes = []  # (kind, text) dialogs shown once startup finishes; kind: info|warning

log = logging.getLogger("launcher")


class StartupCancelled(Exception):
    """Raised when activation is exited or shutdown is requested."""


def stop_requested():
    return STOP_FLAG.exists() or STOP_EVENT.is_set()



def check_cancelled():
    if stop_requested():
        raise StartupCancelled("Shutdown requested.")


# ============================================================
# LOGGING
# ============================================================


class TruncatingFileHandler(logging.FileHandler):
    """Single log file: when it exceeds max_bytes, erase it and start over."""

    def __init__(self, filename, max_bytes=2 * 1024 * 1024, encoding="utf-8"):
        super().__init__(filename, mode="a", encoding=encoding)
        self.max_bytes = max_bytes

    def emit(self, record):
        try:
            self.acquire()
            try:
                if self.stream is None:
                    self.stream = self._open()
                self.stream.flush()
                if self.stream.tell() >= self.max_bytes:
                    self.stream.seek(0)
                    self.stream.truncate()
            finally:
                self.release()
        except Exception:
            pass  # never let log housekeeping break the app
        super().emit(record)


class _StreamToLogger:
    """File-like object so print() / stderr output goes into the log."""

    def __init__(self, logger, level):
        self.logger = logger
        self.level = level

    def write(self, message):
        message = message.strip()
        if message:
            self.logger.log(self.level, message)

    def flush(self):
        pass

    def isatty(self):
        return False


def setup_logging(debug):
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    try:
        handler = TruncatingFileHandler(LAUNCHER_LOG)
    except Exception:
        import tempfile

        handler = TruncatingFileHandler(Path(tempfile.gettempdir()) / "launcher.log")

    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    # Normal mode: keep noisy libraries quiet. Debug mode: everything.
    if not debug:
        for noisy in ("waitress", "django.db.backends", "django.request"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    # Windowed exe: stdout/stderr are None. Send them to the log.
    sys.stdout = _StreamToLogger(logging.getLogger("stdout"), logging.INFO)
    sys.stderr = _StreamToLogger(logging.getLogger("stderr"), logging.ERROR)

    def _excepthook(exc_type, exc, tb):
        log.critical("Unhandled exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _excepthook


def open_log_file(path, max_bytes=2 * 1024 * 1024):
    """Open a child-process log, starting fresh if it has grown too large."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if path.exists() and path.stat().st_size > max_bytes else "a"
    return path.open(mode, encoding="utf-8")


# ============================================================
# SINGLE INSTANCE LOCK / STOP REQUEST
# ============================================================


def acquire_single_instance():
    global LOCK_HANDLE

    DATA.mkdir(parents=True, exist_ok=True)
    LOCK_HANDLE = LOCK_FILE.open("a+b")
    LOCK_HANDLE.seek(0, os.SEEK_END)

    if LOCK_HANDLE.tell() == 0:
        LOCK_HANDLE.write(b"\0")
        LOCK_HANDLE.flush()

    LOCK_HANDLE.seek(0)

    try:
        msvcrt.locking(LOCK_HANDLE.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        try:
            LOCK_HANDLE.close()
        except Exception:
            pass
        LOCK_HANDLE = None
        return False


def release_single_instance():
    global LOCK_HANDLE

    if LOCK_HANDLE:
        try:
            LOCK_HANDLE.seek(0)
            msvcrt.locking(LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            LOCK_HANDLE.close()
        except Exception:
            pass
        LOCK_HANDLE = None


def acquire_activation_lock():
    """Allow only one standalone activation/renewal window at a time."""
    global ACTIVATION_LOCK_HANDLE
    DATA.mkdir(parents=True, exist_ok=True)
    ACTIVATION_LOCK_HANDLE = ACTIVATION_LOCK_FILE.open("a+b")
    ACTIVATION_LOCK_HANDLE.seek(0, os.SEEK_END)
    if ACTIVATION_LOCK_HANDLE.tell() == 0:
        ACTIVATION_LOCK_HANDLE.write(b"\0")
        ACTIVATION_LOCK_HANDLE.flush()
    ACTIVATION_LOCK_HANDLE.seek(0)
    try:
        msvcrt.locking(ACTIVATION_LOCK_HANDLE.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        try:
            ACTIVATION_LOCK_HANDLE.close()
        except Exception:
            pass
        ACTIVATION_LOCK_HANDLE = None
        return False


def release_activation_lock():
    global ACTIVATION_LOCK_HANDLE
    if ACTIVATION_LOCK_HANDLE:
        try:
            ACTIVATION_LOCK_HANDLE.seek(0)
            msvcrt.locking(ACTIVATION_LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            ACTIVATION_LOCK_HANDLE.close()
        except Exception:
            pass
        ACTIVATION_LOCK_HANDLE = None


def request_stop(wait=STOP_WAIT_SECONDS):
    """Request graceful shutdown; return True only after the app releases its lock."""
    DATA.mkdir(parents=True, exist_ok=True)

    # A successful lock acquisition means no launcher instance is running.
    if acquire_single_instance():
        release_single_instance()
        STOP_FLAG.unlink(missing_ok=True)
        READY_FILE.unlink(missing_ok=True)
        log.info("SafiyoLaundry is not running; no shutdown was necessary.")
        return True

    STOP_FLAG.write_text("stop", encoding="utf-8")
    deadline = time.time() + wait
    while time.time() < deadline:
        if acquire_single_instance():
            release_single_instance()
            STOP_FLAG.unlink(missing_ok=True)
            log.info("SafiyoLaundry stopped successfully.")
            return True
        time.sleep(0.5)

    # Keep the flag in place so a long-running startup operation can observe it
    # at its next safe checkpoint. The installer must abort this attempt.
    log.error("SafiyoLaundry did not stop within %s seconds.", wait)
    return False


# ============================================================
# JOB OBJECT (children die with the launcher, no orphans)
# ============================================================


def kill_children_on_exit():
    """Put this process in a job that kills every child when the launcher exits."""
    global JOB_HANDLE

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class BASIC_LIMITS(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMITS),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())

        info = EXTENDED_LIMITS()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            raise ctypes.WinError(ctypes.get_last_error())

        JOB_HANDLE = job  # keep it open for the life of the process
        log.debug("Job object active: child processes will exit with the launcher.")
    except Exception as exc:
        log.warning("Could not create job object (%s); orphan protection is off.", exc)


# ============================================================
# PORT / HTTP CHECKS
# ============================================================


def port_open(port, host=DB_HOST):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            return sock.connect_ex((host, port)) == 0
    except OSError:
        return False


def http_available(url, timeout=2):
    request = urllib.request.Request(url, headers={"User-Agent": "SafiyoLaundry-Launcher"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500  # a 4xx still proves an HTTP server is running
    except Exception:
        return False


def wait_for(check, timeout, alive=None, description="service", cancelled=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cancelled and cancelled():
            return False
        if alive and not alive():
            log.error("%s exited unexpectedly.", description)
            return False
        if check():
            return True
        time.sleep(0.5)
    return False


def run_tool(cmd, timeout=None, check=True):
    """Run a helper exe without a window, capture output, log it on failure."""
    result = subprocess.run(
        [str(c) for c in cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=NOWIN,
    )
    output = (result.stdout or "").strip() + "\n" + (result.stderr or "").strip()
    if output.strip():
        log.debug("%s: %s", Path(str(cmd[0])).name, output.strip())
    if check and result.returncode != 0:
        raise RuntimeError(
            f"{Path(str(cmd[0])).name} failed (exit {result.returncode}): "
            f"{output.strip()[:500]}"
        )
    return result


def terminate_process(process, description, timeout=10):
    if not process or process.poll() is not None:
        return

    log.info("Stopping %s...", description)
    try:
        process.terminate()
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        log.warning("%s did not stop gracefully; killing it.", description)
        try:
            process.kill()
            process.wait(timeout=5)
        except Exception:
            pass
    except Exception as exc:
        log.error("Error stopping %s: %s", description, exc)


# ============================================================
# MARIADB
# ============================================================


def db_exe(*names):
    for name in names:
        path = DB_BIN / name
        if path.is_file():
            return str(path)
    raise FileNotFoundError(f"None of {names} found in {DB_BIN}")


def database_initialized():
    return (DATADIR / "mysql").is_dir()


def database_is_available():
    if not port_open(DB_PORT):
        return False
    try:
        run_tool(
            [
                db_exe("mariadb-admin.exe", "mysqladmin.exe"),
                f"-u{DB_USER}",
                f"--port={DB_PORT}",
                f"--password={DB_PASSWORD}",
                f"-h{DB_HOST}",
                "ping",
            ],
            timeout=5,
        )
        return True
    except Exception:
        return False


def database_belongs_to_app():
    """Return True only when the MariaDB server uses SafiyoLaundry data."""
    try:
        result = run_tool(
            [
                db_exe("mariadb.exe", "mysql.exe"),
                f"-u{DB_USER}",
                f"--password={DB_PASSWORD}",
                f"--port={DB_PORT}",
                f"-h{DB_HOST}",
                "--protocol=TCP",
                "--batch",
                "--skip-column-names",
                "-e",
                "SELECT @@datadir;",
            ],
            timeout=10,
            check=False,
        )
    except Exception as exc:
        log.warning("Could not verify MariaDB data-directory ownership (%s).", type(exc).__name__)
        return False

    if result.returncode != 0:
        return False

    rows = [row.strip() for row in (result.stdout or "").splitlines() if row.strip()]
    if not rows:
        return False

    def normalized(path):
        value = str(path).strip().strip('"')
        return os.path.normcase(os.path.normpath(value))

    return normalized(rows[-1]) == normalized(DATADIR.resolve())


def init_db(status_callback):
    status_callback("Preparing your workspace for first use...")
    DATADIR.mkdir(parents=True, exist_ok=True)
    run_tool(
        [
            db_exe("mariadb-install-db.exe", "mysql_install_db.exe"),
            f"--datadir={DATADIR}",
            f"--port={DB_PORT}",
            f"--password={DB_PASSWORD}",
        ]
    )
    log.info("MariaDB initialization completed.")


def start_db():
    log.info("Starting MariaDB...")
    handle = open_log_file(DB_LOG)
    process = subprocess.Popen(
        [
            db_exe("mariadbd.exe", "mysqld.exe"),
            f"--datadir={DATADIR}",
            f"--port={DB_PORT}",
            f"--bind-address={DB_HOST}",
            f"--log-error={DATA / 'mysql-error.log'}",
            "--skip-name-resolve",
            "--character-set-server=utf8mb4",
            "--collation-server=utf8mb4_unicode_ci",
            "--console",
        ],
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=NOWIN,
    )
    return process, handle


def create_database():
    log.info("Ensuring database '%s' exists...", DB_NAME)
    sql = (
        f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
    )
    run_tool(
        [
            db_exe("mariadb.exe", "mysql.exe"),
            f"-u{DB_USER}",
            f"--password={DB_PASSWORD}",
            f"--port={DB_PORT}",
            f"-h{DB_HOST}",
            "-e",
            sql,
        ]
    )
    log.info("Application database is ready.")


def stop_db():
    log.info("Stopping launcher-owned MariaDB...")
    try:
        run_tool(
            [
                db_exe("mariadb-admin.exe", "mysqladmin.exe"),
                f"-u{DB_USER}",
                f"--password={DB_PASSWORD}",
                f"--port={DB_PORT}",
                f"-h{DB_HOST}",
                "shutdown",
            ],
            timeout=15,
            check=False,
        )
    except Exception as exc:
        log.error("MariaDB shutdown command failed: %s", exc)


# ============================================================
# NGINX
# ============================================================


def prepare_nginx():
    log.info("Preparing Nginx...")
    conf_dir = NGINX_PREFIX / "conf"

    for directory in (
        conf_dir,
        NGINX_PREFIX / "logs",
        NGINX_PREFIX / "temp",
        NGINX_PREFIX / "temp" / "client_body",
        NGINX_PREFIX / "temp" / "proxy",
        NGINX_PREFIX / "temp" / "fastcgi",
        NGINX_PREFIX / "temp" / "uwsgi",
        NGINX_PREFIX / "temp" / "scgi",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    if not NGINX_MIME.exists():
        raise FileNotFoundError(f"Nginx MIME file not found: {NGINX_MIME}")
    shutil.copy2(NGINX_MIME, conf_dir / "mime.types")

    if not NGINX_TEMPLATE.exists():
        raise FileNotFoundError(f"Nginx template not found: {NGINX_TEMPLATE}")

    config_text = NGINX_TEMPLATE.read_text(encoding="utf-8")
    frontend_path = str(FRONTEND_DIR.resolve()).replace("\\", "/")
    config_text = config_text.replace("__ROOT__", frontend_path)

    config_path = conf_dir / "nginx.conf"
    config_path.write_text(config_text, encoding="utf-8")
    log.info("Nginx configuration generated: %s", config_path)
    return config_path


def nginx_cmd(*extra, conf=None):
    command = [str(NGINX), "-p", str(NGINX_PREFIX) + "\\"]
    if conf:
        command += ["-c", str(conf)]
    return command + list(extra)


def test_nginx(config_path):
    log.info("Testing Nginx configuration...")
    run_tool(nginx_cmd("-t", conf=config_path))


def start_nginx(config_path):
    log.info("Starting Nginx...")
    handle = open_log_file(NGINX_LOG)
    process = subprocess.Popen(
        nginx_cmd(conf=config_path),
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=subprocess.STDOUT,
        creationflags=NOWIN,
    )
    return process, handle


def stop_nginx(config_path):
    if not config_path:
        return
    log.info("Stopping launcher-owned Nginx...")
    try:
        run_tool(nginx_cmd("-s", "stop", conf=config_path), timeout=10, check=False)
    except Exception as exc:
        log.error("Nginx shutdown failed: %s", exc)


# ============================================================
# DJANGO BACKEND (runs inside this process)
# ============================================================


def backend_environment():
    return {
        "DB_NAME": DB_NAME,
        "DB_USER": DB_USER,
        "DB_PASSWORD": DB_PASSWORD,
        "DB_HOST": DB_HOST,
        "DB_PORT": str(DB_PORT),
        "APP_DATA_DIR": str(DATA),
        "APP_STATIC_DIR": str(APP_DIR / "staticfiles"),
    }


def run_migrations():
    from django.core.management import call_command

    log.info("Checking migrations...")
    call_command("migrate", interactive=False, verbosity=0)


def load_countries():
    from django.core.management import call_command

    log.info("Loading countries...")
    call_command("load_countries", verbosity=0)


# cspell: ignore superadmin
def create_superadmin():
    from django.contrib.auth import get_user_model

    User = get_user_model()

    if not User.objects.filter(username="superadmin").exists():
        User.objects.create_superuser(
            username="superadmin",
            email="superadmin@example.com",
            password=SUPERADMIN_DEFAULT_PASSWORD,
        )

        log.info("Superadmin created successfully.")
    else:
        log.info("Superadmin already exists.")

# ---- Licensing -------------------------------------------------------------


def license_status():
    """Returns ("missing" | "expired" | "valid", expires_on or None)."""
    from apps.licensing.models import AppliedLicense

    obj = AppliedLicense.objects.filter(is_active=True).order_by("-id").first()
    if not obj:
        return "missing", None
    if obj.expires_on < date.today():
        return "expired", obj.expires_on
    return "valid", obj.expires_on


def sync_ready_marker(state):
    """Advertise readiness only while the current licence is valid."""
    if not READY_ENABLED:
        return
    try:
        if state == "valid":
            READY_FILE.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
        else:
            READY_FILE.unlink(missing_ok=True)
    except OSError:
        log.exception("Could not update the application readiness marker.")



def notify_license_ui(state, expires=None):
    """Queue licensing changes for Tkinter; never update widgets from worker threads."""
    if not READY_ENABLED or LICENSE_UI_QUEUE is None:
        return
    if state == "valid":
        LICENSE_UI_QUEUE.put(("license_restored", None))
    else:
        LICENSE_UI_QUEUE.put(("license_required", (state, expires)))


def refresh_license_state():
    import apps.licensing.state as license_state

    state, expires = license_status()
    license_state.LICENSE_VALID = state == "valid"
    sync_ready_marker(state)
    notify_license_ui(state, expires)
    return state, expires


def _safe_license_error(exc):
    """Return a generic error; validator exceptions may contain submitted key data."""
    log.warning("License validation failed (%s).", type(exc).__name__)
    return "The activation key could not be validated. Check the key and try again."


def apply_key_text(token):
    """Apply a user-entered key and verify that a valid licence was persisted."""
    from apps.licensing.models import apply_license_key

    try:
        apply_license_key(token)
        state, _ = refresh_license_state()
    except Exception as exc:
        return False, _safe_license_error(exc)

    if state != "valid":
        log.warning("The licensing function returned without creating a valid licence.")
        return False, "The key was processed, but no valid licence was found."

    log.info("A user-entered licence key was successfully applied.")
    return True, None


def _apply_one(path: Path) -> bool:
    from apps.licensing.models import apply_license_key

    try:
        stat = path.stat()
        token = path.read_text(encoding="utf-8-sig").strip()
    except Exception as exc:
        log.warning("Could not read activation file %s (%s).", path.name, type(exc).__name__)
        return False

    if not token or token in _applied_tokens:
        return False

    previous = _failed_keys.get(str(path))
    if (
        previous
        and previous[0] == stat.st_mtime_ns
        and time.time() - previous[1] < KEY_RETRY_SECONDS
    ):
        return False

    def rejected(reason, note):
        first_for_this_file_version = previous is None or previous[0] != stat.st_mtime_ns
        _failed_keys[str(path)] = (stat.st_mtime_ns, time.time())
        log.warning("Activation key in %s was rejected (%s).", path.name, reason)
        if first_for_this_file_version and not READY_ENABLED:
            startup_notes.append(("warning", note))
        return False

    try:
        apply_license_key(token)
        state, _ = refresh_license_state()
    except Exception as exc:
        return rejected(
            type(exc).__name__,
            f"The key in {path.name} could not be validated. Please check the file and try again.",
        )

    if state != "valid":
        return rejected(
            f"state {state}",
            f"The key in {path.name} did not produce a valid licence.",
        )

    _failed_keys.pop(str(path), None)
    _applied_tokens.add(token)
    log.info("License key from %s was successfully applied.", path.name)

    try:
        suffix = date.today().strftime("%Y%m%d")
        used = path.with_name(f"{path.stem}_used_{suffix}.txt")
        if used.exists():
            used = path.with_name(
                f"{path.stem}_used_{suffix}_{time.strftime('%H%M%S')}.txt"
            )
        path.rename(used)
    except Exception as exc:
        log.warning("Could not archive activation file %s (%s).", path.name, type(exc).__name__)

    return True


def apply_key_file() -> bool:
    """
    Pick the key file from the license state:
      no license yet      -> license.txt  (first-time activation)
      license expired     -> renewal.txt  (renewal)
      license still valid -> look for nothing
    Never raises.
    """
    try:
        state, _ = license_status()
        if state == "valid":
            return False

        name = ACTIVATION_FILE if state == "missing" else RENEWAL_FILE
        for folder in KEY_DIRS:
            path = folder / name

            if path.is_file():
                if _apply_one(path):
                    return True

        return False
    except Exception:
        log.exception("Key file check failed")
    return False


def check_license():
    """Apply a supplied key file, then return authoritative persisted licence state."""
    apply_key_file()
    state, expires = refresh_license_state()

    if state == "missing":
        log.warning("No license found.")
    elif state == "expired":
        log.warning("License expired on %s.", expires)
    else:
        log.info("License valid. Expires on: %s", expires)
    return state, expires


def periodic_license_check():
    import apps.licensing.state as license_state
    from django.db import close_old_connections

    while not STOP_EVENT.is_set():
        try:
            close_old_connections()
            apply_key_file()  # Picks up activation/renewal files and manual renewals.
            refresh_license_state()
        except Exception:
            log.exception("Periodic licence check failed.")
            license_state.LICENSE_VALID = False
            sync_ready_marker("unknown")
            if READY_ENABLED and LICENSE_UI_QUEUE is not None:
                LICENSE_UI_QUEUE.put(("license_unavailable", None))
        finally:
            close_old_connections()

        STOP_EVENT.wait(LICENSE_RECHECK_SECONDS)


def prepare_backend(status_callback):
    """Prepare Django in order: migrations, countries, superadmin, then licence."""

    os.environ.update(backend_environment())

    status_callback("Initializing SafiyoLaundry...")
    django.setup()
    check_cancelled()

    status_callback("Applying application updates...")
    run_migrations()
    check_cancelled()

    status_callback("Preparing essential information...")
    load_countries()
    check_cancelled()

    status_callback("Preparing account access...")
    create_superadmin()  # Superadmin creation must precede all licence checks.
    check_cancelled()

    status_callback("Verifying your licence...")
    check_license()

    from django.db import connections

    connections.close_all()


def _serve(server):
    try:
        server.run()
    except Exception:
        log.exception("Backend server crashed")


def start_backend_server():
    """Start waitress in a thread. Returns (server, thread)."""
    from waitress import create_server
    from core.wsgi import application

    threading.Thread(
        target=periodic_license_check, name="license-check", daemon=True
    ).start()

    log.info("Starting backend on http://%s:%s", DB_HOST, API_PORT)
    server = create_server(
        application,
        host=DB_HOST,
        port=API_PORT,
        threads=4,
        expose_tracebacks=DEBUG,  # tracebacks only in debug mode
    )
    thread = threading.Thread(target=_serve, args=(server,), name="waitress", daemon=True)
    thread.start()
    return server, thread


# ============================================================
# ACTIVATION / RENEWAL UI
# ============================================================

LICENSE_TEXT = {
    "missing": (
        "Activate SafiyoLaundry",
        "No license is installed. Paste your activation key below.",
    ),
    "expired": (
        "Renew SafiyoLaundry license",
        "Your license expired on {expires}. Paste your renewal key below.",
    ),
    "valid": (
        "SafiyoLaundry license",
        "Your license is valid until {expires}. To renew early, paste a new key below.",
    ),
}


def center_window(win):
    win.update_idletasks()
    x = (win.winfo_screenwidth() - win.winfo_reqwidth()) // 2
    y = (win.winfo_screenheight() - win.winfo_reqheight()) // 2
    win.geometry(f"+{x}+{y}")


def build_license_form(win, state, expires, error, on_submit, on_exit, exit_label="Exit"):
    """Build the SafiyoLaundry activation form. Exiting cancels startup."""
    title, body = LICENSE_TEXT[state]
    win.title(title)
    win.resizable(False, False)
    win.configure(bg=UI_BG)

    frame = tk.Frame(win, bg=UI_BG, padx=24, pady=20)
    frame.pack(fill="both", expand=True)

    tk.Label(
        frame, text="SafiyoLaundry", font=("Segoe UI", 9, "bold"),
        fg="#A9D4D8", bg=UI_BG,
    ).pack(anchor="w", pady=(0, 5))
    tk.Label(
        frame, text=title, font=("Segoe UI", 16, "bold"),
        fg="white", bg=UI_BG,
    ).pack(anchor="w")
    tk.Label(
        frame, text=body.format(expires=expires or ""),
        font=("Segoe UI", 10), fg=UI_FG, bg=UI_BG,
        wraplength=440, justify="left",
    ).pack(anchor="w", pady=(7, 14))

    tk.Label(
        frame, text="Activation Key", font=("Segoe UI", 9, "bold"),
        fg=UI_FG, bg=UI_BG,
    ).pack(anchor="w", pady=(0, 5))

    key_var = tk.StringVar()
    entry = ttk.Entry(frame, textvariable=key_var, width=58, show="•")
    entry.pack(fill="x")
    entry.focus_set()

    show_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(
        frame, text="Show key", variable=show_var,
        command=lambda: entry.configure(show="" if show_var.get() else "•"),
    ).pack(anchor="w", pady=(5, 0))

    if error:
        tk.Label(
            frame, text=error, font=("Segoe UI", 9),
            fg="#FFB4A8", bg=UI_BG, wraplength=440, justify="left",
        ).pack(anchor="w", pady=(8, 0))

    status_label = tk.Label(
        frame, text="", font=("Segoe UI", 9), fg=UI_FG,
        bg=UI_BG, wraplength=440, justify="left",
    )
    status_label.pack(anchor="w", pady=(8, 0))

    buttons = tk.Frame(frame, bg=UI_BG)
    buttons.pack(anchor="e", pady=(16, 0))

    def submit():
        if str(activate_button.cget("state")) == "disabled":
            return
        token = "".join(key_var.get().split())
        if not token:
            messagebox.showwarning(APP_NAME, "Please enter your activation key.", parent=win)
            entry.focus_set()
            return
        activate_button.configure(state="disabled")
        status_label.configure(text="Validating activation key...", fg=UI_FG)
        on_submit(token)

    ttk.Button(buttons, text=exit_label, command=on_exit).pack(side="right", padx=(8, 0))
    activate_button = ttk.Button(buttons, text="Activate", command=submit)
    activate_button.pack(side="right")
    entry.bind("<Return>", lambda _event: submit())

    center_window(win)
    return {"button": activate_button, "status": status_label}


def run_activate_mode():
    """`launcher.exe activate`: open a separate activation/renewal window for a running app."""
    if not acquire_activation_lock():
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(APP_NAME, "An activation window is already open.", parent=root)
        root.destroy()
        return 1

    root = None
    try:
        root = tk.Tk()
        root.withdraw()

        # Do not activate a database unless the primary SafiyoLaundry launcher owns the lock.
        if acquire_single_instance():
            release_single_instance()
            messagebox.showerror(
                APP_NAME,
                f"{APP_NAME} is not running. Start it first, then open licence activation.",
                parent=root,
            )
            return 1

        if not database_is_available() or not port_open(API_PORT) or not http_available(APP_URL):
            messagebox.showerror(
                APP_NAME,
                f"{APP_NAME} is not fully running. Start the application before opening licence activation.",
                parent=root,
            )
            return 1

        os.environ.update(backend_environment())
        django.setup()
        from django.db import close_old_connections

        close_old_connections()
        state, expires = license_status()
        root.deiconify()

        result_queue = queue.Queue()
        controls = {}

        def submit(token):
            controls["status"].configure(text="Validating activation key...", fg=UI_FG)
            controls["button"].configure(state="disabled")

            def validate_in_background():
                try:
                    close_old_connections()
                    result_queue.put(apply_key_text(token))
                except Exception as exc:
                    log.warning("Standalone licence validation failed (%s).", type(exc).__name__)
                    result_queue.put((False, "The activation key could not be validated. Try again."))
                finally:
                    close_old_connections()

            threading.Thread(target=validate_in_background, name="licence-activation", daemon=True).start()

        controls.update(
            build_license_form(root, state, expires, None, submit, root.destroy, "Close")
        )
        root.protocol("WM_DELETE_WINDOW", root.destroy)

        def poll_activation_result():
            try:
                ok, error = result_queue.get_nowait()
            except queue.Empty:
                if root.winfo_exists():
                    root.after(100, poll_activation_result)
                return

            if ok:
                messagebox.showinfo(
                    APP_NAME,
                    "The licence was applied successfully. The running application will refresh its licence state automatically.",
                    parent=root,
                )
                root.destroy()
            else:
                controls["status"].configure(
                    text=error or "The activation key could not be validated.",
                    fg="#FFB4A8",
                )
                controls["button"].configure(state="normal")

        root.after(100, poll_activation_result)
        root.mainloop()
        return 0
    except Exception as exc:
        log.warning("Standalone activation could not be opened (%s).", type(exc).__name__)
        if root is not None:
            try:
                messagebox.showerror(
                    APP_NAME,
                    "Unable to open licence activation. Check that SafiyoLaundry is running and review the application log.",
                    parent=root,
                )
            except Exception:
                pass
        return 1
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
        release_activation_lock()


# ============================================================
# LOADING WINDOW
# ============================================================


class LoadingWindow:
    def __init__(self):
        self.root = tk.Tk()

        icon_path = APP_DIR / "assets" / "SafiyoLaundry.ico"

        if icon_path.is_file():
            try:
                self.root.iconbitmap(str(icon_path))
            except tk.TclError:
                log.warning("Could not load application icon.")

        self.messages = queue.Queue()
        self.runtime_license_win = None
        self.runtime_license_controls = None
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        self.root.configure(bg=UI_BG)

        width, height = 430, 190
        x = self.root.winfo_screenwidth() // 2 - width // 2
        y = self.root.winfo_screenheight() // 2 - height // 2
        self.root.geometry(f"{width}x{height}+{x}+{y}")

        tk.Label(
            self.root,
            text=APP_NAME,
            font=("Segoe UI", 22, "bold"),
            fg="white",
            bg=UI_BG,
        ).pack(pady=(20, 5))

        tk.Label(
            self.root,
            text="Smart Laundry Management System",
            font=("Segoe UI", 9),
            fg=UI_FG,
            bg=UI_BG,
        ).pack(pady=(0, 10))

        self.status_label = tk.Label(
            self.root,
            text="Starting application...",
            font=("Segoe UI", 10),
            fg=UI_FG,
            bg=UI_BG,
        )
        self.status_label.pack(pady=4)

        self.progress = ttk.Progressbar(self.root, mode="indeterminate", length=330)
        self.progress.pack(pady=8)
        self.progress.start(10)

        self.root.protocol("WM_DELETE_WINDOW", self.prevent_close)
        self.root.after(100, self.process_messages)

    def prevent_close(self):
        # Startup is intentionally not interrupted by accidental closing.
        pass

    def allow_close(self):
        # Once running, a system-initiated close (logoff/shutdown) ends the loop,
        # and main() then runs the normal cleanup.
        self.root.protocol("WM_DELETE_WINDOW", self.root.quit)

    def update_status(self, message):
        self.messages.put(("status", message))

    def ask_license(self, state, expires, error):
        """Wait for activation input while remaining responsive to installer stop requests."""
        reply = queue.Queue()
        self.messages.put(("activate", (state, expires, error, reply)))
        while not STOP_FLAG.exists():
            try:
                return reply.get(timeout=0.25)
            except queue.Empty:
                continue
        return None

    def show_license_dialog(self, state, expires, error, reply):
        win = tk.Toplevel(self.root)
        win.transient(self.root)

        def submit(token):
            reply.put(token)
            win.destroy()

        def exit_activation():
            reply.put(None)
            win.destroy()

        build_license_form(win, state, expires, error, submit, exit_activation, "Exit")
        win.protocol("WM_DELETE_WINDOW", exit_activation)
        win.grab_set()

    def show_runtime_license(self, state, expires=None):
        """Show a mandatory renewal dialog while the application is already running."""
        if self.runtime_license_win is not None:
            try:
                if self.runtime_license_win.winfo_exists():
                    self.runtime_license_win.lift()
                    return
            except tk.TclError:
                pass

        if state not in LICENSE_TEXT:
            state = "expired"

        win = tk.Toplevel(self.root)
        win.transient(self.root)
        self.runtime_license_win = win
        result_queue = queue.Queue()
        controls = {}

        def submit(token):
            def validate_in_background():
                from django.db import close_old_connections
                try:
                    close_old_connections()
                    result_queue.put(apply_key_text(token))
                except Exception as exc:
                    log.warning("Runtime licence validation failed (%s).", type(exc).__name__)
                    result_queue.put((False, "The activation key could not be validated. Please try again."))
                finally:
                    close_old_connections()

            threading.Thread(
                target=validate_in_background,
                name="safiyolaundry-runtime-activation",
                daemon=True,
            ).start()

        def exit_application():
            try:
                win.destroy()
            except tk.TclError:
                pass
            self.runtime_license_win = None
            self.runtime_license_controls = None
            self.root.quit()

        controls.update(
            build_license_form(
                win, state, expires, None, submit, exit_application, "Exit SafiyoLaundry"
            )
        )
        self.runtime_license_controls = controls
        win.protocol("WM_DELETE_WINDOW", exit_application)
        win.grab_set()

        def poll_result():
            try:
                ok, error = result_queue.get_nowait()
            except queue.Empty:
                if win.winfo_exists():
                    win.after(100, poll_result)
                return

            if ok:
                messagebox.showinfo(
                    APP_NAME,
                    "Your licence has been renewed successfully. You can continue using SafiyoLaundry.",
                    parent=win,
                )
                try:
                    win.destroy()
                except tk.TclError:
                    pass
                self.runtime_license_win = None
                self.runtime_license_controls = None
            else:
                controls["status"].configure(
                    text=error or "The activation key could not be validated. Please try again.",
                    fg="#FFB4A8",
                )
                controls["button"].configure(state="normal")
                win.after(100, poll_result)

        win.after(100, poll_result)


    def close_runtime_license(self):
        if self.runtime_license_win is not None:
            try:
                self.runtime_license_win.destroy()
            except tk.TclError:
                pass
        self.runtime_license_win = None
        self.runtime_license_controls = None


    def hide(self):
        try:
            self.progress.stop()
            self.root.withdraw()
        except Exception:
            pass

    def process_messages(self):
        try:
            while True:
                kind, message = self.messages.get_nowait()
                if kind == "status":
                    self.status_label.config(text=message)
                elif kind == "activate":
                    self.show_license_dialog(*message)
                elif kind == "hide":
                    self.hide()
                    self.allow_close()
                elif kind == "info":
                    messagebox.showinfo(APP_NAME, message)
                elif kind == "warning":
                    messagebox.showwarning(APP_NAME, message)
                elif kind == "license_required":
                    self.show_runtime_license(*message)
                elif kind == "license_restored":
                    self.close_runtime_license()
                elif kind == "license_unavailable":
                    messagebox.showerror(
                        APP_NAME,
                        "SafiyoLaundry could not verify its licence because the licensing database is unavailable. "
                        "Check the database connection. The application will close.",
                    )
                    self.root.quit()
                    return
                elif kind == "error":
                    self.progress.stop()
                    messagebox.showerror(
                        f"{APP_NAME} Startup Error", message, parent=self.root
                    )
                    self.root.quit()
                    return
                elif kind == "quit":
                    try:
                        self.root.destroy()
                    except Exception:
                        pass
                    return
                elif kind == "monitor":
                    self.root.after(3000, message)
        except queue.Empty:
            pass

        try:
            if self.root.winfo_exists():
                self.root.after(100, self.process_messages)
        except Exception:
            pass


# ============================================================
# APPLICATION CONTROLLER
# ============================================================


class Application:
    def __init__(self, loading):
        self.loading = loading

        self.db = None
        self.web = None
        self.server = None
        self.server_thread = None

        self.db_log_handle = None
        self.nginx_log_handle = None
        self.nginx_config = None

        # True only for services started by this launcher.
        self.owns_db = False
        self.owns_backend = False
        self.owns_nginx = False

        self.startup_complete = False
        self.cleaned = False
        self.shutdown_started = False
        self.exit_code = 0

        self.health_ticks = 0
        self.health_failures = {}
        self._cleanup_lock = threading.Lock()

    def status(self, message):
        self.loading.update_status(message)

    def check_cancelled(self):
        if STOP_FLAG.exists() or STOP_EVENT.is_set():
            raise StartupCancelled("Shutdown requested.")

    def ensure_license(self):
        """Require a valid licence; Exit or window-close cancels application startup."""
        error = None
        while True:
            self.check_cancelled()
            state, expires = license_status()
            if state == "valid":
                log.info("Licence verified before service startup; expires on %s.", expires)
                return

            self.status(
                "Activation required to continue..."
                if state == "missing"
                else "Licence renewal required to continue..."
            )
            token = self.loading.ask_license(state, expires, error)
            if token is None:
                raise StartupCancelled("Activation was cancelled by the user or installer.")

            self.check_cancelled()
            self.status("Verifying your activation...")
            ok, error = apply_key_text(token)
            if ok:
                state, expires = refresh_license_state()
                if state == "valid":
                    log.info("Licence activation completed successfully.")
                    return
                error = "The key was processed, but the licence is still not valid."


    def finish_startup(self):
        global READY_ENABLED
        self.check_cancelled()
        state, expires = refresh_license_state()
        if state != "valid":
            raise StartupCancelled("A valid licence is required before SafiyoLaundry can start.")
        self.startup_complete = True
        READY_ENABLED = True
        sync_ready_marker(state)
        self.status("Opening your workspace...")
        log.info("Licence valid through %s. Opening %s", expires, APP_URL)
        try:
            browser_opened = webbrowser.open(APP_URL)
        except Exception:
            browser_opened = False
            log.exception("Could not open the default browser.")

        if not browser_opened:
            log.warning(
                "SafiyoLaundry is running, but the browser could not be opened. "
                "Open %s manually.",
                APP_URL,
            )

        self.loading.messages.put(("hide", None))
        self.loading.messages.put(("monitor", self.monitor_processes))
        while startup_notes:
            self.loading.messages.put(startup_notes.pop(0))


    def startup(self):
        try:
            log.info("=" * 60)
            log.info("%s startup", APP_NAME)
            log.info("=" * 60)
            self.check_cancelled()

            self.status("Checking application components...")
            for path in (NGINX, NGINX_TEMPLATE, NGINX_MIME, DB_BIN):
                if not path.exists():
                    raise FileNotFoundError(f"Required file not found:\n{path}")
            if not FRONTEND_DIR.exists():
                raise FileNotFoundError(f"Frontend directory not found:\n{FRONTEND_DIR}")

            self.check_cancelled()
            self.status("Checking local services...")
            db_running = database_is_available()
            if not db_running and port_open(DB_PORT):
                raise RuntimeError(
                    f"Port {DB_PORT} is occupied, but the MariaDB health check failed."
                )

            # MariaDB is needed for Django migrations, superadmin creation and licensing.
            if not db_running:
                if not database_initialized():
                    self.check_cancelled()
                    init_db(self.status)
                self.check_cancelled()
                self.status("Starting essential services...")
                self.db, self.db_log_handle = start_db()
                self.owns_db = True
                if not wait_for(
                    lambda: database_is_available(),
                    60,
                    lambda: self.db.poll() is None,
                    "MariaDB",
                    cancelled=lambda: STOP_FLAG.exists(),
                ):
                    self.check_cancelled()
                    raise RuntimeError("MariaDB failed to start or did not pass its health check.")

                if not database_belongs_to_app():
                    raise RuntimeError(
                        f"SafiyoLaundry MariaDB is not using the expected data directory: {DATADIR}"
                    )

                log.info("SafiyoLaundry MariaDB is ready and its data directory is verified.")
            else:
                if not database_belongs_to_app():
                    raise RuntimeError(
                        f"A MariaDB server is already running on port {DB_PORT}, but it does not use "
                        f"the SafiyoLaundry data directory ({DATADIR}). Close that server and try again."
                    )
                log.info("Reusing the existing SafiyoLaundry MariaDB (data directory verified).")

            self.check_cancelled()
            self.status("Preparing your workspace...")
            create_database()

            # Required order: django.setup -> migrations -> countries -> superadmin -> licence check.
            self.check_cancelled()
            prepare_backend(self.status)

            self.check_cancelled()
            self.ensure_license()
            self.check_cancelled()

            # Waitress runs inside this launcher. Never adopt an unrelated listener on API_PORT.
            if port_open(API_PORT):
                raise RuntimeError(
                    f"Port {API_PORT} is already in use. Close the other application using this port and try again."
                )

            if http_available(APP_URL) or port_open(WEB_PORT):
                raise RuntimeError(
                    f"Port {WEB_PORT} is already in use. Close the existing web server and try again."
                )

            self.check_cancelled()
            self.status("Starting application services...")
            self.server, self.server_thread = start_backend_server()
            self.owns_backend = True
            if not wait_for(
                lambda: port_open(API_PORT),
                30,
                self.server_thread.is_alive,
                "Django backend",
                cancelled=lambda: STOP_FLAG.exists(),
            ):
                self.check_cancelled()
                raise RuntimeError("Django backend failed to start.")
            log.info("Backend is ready.")

            self.check_cancelled()
            self.status("Preparing your interface...")
            self.nginx_config = prepare_nginx()
            test_nginx(self.nginx_config)
            self.check_cancelled()

            self.status("Launching your workspace...")
            self.web, self.nginx_log_handle = start_nginx(self.nginx_config)
            self.owns_nginx = True
            if not wait_for(
                lambda: http_available(APP_URL),
                30,
                lambda: self.web.poll() is None,
                "Nginx",
                cancelled=lambda: STOP_FLAG.exists(),
            ):
                self.check_cancelled()
                raise RuntimeError("Frontend failed to start.")
            log.info("Frontend is ready.")

            self.check_cancelled()
            self.status("Finalizing startup...")
            self.finish_startup()

        except StartupCancelled:
            log.info("Startup cancelled; shutting down launcher-owned services.")
            self.cleanup()
            self.loading.messages.put(("quit", None))
        except Exception as exc:
            self.exit_code = 1
            log.exception("Startup failed (%s).", type(exc).__name__)
            self.cleanup()
            self.loading.messages.put(
                ("error", f"{exc}\n\nDetailed log:\n{LAUNCHER_LOG}")
            )


    def health_check(self):
        """Every few seconds-worth of ticks: a service that is alive but not
        answering for HEALTH_MAX_FAILURES checks in a row counts as failed."""
        checks = {}
        if self.owns_db:
            checks["MariaDB"] = database_is_available
        if self.owns_backend:
            checks["Backend"] = lambda: port_open(API_PORT)
        if self.owns_nginx:
            checks["Nginx"] = lambda: http_available(APP_URL)

        failed = []
        for name, check in checks.items():
            if check():
                self.health_failures[name] = 0
                continue
            count = self.health_failures.get(name, 0) + 1
            self.health_failures[name] = count
            log.warning("%s health check failed (%s/%s)", name, count, HEALTH_MAX_FAILURES)
            if count >= HEALTH_MAX_FAILURES:
                failed.append(name)
        return failed

    def monitor_processes(self):
        if self.shutdown_started:
            return

        if STOP_FLAG.exists():
            log.info("Stop requested (installer or `launcher.exe stop`).")
            self.cleanup()
            self.loading.root.quit()
            return

        failures = []
        if self.owns_db and self.db and self.db.poll() is not None:
            failures.append("MariaDB")
        if self.owns_backend and self.server_thread and not self.server_thread.is_alive():
            failures.append("Backend")
        if self.owns_nginx and self.web and self.web.poll() is not None:
            failures.append("Nginx")

        self.health_ticks += 1
        if not failures and self.health_ticks % HEALTH_CHECK_EVERY == 0:
            failures = self.health_check()

        if failures:
            self.exit_code = 1
            log.error("Unexpected service failure: %s", ", ".join(failures))
            self.cleanup()
            message = (
                f"The following {APP_NAME} service stopped unexpectedly:\n\n"
                + ", ".join(failures)
                + f"\n\nPlease restart {APP_NAME}.\n\nLog file:\n{LAUNCHER_LOG}"
            )
            try:
                messagebox.showerror(APP_NAME, message)
            except Exception:
                pass
            try:
                self.loading.root.quit()
            except Exception:
                pass
            return

        self.loading.root.after(3000, self.monitor_processes)

    def cleanup(self):
        global READY_ENABLED

        with self._cleanup_lock:
            if self.cleaned:
                return
            self.cleaned = True
            self.shutdown_started = True
            STOP_EVENT.set()
            READY_ENABLED = False
            READY_FILE.unlink(missing_ok=True)

        log.info("Cleaning up launcher-owned services...")

        if self.owns_nginx and self.nginx_config:
            stop_nginx(self.nginx_config)
            terminate_process(self.web, "Nginx launcher process", timeout=5)

        if self.owns_backend and self.server:
            log.info("Stopping Django backend...")
            try:
                self.server.close()
                if self.server_thread:
                    self.server_thread.join(timeout=10)
            except Exception as exc:
                log.error("Error stopping backend: %s", exc)

        if self.owns_db and self.db:
            stop_db()
            try:
                self.db.wait(timeout=20)
            except subprocess.TimeoutExpired:
                terminate_process(self.db, "MariaDB", timeout=5)

        for handle in (self.db_log_handle, self.nginx_log_handle):
            if handle:
                try:
                    handle.close()
                except Exception:
                    pass

        log.info("Cleanup completed.")


# ============================================================
# MAIN
# ============================================================


def main():
    global DEBUG, LICENSE_UI_QUEUE, READY_ENABLED

    args = [a.lower() for a in sys.argv[1:]]
    DEBUG = "debug" in args
    args = [a for a in args if a != "debug"]
    mode = args[0] if args else "run"

    DATA.mkdir(parents=True, exist_ok=True)
    setup_logging(DEBUG)

    if mode == "stop":
        return 0 if request_stop() else 1

    if mode == "activate":
        return run_activate_mode()

    if mode != "run":
        log.error("Usage: launcher.exe [run|activate|stop] [debug]")
        return 2

    if not acquire_single_instance():
        if READY_FILE.is_file():
            log.info(f"{APP_NAME} is already running. Opening %s.", APP_URL)

            try:
                browser_opened = webbrowser.open(APP_URL)
            except Exception:
                browser_opened = False
                log.exception("Could not open the browser.")

            # Check services after opening the website.
            services_ready = wait_for(
                lambda: port_open(API_PORT) and http_available(APP_URL),
                timeout=5,
                description="existing application",
            )

            if not services_ready:
                log.warning(
                    f"Existing {APP_NAME} instance is not responding correctly."
                )

            if not browser_opened:
                log.warning("Could not open the default browser automatically.")

            return 0

        log.info(
            f"{APP_NAME} is already starting, awaiting activation, or shutting down."
        )
        return 0
    
    STOP_EVENT.clear()
    READY_ENABLED = False
    READY_FILE.unlink(missing_ok=True)
    STOP_FLAG.unlink(missing_ok=True)
    kill_children_on_exit()

    loading = LoadingWindow()
    LICENSE_UI_QUEUE = loading.messages
    app = Application(loading)
    threading.Thread(target=app.startup, name="safiyolaundry-startup", daemon=True).start()

    try:
        loading.root.mainloop()
    finally:
        app.cleanup()
        READY_ENABLED = False
        LICENSE_UI_QUEUE = None
        READY_FILE.unlink(missing_ok=True)
        release_single_instance()

    return app.exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        log.exception("Launcher crashed")
        raise
