"""Run the trusted validator inside a private Windows Job Object."""

import ctypes
from ctypes import wintypes as w
import os
import subprocess
import sys
import time


EXIT_GRACE = 1.0


def process_alive(pid):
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


def run_command(check, stdout, stderr):
    timeout = check["timeout"]
    if os.name != "nt":
        raise OSError("Process tree control for checks is supported on Windows only")
    job = WindowsJob()
    try:
        # The runner waits for one byte and cannot start the validator before assignment.
        with subprocess.Popen(
            [sys.executable, "-I", "-B", os.path.abspath(__file__), *check["argv"]],
            cwd=check["cwd"], stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
            shell=False, env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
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


def spawn_in_job(argv, cwd, stdout, stderr, stdin_path=None, env=None):
    """Start argv inside a fresh Job Object; return (process, job).

    The wrapper process is assigned to the job before it starts argv, so every
    descendant belongs to the job. With stdin_path, argv receives that file as stdin.
    """
    if os.name != "nt":
        raise OSError("Process tree control is supported on Windows only")
    job = WindowsJob()
    prefix = ["--stdin-file", str(stdin_path)] if stdin_path else []
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", os.path.abspath(__file__), *prefix, *argv],
            cwd=cwd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, shell=False,
            env=env or {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
        )
    except OSError:
        job.close()
        raise
    try:
        job.assign(process.pid)
    except OSError:
        process.kill()
        process.wait()
        job.close()
        raise
    process.stdin.write(b"1")
    process.stdin.close()
    return process, job


if __name__ == "__main__":
    if sys.stdin.buffer.read(1) != b"1":
        raise SystemExit(2)
    arguments = sys.argv[1:]
    source = None
    if arguments[:1] == ["--stdin-file"]:
        source = open(arguments[1], "rb")
        arguments = arguments[2:]
    try:
        raise SystemExit(subprocess.call(arguments, stdin=source or subprocess.DEVNULL, shell=False))
    except OSError as error:
        print(error, file=sys.stderr)
        raise SystemExit(125)
    finally:
        if source:
            source.close()
