"""Run a trusted check inside a Windows job or a dedicated POSIX process group."""

import ctypes
from ctypes import wintypes as w
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time


EXIT_GRACE = 1.0


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        # An orphan may be dead but not yet reaped by the host's init process.
        return _live_members(pid=pid) is not False
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    api.OpenProcess.restype = w.HANDLE
    api.WaitForSingleObject.argtypes = (w.HANDLE, w.DWORD)
    api.WaitForSingleObject.restype = w.DWORD
    api.CloseHandle.argtypes = (w.HANDLE,)
    handle = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID absent
    try:
        return api.WaitForSingleObject(handle, 0) != 0
    finally:
        api.CloseHandle(handle)


class JobAccounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_longlong * 4), ("page_faults", w.DWORD),
        ("total", w.DWORD), ("active", w.DWORD), ("terminated", w.DWORD),
    ]


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
        ("flags", w.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_limit", w.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io", ctypes.c_ulonglong * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


class WindowsJob:
    def __init__(self):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": (w.HANDLE, [ctypes.c_void_p, w.LPCWSTR]),
            "SetInformationJobObject": (w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]),
            "AssignProcessToJobObject": (w.BOOL, [w.HANDLE, w.HANDLE]),
            "OpenProcess": (w.HANDLE, [w.DWORD, w.BOOL, w.DWORD]),
            "QueryInformationJobObject": (
                w.BOOL, [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD, ctypes.c_void_p],
            ),
            "TerminateJobObject": (w.BOOL, [w.HANDLE, w.UINT]),
            "CloseHandle": (w.BOOL, [w.HANDLE]),
        }
        for name, (result, parameters) in signatures.items():
            method = getattr(api, name)
            method.restype, method.argtypes = result, parameters
        self.api = api
        self.handle = self.checked(api.CreateJobObjectW(None, None))
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        try:
            self.checked(api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits),
                                                     ctypes.sizeof(limits)))
        except OSError:
            self.close()
            raise

    @staticmethod
    def checked(result):
        if not result:
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def assign(self, pid):
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        handle = self.checked(self.api.OpenProcess(0x101, False, pid))
        try:
            self.checked(self.api.AssignProcessToJobObject(self.handle, handle))
        finally:
            self.api.CloseHandle(handle)

    def active(self):
        info = JobAccounting()
        self.checked(self.api.QueryInformationJobObject(
            self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None,
        ))
        return info.active

    def wait_empty(self, timeout):
        deadline = time.monotonic() + timeout
        while self.active():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.02, remaining))
        return True

    def stop(self):
        try:
            if self.active():
                self.checked(self.api.TerminateJobObject(self.handle, 1))
            return self.wait_empty(3)
        except OSError:
            return False

    def close(self):
        self.api.CloseHandle(self.handle)


def _live_members(*, group=None, pid=None):
    """Treat unknown state as live. ps works on Darwin and Linux, including containers."""
    try:
        rows = subprocess.check_output(
            ["/bin/ps", "-A", "-o", "pid=,pgid=,stat="], timeout=2, stderr=subprocess.DEVNULL,
        ).splitlines()
        if not rows:
            return True
        for row in rows:
            proc, pgid, state = row.split()
            if (int(proc) == pid or int(pgid) == group) and not state.startswith(b"Z"):
                return True
        return False
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _empty(process, timeout):
    end = time.monotonic() + timeout
    while True:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return _live_members(group=process.pid) is False
        if time.monotonic() >= end:
            return _live_members(group=process.pid) is False
        time.sleep(0.02)


def _stop_group(process):
    try:
        for sig, timeout in ((signal.SIGTERM, 5), (signal.SIGKILL, 3)):
            os.killpg(process.pid, sig)
            if _empty(process, timeout):
                return True
    except ProcessLookupError:
        return True
    except PermissionError:
        return _live_members(group=process.pid) is False
    except OSError:
        if process.poll() is None:
            process.kill()
    return False


def _run_posix(check, stdout, stderr, env):
    timeout = check["timeout"]
    with subprocess.Popen(
        check["argv"], cwd=check["cwd"], stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
        start_new_session=True, shell=False, env=env,
    ) as process:
        try:
            result = process.wait(timeout=timeout)
            if _empty(process, EXIT_GRACE):
                return result, "completed", None, None
            status, reason = "lingering", "The command left child processes."
        except subprocess.TimeoutExpired:
            result, status, reason = None, "timeout", f"Timed out after {timeout} s."
        except BaseException:
            _stop_group(process)
            raise
        stopped = _stop_group(process)
        message = "Process group stop confirmed" if stopped else "Tree stop not confirmed"
        return result, status, f"{reason} {message}", stopped


_ports = set()
_port_lock = threading.Lock()


def _port():
    with _port_lock:
        for _ in range(32):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
                if port not in _ports:
                    _ports.add(port)
                    return port
    raise OSError("No free local port for this check")


def run_command(check, stdout, stderr):
    # In a Store venv Windows can start the real interpreter outside the
    # launcher's job. An empty job would then give a false stop confirmation.
    if (os.name == "nt" and sys.prefix != sys.base_prefix
            and Path(sys.base_prefix).name.lower().startswith("pythonsoftwarefoundation.python.")
            and Path(sys.base_prefix).parent.name.lower() == "windowsapps"):
        raise OSError("Cannot guarantee process cleanup in a Microsoft Store virtual environment. "
                      "Create a new environment with Python from python.org.")
    with tempfile.TemporaryDirectory(prefix="adbl-check-") as folder:
        port = _port()
        try:
            env = dict(os.environ, TMP=folder, TMPDIR=folder, TEMP=folder, ADBL_PORT=str(port),
                       PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            return _run(check, stdout, stderr, env)
        finally:
            with _port_lock:
                _ports.discard(port)


def _run(check, stdout, stderr, env):
    timeout = check["timeout"]
    if os.name == "posix":
        return _run_posix(check, stdout, stderr, env)
    if os.name != "nt":
        raise OSError("Process control is unavailable on this platform")
    job = WindowsJob()
    try:
        # The runner waits for one byte and cannot start the validator before assignment.
        with subprocess.Popen(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), *check["argv"]],
            cwd=check["cwd"], stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
            shell=False, env=env,
        ) as process:
            try:
                job.assign(process.pid)
            except OSError:
                process.kill()
                raise
            try:
                process.communicate(input=b"1", timeout=timeout)
            except subprocess.TimeoutExpired:
                stopped = job.stop()
                if not stopped and process.poll() is None:
                    process.kill()
                message = "Whole tree stop confirmed" if stopped else "Tree stop not confirmed"
                return None, "timeout", f"Timed out after {timeout} s. {message}", stopped
            try:
                empty = job.wait_empty(EXIT_GRACE)
            except OSError as error:
                return process.returncode, "lingering", f"Tree stop not confirmed: {error}", False
            if not empty:
                stopped = job.stop()
                message = "Whole tree stop confirmed" if stopped else "Tree stop not confirmed"
                return process.returncode, "lingering", f"The command left child processes. {message}", stopped
            return process.returncode, "completed", None, None
    finally:
        job.close()


if __name__ == "__main__":
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit(2)
    try:
        raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, shell=False))
    except OSError as error:
        print(error, file=sys.stderr)
        raise SystemExit(125)
