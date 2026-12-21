#!/usr/bin/python3
"""Install the approved main push on the Debian prod instance."""
import fcntl
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path("/srv/reminderbot-production")
RELEASE = ROOT / "release"
UNIT = "reminderbot-prod.service"
USER = "reminderbot-prod"
STAGING = Path("/var/lib/reminderbot-prod/.prod-deploy")


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def as_bot(*args, **kwargs):
    return run("/usr/sbin/runuser", "-u", USER, "--", *args, **kwargs)


def job(mode, *args, **kwargs):
    return as_bot("/bin/bash", HERE / "deploy_test.sh", "debian-prod", mode, *args, **kwargs)


def ensure_ci(sha):
    as_bot("/usr/bin/python3", "-I", HERE / "test_release.py", "--branch", "main", "--expected", sha)


def verified_process():
    run("systemctl", "is-active", "--quiet", UNIT)
    pid = run("systemctl", "show", UNIT, "-p", "MainPID", "--value", capture_output=True, text=True).stdout.strip()
    if not pid.isdecimal() or int(pid) == 0:
        raise RuntimeError("Нет PID службы prod")
    as_bot("env", f"SHM_DIR={ROOT / 'state'}", "/bin/bash", ROOT / "prod/manage.sh", "status")
    return pid


def wait_for_bot():
    deadline = time.monotonic() + 60
    while True:
        try:
            return verified_process()
        except (subprocess.CalledProcessError, RuntimeError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def deployment_backup(export_fd):
    # Only the synchronous pre-install snapshot inherits the export lock.
    as_bot("env", f"SHM_DIR={ROOT / 'state'}", f"REMINDER_BOT_EXPORT_FD={export_fd}",
           "/bin/bash", ROOT / "prod/manage.sh", "backup-data", pass_fds=(export_fd,))


def install(sha, export_fd):
    marker = RELEASE / "installed"
    ensure_ci(sha)
    previous = RELEASE / "previous-installed"
    intent = RELEASE / "deploy-intent"
    if (STAGING / "pending").exists() or previous.exists() or intent.exists() or (RELEASE / "blocked").exists():
        raise RuntimeError("Сначала завершите восстановление предыдущей выкладки prod")
    if marker.read_text().strip() == sha:
        verified_process()
        print(f"Debian prod уже обслуживает {sha}", flush=True)
        return
    prepared = job("prepare", capture_output=True, text=True).stdout.strip()
    if prepared != sha:
        raise RuntimeError("Подготовлен другой SHA или ветка успела измениться")
    archive = RELEASE / f"project-{sha}.tar.gz"
    with (RELEASE / ".archive.tmp").open("wb") as stream:
        as_bot("git", "-C", STAGING / sha / "repository", "archive", "--format=tar.gz", sha, stdout=stream)
    candidate = RELEASE / ".archive.tmp"
    os.chown(candidate, 0, pwd.getpwnam(USER).pw_gid)
    candidate.chmod(0o640)
    candidate.replace(archive)
    ensure_ci(sha)
    tmp = RELEASE / ".intent.tmp"
    tmp.write_text(sha + "\n")
    tmp.replace(intent)
    run("systemctl", "stop", UNIT)
    # Capture delivery state after polling stops and before any code changes.
    deployment_backup(export_fd)
    marker.replace(previous)
    job("install", sha)
    run("systemctl", "start", UNIT)
    pid = wait_for_bot()
    time.sleep(20)
    if verified_process() != pid:
        raise RuntimeError("Prod перезапустился во время проверки")
    job("confirm", sha)
    tmp = RELEASE / ".installed.tmp"
    tmp.write_text(sha + "\n")
    os.chown(tmp, 0, pwd.getpwnam(USER).pw_gid)
    tmp.chmod(0o640)
    tmp.replace(marker)
    previous.replace(RELEASE / "last-installed")
    # The unprivileged journal contains the rollback path. Clear it last.
    job("finish", sha)
    intent.unlink()
    print(f"Debian prod установлен и проверен: {sha}", flush=True)


def recover(sha):
    """Recover under both locks after the deployment process exits."""
    intent = RELEASE / "deploy-intent"
    if not intent.exists() or intent.read_text().strip() != sha:
        return
    marker = RELEASE / "installed"
    previous = RELEASE / "previous-installed"
    if (STAGING / "pending").exists() or (STAGING / "installing").exists():
        # New code may already have migrated SQLite or acknowledged a delivery.
        (RELEASE / "blocked").touch()
        run("systemctl", "stop", UNIT)
        return
    if previous.exists():
        previous.replace(marker)
    if not marker.is_file():
        raise RuntimeError("Не удалось определить рабочий релиз")
    # systemctl start is idempotent for a running service.
    run("systemctl", "start", UNIT)
    wait_for_bot()
    intent.unlink()


def main():
    cleanup = sys.argv[1:2] == ["--recover"]
    if len(sys.argv) != (3 if cleanup else 2) or not re.fullmatch(r"[a-f0-9]{40}", sys.argv[-1]):
        raise SystemExit("Требуется полный SHA main")
    os.umask(0o077)
    # Serialize concurrent requests before waiting for a shared export lock.
    with (RELEASE / ".deploy.lock").open("a") as deploy_lock:
        try:
            fcntl.flock(deploy_lock, fcntl.LOCK_EX if cleanup else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Контроллер выпуска занят") from None
        sha = sys.argv[-1]
        intent = RELEASE / "deploy-intent"
        if cleanup:
            if not intent.exists() or intent.read_text().strip() != sha:
                return
        elif intent.exists():
            raise RuntimeError("Сначала завершите восстановление предыдущей выкладки prod")
        path = ROOT / "state/export.lock"
        as_bot("/usr/bin/touch", "-a", path)
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as export_lock:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != pwd.getpwnam(USER).pw_uid or info.st_nlink != 1:
                raise RuntimeError("Некорректная блокировка экспорта prod")
            fcntl.flock(export_lock, fcntl.LOCK_EX)
            if cleanup:
                recover(sha)
            else:
                install(sha, export_lock.fileno())


if __name__ == "__main__":
    main()
