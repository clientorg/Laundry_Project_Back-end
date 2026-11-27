import os
import sys
import time
import django
import logging
import platform
import threading
from datetime import date
from pathlib import Path
 
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
 
# Key files looked up next to the exe
ACTIVATION_FILE = "license.txt"  # used only when there is no license yet
RENEWAL_FILE = "renewal.txt"  # used only when the license has expired
 
_applied_tokens = set()  # avoids re-applying a key that couldn't be renamed
 
log = logging.getLogger("launcher")
 
 
def get_app_dir() -> Path:
    """Folder containing the exe (PyInstaller) or this script (dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent
 
 
# ---------------------------------------------------------------------------
# Logging (silent app: everything goes to launcher.txt next to the exe)
# ---------------------------------------------------------------------------
 
 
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
 
 
def setup_logging(debug: bool = False):
    level = logging.DEBUG if debug else logging.INFO
 
    # Fall back to temp dir if the exe folder is read-only
    log_path = get_app_dir() / "launcher.txt"
    try:
        handler = TruncatingFileHandler(log_path)
    except Exception:
        import tempfile
 
        log_path = Path(tempfile.gettempdir()) / "launcher.txt"
        handler = TruncatingFileHandler(log_path)
 
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
 
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
 
    # Normal mode: keep noisy libraries quiet. Debug mode: everything.
    if not debug:
        for noisy in ("waitress", "django.db.backends", "django.request"):
            logging.getLogger(noisy).setLevel(logging.WARNING)
 
    # No console: stdout/stderr are None in a windowed exe.
    # Send them to the log so nothing crashes or gets lost.
    sys.stdout = _StreamToLogger(logging.getLogger("stdout"), logging.INFO)
    sys.stderr = _StreamToLogger(logging.getLogger("stderr"), logging.ERROR)
 
    def _excepthook(exc_type, exc, tb):
        log.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
 
    sys.excepthook = _excepthook
 
 
# ---------------------------------------------------------------------------
# Django setup
# ---------------------------------------------------------------------------
 
 
def setup_django():
    django.setup()
 
 
def run_migrations():
    from django.core.management import call_command
 
    log.info("Checking migrations...")
    call_command("migrate", interactive=False, verbosity=0)
 
 
def load_countries():
    from django.core.management import call_command
 
    log.info("Loading countries...")
    call_command("load_countries", verbosity=0)
 
 
# ---------------------------------------------------------------------------
# Licensing (key file next to the exe; no prompts)
# ---------------------------------------------------------------------------
 
 
def _apply_one(path: Path) -> bool:
    from apps.licensing.models import apply_license_key
 
    try:
        token = path.read_text(encoding="utf-8-sig").strip()
    except Exception as e:
        log.error("Could not read %s: %s", path.name, e)
        return False
 
    if not token or token in _applied_tokens:
        return False
 
    _applied_tokens.add(token)  # don't retry the same key every cycle
 
    try:
        apply_license_key(token)
    except Exception as e:
        log.error("License key in %s was rejected: %s", path.name, e)
        return False
 
    log.info("License key from %s applied.", path.name)
 
    # Rename so the same key isn't re-applied on every start
    try:
        used = path.with_name(f"{path.stem}_used_{date.today():%Y%m%d}.txt")
        if used.exists():
            used.unlink()
        path.rename(used)
    except Exception as e:
        log.debug("Could not rename key file: %s", e)
 
    return True
 
 
def apply_key_file() -> bool:
    """
    Decide which key file to look for based on the license state:
      - no license yet      -> license.txt  (first-time activation)
      - license expired     -> renewal.txt  (renewal)
      - license still valid -> look for nothing
    Never raises.
    """
    try:
        from apps.licensing.models import AppliedLicense
 
        license_obj = (
            AppliedLicense.objects.filter(is_active=True).order_by("-id").first()
        )
 
        if not license_obj:
            name = ACTIVATION_FILE
        elif license_obj.expires_on < date.today():
            name = RENEWAL_FILE
        else:
            return False
 
        path = get_app_dir() / name
        if path.is_file():
            return _apply_one(path)
    except Exception:
        log.exception("Key file check failed")
    return False
 
 
def check_license():
    from apps.licensing.models import AppliedLicense
 
    apply_key_file()
 
    license_obj = AppliedLicense.objects.filter(is_active=True).order_by("-id").first()
 
    if not license_obj:
        log.warning("No license found. Place license.txt (activation) next to the exe.")
    elif license_obj.expires_on < date.today():
        log.warning(
            "License expired on %s. Place renewal.txt next to the exe.",
            license_obj.expires_on,
        )
    else:
        log.info("License valid. Expires on: %s", license_obj.expires_on)
 
 
def periodic_license_check():
    import apps.licensing.state as license_state
    from apps.licensing.models import AppliedLicense
    from django.db import close_old_connections
 
    while True:
        try:
            close_old_connections()
 
            # Picks up renewal keys dropped in while the app is running
            apply_key_file()
 
            license_obj = (
                AppliedLicense.objects.filter(is_active=True).order_by("-id").first()
            )
            license_state.LICENSE_VALID = bool(
                license_obj and license_obj.expires_on >= date.today()
            )
        except Exception:
            log.exception("Periodic license check failed")
            license_state.LICENSE_VALID = False
 
        time.sleep(300)
 
 
# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------
 
 
# cspell: ignore superadmin
def create_superadmin():
    from django.contrib.auth import get_user_model
 
    User = get_user_model()
 
    if not User.objects.filter(username="superadmin").exists():
        User.objects.create_superuser(
            username="superadmin",
            email="superadmin@example.com",
            password="Superadmin@123",
        )
        log.info("Superadmin created.")
 
 
def prepare():
    log.info("Running on %s", platform.system())
 
    setup_django()
    run_migrations()
    load_countries()
    create_superadmin()
    check_license()
 
 
def run_server(debug: bool = False):
    setup_django()
 
    from waitress import serve
    from core.wsgi import application
 
    # Apply any key file before serving, in case "check" wasn't run first
    try:
        apply_key_file()
    except Exception:
        log.exception("License key check failed")
 
    log.info("Starting backend on http://127.0.0.1:8000")
 
    threading.Thread(target=periodic_license_check, daemon=True).start()
 
    serve(
        application,
        host="127.0.0.1",
        port=8000,
        threads=4,
        expose_tracebacks=debug,  # tracebacks only in debug mode
    )
 
 
if __name__ == "__main__":
    args = [a.lower() for a in sys.argv[1:]]
    debug = "debug" in args
    args = [a for a in args if a != "debug"]
    mode = args[0] if args else "run"
 
    setup_logging(debug)
 
    try:
        if mode == "check":
            prepare()
        elif mode == "run":
            run_server(debug)
        else:
            log.error("Usage: launcher [check|run] [debug]")
    except Exception:
        log.exception("Launcher crashed")
        raise
 