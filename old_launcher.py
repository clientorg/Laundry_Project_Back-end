import os
import sys
import time
import django
import logging
import logging.config
import platform
import threading
from datetime import date

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")

# ==================================================
# Debug flag
# --------------------------------------------------
#   launcher.exe run            -> normal: only important logs
#   launcher.exe run debug      -> debug : everything
#   launcher.exe debug          -> same as "run debug"
# runner.exe debug also sets LAUNCHER_DEBUG=1 for this process.
# ==================================================
ARGS = [a.lower().lstrip("-") for a in sys.argv[1:]]
DEBUG = "debug" in ARGS or os.environ.get("LAUNCHER_DEBUG") == "1"

log = logging.getLogger("launcher")


def dprint(*args, **kwargs):
    """print() that only shows in debug mode."""
    if DEBUG:
        print(*args, **kwargs)


# ==================================================
# Logging
# ==================================================
def setup_logging():
    """Send all logs to stdout. The runner captures stdout into
    logs/backend-console.log, so no separate file handler is needed.

    Normal mode: warnings/errors from Django & waitress, plus launcher milestones.
    Debug mode : everything (request details, queue info, SQL, per-request lines).
    """
    lib_level = "DEBUG" if DEBUG else "WARNING"

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "std": {
                    "format": "%(asctime)s %(levelname)s [%(name)s] %(message)s"
                },
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                    "formatter": "std",
                },
            },
            "root": {"handlers": ["console"], "level": "INFO" if DEBUG else "WARNING"},
            "loggers": {
                "launcher": {"level": "INFO"},  # start/stop milestones always shown
                "license": {"level": "INFO"},
                "django": {"level": "INFO" if DEBUG else "WARNING"},
                "django.request": {"level": lib_level},  # 4xx/5xx always, details in debug
                "django.security": {"level": lib_level},
                "waitress": {"level": lib_level},
                "waitress.queue": {"level": lib_level},  # warns when requests queue up
                "django.db.backends": {"level": "DEBUG" if DEBUG else "WARNING"},
            },
        }
    )

    if DEBUG:
        enable_sql_logging()


def enable_sql_logging():
    """Log every SQL query in debug mode without turning on settings.DEBUG.

    waitress runs requests in worker threads and each thread has its own DB
    connection, so force_debug_cursor is set whenever a connection is created.
    """
    from django.db.backends.signals import connection_created

    def _force_debug_cursor(sender, connection, **kwargs):
        connection.force_debug_cursor = True

    connection_created.connect(_force_debug_cursor)


# ==================================================
# Input helpers
# ==================================================
def safe_input(prompt):
    """Return None instead of crashing when there is no usable console."""
    try:
        return input(prompt).strip()
    except (OSError, EOFError):
        return None


def input_with_timeout(prompt, timeout=5, default=""):
    """Like input(), but returns `default` if nothing is typed within `timeout`
    seconds. Once the user starts typing the timer stops, so nobody gets cut off
    mid-entry. Returns None if there is no usable console."""
    print(prompt, end="", flush=True)

    try:
        if os.name == "nt":
            import msvcrt

            buf = ""
            deadline = time.time() + timeout
            typing = False

            while typing or time.time() < deadline:
                if msvcrt.kbhit():
                    typing = True
                    ch = msvcrt.getwch()

                    if ch in ("\r", "\n"):
                        print()
                        return buf.strip()
                    if ch == "\x03":  # Ctrl+C
                        raise KeyboardInterrupt
                    if ch in ("\x00", "\xe0"):  # arrow/function keys: skip 2nd code
                        msvcrt.getwch()
                    elif ch == "\b":
                        if buf:
                            buf = buf[:-1]
                            print("\b \b", end="", flush=True)
                    else:
                        buf += ch
                        print(ch, end="", flush=True)
                else:
                    time.sleep(0.05)

            print()
            return default

        import select

        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if ready:
            return sys.stdin.readline().strip()
        print()
        return default

    except (OSError, EOFError, ValueError):
        return None


def setup_django():
    django.setup()


# ==================================================
# Setup steps (check mode)
# ==================================================
def run_migrations():
    from django.core.management import call_command

    dprint("Checking migrations...")
    call_command("migrate", interactive=False, verbosity=0)


def load_countries():
    from django.core.management import call_command

    dprint("Loading countries...")
    call_command("load_countries", verbosity=0)


def check_license():
    from apps.licensing.models import AppliedLicense, apply_license_key

    license_obj = AppliedLicense.objects.filter(is_active=True).order_by("-id").first()

    if not license_obj:
        print("\nNo license found.")
        token = safe_input("Paste Activation Key: ")
        if not token:
            raise SystemExit(
                "No license and no console available to enter one. "
                "Run LaundryApp.exe from cmd, PowerShell or by double-clicking it."
            )
        apply_license_key(token)
        print("License activated.\n")
        return

    if license_obj.expires_on < date.today():
        print("\nLicense expired.")
        token = safe_input("Paste Renewal Key: ")
        if not token:
            raise SystemExit(
                "License expired and no console available to enter a key. "
                "Run LaundryApp.exe from cmd, PowerShell or by double-clicking it."
            )
        apply_license_key(token)
        print("License renewed.\n")
        return

    print("\nLicense valid.")
    print(f"Current expiry: {license_obj.expires_on}")

    # No input for 5 seconds -> continue automatically
    choice = input_with_timeout(
        "Choose option: [1] Continue  [2] Upgrade / Renew Plan  "
        "(auto-continues in 5s): ",
        timeout=5,
        default="1",
    )

    if choice == "2":
        token = safe_input("Paste Upgrade / Renewal Key: ")
        if token:
            apply_license_key(token)
            print("Plan updated successfully.\n")
            return

    print("Continuing startup...\n")


def periodic_license_check():
    import apps.licensing.state as license_state
    from apps.licensing.models import AppliedLicense

    while True:
        try:
            license_obj = (
                AppliedLicense.objects.filter(is_active=True).order_by("-id").first()
            )

            if not license_obj:
                license_state.LICENSE_VALID = False
            elif license_obj.expires_on < date.today():
                license_state.LICENSE_VALID = False
            else:
                license_state.LICENSE_VALID = True

        except Exception:
            logging.getLogger("license").exception("License check failed")
            license_state.LICENSE_VALID = False

        time.sleep(300)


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
        print("Superadmin created.")


def prepare():
    dprint(f"Running on {platform.system()}")

    setup_django()
    setup_logging()

    run_migrations()
    load_countries()
    create_superadmin()
    check_license()


# ==================================================
# Server (run mode)
# ==================================================
def run_server():
    setup_django()
    setup_logging()  # after django.setup() so it isn't overridden by settings.LOGGING

    from django.core.management import call_command
    from waitress import serve
    from core.wsgi import application

    if DEBUG:
        log.info("Debug mode ON: logging everything")
        log.info("Performing system checks...")
        call_command("check")  # prints "System check identified no issues (0 silenced)."
    else:
        call_command("check", verbosity=0)  # still fails loudly on real errors

    def logged_app(environ, start_response):
        start = time.time()
        status_holder = {}

        def _start_response(status, headers, exc_info=None):
            status_holder["status"] = status.split()[0]
            return start_response(status, headers, exc_info)

        try:
            return application(environ, _start_response)
        except Exception:
            log.exception(
                "Unhandled error on %s %s",
                environ.get("REQUEST_METHOD"),
                environ.get("PATH_INFO"),
            )
            raise
        finally:
            if DEBUG:  # one line per request only in debug mode
                ms = (time.time() - start) * 1000
                log.info(
                    '%s "%s %s" %s (%.0f ms)',
                    environ.get("REMOTE_ADDR", "-"),
                    environ.get("REQUEST_METHOD"),
                    environ.get("PATH_INFO", ""),
                    status_holder.get("status", "-"),
                    ms,
                )

    log.info("Starting backend on http://127.0.0.1:8000")

    threading.Thread(target=periodic_license_check, daemon=True).start()

    serve(logged_app, host="127.0.0.1", port=8000, threads=4, expose_tracebacks=True)


if __name__ == "__main__":
    modes = [a for a in ARGS if a in ("check", "run")]

    # "launcher.exe debug" alone means: run the server in debug mode
    mode = modes[0] if modes else ("run" if len(ARGS) == 0 or "debug" in ARGS else None)

    if mode == "check":
        prepare()

    elif mode == "run":
        run_server()

    else:
        print("Usage: launcher [check|run] [debug]")