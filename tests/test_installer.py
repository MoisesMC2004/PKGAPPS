"""Tests for hardened install.sh, shell completions, sudo() cleanup, and isolated DESTDIR deployment."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

WORKTREE = Path(__file__).resolve().parents[1]
INSTALL_SH = WORKTREE / "install.sh"
COMP_BASH = WORKTREE / "completions" / "pkgapps.bash"
COMP_ZSH = WORKTREE / "completions" / "_pkgapps"
COMP_FISH = WORKTREE / "completions" / "pkgapps.fish"


class InstallerStaticAndSyntaxTests(unittest.TestCase):
    def test_syntax_and_no_forbidden_patterns(self) -> None:
        self.assertTrue(INSTALL_SH.is_file())
        self.assertTrue(COMP_BASH.is_file())
        self.assertTrue(COMP_ZSH.is_file())
        self.assertTrue(COMP_FISH.is_file())

        for script in (INSTALL_SH, COMP_BASH):
            proc = subprocess.run(["bash", "-n", str(script)], shell=False, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {script}: {proc.stderr}")

        zsh_bin = shutil.which("zsh")
        if zsh_bin:
            proc = subprocess.run([zsh_bin, "-n", str(COMP_ZSH)], shell=False, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        fish_bin = shutil.which("fish")
        if fish_bin:
            proc = subprocess.run([fish_bin, "-n", str(COMP_FISH)], shell=False, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        text = INSTALL_SH.read_text(encoding="utf-8")
        for forbidden in (
            "libsecret",
            "/var/lib/pacman/local",
            "sudo pacman -Sy",
            "sudo curl -o",
            "sudo() {",
            "function sudo",
            "$USER:$USER",
        ):
            self.assertNotIn(forbidden, text, f"Forbidden pattern found in install.sh: {forbidden!r}")
        self.assertIn("id -gn", text)
        self.assertIn(".pkgapps-repo", text)

        required_flags = (
            "--sync-db",
            "--refresh-icon",
            "--force-check",
            "--allow-http",
            "--suid-sandbox",
            "--debug",
            "--verbose",
        )
        for comp in (COMP_BASH, COMP_ZSH, COMP_FISH):
            comp_text = comp.read_text(encoding="utf-8")
            self.assertIn("state.json", comp_text, f"{comp.name} must read state.json")
            self.assertIn("sources.conf", comp_text, f"{comp.name} must fall back to sources.conf")
            for flag in required_flags:
                needle = f"-l {flag[2:]}" if comp == COMP_FISH else flag
                self.assertIn(needle, comp_text, f"{comp.name} missing flag {flag}")


class InstallerHelperAndDeployTests(unittest.TestCase):
    def _run_sourced(self, script_body: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        full_env = dict(os.environ)
        if env:
            full_env.update(env)
        return subprocess.run(
            ["bash", "-c", f'set -euo pipefail; source "$1"; {script_body}', "--", str(INSTALL_SH)],
            shell=False,
            capture_output=True,
            text=True,
            env=full_env,
            check=False,
        )

    def test_path_and_repo_name_validation_rejects_dangerous_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = str(Path(tmp) / "home")
            env = {"HOME": fake_home}
            bad_repos = ("/", "/var/cache", "/var", "/etc", "/usr", "/usr/local", "/opt", fake_home, "myapps", "../evil", "/var/cache/my*apps", "/var/cache/my apps")
            for bad in bad_repos:
                proc = self._run_sourced(f'validate_safe_path REPO_DIR "{bad}"', env=env)
                self.assertNotEqual(proc.returncode, 0, f"REPO_DIR={bad!r} should have been rejected")

            for bad_app in ("/", "/usr", "/etc", fake_home, "opt", "../opt"):
                proc = self._run_sourced(f'validate_safe_path APP_BASE_DIR "{bad_app}"', env=env)
                self.assertNotEqual(proc.returncode, 0, f"APP_BASE_DIR={bad_app!r} should have been rejected")

            for bad_bin in ("/", fake_home, "bin/pkgapps", "/usr/local/bin/"):
                proc = self._run_sourced(f'validate_safe_path BIN_PATH "{bad_bin}"', env=env)
                self.assertNotEqual(proc.returncode, 0, f"BIN_PATH={bad_bin!r} should have been rejected")

            for bad_name in ("../bad", "Bad Name", ""):
                proc = self._run_sourced(f'validate_repo_name "{bad_name}"', env=env)
                self.assertNotEqual(proc.returncode, 0, f"REPO_NAME={bad_name!r} should have been rejected")

            self.assertEqual(self._run_sourced('validate_safe_path REPO_DIR "/var/cache/myapps"', env=env).returncode, 0)
            self.assertEqual(self._run_sourced('validate_safe_path APP_BASE_DIR "/opt"', env=env).returncode, 0)
            self.assertEqual(self._run_sourced('validate_safe_path BIN_PATH "/usr/local/bin/pkgapps"', env=env).returncode, 0)
            self.assertEqual(self._run_sourced('validate_repo_name "myapps"', env=env).returncode, 0)

    def test_safe_remove_repo_dir_requires_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"HOME": str(root / "home")}
            unmarked = root / "cache" / "myapps"
            unmarked.mkdir(parents=True)
            (unmarked / "keep.txt").write_text("important", encoding="utf-8")

            proc_refuse = self._run_sourced(f'NO_SUDO=1; safe_remove_repo_dir "{unmarked}"', env=env)
            self.assertNotEqual(proc_refuse.returncode, 0)
            self.assertTrue((unmarked / "keep.txt").exists())

            (unmarked / ".pkgapps-repo").write_text("pkgapps\n", encoding="utf-8")
            proc_ok = self._run_sourced(f'NO_SUDO=1; safe_remove_repo_dir "{unmarked}"', env=env)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertFalse(unmarked.exists())

    def test_clean_legacy_sudo_hooks_idempotent_and_preserves_user_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            bashrc = fake_home / ".bashrc"
            zshrc = fake_home / ".zshrc"
            fish_conf = fake_home / ".config" / "fish" / "conf.d" / "pkgapps.fish"
            fish_mixed = fake_home / ".config" / "fish" / "functions" / "sudo.fish"
            fish_conf.parent.mkdir(parents=True)
            fish_mixed.parent.mkdir(parents=True)

            before_bash = "export EDITOR=nvim\n# user line before\n"
            after_bash = "\nalias ll='ls -la'\n"
            bashrc.write_text(
                before_bash
                + "# --- pkgapps auto-updater start ---\n"
                + "sudo() {\n  echo old\n}\n"
                + "# --- pkgapps auto-updater end ---\n"
                + after_bash,
                encoding="utf-8",
            )
            zshrc.write_text(
                "setopt autocd\n"
                "# >>> pkgapps auto-updater >>>\n"
                "sudo() { command sudo \"$@\"; }\n"
                "# <<< pkgapps auto-updater <<<\n"
                "export PATH=$HOME/.local/bin:$PATH\n",
                encoding="utf-8",
            )
            fish_conf.write_text(
                "# --- pkgapps auto-updater (Fish) start ---\n"
                "function sudo --wraps=sudo\n  command sudo $argv\nend\n"
                "# --- pkgapps auto-updater (Fish) end ---\n",
                encoding="utf-8",
            )
            fish_mixed.write_text(
                "# custom user note\n"
                "# --- pkgapps auto-updater (Fish) start ---\n"
                "function sudo --wraps=sudo\n  command sudo $argv\nend\n"
                "# --- pkgapps auto-updater (Fish) end ---\n"
                "set -gx CUSTOM_VAR 1\n",
                encoding="utf-8",
            )

            # Run twice to assert idempotency.
            for _ in range(2):
                proc = self._run_sourced("clean_legacy_sudo_hooks", env={"HOME": str(fake_home)})
                self.assertEqual(proc.returncode, 0, proc.stderr)

            new_bash = bashrc.read_text(encoding="utf-8")
            self.assertIn("export EDITOR=nvim", new_bash)
            self.assertIn("alias ll='ls -la'", new_bash)
            self.assertNotIn("pkgapps auto-updater", new_bash)
            self.assertNotIn("sudo()", new_bash)

            new_zsh = zshrc.read_text(encoding="utf-8")
            self.assertIn("setopt autocd", new_zsh)
            self.assertIn("export PATH=$HOME/.local/bin:$PATH", new_zsh)
            self.assertNotIn("pkgapps auto-updater", new_zsh)
            self.assertNotIn("sudo()", new_zsh)

            self.assertFalse(fish_conf.exists(), "Hook-only pkgapps.fish should be removed")
            new_mixed = fish_mixed.read_text(encoding="utf-8")
            self.assertIn("# custom user note", new_mixed)
            self.assertIn("set -gx CUSTOM_VAR 1", new_mixed)
            self.assertNotIn("function sudo", new_mixed)

    def test_deploy_only_destdir_and_isolated_execution_uses_installed_lib(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            destdir = root / "dest"
            pconf_file = destdir / "etc" / "pacman.conf"
            pconf_file.parent.mkdir(parents=True)
            pconf_file.write_text("[options]\nArchitecture = auto\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    "bash",
                    str(INSTALL_SH),
                    "--deploy-only",
                    "--no-sudo",
                    "--destdir",
                    str(destdir),
                    "--lib-dir",
                    "/usr/local/lib/pkgapps",
                    "--bin-path",
                    "/usr/local/bin/pkgapps",
                    "--repo-name",
                    "myapps",
                    "--repo-dir",
                    "/var/cache/myapps",
                    "--app-base-dir",
                    "/opt",
                    "--conf",
                    "/etc/pkgapps.conf",
                    "--pacman-conf",
                    "/etc/pacman.conf",
                    "--hooks-dir",
                    "/etc/pacman.d/hooks",
                ],
                shell=False,
                capture_output=True,
                text=True,
                env={**os.environ, "HOME": str(fake_home), "PKGAPPS_NO_TTY": "1"},
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

            staged_bin = destdir / "usr" / "local" / "bin" / "pkgapps"
            staged_init = destdir / "usr" / "local" / "lib" / "pkgapps" / "pkgapps" / "__init__.py"
            self.assertTrue(staged_bin.is_file())
            self.assertTrue(staged_init.is_file())
            self.assertTrue(stat.S_IMODE(staged_bin.stat().st_mode) & 0o111)
            self.assertEqual(staged_bin.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/python3")

            self.assertTrue((destdir / "var" / "cache" / "myapps" / ".pkgapps-repo").is_file())
            hook_file = destdir / "etc" / "pacman.d" / "hooks" / "myapps-cleanup.hook"
            self.assertTrue(hook_file.is_file())
            self.assertIn("/usr/local/bin/pkgapps --hook-remove", hook_file.read_text(encoding="utf-8"))
            self.assertIn("[myapps]", pconf_file.read_text(encoding="utf-8"))

            # Copy /usr/local to an isolated prefix with NO src/ anywhere above it.
            isolated = root / "isolated_prefix"
            shutil.copytree(destdir / "usr" / "local", isolated)
            iso_bin = isolated / "bin" / "pkgapps"
            help_proc = subprocess.run(
                [str(iso_bin), "--help"],
                cwd=str(root),
                env={"PATH": "/usr/bin:/bin", "HOME": str(fake_home), "PYTHONPATH": ""},
                shell=False,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
            self.assertEqual(help_proc.stderr, "")
            self.assertIn("--sync-db", help_proc.stdout)

            # Verify imported pkgapps.__file__ resolves strictly inside isolated/lib/pkgapps.
            expected_pkg_dir = (isolated / "lib" / "pkgapps" / "pkgapps").resolve()
            probe_proc = subprocess.run(
                [
                    "/usr/bin/python3",
                    "-c",
                    (
                        "import importlib.machinery, importlib.util, pathlib, sys; "
                        f"bin_p = pathlib.Path({str(iso_bin)!r}); "
                        "loader = importlib.machinery.SourceFileLoader('pkgapps_launcher', str(bin_p)); "
                        "spec = importlib.util.spec_from_loader('pkgapps_launcher', loader); "
                        "m = importlib.util.module_from_spec(spec); "
                        "loader.exec_module(m); "
                        "import pkgapps; print(pathlib.Path(pkgapps.__file__).resolve().parent)"
                    ),
                ],
                cwd=str(root),
                env={"PATH": "/usr/bin:/bin", "HOME": str(fake_home), "PYTHONPATH": ""},
                shell=False,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(probe_proc.returncode, 0, probe_proc.stderr)
            self.assertEqual(Path(probe_proc.stdout.strip()), expected_pkg_dir)

    def test_remote_tarball_deploy_mode_via_file_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tarball = root / "pkgapps-v2.tar.gz"
            with tarfile.open(tarball, "w:gz") as tf:
                for rel in ("src", "bin", "completions"):
                    tf.add(WORKTREE / rel, arcname=f"PKGAPPS-master/{rel}")

            destdir = root / "remote_dest"
            fake_home = root / "home"
            fake_home.mkdir()
            proc = subprocess.run(
                [
                    "bash",
                    str(INSTALL_SH),
                    "--deploy-only",
                    "--no-sudo",
                    "--destdir",
                    str(destdir),
                    "--lib-dir",
                    "/usr/local/lib/pkgapps",
                    "--bin-path",
                    "/usr/local/bin/pkgapps",
                    "--repo-dir",
                    str(root / "repo"),
                    "--conf",
                    str(root / "etc" / "pkgapps.conf"),
                    "--pacman-conf",
                    str(root / "etc" / "pacman.conf"),
                    "--hooks-dir",
                    str(root / "etc" / "pacman.d" / "hooks"),
                ],
                shell=False,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "HOME": str(fake_home),
                    "PKGAPPS_NO_TTY": "1",
                    "PKGAPPS_FORCE_REMOTE": "1",
                    "PKGAPPS_ARCHIVE_URL": tarball.resolve().as_uri(),
                },
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            self.assertTrue((destdir / "usr" / "local" / "bin" / "pkgapps").is_file())
            self.assertTrue((destdir / "usr" / "local" / "lib" / "pkgapps" / "pkgapps" / "cli.py").is_file())

    def test_bash_completion_reads_state_json_and_falls_back_to_sources_conf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cfg_dir = home / ".config" / "myapps"
            cfg_dir.mkdir(parents=True)
            conf = root / "pkgapps.conf"
            conf.write_text('REPO_NAME="myapps"\n', encoding="utf-8")

            # state.json takes precedence
            (cfg_dir / "state.json").write_text(
                json.dumps({"schema_version": 1, "apps": {"alpha": {}, "beta": {}}}),
                encoding="utf-8",
            )
            (cfg_dir / "sources.conf").write_text("legacy|https://example.com\n", encoding="utf-8")
            out_state = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'source "{COMP_BASH}"; COMP_WORDS=(pkgapps -u ""); COMP_CWORD=2; _pkgapps_bash; printf "%s\\n" "${{COMPREPLY[@]}}"',
                ],
                env={**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "PKGAPPS_CONF": str(conf)},
                shell=False,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(sorted(out_state.stdout.split()), ["alpha", "beta"])

            # Fallback to sources.conf when state.json is missing
            (cfg_dir / "state.json").unlink()
            out_legacy = subprocess.run(
                [
                    "bash",
                    "-c",
                    f'source "{COMP_BASH}"; COMP_WORDS=(pkgapps -d ""); COMP_CWORD=2; _pkgapps_bash; printf "%s\\n" "${{COMPREPLY[@]}}"',
                ],
                env={**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "PKGAPPS_CONF": str(conf)},
                shell=False,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(out_legacy.stdout.split(), ["legacy"])


if __name__ == "__main__":
    unittest.main()
