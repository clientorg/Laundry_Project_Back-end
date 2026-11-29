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

import stat
import uuid
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Generator

from django.conf import settings
from django.db import connections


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
    def get_media_dir(cls) -> Path:
        media_root = getattr(settings, "MEDIA_ROOT", None)

        if not media_root:
            raise RuntimeError("Django MEDIA_ROOT is not configured.")

        return Path(media_root).expanduser().resolve()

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
    def _client_options_file(cls, config: dict[str, str]) -> Generator[Path, None, None]:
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
    def _run_pending_migrations(cls):
        from django.core.management import call_command
        from django.db import connections

        connections.close_all()

        call_command(
            "migrate",
            interactive=False,
            verbosity=0,
        )

        connections.close_all()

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
            raise RuntimeError(
                f"MariaDB dump executable not found: {mysql_dump}"
            )

        backup_dir = cls.ensure_backup_directory()
        media_root = cls.get_media_dir()

        if media_root.exists() and not media_root.is_dir():
            raise RuntimeError("MEDIA_ROOT is not a directory.")

        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        base_name = f"safiolaundry_{timestamp}"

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
            # Create SQL database dump.
            with sql_temp.open("wb") as sql_output:
                result = cls._run_client(
                    mysql_dump,
                    command_args,
                    config,
                    stdout=sql_output,
                    stderr=subprocess.PIPE,
                )

            if result.returncode != 0:
                error = (
                    (result.stderr or b"")
                    .decode("utf-8", errors="replace")
                    .strip()
                )
                raise RuntimeError(
                    error or "MariaDB database backup failed."
                )

            if not sql_temp.is_file() or sql_temp.stat().st_size == 0:
                raise RuntimeError("MariaDB produced an empty backup.")

            # Create ZIP with SQL at root and media directory.
            with zipfile.ZipFile(
                zip_temp,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
                allowZip64=True,
            ) as archive:

                archive.write(
                    sql_temp,
                    arcname=f"{base_name}.sql",
                )

                # Preserve even an empty media directory.
                archive.writestr("media/", b"")

                if media_root.is_dir():
                    def raise_walk_error(error: OSError):
                        raise error

                    for current_root, dirnames, filenames in os.walk(
                        media_root,
                        followlinks=False,
                        onerror=raise_walk_error,
                    ):
                        current_dir = Path(current_root)

                        for dirname in dirnames:
                            directory = current_dir / dirname

                            if directory.is_symlink():
                                raise RuntimeError(
                                    f"Symbolic links are not supported: {directory}"
                                )

                            relative_path = directory.relative_to(
                                media_root
                            ).as_posix()

                            archive.writestr(
                                f"media/{relative_path}/",
                                b"",
                            )

                        for filename in filenames:
                            media_file = current_dir / filename

                            if media_file.is_symlink() or not media_file.is_file():
                                raise RuntimeError(
                                    f"Invalid media file: {media_file}"
                                )

                            relative_path = media_file.relative_to(
                                media_root
                            ).as_posix()

                            archive.write(
                                media_file,
                                arcname=f"media/{relative_path}",
                            )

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
    def _validate_uploaded_backup(cls, backup_file: Path) -> None:
        if backup_file.suffix.lower() != ".zip":
            raise ValueError("Only .zip backup files are supported.")

        max_size = int(
            getattr(settings, "DB_BACKUP_MAX_UNCOMPRESSED_SIZE", 20 * 1024**3)
        )

        try:
            with zipfile.ZipFile(backup_file, "r") as archive:
                members = archive.infolist()

                sql_members = [
                    item
                    for item in members
                    if not item.is_dir()
                    and PurePosixPath(item.filename).parts[0].casefold() != "media"
                    and item.filename.lower().endswith(".sql")
                ]

                if len(sql_members) != 1:
                    raise ValueError(
                        "Backup ZIP must contain exactly one SQL backup file."
                    )

                sql_member = sql_members[0]

                if sql_member.file_size <= 0:
                    raise ValueError("The SQL backup inside the ZIP is empty.")

                sql_parts = PurePosixPath(sql_member.filename).parts
                sql_parent_dirs = {
                    "/".join(sql_parts[:i]) + "/"
                    for i in range(1, len(sql_parts))
                }

                seen = set()
                total_size = 0

                for item in members:
                    name = item.filename

                    if not name or "\x00" in name or "\\" in name:
                        raise ValueError("Invalid path in backup archive.")

                    path = PurePosixPath(name)
                    parts = path.parts

                    if (
                        path.is_absolute()
                        or not parts
                        or ".." in parts
                        or any(":" in part for part in parts)
                    ):
                        raise ValueError("Invalid path in backup archive.")

                    if parts[0].casefold() == "media" and parts[0] != "media":
                        raise ValueError("Invalid media directory name.")

                    mode = item.external_attr >> 16

                    if stat.S_ISLNK(mode):
                        raise ValueError(
                            "Symbolic links are not allowed in backups."
                        )

                    if item.flag_bits & 0x1:
                        raise ValueError(
                            "Password-protected backup ZIP files are not supported."
                        )

                    normalized_name = path.as_posix().casefold()

                    if normalized_name in seen:
                        raise ValueError(
                            "Backup archive contains duplicate paths."
                        )

                    seen.add(normalized_name)

                    is_media = parts[0] == "media"

                    if is_media:
                        if len(parts) == 1 and not item.is_dir():
                            raise ValueError("Invalid media directory entry.")
                    elif item.is_dir():
                        if name not in sql_parent_dirs:
                            raise ValueError(
                                "Unsupported directory in backup archive."
                            )
                    elif name != sql_member.filename:
                        raise ValueError(
                            "Unsupported file in backup archive."
                        )

                    if not item.is_dir():
                        total_size += item.file_size

                if max_size > 0 and total_size > max_size:
                    raise ValueError(
                        "Backup archive exceeds the maximum "
                        "allowed uncompressed size."
                    )

                bad_member = archive.testzip()

                if bad_member is not None:
                    raise ValueError(
                        f"Backup archive is corrupted: {bad_member}"
                    )

        except ValueError:
            raise

        except Exception as exc:
            raise ValueError(
                "Invalid or corrupted backup ZIP file."
            ) from exc

    @classmethod
    def upload_backup(cls, uploaded_file) -> dict:
        """Validate and save an uploaded ZIP backup."""
        original_filename = getattr(uploaded_file, "name", None)

        if (
            not isinstance(original_filename, str)
            or not original_filename.strip()
        ):
            raise ValueError("Backup filename is required.")

        if (
            "\x00" in original_filename
            or "/" in original_filename
            or "\\" in original_filename
            or original_filename in {".", ".."}
            or Path(original_filename).name != original_filename
        ):
            raise ValueError("Invalid backup filename.")

        suffix = Path(original_filename).suffix.lower()

        if suffix != ".zip":
            raise ValueError("Only .zip backup files are supported.")

        max_upload_size = int(
            getattr(settings, "DB_BACKUP_MAX_UPLOAD_SIZE", 2 * 1024**3)
        )

        file_size = getattr(uploaded_file, "size", None)

        if file_size is not None and file_size > max_upload_size:
            raise ValueError(
                "Uploaded backup exceeds the maximum allowed file size."
            )

        # Generate the standard SafiyoLaundry backup filename.
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        filename = f"safiolaundry_{timestamp}.zip"

        backup_dir = cls.ensure_backup_directory()
        destination = backup_dir / filename

        temp_path = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=".safiyolaundry-upload-",
                suffix=".zip",
                dir=backup_dir,
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                total_size = 0

                for chunk in uploaded_file.chunks():
                    total_size += len(chunk)

                    if total_size > max_upload_size:
                        raise ValueError(
                            "Uploaded backup exceeds the maximum allowed file size."
                        )

                    temp_file.write(chunk)

            if total_size == 0:
                raise ValueError("The uploaded backup file is empty.")

            # Validate the ZIP before publishing it.
            cls._validate_uploaded_backup(temp_path)

            # Atomically publish without overwriting an existing backup.
            try:
                os.link(temp_path, destination)
            except FileExistsError:
                raise FileExistsError(
                    f"A backup named '{filename}' already exists."
                )

            temp_path.unlink()
            temp_path = None

            return cls.get_backup_details(destination)

        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    @classmethod
    def list_backups(cls) -> list[dict]:
        backup_dir = cls.ensure_backup_directory()
        backups: list[dict] = []

        for file in backup_dir.iterdir():
            if file.is_symlink() or not file.is_file():
                continue
            if file.suffix.lower() != ".zip":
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
        if backup_file.suffix.lower() != ".zip":
            raise ValueError("Invalid backup file type.")
        return backup_file

    @classmethod
    def _restore_zip_file(
        cls,
        backup_file: Path,
        config: dict[str, str],
        mysql: Path,
    ) -> None:
        """Import a ZIP backup into the configured MariaDB database."""
        temp_sql: Path | None = None

        try:
            cls._validate_uploaded_backup(backup_file)

            with zipfile.ZipFile(backup_file, "r") as archive:
                sql_members = [
                    item
                    for item in archive.infolist()
                    if not item.is_dir()
                    and PurePosixPath(item.filename).parts[0].casefold() != "media"
                    and item.filename.lower().endswith(".sql")
                ]

                if len(sql_members) != 1:
                    raise RuntimeError(
                        "Backup ZIP must contain exactly one SQL backup file."
                    )

                member = sql_members[0]

                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    prefix="safiyolaundry-restore-",
                    suffix=".sql",
                    delete=False,
                ) as output:
                    temp_sql = Path(output.name)

                    with archive.open(member, "r") as source:
                        shutil.copyfileobj(
                            source,
                            output,
                            length=1024 * 1024,
                        )

            if not temp_sql.is_file() or temp_sql.stat().st_size == 0:
                raise RuntimeError("The extracted SQL backup is empty.")

            with temp_sql.open("rb") as sql_input:
                result = cls._run_client(
                    mysql,
                    [
                        "--protocol=TCP",
                        config["name"],
                    ],
                    config,
                    stdin=sql_input,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )

            if result.returncode != 0:
                error = (result.stderr or b"").decode(
                    "utf-8",
                    errors="replace",
                ).strip()

                raise RuntimeError(error or "Database restore failed.")

        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Database restore timed out.") from exc

        finally:
            if temp_sql is not None:
                temp_sql.unlink(missing_ok=True)

    @classmethod
    def _restore_media_from_zip(cls, backup_file: Path) -> bool:
        """Restore media files when the ZIP contains a media directory."""

        cls._validate_uploaded_backup(backup_file)

        with zipfile.ZipFile(backup_file, "r") as archive:
            media_members = [
                item
                for item in archive.infolist()
                if PurePosixPath(item.filename).parts[0] == "media"
            ]

            # Legacy SQL-only backup: leave existing media untouched.
            if not media_members:
                return False

            media_root = cls.get_media_dir()
            media_parent = media_root.parent

            media_parent.mkdir(parents=True, exist_ok=True)

            if media_root.exists() and not media_root.is_dir():
                raise RuntimeError("MEDIA_ROOT is not a directory.")

            staging_dir = Path(
                tempfile.mkdtemp(
                    prefix=".safiyolaundry-media-restore-",
                    dir=media_parent,
                )
            )

            old_media_dir = None

            try:
                # Extract the media directory into staging.
                for item in media_members:
                    relative_parts = PurePosixPath(item.filename).parts[1:]

                    if not relative_parts:
                        continue

                    destination = staging_dir.joinpath(*relative_parts)

                    if item.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                        continue

                    destination.parent.mkdir(
                        parents=True,
                        exist_ok=True,
                    )

                    with archive.open(item, "r") as source:
                        with destination.open("wb") as output:
                            shutil.copyfileobj(
                                source,
                                output,
                                length=1024 * 1024,
                            )

                # Move the current media directory aside.
                if media_root.exists():
                    old_media_dir = (
                        media_parent
                        / f".{media_root.name}.old-{uuid.uuid4().hex}"
                    )

                    os.replace(media_root, old_media_dir)

                try:
                    # Publish the restored media directory.
                    os.replace(staging_dir, media_root)
                    staging_dir = None

                except Exception:
                    # Restore the previous directory if publication fails.
                    if (
                        old_media_dir is not None
                        and old_media_dir.exists()
                        and not media_root.exists()
                    ):
                        os.replace(old_media_dir, media_root)
                        old_media_dir = None

                    raise

                # Remove old media after successful publication.
                if old_media_dir is not None:
                    shutil.rmtree(old_media_dir, ignore_errors=True)

                return True

            finally:
                if staging_dir is not None and staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)

    @classmethod
    def restore_backup(cls, filename: str) -> bool:
        """
        Restore a database and media backup with automatic safety backup,
        migrations, and rollback.

        If restoration or migrations fail, attempt to restore both the
        original database and media using the automatic safety backup.
        """

        from django.db import connections

        # 1. Validate the selected backup.
        backup_file = cls.get_backup_file(filename)

        if backup_file.suffix.lower() != ".zip":
            raise ValueError("Only ZIP backup files can be restored.")

        cls._validate_uploaded_backup(backup_file)

        # 2. Verify MariaDB executable.
        mysql = cls.get_mysql()

        if not mysql.is_file():
            raise RuntimeError(
                f"MariaDB executable not found: {mysql}"
            )

        config = cls.get_database_config()

        # 3. Create automatic safety backup.
        # Do not proceed if safety backup creation fails.
        safety_backup = cls.create_backup()

        safety_backup_filename = safety_backup["name"]

        safety_backup_file = cls.get_backup_file(
            safety_backup_filename
        )

        try:
            # 4. Restore selected database and media.
            connections.close_all()

            try:
                # Restore database.
                cls._restore_zip_file(
                    backup_file,
                    config,
                    mysql,
                )

                # Restore media files.
                # Legacy SQL-only backups leave existing media untouched.
                cls._restore_media_from_zip(backup_file)

                # Apply migrations required by the current application.
                cls._run_pending_migrations()

                connections.close_all()

                return True

            except Exception as restore_error:
                connections.close_all()

                # 5. Selected restore or migration failed.
                # Attempt to restore the original database and media.
                rollback_errors = []

                # Roll back database independently.
                try:
                    cls._restore_zip_file(
                        safety_backup_file,
                        config,
                        mysql,
                    )
                except Exception as exc:
                    rollback_errors.append(
                        f"Database rollback failed: {exc}"
                    )

                # Roll back media independently.
                try:
                    cls._restore_media_from_zip(
                        safety_backup_file
                    )
                except Exception as exc:
                    rollback_errors.append(
                        f"Media rollback failed: {exc}"
                    )

                connections.close_all()

                # 6. Report rollback failure.
                if rollback_errors:
                    raise RuntimeError(
                        "Database restore failed. "
                        f"Restore error: {restore_error}. "
                        "Automatic rollback was incomplete. "
                        f"{' '.join(rollback_errors)}. "
                        "Safety backup retained at: "
                        f"{safety_backup_filename}"
                    ) from restore_error

                # 7. Both database and media rollback succeeded.
                raise RuntimeError(
                    "Database restore failed. "
                    "The original database and media were restored "
                    "using the automatic safety backup: "
                    f"{safety_backup_filename}. "
                    f"Restore error: {restore_error}"
                ) from restore_error

        finally:
            connections.close_all()
            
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
