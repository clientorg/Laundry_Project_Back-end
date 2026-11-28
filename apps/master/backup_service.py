"""MariaDB backup and restore service for SafiyoLaundry.

Packaged layout:
    <install-root>/backend/launcher.exe
    <install-root>/mariadb/bin/mariadb.exe
    <install-root>/mariadb/bin/mariadb-dump.exe
    %PROGRAMDATA%/SafiyoLaundry/backups/

The public method names and response shapes are kept compatible with the
original DatabaseBackupService implementation.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterator

from django.conf import settings


class DatabaseBackupService:
    """Create, list, restore, and delete SafiyoLaundry database backups."""

    APP_NAME = "SafiyoLaundry"
    BACKUP_TIMEOUT_SECONDS = 30 * 60

    @classmethod
    def is_frozen(cls) -> bool:
        return bool(getattr(sys, "frozen", False))

    @classmethod
    def get_app_dir(cls) -> Path:
        """Return the directory containing launcher.exe in packaged mode."""
        if cls.is_frozen():
            return Path(sys.executable).resolve().parent
        return Path(settings.BASE_DIR).resolve()

    @classmethod
    def get_install_root(cls) -> Path:
        """Return the directory containing backend/, mariadb/, nginx/, etc."""
        configured_root = os.environ.get("SAFIYOLAUNDRY_ROOT") or getattr(
            settings, "SAFIYOLAUNDRY_ROOT", None
        )
        if configured_root:
            return Path(configured_root).expanduser().resolve()

        if cls.is_frozen():
            # launcher.exe is installed in <install-root>/backend/.
            return cls.get_app_dir().parent

        base_dir = Path(settings.BASE_DIR).resolve()
        # Support both a BASE_DIR that is the install root and one that is
        # the backend project directory. Prefer the root containing MariaDB.
        for candidate in (base_dir, base_dir.parent):
            if (candidate / "mariadb" / "bin").is_dir():
                return candidate
        # Standard source layout: <repo>/backend/manage.py, <repo>/mariadb/.
        return base_dir.parent

    @classmethod
    def get_db_bin(cls) -> Path:
        return cls.get_install_root() / "mariadb" / "bin"

    @classmethod
    def get_backup_dir(cls) -> Path:
        """Use ProgramData in packaged mode, never Program Files."""
        configured_dir = os.environ.get("SAFIYOLAUNDRY_BACKUP_DIR") or getattr(
            settings, "DB_BACKUP_DIR", None
        )
        if configured_dir:
            return Path(configured_dir).expanduser().resolve()

        if cls.is_frozen():
            program_data = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
            return program_data / cls.APP_NAME / "backups"

        # Keep development backups inside the Django project unless overridden.
        return Path(settings.BASE_DIR).resolve() / "backups"

    @classmethod
    def get_mysql(cls) -> Path:
        return cls.get_db_bin() / "mariadb.exe"

    @classmethod
    def get_mysql_dump(cls) -> Path:
        return cls.get_db_bin() / "mariadb-dump.exe"

    @classmethod
    def get_database_config(cls) -> dict[str, str]:
        """Read backup overrides, falling back to Django's default DB config."""
        django_db = getattr(settings, "DATABASES", {}).get("default", {})
        return {
            "host": str(
                getattr(settings, "DB_BACKUP_HOST", None)
                or django_db.get("HOST")
                or "127.0.0.1"
            ),
            "port": str(
                getattr(settings, "DB_BACKUP_PORT", None)
                or django_db.get("PORT")
                or 3307
            ),
            "name": str(
                getattr(settings, "DB_BACKUP_NAME", None)
                or django_db.get("NAME")
                or "laundry"
            ),
            "user": str(
                getattr(settings, "DB_BACKUP_USER", None)
                or django_db.get("USER")
                or "root"
            ),
            "password": str(
                (
                    getattr(settings, "DB_BACKUP_PASSWORD", None)
                    if getattr(settings, "DB_BACKUP_PASSWORD", None) is not None
                    else django_db.get("PASSWORD", "")
                )
                or ""
            ),
        }

    @classmethod
    def ensure_backup_directory(cls) -> Path:
        backup_dir = cls.get_backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True)
        return backup_dir

    @staticmethod
    def _quote_option_value(value: str) -> str:
        """Quote a MariaDB option-file value and reject multiline values."""
        if any(char in value for char in ("\x00", "\r", "\n")):
            raise ValueError("Database configuration contains an invalid control character.")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    @classmethod
    @contextmanager
    def _client_options_file(cls, config: dict[str, str]) -> Iterator[Path]:
        """Write credentials to a short-lived user-temp option file.

        This avoids exposing a non-empty database password in process command
        lines. The file is created in the current user's temp directory and is
        removed immediately after the MariaDB client exits.
        """
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".cnf",
                prefix="safiyolaundry-db-",
                delete=False,
                newline="\n",
            ) as option_file:
                temp_path = Path(option_file.name)
                option_file.write("[client]\n")
                option_file.write(f"host={cls._quote_option_value(config['host'])}\n")
                option_file.write(f"port={cls._quote_option_value(config['port'])}\n")
                option_file.write(f"user={cls._quote_option_value(config['user'])}\n")
                if config["password"]:
                    option_file.write(
                        f"password={cls._quote_option_value(config['password'])}\n"
                    )

            # On POSIX development systems, make the temporary credential file
            # owner-only. On Windows, the file inherits the current user's TEMP
            # directory ACL; do not place this file in shared ProgramData.
            if os.name != "nt":
                os.chmod(temp_path, 0o600)

            yield temp_path
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    @classmethod
    def _run_client(
        cls,
        executable: Path,
        args: list[str],
        config: dict[str, str],
        *,
        timeout: int | None = None,
        **run_kwargs,
    ) -> subprocess.CompletedProcess:
        if not executable.is_file():
            raise RuntimeError(f"MariaDB executable not found: {executable}")

        with cls._client_options_file(config) as option_file:
            # MariaDB requires --defaults-extra-file to appear before other
            # client options.
            command = [str(executable), f"--defaults-extra-file={option_file}", *args]
            return subprocess.run(
                command,
                text=False,
                timeout=timeout or cls.BACKUP_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **run_kwargs,
            )

    @classmethod
    def check_database(cls) -> bool:
        config = cls.get_database_config()
        result = cls._run_client(
            cls.get_mysql(),
            [
                "--protocol=TCP",
                "--batch",
                "--skip-column-names",
                "--execute=SELECT 1;",
                config["name"],
            ],
            config,
            timeout=15,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        if result.returncode != 0:
            error = (result.stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(error or "Database connection failed.")
        return True

    @classmethod
    def create_backup(cls) -> dict:
        config = cls.get_database_config()
        cls.check_database()

        mysql_dump = cls.get_mysql_dump()
        if not mysql_dump.is_file():
            raise RuntimeError(f"MariaDB dump executable not found: {mysql_dump}")

        backup_dir = cls.ensure_backup_directory()
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        base_name = f"{config['name']}_{timestamp}"
        sql_temp = backup_dir / f".{base_name}.sql.tmp"
        zip_temp = backup_dir / f".{base_name}.zip.tmp"
        zip_file = backup_dir / f"{base_name}.zip"

        command_args = [
            "--protocol=TCP",
            "--single-transaction",
            "--quick",
            "--routines",
            "--events",
            "--triggers",
            "--hex-blob",
            "--add-drop-table",
            "--default-character-set=utf8mb4",
            config["name"],
        ]

        try:
            with sql_temp.open("wb") as sql_output:
                result = cls._run_client(
                    mysql_dump,
                    command_args,
                    config,
                    stdout=sql_output,
                    stderr=subprocess.PIPE,
                )

            if result.returncode != 0:
                error = (result.stderr or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(error or "MariaDB database backup failed.")

            if not sql_temp.is_file() or sql_temp.stat().st_size == 0:
                raise RuntimeError("MariaDB produced an empty backup.")

            with zipfile.ZipFile(
                zip_temp,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
                allowZip64=True,
            ) as archive:
                archive.write(sql_temp, arcname=f"{base_name}.sql")

            # Publish only a complete archive; clients never see a partial ZIP.
            os.replace(zip_temp, zip_file)
            sql_temp.unlink(missing_ok=True)
            return cls.get_backup_details(zip_file)

        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Database backup timed out.") from exc
        except Exception:
            sql_temp.unlink(missing_ok=True)
            zip_temp.unlink(missing_ok=True)
            zip_file.unlink(missing_ok=True)
            raise

    @classmethod
    def list_backups(cls) -> list[dict]:
        backup_dir = cls.ensure_backup_directory()
        backups: list[dict] = []

        for file in backup_dir.iterdir():
            if file.is_symlink() or not file.is_file():
                continue
            if file.suffix.lower() not in {".zip", ".sql"}:
                continue
            backups.append(cls.get_backup_details(file))

        backups.sort(
            key=lambda item: (backup_dir / item["name"]).stat().st_mtime,
            reverse=True,
        )
        return backups

    @classmethod
    def get_backup_file(cls, filename: str) -> Path:
        if not isinstance(filename, str) or not filename:
            raise ValueError("Invalid backup filename.")
        if "\x00" in filename or "/" in filename or "\\" in filename:
            raise ValueError("Only a backup filename is allowed; paths are not accepted.")
        if filename in {".", ".."} or Path(filename).name != filename:
            raise ValueError("Invalid backup filename.")

        backup_dir = cls.ensure_backup_directory().resolve()
        backup_file = backup_dir / filename

        if backup_file.is_symlink():
            raise ValueError("Symbolic-link backups are not allowed.")
        if not backup_file.exists():
            raise FileNotFoundError(f"Backup not found: {filename}")
        if not backup_file.is_file() or backup_file.resolve().parent != backup_dir:
            raise ValueError("Invalid backup file location.")
        if backup_file.suffix.lower() not in {".zip", ".sql"}:
            raise ValueError("Invalid backup file type.")
        return backup_file

    @classmethod
    def restore_backup(cls, filename: str) -> bool:
        config = cls.get_database_config()
        cls.check_database()

        backup_file = cls.get_backup_file(filename)
        mysql = cls.get_mysql()
        temp_sql: Path | None = None

        try:
            if backup_file.suffix.lower() == ".zip":
                with zipfile.ZipFile(backup_file, "r") as archive:
                    bad_member = archive.testzip()
                    if bad_member is not None:
                        raise RuntimeError(f"Backup archive is corrupted: {bad_member}")

                    sql_members = [
                        item
                        for item in archive.infolist()
                        if not item.is_dir() and item.filename.lower().endswith(".sql")
                    ]
                    if len(sql_members) != 1:
                        raise RuntimeError(
                            "Backup ZIP must contain exactly one SQL backup file."
                        )

                    member = sql_members[0]
                    member_path = PurePosixPath(member.filename)
                    if (
                        member_path.is_absolute()
                        or ".." in member_path.parts
                        or "\\" in member.filename
                        or not member_path.name
                    ):
                        raise RuntimeError("Invalid SQL file path in backup archive.")
                    if member.file_size <= 0:
                        raise RuntimeError("The SQL backup inside the ZIP is empty.")

                    # Stream the one validated SQL member to a random temp file;
                    # do not extract archive-controlled paths to the filesystem.
                    with tempfile.NamedTemporaryFile(
                        mode="wb",
                        prefix="safiyolaundry-restore-",
                        suffix=".sql",
                        delete=False,
                    ) as output:
                        temp_sql = Path(output.name)
                        with archive.open(member, "r") as source:
                            shutil.copyfileobj(source, output, length=1024 * 1024)
            else:
                temp_sql = backup_file

            with temp_sql.open("rb") as sql_input:
                result = cls._run_client(
                    mysql,
                    ["--protocol=TCP", config["name"]],
                    config,
                    stdin=sql_input,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            if result.returncode != 0:
                error = (result.stderr or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(error or "Database restore failed.")
            return True

        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Database restore timed out.") from exc
        finally:
            if temp_sql is not None and temp_sql != backup_file:
                temp_sql.unlink(missing_ok=True)

    @classmethod
    def delete_backup(cls, filename: str) -> bool:
        backup_file = cls.get_backup_file(filename)
        backup_file.unlink()
        return True

    @classmethod
    def get_backup_details(cls, file: Path) -> dict:
        stat = file.stat()
        return {
            "name": file.name,
            "size": stat.st_size,
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "created_at": datetime.fromtimestamp(stat.st_mtime).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        }
