import errno
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


@contextmanager
def _acquisition_guard(path):
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
        yield locked
    finally:
        try:
            if locked:
                if os.name == "nt":
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


class ExecutionLock:
    def __init__(self, lock_path, stale_seconds=86400):
        self.lock_path = Path(lock_path)
        self.stale_seconds = stale_seconds

    def _pid_is_running(self, pid):
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return ctypes.windll.kernel32.GetLastError() != 87
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except ProcessLookupError:
            return False

    def acquire(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _acquisition_guard(self.lock_path.with_suffix(".guard")) as acquired:
            if not acquired:
                return None
            return self._acquire_guarded()

    def _acquire_guarded(self):
        if self.lock_path.exists():
            try:
                state = json.loads(self.lock_path.read_text(encoding="utf-8"))
                pid = int(state.get("pid", 0))
                if self._pid_is_running(pid):
                    return None
                self.lock_path.unlink(missing_ok=True)
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                try:
                    age = time.time() - self.lock_path.stat().st_mtime
                except OSError:
                    age = 0
                if age < self.stale_seconds:
                    return None
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError:
                    return None

        payload = {
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        temporary_path = self.lock_path.with_suffix(".tmp")
        temporary_path.write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )
        try:
            os.link(temporary_path, self.lock_path)
        except FileExistsError:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        finally:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        return payload

    def release(self):
        try:
            if self.lock_path.exists():
                state = json.loads(self.lock_path.read_text(encoding="utf-8"))
                if int(state.get("pid", 0)) == os.getpid():
                    self.lock_path.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
