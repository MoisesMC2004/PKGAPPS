"""Backward-compatible CLI parser and entrypoint dispatcher for PKGAPPS v2."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass

from pkgapps.config import load_config
from pkgapps.errors import ValidationError
from pkgapps.logging_util import configure_logging
from pkgapps.tui import InteractiveTuiPrompter, is_tty, render_banner
from pkgapps.workflows import (
    NonInteractivePrompter,
    WorkflowDeps,
    build_default_deps,
    workflow_delete,
    workflow_hook_remove,
    workflow_init,
    workflow_install,
    workflow_list,
    workflow_sync_db,
    workflow_update,
)

_ACTION_FLAGS: dict[str, str] = {
    "-h": "help",
    "--help": "help",
    "-l": "list",
    "--list": "list",
    "-i": "install",
    "--install": "install",
    "-u": "update",
    "--update": "update",
    "-d": "delete",
    "--delete": "delete",
    "-r": "delete",
    "--remove": "delete",
    "--init": "init",
    "--sync-db": "sync_db",
    "--sync-repo": "sync_db",
    "--hook-upgrade": "hook_upgrade",
    "--hook-remove": "hook_remove",
    "--uninstall-all": "uninstall_all",
}


@dataclass(frozen=True)
class CliCommand:
    """Parsed, conflict-validated CLI command."""

    action: str
    targets: tuple[str, ...] = ()
    data_mode: str = ""
    all_apps: bool = False
    auto_yes: bool = False
    refresh_icon: bool = False
    force_check: bool = False
    allow_http: bool = False
    suid_sandbox: bool = False
    debug: bool = False
    verbose: bool = False


def format_help() -> str:
    """Return full CLI usage and flag reference."""
    return (
        "pkgapps — Precompiled Linux (.tar.* / .AppImage) package manager for Pacman\n"
        "\n"
        "Usage:\n"
        "  pkgapps                          Open interactive Home TUI\n"
        "  pkgapps -i <URL|file> [...]      Install from URL(s) or local archive(s)\n"
        "  pkgapps -u [app...]              Update tracked apps (-a all, -y yes)\n"
        "  pkgapps -d [app...]              Uninstall tracked apps (-k keep, -fr wipe)\n"
        "  pkgapps -l                       List tracked applications\n"
        "\n"
        "Actions:\n"
        "  -i, --install [URL|file...]      Install package(s) from URL or local file\n"
        "  -u, --update [app...]            Check and update tracked applications\n"
        "  -d, --delete, -r, --remove       Uninstall tracked application(s)\n"
        "  -l, --list                       Display table of tracked applications\n"
        "  --init                           Verify dependencies and migrate legacy config\n"
        "  --sync-db, --sync-repo           Reconcile local DB and sync only [myapps]\n"
        "  --hook-upgrade                   Unattended Omarchy post-update upgrade run\n"
        "  --hook-remove                    Silent ALPM post-remove hook (reads stdin)\n"
        "  --uninstall-all                  Uninstall all tracked applications\n"
        "  -h, --help                       Show this help message\n"
        "\n"
        "Modifiers:\n"
        "  -k, --keep, -kd, -dk             Delete app while keeping $HOME user data\n"
        "  -p, --purge, -fr, --factory-reset, -dp, -pd\n"
        "                                   Delete app with hardened Factory Reset\n"
        "  -a, --all                        Select all tracked applications\n"
        "  -y, --yes, --noconfirm           Skip interactive confirmation prompts\n"
        "  --refresh-icon                   Re-detect icon instead of reusing pinned cache\n"
        "  --force-check                    Re-inspect unversioned/remote artifacts\n"
        "  --allow-http                     Permit plain http:// URLs and redirects\n"
        "  --suid-sandbox                   Apply 4755 SUID to verified ELF chrome-sandbox\n"
        "  --debug                          Enable debug logging to stderr and log file\n"
        "  --verbose                        Enable verbose info logging to stderr\n"
    )


def _set_action(current: str, requested: str, flag: str) -> str:
    if current and current != requested:
        raise ValidationError(
            "CONFLICTING_FLAGS",
            f"Conflicting action flag {flag!r}: action already set to {current!r}.",
        )
    return requested


def _set_data_mode(current: str, requested: str, flag: str) -> str:
    if current and current != requested:
        raise ValidationError(
            "CONFLICTING_FLAGS",
            f"Conflicting data-mode flag {flag!r}: mode already set to {current!r}.",
        )
    return requested


def parse_cli_args(argv: Sequence[str]) -> CliCommand:
    """Parse CLI arguments strictly, fixing -fr/-k without -d and rejecting conflicts."""
    action = ""
    data_mode = ""
    all_apps = False
    auto_yes = False
    refresh_icon = False
    force_check = False
    allow_http = False
    suid_sandbox = False
    debug = False
    verbose = False
    targets: list[str] = []

    idx = 0
    items = list(argv)
    while idx < len(items):
        token = items[idx]
        if token == "--":
            targets.extend(items[idx + 1 :])
            break
        if token in _ACTION_FLAGS:
            action = _set_action(action, _ACTION_FLAGS[token], token)
        elif token in {"-iy", "-yi"}:
            action = _set_action(action, "install", token)
            auto_yes = True
        elif token in {"-ua", "-au"}:
            action = _set_action(action, "update", token)
            all_apps = True
        elif token in {"-uy", "-yu"}:
            action = _set_action(action, "update", token)
            auto_yes = True
        elif token in {"-uay", "-uya", "-auy", "-ayu", "-yua", "-yau"}:
            action = _set_action(action, "update", token)
            all_apps = True
            auto_yes = True
        elif token in {"-dk", "-kd"}:
            action = _set_action(action, "delete", token)
            data_mode = _set_data_mode(data_mode, "keep", token)
        elif token in {"-dp", "-pd"}:
            action = _set_action(action, "delete", token)
            data_mode = _set_data_mode(data_mode, "wipe", token)
        elif token in {"-k", "--keep", "--keep-data"}:
            data_mode = _set_data_mode(data_mode, "keep", token)
            if not action:
                action = "delete"
            elif action not in {"delete", "uninstall_all"}:
                raise ValidationError(
                    "CONFLICTING_FLAGS",
                    f"Modifier {token!r} is only valid with delete actions, not {action!r}.",
                )
        elif token in {"-p", "--purge", "--reset", "--factory-reset", "--wipe", "-fr"}:
            data_mode = _set_data_mode(data_mode, "wipe", token)
            if not action:
                action = "delete"
            elif action not in {"delete", "uninstall_all"}:
                raise ValidationError(
                    "CONFLICTING_FLAGS",
                    f"Modifier {token!r} is only valid with delete actions, not {action!r}.",
                )
        elif token in {"-a", "--all"}:
            all_apps = True
        elif token in {"-y", "--yes", "--noconfirm"}:
            auto_yes = True
        elif token == "--refresh-icon":
            refresh_icon = True
        elif token == "--force-check":
            force_check = True
        elif token == "--allow-http":
            allow_http = True
        elif token == "--suid-sandbox":
            suid_sandbox = True
        elif token == "--debug":
            debug = True
        elif token == "--verbose":
            verbose = True
        elif token.startswith("-") and token != "-":
            raise ValidationError("UNKNOWN_OPTION", f"Unknown option {token!r}. Run 'pkgapps --help' for usage.")
        else:
            targets.append(token)
        idx += 1

    if data_mode and action not in {"delete", "uninstall_all"}:
        raise ValidationError(
            "CONFLICTING_FLAGS",
            f"Data-mode modifier ({data_mode}) cannot be combined with action {action!r}.",
        )

    if not action:
        action = "install" if targets else "home"

    return CliCommand(
        action=action,
        targets=tuple(targets),
        data_mode=data_mode,
        all_apps=all_apps,
        auto_yes=auto_yes,
        refresh_icon=refresh_icon,
        force_check=force_check,
        allow_http=allow_http,
        suid_sandbox=suid_sandbox,
        debug=debug,
        verbose=verbose,
    )


def run_home_tui(*, deps: WorkflowDeps, prompter: InteractiveTuiPrompter) -> int:
    """Interactive Home dashboard matching Omarchy layout and shortcuts."""
    shortcuts = {"i": "install", "u": "update", "d": "delete", "v": "list", "?": "help", "q": "quit"}
    while True:
        apps = deps.state_store.load()
        total = len(apps)
        app_word = "application" if total == 1 else "applications"

        sys.stdout.write(render_banner("Interactive Package Manager & System Installer", use_color=is_tty()) + "\n\n")
        prompter.show_table(
            "Environment",
            [
                ("Pacman Repository", f"[{deps.config.repo_name}] ({deps.config.repo_dir})"),
                ("Apps Base Path", f"{deps.config.app_base_dir}/[app-name]"),
                ("Managed Packages", f"{total} {app_word}"),
            ],
        )
        idx, shortcut = prompter.prompt_buttons(
            "Choose an action:",
            ("Install", "Update", "Delete", "Quit"),
            hint="i Install • u Update • d Delete • v List Apps • ? Help • q Quit",
            shortcuts=shortcuts,
        )
        chosen = shortcuts.get(shortcut) if shortcut else ("install", "update", "delete", "quit")[idx]
        if chosen == "quit":
            return 0
        if chosen == "help":
            sys.stdout.write(format_help() + "\n")
            prompter.wait_for_key()
        elif chosen == "list":
            workflow_list(deps=deps, prompter=prompter)
            prompter.wait_for_key()
        elif chosen == "install":
            src = prompter.prompt_text("Download URL or local package file")
            if src:
                workflow_install(src, deps=deps, prompter=prompter)
                prompter.wait_for_key()
        elif chosen == "update":
            rc = workflow_update((), deps=deps, prompter=prompter)
            if rc != 2:
                prompter.wait_for_key()
        elif chosen == "delete":
            rc = workflow_delete((), deps=deps, prompter=prompter)
            if rc != 2:
                prompter.wait_for_key()


def main(argv: Sequence[str] | None = None) -> int:
    """Main CLI entrypoint."""
    raw_args = sys.argv[1:] if argv is None else argv
    try:
        cmd = parse_cli_args(raw_args)
    except ValidationError as exc:
        sys.stderr.write(f"error: {exc.message}\n")
        return 1

    if cmd.action == "help":
        sys.stdout.write(format_help())
        return 0

    config = load_config()
    deps = build_default_deps(config)

    # ALPM post-remove hook MUST stay fast and emit zero bytes on unrelated *-bin removals.
    if cmd.action == "hook_remove":
        return workflow_hook_remove(sys.stdin.read().splitlines(), deps=deps)

    configure_logging(config.log_file, debug=cmd.debug, verbose=cmd.verbose)
    deps.state_store.migrate_if_needed()

    interactive_ok = is_tty(sys.stdin) and is_tty(sys.stdout) and not cmd.auto_yes
    if cmd.action == "home":
        prompter_tui = InteractiveTuiPrompter()
        return run_home_tui(deps=deps, prompter=prompter_tui)

    prompter: InteractiveTuiPrompter | NonInteractivePrompter
    if cmd.action in {"hook_upgrade", "sync_db"} or not interactive_ok:
        prompter = NonInteractivePrompter(auto_yes=cmd.auto_yes or cmd.action == "hook_upgrade")
    else:
        prompter = InteractiveTuiPrompter()

    if cmd.action == "init":
        return workflow_init(deps=deps, prompter=prompter)
    if cmd.action == "list":
        return workflow_list(deps=deps, prompter=prompter)
    if cmd.action == "sync_db":
        return workflow_sync_db(deps=deps, prompter=prompter)
    if cmd.action == "hook_upgrade":
        return workflow_update(
            (),
            deps=deps,
            prompter=prompter,
            all_apps=True,
            auto_yes=True,
            unattended=True,
            refresh_icon=cmd.refresh_icon,
            force_check=cmd.force_check,
            allow_http=cmd.allow_http,
            suid_sandbox=cmd.suid_sandbox,
        )
    if cmd.action == "install":
        targets = cmd.targets
        if not targets:
            src = prompter.prompt_text("Download URL or local package file")
            if not src:
                return 2
            targets = (src,)
        failed = 0
        for src in targets:
            rc = workflow_install(
                src,
                deps=deps,
                prompter=prompter,
                allow_http=cmd.allow_http,
                suid_sandbox=cmd.suid_sandbox,
                refresh_icon=cmd.refresh_icon,
                auto_yes=cmd.auto_yes,
            )
            if rc == 2 and len(targets) == 1:
                return 2
            if rc != 0:
                failed += 1
        return 1 if failed > 0 else 0
    if cmd.action == "update":
        rc = workflow_update(
            cmd.targets,
            deps=deps,
            prompter=prompter,
            all_apps=cmd.all_apps,
            auto_yes=cmd.auto_yes,
            unattended=cmd.auto_yes and not interactive_ok,
            force_check=cmd.force_check,
            refresh_icon=cmd.refresh_icon,
            allow_http=cmd.allow_http,
            suid_sandbox=cmd.suid_sandbox,
        )
        return rc
    if cmd.action in {"delete", "uninstall_all"}:
        return workflow_delete(
            cmd.targets,
            deps=deps,
            prompter=prompter,
            data_mode=cmd.data_mode,
            all_apps=cmd.all_apps or cmd.action == "uninstall_all",
            auto_yes=cmd.auto_yes,
        )
    return 1
