"""What differs between Windows, Linux and a Mac: which programs run, how the engine
is tied to this process and asked to stop, and how much memory the card has in use."""
from contextlib import suppress
import ctypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")


def programs(proc=Path("/proc")):
    """Paths of the programs that run now, as far as this user may see them."""
    if WINDOWS:
        return _windows_programs()
    if LINUX:
        return _linux_programs(proc)
    return subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, errors="replace",
                          check=True).stdout.splitlines()


def _linux_programs(proc):
    found = []
    for entry in proc.glob("[0-9]*"):
        try:
            path = os.readlink(entry / "exe")
            found.append(path)
            if Path(path).name.startswith("wine"):
                # A Windows game under Proton: the program is Wine, the game is its argument.
                arguments = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")
                found += [text for text in arguments[:2] if text.lower().endswith(".exe")]
        except OSError:
            pass  # It has ended, or it belongs to another user.
    return found


def _windows_programs():
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.EnumProcesses.argtypes = (ctypes.POINTER(w.DWORD), w.DWORD, ctypes.POINTER(w.DWORD))
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    room = 4096
    while True:
        numbers, used = (w.DWORD * room)(), w.DWORD()
        if not psapi.EnumProcesses(numbers, ctypes.sizeof(numbers), ctypes.byref(used)):
            raise ctypes.WinError(ctypes.get_last_error())
        if used.value < ctypes.sizeof(numbers):
            break
        room *= 2
    found, text = [], ctypes.create_unicode_buffer(32768)
    for number in numbers[:used.value // ctypes.sizeof(w.DWORD)]:
        handle = kernel.OpenProcess(0x1000, False, number)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            size = w.DWORD(len(text))
            if kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(size)):
                found.append(text.value)
            kernel.CloseHandle(handle)
    return found


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32)]


class _Limits(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimits), ("IoCounters", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _ProcessIds(ctypes.Structure):
    _fields_ = [("NumberOfAssignedProcesses", ctypes.c_uint32), ("NumberOfProcessIdsInList", ctypes.c_uint32),
                ("ProcessIdList", ctypes.c_size_t * 1000)]


class _Job:
    """Windows: the engine and everything that it starts. Windows ends all of it when the handle closes: at the
    latest when this process ends, even when it is killed."""

    def __init__(self, child):
        """Put a suspended program into a new job and let it run. What it starts joins the job."""
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.restype = self.kernel.OpenProcess.restype = ctypes.c_void_p
        self.handle = ctypes.c_void_p(self.kernel.CreateJobObjectW(None, None))
        self.programs = {}  # number: handle
        limits, process = _Limits(), ctypes.c_void_p(int(child._handle))
        limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.call("SetInformationJobObject", 9, ctypes.byref(limits), ctypes.sizeof(limits))
        self.call("AssignProcessToJobObject", process)
        # ResumeThread needs a handle that Popen has closed.
        status = ctypes.WinDLL("ntdll").NtResumeProcess(process)
        if status:
            raise OSError(status, "NtResumeProcess failed")

    def call(self, name, *arguments):
        if not getattr(self.kernel, name)(self.handle, *arguments):
            raise ctypes.WinError(ctypes.get_last_error())

    def runs(self):
        """Whether any of its programs still runs. A program that is ended by force leaves the job before its end
        is complete and its memory is free, so the handle of each program decides."""
        ids, unknown = _ProcessIds(), False
        self.call("QueryInformationJobObject", 3, ctypes.byref(ids), ctypes.sizeof(ids), None)
        for number in ids.ProcessIdList[:ids.NumberOfProcessIdsInList]:
            if number not in self.programs:
                handle = self.kernel.OpenProcess(0x100000, False, number)  # SYNCHRONIZE
                if handle:
                    self.programs[number] = ctypes.c_void_p(handle)
                else:
                    unknown = True
        return unknown or any(self.kernel.WaitForSingleObject(handle, 0) for handle in self.programs.values())

    def close(self):
        for handle in (*self.programs.values(), self.handle):
            self.kernel.CloseHandle(handle)


def start(command, output):
    """Start the engine in a process group of its own, so that Ctrl+C in this window does not reach it."""
    if WINDOWS:
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | 0x4}  # CREATE_SUSPENDED, until it is in its job
    else:
        group = {"start_new_session": True}
        if LINUX and shutil.which("setpriv"):
            # The kernel stops the engine when the thread that started it ends.
            command = ["setpriv", "--pdeathsig", "TERM", *command]
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, **group)
    if WINDOWS:
        try:
            child.job = _Job(child)
        except OSError:
            child.kill()
            raise
    return child


def stop(child, patience):
    """Ask the engine to end, wait that many seconds, then end it. The command can be a script that starts the
    engine, so this is for everything that came from the command, and returns when nothing of it runs."""
    until = time.monotonic() + patience
    if WINDOWS:
        if child.job.runs():
            try:
                os.kill(child.pid, signal.CTRL_BREAK_EVENT)  # Goes to the whole process group.
            except OSError:
                until = 0  # It can not be asked.
        while child.job.runs():
            if time.monotonic() >= until:
                child.job.call("TerminateJobObject", 1)
            time.sleep(0.05)
        child.job.close()
    else:
        groups, sign = {str(child.pid)}, signal.SIGTERM
        while groups := _groups(groups):
            for group in groups:
                with suppress(ProcessLookupError, PermissionError):  # It has ended since then.
                    os.killpg(int(group), sign)
            time.sleep(0.05)
            sign = signal.SIGKILL if time.monotonic() >= until else 0
    child.wait()


def _groups(groups, proc=Path("/proc")):
    """Mac and Linux: those of these process groups in which something runs, and the groups of what came from them.

    A script can give its engine a group of its own. A program that has ended stays in the list, with the
    state Z, until somebody reads its result.
    """
    if LINUX:
        rows = []
        for entry in proc.glob("[0-9]*"):
            with suppress(OSError):  # It has ended since then.
                rows.append([entry.name, *(entry / "stat").read_text(errors="replace").rpartition(")")[2].split()[:3]])
    else:
        rows = map(str.split, subprocess.run(["ps", "-A", "-o", "pid=", "-o", "stat=", "-o", "ppid=", "-o", "pgid="],
                                             capture_output=True, text=True, check=True).stdout.splitlines())
    rows = [(number, parent, group) for number, state, parent, group in rows if state[0] != "Z"]
    more = groups
    while more:
        groups = groups | more
        members = {number for number, _, group in rows if group in groups}
        more = {group for _, parent, group in rows if parent in members} - groups
    return {group for _, _, group in rows if group in groups}


def card():
    """Name and memory of the first NVIDIA card, or None when nvidia-smi does not answer."""
    try:
        answer = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total",
                                 "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        name, used, total = answer.stdout.splitlines()[0].rsplit(",", 2)
        return {"name": name.strip(), "used_mib": int(used), "total_mib": int(total)}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
