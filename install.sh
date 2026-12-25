#!/usr/bin/env bash
set -euo pipefail

# Hardened installer, updater, migrator, and uninstaller for PKGAPPS v2 (Python 3).

SCRIPT_SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
DEFAULT_ARCHIVE_URL="https://github.com/MoisesMC2004/PKGAPPS/archive/refs/heads/master.tar.gz"
DEFAULT_REPO_NAME="myapps"
DEFAULT_REPO_DIR="/var/cache/myapps"
DEFAULT_LIB_DIR="/usr/local/lib/pkgapps"
DEFAULT_BIN_PATH="/usr/local/bin/pkgapps"
DEFAULT_APP_DIR="/opt"

REQUIRED_PKGS=(
    "curl"
    "tar"
    "base-devel"
    "chafa"
    "file"
    "librsvg"
    "imagemagick"
    "xz"
    "zstd"
    "bzip2"
    "squashfs-tools"
    "python"
    "python-dbus"
    "desktop-file-utils"
    "gtk-update-icon-cache"
)

REPO_NAME="${DEFAULT_REPO_NAME}"
REPO_DIR="${DEFAULT_REPO_DIR}"
LIB_DIR="${DEFAULT_LIB_DIR}"
BIN_PATH="${DEFAULT_BIN_PATH}"
APP_BASE_DIR="${DEFAULT_APP_DIR}"
GLOBAL_CONF="${PKGAPPS_CONF:-/etc/pkgapps.conf}"
PACMAN_CONF="${PKGAPPS_PACMAN_CONF:-/etc/pacman.conf}"
PACMAN_HOOKS_DIR="${PKGAPPS_HOOKS_DIR:-/etc/pacman.d/hooks}"
PACMAN_SYNC_DIR="${PKGAPPS_PACMAN_SYNC_DIR:-/var/lib/pacman/sync}"
DESTDIR=""
NO_SUDO=0

PYTHON_BIN="/usr/bin/python3"
if [ ! -x "$PYTHON_BIN" ]; then
    PYTHON_BIN="$(command -v python3 || true)"
fi

OLD_REPO_NAME="$REPO_NAME"
OLD_REPO_DIR="$REPO_DIR"
OLD_LIB_DIR="$LIB_DIR"
OLD_BIN_PATH="$BIN_PATH"
OLD_APP_BASE_DIR="$APP_BASE_DIR"
IS_INSTALLED=0

# Colors (only when stdout is a TTY)
if [ -t 1 ] && [ "${PKGAPPS_NO_TTY:-0}" != "1" ]; then
    C_RESET=$'\033[0m'
    C_CYAN=$'\033[38;2;0;240;255m'
    C_GREEN=$'\033[38;2;166;227;161m'
    C_YELLOW=$'\033[38;2;249;226;175m'
    C_RED=$'\033[38;2;243;139;168m'
    C_DIM=$'\033[38;2;108;112;134m'
else
    C_RESET=""
    C_CYAN=""
    C_GREEN=""
    C_YELLOW=""
    C_RED=""
    C_DIM=""
fi

die() {
    printf '%sError: %s%s\n' "$C_RED" "$1" "$C_RESET" >&2
    exit 1
}

info() {
    printf '%s::%s %s\n' "$C_CYAN" "$C_RESET" "$1"
}

warn() {
    printf '%sWarning:%s %s\n' "$C_YELLOW" "$C_RESET" "$1" >&2
}

run_priv() {
    if [ "$NO_SUDO" -eq 1 ] || [ "${EUID:-$(id -u)}" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

prefixed_path() {
    local target="$1"
    if [ -n "$DESTDIR" ]; then
        printf '%s%s\n' "${DESTDIR%/}" "$target"
    else
        printf '%s\n' "$target"
    fi
}

validate_repo_name() {
    local name="${1:-}"
    if [[ ! "$name" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; then
        echo "Invalid REPO_NAME: '$name' (must match ^[a-z0-9][a-z0-9._-]*$)" >&2
        return 1
    fi
    return 0
}

validate_safe_path() {
    local kind="$1"
    local raw="${2:-}"
    local home_norm="${HOME%/}"

    if [ -z "$raw" ]; then
        echo "Empty path for ${kind}" >&2
        return 1
    fi
    if [[ "$raw" != /* ]]; then
        echo "Path for ${kind} must be absolute: '${raw}'" >&2
        return 1
    fi
    if [[ ! "$raw" =~ ^[A-Za-z0-9._/@:+-]+$ ]]; then
        echo "Path for ${kind} contains disallowed characters: '${raw}'" >&2
        return 1
    fi
    if [[ "$raw" == *"/../"* || "$raw" == */.. || "$raw" == "/.." ]]; then
        echo "Path for ${kind} must not contain '..': '${raw}'" >&2
        return 1
    fi

    if [ "$kind" = "BIN_PATH" ]; then
        if [[ "$raw" == */ ]]; then
            echo "BIN_PATH must point to a file, not a directory: '${raw}'" >&2
            return 1
        fi
    fi

    local norm="${raw%/}"
    [ -z "$norm" ] && norm="/"

    case "$norm" in
        /|/bin|/boot|/dev|/etc|/home|/lib|/lib64|/proc|/root|/run|/sbin|/sys|/tmp|/usr|/usr/bin|/usr/lib|/usr/local|/usr/local/bin|/usr/local/lib|/var|/var/cache|/var/lib)
            echo "Refusing dangerous system path for ${kind}: '${raw}'" >&2
            return 1
            ;;
    esac

    if [ -n "$home_norm" ] && [ "$norm" = "$home_norm" ]; then
        echo "Refusing HOME directory itself for ${kind}: '${raw}'" >&2
        return 1
    fi

    if [ "$kind" = "REPO_DIR" ] && [ "$norm" = "/opt" ]; then
        echo "Refusing /opt as REPO_DIR" >&2
        return 1
    fi
    return 0
}

validate_all_paths() {
    validate_repo_name "$REPO_NAME"
    validate_safe_path "REPO_DIR" "$REPO_DIR"
    validate_safe_path "LIB_DIR" "$LIB_DIR"
    validate_safe_path "BIN_PATH" "$BIN_PATH"
    validate_safe_path "APP_BASE_DIR" "$APP_BASE_DIR"
}

safe_remove_repo_dir() {
    local target="$1"
    validate_safe_path "REPO_DIR" "$target" || return 1
    if [ ! -d "$target" ]; then
        return 0
    fi
    if [ ! -f "${target}/.pkgapps-repo" ]; then
        echo "Refusing to remove '${target}': missing .pkgapps-repo marker file." >&2
        return 1
    fi
    run_priv rm -rf -- "$target"
}

parse_existing_conf() {
    local conf_file="$1"
    [ -f "$conf_file" ] || return 0
    local line key val
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        [[ "$line" =~ ^([A-Z_]+)=(.*)$ ]] || continue
        key="${BASH_REMATCH[1]}"
        val="${BASH_REMATCH[2]}"
        val="${val#\"}"
        val="${val%\"}"
        val="${val#\'}"
        val="${val%\'}"
        case "$key" in
            REPO_NAME) REPO_NAME="$val" ;;
            REPO_DIR) REPO_DIR="$val" ;;
            LIB_DIR) LIB_DIR="$val" ;;
            BIN_PATH) BIN_PATH="$val" ;;
            APP_BASE_DIR) APP_BASE_DIR="$val" ;;
        esac
    done < "$conf_file"
}

load_existing_state() {
    if [ -f "$GLOBAL_CONF" ]; then
        parse_existing_conf "$GLOBAL_CONF"
        IS_INSTALLED=1
    elif [ -x "$DEFAULT_BIN_PATH" ]; then
        IS_INSTALLED=1
    fi
    OLD_REPO_NAME="$REPO_NAME"
    OLD_REPO_DIR="$REPO_DIR"
    OLD_LIB_DIR="$LIB_DIR"
    OLD_BIN_PATH="$BIN_PATH"
    OLD_APP_BASE_DIR="$APP_BASE_DIR"
}

is_omarchy_system() {
    [ -d "${HOME}/.local/share/omarchy" ] \
        || [ -d "/usr/share/omarchy" ] \
        || command -v omarchy-update >/dev/null 2>&1 \
        || command -v omarchy-hook >/dev/null 2>&1
}

clean_legacy_sudo_hooks() {
    [ -x "$PYTHON_BIN" ] || die "Python 3 (/usr/bin/python3) is required."
    "$PYTHON_BIN" - "$HOME" <<'PY'
import os
import re
import sys
import tempfile
from pathlib import Path

home = Path(sys.argv[1])
targets = [
    (home / ".bashrc", False),
    (home / ".zshrc", False),
    (home / ".config" / "fish" / "conf.d" / "pkgapps.fish", True),
    (home / ".config" / "fish" / "functions" / "sudo.fish", True),
]

block_patterns = [
    re.compile(r"(?ms)^[ \t]*# >>> pkgapps auto-updater >>>.*?^[ \t]*# <<< pkgapps auto-updater <<<[ \t]*\n?"),
    re.compile(r"(?ms)^[ \t]*# --- pkgapps auto-updater start ---.*?^[ \t]*# --- pkgapps auto-updater end ---[ \t]*\n?"),
    re.compile(r"(?ms)^[ \t]*# --- pkgapps auto-updater \(Fish\) start ---.*?^[ \t]*# --- pkgapps auto-updater \(Fish\) end ---[ \t]*\n?"),
]

for path, remove_if_empty in targets:
    if not path.is_file():
        continue
    original = path.read_text(encoding="utf-8", errors="replace")
    updated = original
    for pat in block_patterns:
        updated = pat.sub("", updated)
    if updated == original:
        continue
    updated = re.sub(r"\n{3,}", "\n\n", updated)
    if remove_if_empty and not updated.strip():
        path.unlink()
        continue
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, path.stat().st_mode & 0o777)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
PY
}

cleanup_legacy_omarchy_hooks() {
    local legacy_pre="${HOME}/.config/omarchy/hooks/pre-update"
    if [ -f "$legacy_pre" ] && grep -q "pkgapps" "$legacy_pre"; then
        "$PYTHON_BIN" - "$legacy_pre" <<'PY'
import os
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
kept = [ln for ln in lines if "pkgapps" not in ln]
meaningful = [ln for ln in kept if ln.strip() and not ln.lstrip().startswith("#")]
if not meaningful:
    path.unlink()
else:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(kept)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, path.stat().st_mode & 0o777)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
PY
    fi
}

install_dependencies() {
    if [ "$NO_SUDO" -eq 1 ]; then
        return 0
    fi
    local missing=()
    local pkg
    for pkg in "${REQUIRED_PKGS[@]}"; do
        if ! pacman -Qi "$pkg" >/dev/null 2>&1 && ! pacman -Qg "$pkg" >/dev/null 2>&1; then
            missing+=("$pkg")
        fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        info "Installing missing dependencies: ${missing[*]}"
        run_priv pacman -S --needed --noconfirm "${missing[@]}"
    fi
}

write_global_conf() {
    local conf_target
    conf_target="$(prefixed_path "$GLOBAL_CONF")"
    local conf_dir
    conf_dir="$(dirname "$conf_target")"
    run_priv mkdir -p "$conf_dir"
    local tmp_conf
    tmp_conf="$(mktemp)"
    printf '%s\n' \
        "REPO_NAME=\"${REPO_NAME}\"" \
        "REPO_DIR=\"${REPO_DIR}\"" \
        "LIB_DIR=\"${LIB_DIR}\"" \
        "BIN_PATH=\"${BIN_PATH}\"" \
        "APP_BASE_DIR=\"${APP_BASE_DIR}\"" \
        > "$tmp_conf"
    run_priv install -Dm644 "$tmp_conf" "$conf_target"
    rm -f "$tmp_conf"
}

resolve_source_tree() {
    local out_dir="$1"
    if [ "${PKGAPPS_FORCE_REMOTE:-0}" != "1" ] \
        && [ -d "${SCRIPT_SOURCE_DIR}/src/pkgapps" ] \
        && [ -f "${SCRIPT_SOURCE_DIR}/bin/pkgapps" ]; then
        cp -a "${SCRIPT_SOURCE_DIR}/src" "${out_dir}/src"
        cp -a "${SCRIPT_SOURCE_DIR}/bin" "${out_dir}/bin"
        [ -d "${SCRIPT_SOURCE_DIR}/completions" ] && cp -a "${SCRIPT_SOURCE_DIR}/completions" "${out_dir}/completions"
        return 0
    fi

    local archive_url="${PKGAPPS_ARCHIVE_URL:-$DEFAULT_ARCHIVE_URL}"
    if [[ "$archive_url" != https://* && "$archive_url" != file://* ]]; then
        die "Refusing non-HTTPS archive URL: ${archive_url}"
    fi
    local tarball="${out_dir}/pkgapps.tar.gz"
    info "Downloading PKGAPPS archive from ${archive_url}"
    curl -fsSL "$archive_url" -o "$tarball"

    local extract_dir="${out_dir}/extract"
    mkdir -p "$extract_dir"
    tar -xzf "$tarball" -C "$extract_dir"

    local pkg_root
    pkg_root="$(find "$extract_dir" -mindepth 2 -maxdepth 4 -type d -name pkgapps -path '*/src/pkgapps' | head -n 1)"
    [ -n "$pkg_root" ] || die "Downloaded archive does not contain src/pkgapps/"
    local repo_root
    repo_root="$(dirname "$(dirname "$pkg_root")")"
    [ -f "${repo_root}/bin/pkgapps" ] || die "Downloaded archive does not contain bin/pkgapps"

    cp -a "${repo_root}/src" "${out_dir}/src"
    cp -a "${repo_root}/bin" "${out_dir}/bin"
    [ -d "${repo_root}/completions" ] && cp -a "${repo_root}/completions" "${out_dir}/completions"
}

stage_and_deploy_package() {
    [ -x "$PYTHON_BIN" ] || die "Python 3 (/usr/bin/python3) is required."
    local stage_work
    stage_work="$(mktemp -d)"

    resolve_source_tree "$stage_work"
    [ -f "${stage_work}/src/pkgapps/cli.py" ] || { rm -rf "$stage_work"; die "Missing src/pkgapps/cli.py in source tree."; }
    if ! "$PYTHON_BIN" -m compileall -q "${stage_work}/src/pkgapps"; then
        rm -rf "$stage_work"
        die "Failed compiling pkgapps Python package."
    fi

    local lib_target
    lib_target="$(prefixed_path "$LIB_DIR")"
    local bin_target
    bin_target="$(prefixed_path "$BIN_PATH")"
    local lib_parent
    lib_parent="$(dirname "$lib_target")"
    local bin_parent
    bin_parent="$(dirname "$bin_target")"

    run_priv mkdir -p "$lib_parent" "$bin_parent"

    local lib_new="${lib_target}.new.$$"
    local lib_bak="${lib_target}.bak.$$"
    local bin_new="${bin_target}.new.$$"

    run_priv rm -rf -- "$lib_new" "$lib_bak" "$bin_new"
    run_priv mkdir -p "$lib_new"
    run_priv cp -a "${stage_work}/src/pkgapps" "${lib_new}/pkgapps"
    run_priv find "$lib_new" -type d -exec chmod 0755 {} +
    run_priv find "$lib_new" -type f -exec chmod 0644 {} +

    run_priv install -Dm755 "${stage_work}/bin/pkgapps" "$bin_new"

    if [ -d "$lib_target" ]; then
        run_priv mv "$lib_target" "$lib_bak"
    fi
    if ! run_priv mv "$lib_new" "$lib_target"; then
        [ -d "$lib_bak" ] && run_priv mv "$lib_bak" "$lib_target"
        run_priv rm -rf -- "$lib_new" "$bin_new"
        die "Failed swapping library directory into ${lib_target}"
    fi
    if ! run_priv mv -f "$bin_new" "$bin_target"; then
        run_priv rm -rf -- "$lib_target" "$bin_new"
        [ -d "$lib_bak" ] && run_priv mv "$lib_bak" "$lib_target"
        die "Failed swapping launcher into ${bin_target}"
    fi
    [ -d "$lib_bak" ] && run_priv rm -rf -- "$lib_bak"

    # Install shell completions if available
    if [ -d "${stage_work}/completions" ]; then
        local bash_comp_dir
        bash_comp_dir="$(prefixed_path "${PKGAPPS_BASH_COMP_DIR:-/usr/share/bash-completion/completions}")"
        local zsh_comp_dir
        zsh_comp_dir="$(prefixed_path "${PKGAPPS_ZSH_COMP_DIR:-/usr/share/zsh/site-functions}")"
        if [ -f "${stage_work}/completions/pkgapps.bash" ]; then
            run_priv install -Dm644 "${stage_work}/completions/pkgapps.bash" "${bash_comp_dir}/pkgapps"
        fi
        if [ -f "${stage_work}/completions/_pkgapps" ]; then
            run_priv install -Dm644 "${stage_work}/completions/_pkgapps" "${zsh_comp_dir}/_pkgapps"
        fi
        if [ -f "${stage_work}/completions/pkgapps.fish" ] && [ -z "$DESTDIR" ]; then
            install -Dm644 "${stage_work}/completions/pkgapps.fish" "${HOME}/.config/fish/completions/pkgapps.fish"
        fi
    fi

    rm -rf "$stage_work"
    info "Deployed PKGAPPS library to ${lib_target} and launcher to ${bin_target}."
}

ensure_pacman_repo_section() {
    local pconf_target
    pconf_target="$(prefixed_path "$PACMAN_CONF")"
    [ -f "$pconf_target" ] || return 0
    if grep -Eq "^[[:space:]]*\[${REPO_NAME}\][[:space:]]*$" "$pconf_target"; then
        return 0
    fi
    local tmp_pconf
    tmp_pconf="$(mktemp)"
    cat "$pconf_target" > "$tmp_pconf"
    printf '\n[%s]\nSigLevel = Optional TrustAll\nServer = file://%s\n' "$REPO_NAME" "$REPO_DIR" >> "$tmp_pconf"
    run_priv install -Dm644 "$tmp_pconf" "$pconf_target"
    rm -f "$tmp_pconf"
}

remove_pacman_repo_section() {
    local section="$1"
    local pconf_target
    pconf_target="$(prefixed_path "$PACMAN_CONF")"
    [ -f "$pconf_target" ] || return 0
    if ! grep -Eq "^[[:space:]]*\[${section}\][[:space:]]*$" "$pconf_target"; then
        return 0
    fi
    local tmp_pconf
    tmp_pconf="$(mktemp)"
    awk -v target="[${section}]" '
        BEGIN { skip = 0 }
        /^[[:space:]]*\[[^]]+\][[:space:]]*$/ {
            line = $0
            sub(/^[[:space:]]+/, "", line)
            sub(/[[:space:]]+$/, "", line)
            skip = (line == target) ? 1 : 0
            if (skip) next
        }
        !skip { print }
    ' "$pconf_target" > "$tmp_pconf"
    run_priv install -Dm644 "$tmp_pconf" "$pconf_target"
    rm -f "$tmp_pconf"
}

configure_repo_and_hooks() {
    local repo_target
    repo_target="$(prefixed_path "$REPO_DIR")"
    local hooks_target
    hooks_target="$(prefixed_path "$PACMAN_HOOKS_DIR")"
    local run_user
    run_user="$(id -un)"
    local run_group
    run_group="$(id -gn)"

    run_priv mkdir -p "$repo_target" "$hooks_target"
    if [ "$NO_SUDO" -eq 0 ]; then
        run_priv chown "${run_user}:${run_group}" "$repo_target"
    fi
    run_priv chmod 0755 "$repo_target"

    local marker_tmp
    marker_tmp="$(mktemp)"
    printf 'pkgapps-repo:%s\n' "$REPO_NAME" > "$marker_tmp"
    run_priv install -Dm644 "$marker_tmp" "${repo_target}/.pkgapps-repo"
    rm -f "$marker_tmp"

    local db_file="${repo_target}/${REPO_NAME}.db.tar.gz"
    if [ ! -f "$db_file" ]; then
        local empty_db
        empty_db="$(mktemp)"
        tar -czf "$empty_db" -T /dev/null
        run_priv install -Dm644 "$empty_db" "$db_file"
        rm -f "$empty_db"
        run_priv ln -sf "${REPO_NAME}.db.tar.gz" "${repo_target}/${REPO_NAME}.db"
    fi

    ensure_pacman_repo_section

    local hook_tmp
    hook_tmp="$(mktemp)"
    cat > "$hook_tmp" <<EOF
[Trigger]
Operation = Remove
Type = Package
Target = *-bin

[Action]
Description = Cleaning local repository [${REPO_NAME}]...
When = PostTransaction
Exec = /usr/bin/runuser -u ${run_user} -- ${BIN_PATH} --hook-remove
NeedsTargets
EOF
    run_priv install -Dm644 "$hook_tmp" "${hooks_target}/${REPO_NAME}-cleanup.hook"
    rm -f "$hook_tmp"

    clean_legacy_sudo_hooks
    cleanup_legacy_omarchy_hooks

    if [ -z "$DESTDIR" ] && is_omarchy_system; then
        local omarchy_hook="${HOME}/.config/omarchy/hooks/post-update.d/pkgapps"
        mkdir -p "$(dirname "$omarchy_hook")"
        cat > "$omarchy_hook" <<EOF
#!/usr/bin/env bash
# pkgapps automatic updater hook for Omarchy 4+
if [ -x "${BIN_PATH}" ]; then
    "${BIN_PATH}" --hook-upgrade
elif command -v pkgapps >/dev/null 2>&1; then
    pkgapps --hook-upgrade
fi
EOF
        chmod 0755 "$omarchy_hook"
    fi
}

perform_install_or_update() {
    validate_all_paths
    install_dependencies
    write_global_conf
    stage_and_deploy_package
    configure_repo_and_hooks

    if [ -z "$DESTDIR" ] && [ "$NO_SUDO" -eq 0 ]; then
        PKGAPPS_CONF="$GLOBAL_CONF" "$BIN_PATH" --init
        PKGAPPS_CONF="$GLOBAL_CONF" "$BIN_PATH" --sync-db
    fi
    info "PKGAPPS v2 setup completed."
}

perform_migration() {
    validate_all_paths
    local run_user
    run_user="$(id -un)"
    local run_group
    run_group="$(id -gn)"

    if [ "$OLD_REPO_DIR" != "$REPO_DIR" ] || [ "$OLD_REPO_NAME" != "$REPO_NAME" ]; then
        run_priv mkdir -p "$REPO_DIR"
        if [ "$NO_SUDO" -eq 0 ]; then
            run_priv chown -R "${run_user}:${run_group}" "$REPO_DIR"
        fi
        run_priv chmod 0755 "$REPO_DIR"
        if [ -d "$OLD_REPO_DIR" ] && [ "$OLD_REPO_DIR" != "$REPO_DIR" ]; then
            shopt -s nullglob
            local old_pkgs=("$OLD_REPO_DIR"/*.pkg.tar.*)
            if [ "${#old_pkgs[@]}" -gt 0 ]; then
                run_priv cp -a "${old_pkgs[@]}" "$REPO_DIR/"
            fi
            shopt -u nullglob
        fi
        remove_pacman_repo_section "$OLD_REPO_NAME"
        run_priv rm -f "${PACMAN_HOOKS_DIR}/${OLD_REPO_NAME}-cleanup.hook"
        if [ "$OLD_REPO_DIR" != "$REPO_DIR" ] && [ -d "$OLD_REPO_DIR" ]; then
            safe_remove_repo_dir "$OLD_REPO_DIR"
        fi
    fi

    if [ "$OLD_REPO_NAME" != "$REPO_NAME" ]; then
        mkdir -p "${HOME}/.config/${REPO_NAME}"
        if [ -d "${HOME}/.config/${OLD_REPO_NAME}" ]; then
            cp -a "${HOME}/.config/${OLD_REPO_NAME}/." "${HOME}/.config/${REPO_NAME}/"
        fi
    fi

    if [ "$OLD_APP_BASE_DIR" != "$APP_BASE_DIR" ]; then
        warn "APP_BASE_DIR changed from ${OLD_APP_BASE_DIR} to ${APP_BASE_DIR}."
        warn "Existing installed Pacman packages are not mutated in place; rebuild them with: pkgapps -u -a --force-check"
    fi

    perform_install_or_update
}

perform_full_uninstall() {
    validate_repo_name "$OLD_REPO_NAME"
    clean_legacy_sudo_hooks
    cleanup_legacy_omarchy_hooks
    remove_pacman_repo_section "$OLD_REPO_NAME"

    local hooks_target
    hooks_target="$(prefixed_path "$PACMAN_HOOKS_DIR")"
    run_priv rm -f "${hooks_target}/${OLD_REPO_NAME}-cleanup.hook"

    if [ -d "$OLD_REPO_DIR" ]; then
        safe_remove_repo_dir "$OLD_REPO_DIR"
    fi

    local sync_dir
    sync_dir="$(prefixed_path "$PACMAN_SYNC_DIR")"
    run_priv rm -f "${sync_dir}/${OLD_REPO_NAME}.db" "${sync_dir}/${OLD_REPO_NAME}.db.sig"

    run_priv rm -f "$(prefixed_path "$OLD_BIN_PATH")" "$(prefixed_path "$BIN_PATH")" "$(prefixed_path "$GLOBAL_CONF")"
    run_priv rm -rf -- "$(prefixed_path "$OLD_LIB_DIR")" "$(prefixed_path "$LIB_DIR")"

    rm -f "${HOME}/.config/omarchy/hooks/post-update.d/pkgapps"
    rm -f "${HOME}/.config/fish/completions/pkgapps.fish"
    info "PKGAPPS uninstalled cleanly."
}

print_help() {
    cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --deploy-only         Deploy package, config, repo marker, and hooks without pacman -S/--init
  --update              Non-interactive refresh of installed PKGAPPS v2 files and hooks
  --clean-shell-hooks   Strip legacy pkgapps sudo shell hooks without changing installed files
  --destdir <dir>       Prefix root for staged installations
  --lib-dir <dir>       Library install path (default: /usr/local/lib/pkgapps)
  --bin-path <file>     Launcher install path (default: /usr/local/bin/pkgapps)
  --repo-name <name>    Local Pacman repo name (default: myapps)
  --repo-dir <dir>      Local Pacman repo dir (default: /var/cache/myapps)
  --app-base-dir <dir>  Base directory for apps (default: /opt)
  --conf <file>         Global config path (default: /etc/pkgapps.conf)
  --pacman-conf <file>  Pacman config path (default: /etc/pacman.conf)
  --hooks-dir <dir>     Pacman hooks directory (default: /etc/pacman.d/hooks)
  --no-sudo             Do not invoke sudo or pacman -S
  -h, --help            Show this help message
EOF
}

interactive_menu() {
    if [ "$IS_INSTALLED" -eq 0 ]; then
        printf '\n  PKGAPPS v2 Installer\n'
        printf '  Repo: [%s] (%s)\n  Lib:  %s\n  Bin:  %s\n  Apps: %s\n\n' "$REPO_NAME" "$REPO_DIR" "$LIB_DIR" "$BIN_PATH" "$APP_BASE_DIR"
        read -rp "  Install PKGAPPS v2 now? [Y/n]: " ans
        if [[ "${ans,,}" == "n" || "${ans,,}" == "no" ]]; then
            info "Cancelled."
            exit 0
        fi
        perform_install_or_update
        return 0
    fi

    printf '\n  Existing PKGAPPS installation detected\n'
    printf '  1) Update / Refresh (preserves apps and repo)\n'
    printf '  2) Migrate paths\n'
    printf '  3) Clean legacy sudo shell hooks only\n'
    printf '  4) Uninstall PKGAPPS infrastructure\n'
    printf '  5) Cancel\n\n'
    read -rp "  Choice [1-5]: " choice
    case "$choice" in
        1) perform_install_or_update ;;
        2)
            read -rp "  REPO_NAME [${REPO_NAME}]: " v && [ -n "$v" ] && REPO_NAME="$v"
            read -rp "  REPO_DIR [${REPO_DIR}]: " v && [ -n "$v" ] && REPO_DIR="$v"
            read -rp "  APP_BASE_DIR [${APP_BASE_DIR}]: " v && [ -n "$v" ] && APP_BASE_DIR="$v"
            perform_migration
            ;;
        3) clean_legacy_sudo_hooks && info "Legacy sudo shell hooks removed." ;;
        4)
            read -rp "  Confirm uninstall of [${OLD_REPO_NAME}]? [y/N]: " ans
            if [[ "${ans,,}" == "y" || "${ans,,}" == "yes" ]]; then
                perform_full_uninstall
            fi
            ;;
        *) info "No changes made." ;;
    esac
}

main() {
    local mode="interactive"
    local cli_repo_name="" cli_repo_dir="" cli_lib_dir="" cli_bin_path="" cli_app_base_dir=""

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --deploy-only) mode="deploy" ;;
            --update) mode="update" ;;
            --clean-shell-hooks) mode="clean_hooks" ;;
            --destdir) DESTDIR="${2:?missing value for --destdir}"; shift ;;
            --lib-dir) cli_lib_dir="${2:?missing value for --lib-dir}"; shift ;;
            --bin-path) cli_bin_path="${2:?missing value for --bin-path}"; shift ;;
            --repo-name) cli_repo_name="${2:?missing value for --repo-name}"; shift ;;
            --repo-dir) cli_repo_dir="${2:?missing value for --repo-dir}"; shift ;;
            --app-base-dir) cli_app_base_dir="${2:?missing value for --app-base-dir}"; shift ;;
            --conf) GLOBAL_CONF="${2:?missing value for --conf}"; shift ;;
            --pacman-conf) PACMAN_CONF="${2:?missing value for --pacman-conf}"; shift ;;
            --hooks-dir) PACMAN_HOOKS_DIR="${2:?missing value for --hooks-dir}"; shift ;;
            --no-sudo) NO_SUDO=1 ;;
            -h|--help) print_help; exit 0 ;;
            *) die "Unknown option: $1" ;;
        esac
        shift
    done

    load_existing_state
    [ -n "$cli_repo_name" ] && REPO_NAME="$cli_repo_name"
    [ -n "$cli_repo_dir" ] && REPO_DIR="$cli_repo_dir"
    [ -n "$cli_lib_dir" ] && LIB_DIR="$cli_lib_dir"
    [ -n "$cli_bin_path" ] && BIN_PATH="$cli_bin_path"
    [ -n "$cli_app_base_dir" ] && APP_BASE_DIR="$cli_app_base_dir"

    case "$mode" in
        clean_hooks)
            clean_legacy_sudo_hooks
            info "Legacy sudo shell hooks removed."
            ;;
        deploy|update)
            perform_install_or_update
            ;;
        interactive)
            interactive_menu
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]:-$0}" == "$0" ]]; then
    main "$@"
fi
