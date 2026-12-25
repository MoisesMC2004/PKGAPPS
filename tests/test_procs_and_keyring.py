"""Tests for /proc self-hosting process guard and explicit D-Bus keyring client."""

from __future__ import annotations

import json
import os
import signal
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from pkgapps.errors import PkgappsError
from pkgapps.keyring import (
    KeyringItem,
    list_keyring_items,
    purge_keyring_items,
)
from pkgapps.procs import (
    ProcessGuardReport,
    find_running_processes,
    get_ancestor_pids,
    get_proc_root,
    terminate_processes,
)


def _create_fake_proc_entry(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    state: str = "S",
    ppid: int = 1,
    exe: str | None = None,
    cmdline: tuple[str, ...] = (),
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # /proc/<pid>/stat format: "<pid> (<comm>) <state> <ppid> ..."
    (pdir / "stat").write_text(f"{pid} ({comm}) {state} {ppid} 1 1 0 -1 0 0 0\n", encoding="utf-8")
    if exe is not None:
        os.symlink(exe, pdir / "exe")
    if cmdline:
        (pdir / "cmdline").write_bytes(b"\x00".join(arg.encode("utf-8") for arg in cmdline) + b"\x00")
    else:
        (pdir / "cmdline").write_bytes(b"")


class ProcessGuardTests(unittest.TestCase):
    def test_get_proc_root_respects_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "proc"
            fake.mkdir()
            with patch.dict(os.environ, {"PKGAPPS_PROC_ROOT": str(fake)}):
                self.assertEqual(get_proc_root(), fake)
            self.assertEqual(get_proc_root(fake), fake)

    def test_matches_exe_deleted_and_cmdline_ignores_zombie_and_self(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            install_dir = Path("/opt/demo")

            # Active exe inside install_dir
            _create_fake_proc_entry(
                proc_root,
                101,
                comm="my (app) 1",
                state="S",
                ppid=1,
                exe="/opt/demo/bin/demo",
                cmdline=("/opt/demo/bin/demo", "--flag"),
            )
            # Active exe marked deleted after upgrade
            _create_fake_proc_entry(
                proc_root,
                102,
                comm="demo-old",
                state="R",
                ppid=1,
                exe="/opt/demo/demo (deleted)",
                cmdline=("/opt/demo/demo",),
            )
            # Launched via shell/wrapper cmdline referencing install_dir
            _create_fake_proc_entry(
                proc_root,
                103,
                comm="python3",
                state="S",
                ppid=1,
                exe="/usr/bin/python3",
                cmdline=("/usr/bin/python3", "/opt/demo/launcher.py"),
            )
            # Zombie process (must be ignored)
            _create_fake_proc_entry(
                proc_root,
                104,
                comm="demo",
                state="Z",
                ppid=1,
                exe="/opt/demo/demo",
                cmdline=("/opt/demo/demo",),
            )
            # Dead process (must be ignored)
            _create_fake_proc_entry(
                proc_root,
                105,
                comm="demo",
                state="X",
                ppid=1,
                exe="/opt/demo/demo",
            )
            # Current process itself (must be ignored even if matching)
            _create_fake_proc_entry(
                proc_root,
                200,
                comm="pkgapps",
                state="R",
                ppid=1,
                exe="/opt/demo/demo",
            )
            # Prefix collision (must NOT match /opt/demo-extra)
            _create_fake_proc_entry(
                proc_root,
                106,
                comm="demo-extra",
                state="S",
                ppid=1,
                exe="/opt/demo-extra/demo-extra",
                cmdline=("/opt/demo-extra/demo-extra",),
            )

            report = find_running_processes(
                "demo",
                install_dir,
                proc_root=proc_root,
                current_pid=200,
            )
            self.assertIsInstance(report, ProcessGuardReport)
            self.assertEqual([p.pid for p in report.processes], [101, 102, 103])
            self.assertEqual(report.processes[0].comm, "my (app) 1")
            self.assertFalse(report.self_hosted)
            self.assertEqual(report.self_pids, ())

    def test_self_hosting_ancestor_detection_and_refusal_to_kill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            _create_fake_proc_entry(
                proc_root,
                300,
                comm="antigravity-ide",
                state="S",
                ppid=1,
                exe="/opt/antigravity-ide/antigravity-ide",
            )
            _create_fake_proc_entry(
                proc_root,
                400,
                comm="bash",
                state="S",
                ppid=300,
                exe="/usr/bin/bash",
            )
            _create_fake_proc_entry(
                proc_root,
                500,
                comm="pkgapps",
                state="R",
                ppid=400,
                exe="/usr/bin/python3",
            )
            _create_fake_proc_entry(
                proc_root,
                600,
                comm="antigravity-ide",
                state="S",
                ppid=300,
                exe="/opt/antigravity-ide/helper",
            )

            ancestors = get_ancestor_pids(500, proc_root=proc_root)
            self.assertEqual(ancestors, {400, 300, 1})

            report = find_running_processes(
                "antigravity-ide",
                Path("/opt/antigravity-ide"),
                proc_root=proc_root,
                current_pid=500,
            )
            self.assertTrue(report.self_hosted)
            self.assertEqual(report.self_pids, (300,))
            self.assertTrue(any(p.pid == 300 and p.is_self_ancestor for p in report.processes))
            self.assertTrue(any(p.pid == 600 and not p.is_self_ancestor for p in report.processes))

            killed: list[tuple[int, int]] = []
            with self.assertRaises(PkgappsError) as ctx:
                terminate_processes(report, kill_fn=lambda pid, sig: killed.append((pid, sig)))
            self.assertEqual(ctx.exception.code, "SELF_HOSTED_APP")
            self.assertEqual(killed, [])

    def test_terminate_processes_sigterm_then_sigkill_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            _create_fake_proc_entry(proc_root, 10, comm="graceful", exe="/opt/demo/a")
            _create_fake_proc_entry(proc_root, 20, comm="stubborn", exe="/opt/demo/b")
            report = find_running_processes("demo", Path("/opt/demo"), proc_root=proc_root, current_pid=99)

            alive = {10, 20}
            signals_sent: list[tuple[int, int]] = []

            def fake_kill(pid: int, sig: int) -> None:
                signals_sent.append((pid, sig))
                if pid == 10 and sig == signal.SIGTERM:
                    alive.discard(10)
                elif pid == 20 and sig == signal.SIGKILL:
                    alive.discard(20)

            terminated, failed = terminate_processes(
                report,
                timeout=0.05,
                kill_fn=fake_kill,
                is_alive_fn=lambda pid: pid in alive,
                sleep_fn=lambda _dt: None,
            )
            self.assertEqual(terminated, [10, 20])
            self.assertEqual(failed, [])
            self.assertIn((10, signal.SIGTERM), signals_sent)
            self.assertIn((20, signal.SIGTERM), signals_sent)
            self.assertIn((20, signal.SIGKILL), signals_sent)
            self.assertNotIn((10, signal.SIGKILL), signals_sent)


class _FakeDBusException(Exception):
    pass


class _FakeObject:
    def __init__(self, props: dict[tuple[str, str], object], *, delete_fn=None) -> None:
        self._props = props
        self._delete_fn = delete_fn

    def Get(self, iface: str, prop: str, dbus_interface: str = "") -> object:
        assert dbus_interface == "org.freedesktop.DBus.Properties"
        return self._props[(iface, prop)]

    def Delete(self, dbus_interface: str = "") -> str:
        if self._delete_fn is None:
            return "/"
        return self._delete_fn()


def _make_fake_dbus_module(*, bus_error: Exception | None = None, collections=None, objects=None):
    mod = types.ModuleType("dbus")
    mod.DBusException = _FakeDBusException  # type: ignore[attr-defined]
    objs = dict(objects or {})
    if collections is not None:
        objs["/org/freedesktop/secrets"] = _FakeObject(
            {("org.freedesktop.Secret.Service", "Collections"): collections}
        )

    class _FakeBus:
        def get_object(self, _bus_name: str, obj_path: str) -> _FakeObject:
            if obj_path not in objs:
                raise _FakeDBusException(f"Object not found: {obj_path}")
            return objs[obj_path]

    def _session_bus() -> _FakeBus:
        if bus_error is not None:
            raise bus_error
        return _FakeBus()

    mod.SessionBus = _session_bus  # type: ignore[attr-defined]
    return mod


class KeyringClientTests(unittest.TestCase):
    def test_mock_keyring_list_and_atomic_purge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mock_file = Path(tmp) / "keyring.json"
            mock_file.write_text(
                json.dumps(
                    [
                        {
                            "path": "/item/1",
                            "label": "Demo Token",
                            "attributes": {"service": "demo"},
                        },
                        {
                            "path": "/item/2",
                            "label": "Keep Token",
                            "attributes": {"service": "other"},
                        },
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"PKGAPPS_MOCK_KEYRING_FILE": str(mock_file)}):
                res = list_keyring_items()
                self.assertIsNone(res.warning)
                self.assertEqual(
                    res.items,
                    (
                        KeyringItem(path="/item/1", label="Demo Token", attributes={"service": "demo"}),
                        KeyringItem(path="/item/2", label="Keep Token", attributes={"service": "other"}),
                    ),
                )

                purge_res = purge_keyring_items(["/item/1"])
                self.assertIsNone(purge_res.warning)
                self.assertEqual(purge_res.purged, ("/item/1",))
                self.assertEqual(purge_res.failed, ())

                remaining = json.loads(mock_file.read_text(encoding="utf-8"))
                self.assertEqual([item["path"] for item in remaining], ["/item/2"])

    def test_corrupt_mock_keyring_and_disabled_dbus_emit_explicit_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            with self.assertLogs("pkgapps", level="WARNING"):
                res = list_keyring_items(mock_file=bad)
            self.assertEqual(res.items, ())
            self.assertIsNotNone(res.warning)

            with (
                patch.dict(os.environ, {"PKGAPPS_DISABLE_LIVE_DBUS": "1"}, clear=False),
                self.assertLogs("pkgapps", level="WARNING"),
            ):
                disabled_res = list_keyring_items()
            self.assertEqual(disabled_res.items, ())
            self.assertIsNotNone(disabled_res.warning)
            self.assertIn("disabled", disabled_res.warning.lower())

    def test_fake_dbus_lists_unlocked_warns_locked_and_handles_session_error(self) -> None:
        unlocked_col = _FakeObject(
            {
                ("org.freedesktop.Secret.Collection", "Locked"): False,
                ("org.freedesktop.Secret.Collection", "Items"): ["/item/a"],
            }
        )
        locked_col = _FakeObject(
            {
                ("org.freedesktop.Secret.Collection", "Locked"): True,
                ("org.freedesktop.Secret.Collection", "Items"): ["/item/b"],
            }
        )
        item_a = _FakeObject(
            {
                ("org.freedesktop.Secret.Item", "Label"): "Alpha",
                ("org.freedesktop.Secret.Item", "Attributes"): {"service": "alpha"},
            },
            delete_fn=lambda: "/",
        )
        fake_dbus = _make_fake_dbus_module(
            collections=["/col/unlocked", "/col/locked"],
            objects={
                "/col/unlocked": unlocked_col,
                "/col/locked": locked_col,
                "/item/a": item_a,
            },
        )
        with self.assertLogs("pkgapps", level="WARNING"):
            res = list_keyring_items(dbus_module=fake_dbus, disable_live_dbus=False)
        self.assertEqual(res.items, (KeyringItem(path="/item/a", label="Alpha", attributes={"service": "alpha"}),))
        self.assertIsNotNone(res.warning)
        self.assertIn("locked", res.warning.lower())

        # Purge prompting path warning + DBus exception handling
        prompt_item = _FakeObject({}, delete_fn=lambda: "/org/freedesktop/secrets/prompt/p1")
        err_dbus = _make_fake_dbus_module(
            objects={"/item/a": item_a, "/item/prompt": prompt_item}
        )
        with self.assertLogs("pkgapps", level="WARNING"):
            purge_res = purge_keyring_items(
                ["/item/a", "/item/prompt"],
                dbus_module=err_dbus,
                disable_live_dbus=False,
            )
        self.assertEqual(purge_res.purged, ("/item/a",))
        self.assertEqual(len(purge_res.failed), 1)
        self.assertEqual(purge_res.failed[0][0], "/item/prompt")
        self.assertIsNotNone(purge_res.warning)

        # Missing D-Bus session
        dead_dbus = _make_fake_dbus_module(bus_error=_FakeDBusException("No D-Bus session"))
        with self.assertLogs("pkgapps", level="WARNING"):
            dead_res = list_keyring_items(dbus_module=dead_dbus, disable_live_dbus=False)
        self.assertEqual(dead_res.items, ())
        self.assertIsNotNone(dead_res.warning)
        self.assertIn("No D-Bus session", dead_res.warning)


if __name__ == "__main__":
    unittest.main()
