"""/proc-based process detection, self-hosting guard, and graceful termination."""

from __future__ import annotations

import math
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pkgapps.errors import PkgappsError

_MAX_ANCESTOR_HOPS = 256
_DEFAULT_POLL_INTERVAL = 0.05
_DELETED_SUFFIX = " (deleted)"
_IGNORED_STATES = frozenset({"Z", "X"})


@dataclass(frozen=True)
class RunningProcess:
    """Snapshot of a live process matched against an application install directory."""

    pid: int
    ppid: int
    comm: str
    exe: str | None
    cmdline: tuple[str, ...]
    is_self_ancestor: bool = False


@dataclass(frozen=True)
class ProcessGuardReport:
    """Matched processes for an app and whether any is an ancestor of this process."""

    slug: str
    install_dir: Path
    processes: tuple[RunningProcess, ...]
    self_hosted: bool
    self_pids: tuple[int, ...]


def get_proc_root(proc_root: Path | None = None) -> Path:
    """Resolve the /proc root, honoring proc_root or PKGAPPS_PROC_ROOT."""
    if proc_root is not None:
        return proc_root
    env_root = os.environ.get("PKGAPPS_PROC_ROOT")
    if env_root:
        return Path(env_root)
    return Path("/proc")


def _parse_stat(stat_path: Path) -> tuple[str, str, int] | None:
    """Parse (comm, state, ppid) from a /proc/<pid>/stat file using rfind(')')."""
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lpar = raw.find("(")
    rpar = raw.rfind(")")
    if lpar == -1 or rpar == -1 or rpar <= lpar:
        return None
    comm = raw[lpar + 1 : rpar]
    fields = raw[rpar + 1 :].split()
    if len(fields) < 2:
        return None
    state = fields[0]
    try:
        ppid = int(fields[1])
    except ValueError:
        return None
    return comm, state, ppid


def _read_exe(exe_path: Path) -> str | None:
    """Read /proc/<pid>/exe symlink target, stripping any trailing ' (deleted)'."""
    try:
        target = os.readlink(exe_path)
    except OSError:
        return None
    if target.endswith(_DELETED_SUFFIX):
        target = target[: -len(_DELETED_SUFFIX)]
    return target


def _read_cmdline(cmdline_path: Path) -> tuple[str, ...]:
    """Read /proc/<pid>/cmdline split on NUL bytes."""
    try:
        raw = cmdline_path.read_bytes()
    except OSError:
        return ()
    raw = raw.rstrip(b"\x00")
    if not raw:
        return ()
    return tuple(part.decode("utf-8", errors="replace") for part in raw.split(b"\x00"))


def _path_within_dir(candidate: str, root: str) -> bool:
    """Return True when candidate equals root or lies strictly under root/."""
    if not candidate:
        return False
    if root == "/":
        return candidate.startswith("/")
    return candidate == root or candidate.startswith(root + "/")


def get_ancestor_pids(pid: int | None = None, *, proc_root: Path | None = None) -> set[int]:
    """Walk /proc/<pid>/stat upward and return ancestor PIDs (excluding starting pid)."""
    root = get_proc_root(proc_root)
    start_pid = os.getpid() if pid is None else pid
    ancestors: set[int] = set()
    visited: set[int] = {start_pid}
    current = start_pid

    for _ in range(_MAX_ANCESTOR_HOPS):
        stat = _parse_stat(root / str(current) / "stat")
        if stat is None:
            break
        _comm, _state, ppid = stat
        if ppid <= 0 or ppid in visited:
            break
        ancestors.add(ppid)
        visited.add(ppid)
        current = ppid

    return ancestors


def find_running_processes(
    slug: str,
    install_dir: Path,
    *,
    proc_root: Path | None = None,
    current_pid: int | None = None,
) -> ProcessGuardReport:
    """Find live processes executing from or referencing install_dir."""
    root = get_proc_root(proc_root)
    curr = os.getpid() if current_pid is None else current_pid
    install_dir_str = str(install_dir).rstrip("/") or "/"

    if not root.is_dir():
        return ProcessGuardReport(
            slug=slug,
            install_dir=install_dir,
            processes=(),
            self_hosted=False,
            self_pids=(),
        )

    ancestors = get_ancestor_pids(curr, proc_root=root)
    matched: list[RunningProcess] = []

    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []

    for entry in entries:
        name = entry.name
        if not (name.isascii() and name.isdigit()):
            continue
        pid = int(name)
        if pid == curr:
            continue
        stat = _parse_stat(entry / "stat")
        if stat is None:
            continue
        comm, state, ppid = stat
        if state in _IGNORED_STATES:
            continue
        exe = _read_exe(entry / "exe")
        cmdline = _read_cmdline(entry / "cmdline")
        exe_match = exe is not None and _path_within_dir(exe, install_dir_str)
        cmdline_match = any(_path_within_dir(token, install_dir_str) for token in cmdline)
        if not (exe_match or cmdline_match):
            continue
        matched.append(
            RunningProcess(
                pid=pid,
                ppid=ppid,
                comm=comm,
                exe=exe,
                cmdline=cmdline,
                is_self_ancestor=pid in ancestors,
            )
        )

    matched.sort(key=lambda proc: proc.pid)
    self_pids = tuple(proc.pid for proc in matched if proc.is_self_ancestor)
    return ProcessGuardReport(
        slug=slug,
        install_dir=install_dir,
        processes=tuple(matched),
        self_hosted=bool(self_pids),
        self_pids=self_pids,
    )


def _default_is_alive(pid: int) -> bool:
    """Return True if pid appears alive according to signal 0."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate_processes(
    report: ProcessGuardReport,
    *,
    timeout: float = 3.0,
    kill_fn: Callable[[int, int], None] | None = None,
    is_alive_fn: Callable[[int], bool] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[list[int], list[int]]:
    """Gracefully terminate matched processes with SIGTERM, escalating survivors to SIGKILL."""
    if report.self_hosted:
        pids_text = ", ".join(str(pid) for pid in report.self_pids)
        raise PkgappsError(
            "SELF_HOSTED_APP",
            f"Refusing to terminate {report.slug!r}: running as an ancestor of the current process (pids: {pids_text}).",
            details={"slug": report.slug, "self_pids": list(report.self_pids)},
        )

    if not report.processes:
        return [], []

    send_signal = os.kill if kill_fn is None else kill_fn
    check_alive = _default_is_alive if is_alive_fn is None else is_alive_fn
    do_sleep = time.sleep if sleep_fn is None else sleep_fn

    terminated: set[int] = set()
    failed: set[int] = set()
    pending: list[int] = []

    for pid in sorted({proc.pid for proc in report.processes}):
        try:
            send_signal(pid, signal.SIGTERM)
        except ProcessLookupError:
            terminated.add(pid)
        except OSError:
            failed.add(pid)
        else:
            pending.append(pid)

    safe_timeout = max(timeout, 0.0)
    if safe_timeout > 0.0:
        poll_interval = min(_DEFAULT_POLL_INTERVAL, max(safe_timeout / 5.0, 0.005))
        max_polls = max(1, math.ceil(safe_timeout / poll_interval))
    else:
        poll_interval = 0.0
        max_polls = 0

    deadline = time.monotonic() + safe_timeout
    polls = 0
    while pending:
        still_alive: list[int] = []
        for pid in pending:
            if check_alive(pid):
                still_alive.append(pid)
            else:
                terminated.add(pid)
        pending = still_alive
        if not pending or polls >= max_polls or time.monotonic() >= deadline:
            break
        do_sleep(poll_interval)
        polls += 1

    for pid in pending:
        try:
            send_signal(pid, signal.SIGKILL)
        except ProcessLookupError:
            terminated.add(pid)
        except OSError:
            failed.add(pid)
        else:
            terminated.add(pid)

    return sorted(terminated), sorted(failed)
