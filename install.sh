#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# PKGAPPS - Automated System Installer, Migrator & Uninstaller (Omarchy TUI)
# ==============================================================================

SCRIPT_SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"

TTY_IN="/dev/stdin"
if [ -z "${PKGAPPS_NO_TTY:-}" ] && { true < /dev/tty; } 2>/dev/null; then
    TTY_IN="/dev/tty"
fi

main() {

GITHUB_USER="MoisesMC2004"
REPO_RAW_URL="${PKGAPPS_RAW_URL:-https://raw.githubusercontent.com/${GITHUB_USER}/PKGAPPS/master/pkgapps}"
GLOBAL_CONF="${PKGAPPS_CONF:-/etc/pkgapps.conf}"
PACMAN_CONF="${PKGAPPS_PACMAN_CONF:-/etc/pacman.conf}"
PACMAN_HOOKS_DIR="${PKGAPPS_HOOKS_DIR:-/etc/pacman.d/hooks}"
PACMAN_LOCAL_DB_DIR="${PKGAPPS_PACMAN_LOCAL_DIR:-/var/lib/pacman/local}"
OS_RELEASE_FILE="${PKGAPPS_OS_RELEASE:-/etc/os-release}"

# TrueColor & ANSI Palette
C_RESET="\033[0m"
C_BOLD=$'\033[1m'
C_DIM=$'\033[38;2;108;112;134m'
C_TEXT=$'\033[38;2;205;214;244m'
C_SUBTEXT=$'\033[38;2;166;173;200m'
C_BORDER=$'\033[38;2;116;199;236m'
C_CYAN=$'\033[38;2;0;240;255m'
C_PURPLE=$'\033[38;2;168;85;247m'
C_GREEN=$'\033[38;2;166;227;161m'
C_YELLOW=$'\033[38;2;249;226;175m'
C_RED=$'\033[38;2;243;139;168m'

# Active Button Highlight (Cyan/Red pill with dark bold text like Omarchy)
BTN_ACTIVE=$'\033[48;2;137;220;235m\033[38;2;17;17;27m\033[1m'
BTN_WARN_ACTIVE=$'\033[48;2;243;139;168m\033[38;2;17;17;27m\033[1m'
BTN_INACTIVE=$'\033[38;2;205;214;244m'

# Gradient rows (Cyan -> Purple)
G1=$'\033[38;2;0;242;254m'
G2=$'\033[38;2;45;205;253m'
G3=$'\033[38;2;90;165;251m'
G4=$'\033[38;2;130;125;249m'
G5=$'\033[38;2;168;85;247m'
G6=$'\033[38;2;192;58;242m'

cleanup_cursor() {
    tput cnorm 2>/dev/null || true
}
trap cleanup_cursor EXIT INT TERM

# Verify Pacman-based system
if ! command -v pacman &>/dev/null; then
    echo -e "${C_RED}Error: 'pacman' was not found on this system.${C_RESET}" >&2
    echo "pkgapps is designed exclusively for Arch Linux, Omarchy, and CachyOS." >&2
    exit 1
fi

is_omarchy_system() {
    [ -d "$HOME/.local/share/omarchy" ] \
        || [ -d "/usr/share/omarchy" ] \
        || command -v omarchy-update &>/dev/null \
        || command -v omarchy-hook &>/dev/null \
        || grep -qi "omarchy" "$OS_RELEASE_FILE" 2>/dev/null
}

# Detect Operating System (including Omarchy)
detect_os_name() {
    if is_omarchy_system; then
        echo "Omarchy"
        return
    fi
    if [ -f "$OS_RELEASE_FILE" ]; then
        # shellcheck source=/dev/null
        source "$OS_RELEASE_FILE"
        echo "${PRETTY_NAME:-${NAME:-Arch Linux}}"
    else
        echo "Arch Linux"
    fi
}

OS_NAME="$(detect_os_name)"

# Default Configuration Values
DEFAULT_REPO_NAME="myapps"
DEFAULT_REPO_DIR="/var/cache/myapps"
DEFAULT_BIN_PATH="/usr/local/bin/pkgapps"
DEFAULT_APP_DIR="/opt"

REPO_NAME="$DEFAULT_REPO_NAME"
REPO_DIR="$DEFAULT_REPO_DIR"
BIN_PATH="$DEFAULT_BIN_PATH"
APP_BASE_DIR="$DEFAULT_APP_DIR"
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
    "libsecret"
    "desktop-file-utils"
    "gtk-update-icon-cache"
)

# Load existing configuration if installed
IS_INSTALLED=0
if [ -f "$GLOBAL_CONF" ]; then
    # shellcheck source=/dev/null
    source "$GLOBAL_CONF"
    IS_INSTALLED=1
elif [ "$GLOBAL_CONF" = "/etc/pkgapps.conf" ]; then
    if [ -x "$DEFAULT_BIN_PATH" ]; then
        IS_INSTALLED=1
    elif [ -x "$HOME/.local/bin/pkgapps" ]; then
        IS_INSTALLED=1
        OLD_BIN_PATH="$HOME/.local/bin/pkgapps"
    elif [ -d "$DEFAULT_REPO_DIR" ] && [ -f "${DEFAULT_REPO_DIR}/${DEFAULT_REPO_NAME}.db.tar.gz" ]; then
        IS_INSTALLED=1
    elif grep -q "^\[${DEFAULT_REPO_NAME}\][[:space:]]*$" "$PACMAN_CONF" 2>/dev/null; then
        IS_INSTALLED=1
    fi
fi

OLD_REPO_NAME="$REPO_NAME"
OLD_REPO_DIR="$REPO_DIR"
OLD_BIN_PATH="${OLD_BIN_PATH:-$BIN_PATH}"
OLD_APP_BASE_DIR="$APP_BASE_DIR"

# ==============================================================================
# TUI Rendering Engine (Omarchy Style)
# ==============================================================================
render_header() {
    local subtitle="${1:-Lets setup pkgapps on your ${OS_NAME}...}"
    clear 2>/dev/null || true
    echo ""
    echo -e "  ${G1}██████╗ ██╗  ██╗ ██████╗  █████╗ ██████╗ ██████╗ ███████╗${C_RESET}"
    echo -e "  ${G2}██╔══██╗██║ ██╔╝██╔════╝ ██╔══██╗██╔══██╗██╔══██╗██╔════╝${C_RESET}"
    echo -e "  ${G3}██████╔╝█████╔╝ ██║  ███╗███████║██████╔╝██████╔╝███████╗${C_RESET}"
    echo -e "  ${G4}██╔═══╝ ██╔═██╗ ██║   ██║██╔══██║██╔═══╝ ██╔═══╝ ╚════██║${C_RESET}"
    echo -e "  ${G5}██║     ██║  ██╗╚██████╔╝██║  ██║██║     ██║     ███████║${C_RESET}"
    echo -e "  ${G6}╚═╝     ╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚═╝     ╚═╝     ╚══════╝${C_RESET}"
    echo -e "  ${C_PURPLE}:: PRECOMPILED ARCHIVE (.TAR.*) & APPIMAGE SYSTEM MANAGER ::${C_RESET}"
    echo ""
    echo -e "  ${C_TEXT}${subtitle}${C_RESET}"
    echo ""
}

strip_ansi() {
    local text="$1"
    echo -e "$text" | sed -E "s/(\x1b|\033)\[[0-9;]*[a-zA-Z]//g"
}

render_cell() {
    local val="$1"
    local width="$2"
    local clean
    clean="$(strip_ansi "$val")"
    local vis_len="${#clean}"
    local pad_len=$(( width - vis_len ))
    [ "$pad_len" -lt 0 ] && pad_len=0
    local pad=""
    [ "$pad_len" -gt 0 ] && printf -v pad "%*s" "$pad_len" ""
    printf "%b%s" "$val" "$pad"
}

# Renders an Omarchy-style ASCII table: takes pairs of "Field" "Value"
render_table() {
    local -a fields=()
    local -a values=()
    local max_f=14
    local max_v=36

    while [ $# -ge 2 ]; do
        local f="$1"
        local v="$2"
        shift 2
        f="${f//$'\r'/}"
        v="${v//$'\r'/}"
        f="${f//$'\n'/ }"
        v="${v//$'\n'/ }"
        fields+=("$f")
        values+=("$v")
        local clean_f clean_v
        clean_f="$(strip_ansi "$f")"
        clean_v="$(strip_ansi "$v")"
        [ "${#clean_f}" -gt "$max_f" ] && max_f="${#clean_f}"
        [ "${#clean_v}" -gt "$max_v" ] && max_v="${#clean_v}"
    done

    max_f=$((max_f + 2))
    max_v=$((max_v + 2))

    local h_f="" h_v=""
    printf -v h_f "%*s" $((max_f + 1)) ""
    printf -v h_v "%*s" $((max_v + 1)) ""
    h_f="${h_f// /-}"
    h_v="${h_v// /-}"

    local sep="  ${C_BORDER}+${h_f}+${h_v}+${C_RESET}"

    echo -e "$sep"
    printf "  ${C_BORDER}|${C_RESET} ${C_SUBTEXT}%-*s${C_RESET}${C_BORDER}|${C_RESET} ${C_SUBTEXT}%-*s${C_RESET}${C_BORDER}|${C_RESET}\n" "$max_f" "Field" "$max_v" "Value"
    echo -e "$sep"

    local idx
    local total_fields="${#fields[@]}"
    for ((idx=0; idx!=total_fields; idx++)); do
        local f_str="${fields[$idx]}"
        local v_str="${values[$idx]}"
        local f_cell
        f_cell="$(render_cell "$f_str" "$max_f")"
        if [[ "$v_str" != *$'\033'* && "$v_str" != *"\\033"* ]]; then
            v_str="${C_CYAN}${v_str}${C_RESET}"
        fi
        local v_cell
        v_cell="$(render_cell "$v_str" "$max_v")"
        printf "  ${C_BORDER}|${C_RESET} ${C_TEXT}%s${C_RESET}${C_BORDER}|${C_RESET} %s${C_BORDER}|${C_RESET}\n" "$f_cell" "$v_cell"
    done

    echo -e "$sep"
    echo ""
}

# Interactive Horizontal Button Selector
SELECTED_INDEX=0
DIRECT_FIELD_CHOICE=""
prompt_buttons() {
    local question="$1"
    local hint="$2"
    shift 2
    local -a btns=("$@")
    local count="${#btns[@]}"
    local cur=0
    local key=""
    DIRECT_FIELD_CHOICE=""

    tput civis 2>/dev/null || true
    echo -e "  ${C_BORDER}${question}${C_RESET}"
    echo ""
    tput sc 2>/dev/null || true

    while true; do
        tput rc 2>/dev/null || printf "\r"
        tput ed 2>/dev/null || true

        local line="  "
        local i
        for ((i=0; i!=count; i++)); do
            if [ "$i" -eq "$cur" ]; then
                if [[ "${btns[$i]}" =~ (Delete|Uninstall|Overwrite|Reinstall|No|Abort|Cancel) && "$i" -gt 0 ]]; then
                    line+="${BTN_WARN_ACTIVE}   ${btns[$i]}   ${C_RESET}   "
                else
                    line+="${BTN_ACTIVE}   ${btns[$i]}   ${C_RESET}   "
                fi
            else
                line+="${BTN_INACTIVE}   ${btns[$i]}   ${C_RESET}   "
            fi
        done
        echo -e "$line"
        echo ""
        echo -e "  ${C_DIM}↔ toggle • enter submit • ${hint}${C_RESET}"

        if ! IFS= read -rsn1 key < "$TTY_IN"; then
            SELECTED_INDEX="$cur"
            break
        fi

        if [[ -z "$key" ]]; then
            SELECTED_INDEX="$cur"
            break
        elif [[ "$key" == $'\x1b' ]]; then
            local seq=""
            read -rsn2 -t 0.05 seq < "$TTY_IN" || true
            case "$seq" in
                "[C"|"[B") cur=$(( (cur + 1) % count )) ;;
                "[D"|"[A") cur=$(( (cur - 1 + count) % count )) ;;
            esac
        else
            case "${key,,}" in
                l) cur=$(( (cur + 1) % count )) ;;
                h) cur=$(( (cur - 1 + count) % count )) ;;
                y)
                    if [[ "${btns[0],,}" == y* ]] || [[ "${btns[0],,}" == *yes* ]]; then
                        SELECTED_INDEX=0
                        break
                    fi
                    ;;
                s)
                    if [[ "${btns[0],,}" == s* ]]; then
                        SELECTED_INDEX=0
                        break
                    fi
                    ;;
                n)
                    if [ "$count" -ge 2 ] && { [[ "${btns[1],,}" == n* ]] || [[ "${btns[1],,}" == *no* ]]; }; then
                        SELECTED_INDEX=1
                        break
                    fi
                    ;;
                b)
                    if [ "$count" -ge 3 ] && [[ "${btns[2],,}" == b* ]]; then
                        SELECTED_INDEX=2
                        break
                    elif [ "$count" -ge 2 ] && [[ "${btns[1],,}" == *back* ]]; then
                        SELECTED_INDEX=1
                        break
                    fi
                    ;;
                c)
                    if [ "$count" -ge 5 ] && [[ "${btns[4],,}" == c* ]]; then
                        SELECTED_INDEX=4
                        break
                    elif [ "$count" -ge 3 ] && [[ "${btns[2],,}" == c* ]]; then
                        SELECTED_INDEX=2
                        break
                    elif [[ "${btns[0],,}" == c* ]]; then
                        SELECTED_INDEX=0
                        break
                    fi
                    ;;
                u)
                    if [[ "${btns[0],,}" == u* ]]; then
                        SELECTED_INDEX=0
                        break
                    fi
                    ;;
                r)
                    if [ "$count" -ge 2 ] && [[ "${btns[1],,}" == r* ]]; then
                        SELECTED_INDEX=1
                        break
                    fi
                    ;;
                e)
                    if [ "$count" -ge 3 ] && [[ "${btns[2],,}" == e* ]]; then
                        SELECTED_INDEX=2
                        break
                    elif [ "$count" -ge 2 ] && [[ "${btns[1],,}" == e* ]]; then
                        SELECTED_INDEX=1
                        break
                    fi
                    ;;
                d)
                    if [ "$count" -ge 4 ] && [[ "${btns[3],,}" == d* ]]; then
                        SELECTED_INDEX=3
                        break
                    fi
                    ;;
                1|2|3|4)
                    if [ "$count" -ge 2 ] && [[ "${btns[1]}" == *"1-4"* ]]; then
                        SELECTED_INDEX=1
                        DIRECT_FIELD_CHOICE="$key"
                        break
                    else
                        local num_idx=$((key - 1))
                        if [ "$num_idx" -lt "$count" ]; then
                            SELECTED_INDEX="$num_idx"
                            break
                        fi
                    fi
                    ;;
            esac
        fi
    done

    tput cnorm 2>/dev/null || true
    echo ""
}

detect_shells_summary() {
    local s=()
    [ -f "$HOME/.bashrc" ] && s+=("bash")
    [ -f "$HOME/.zshrc" ] && s+=("zsh")
    { [ -d "$HOME/.config/fish" ] || command -v fish &>/dev/null; } && s+=("fish")
    is_omarchy_system && s+=("omarchy-post-update")
    echo "${s[*]:-none}"
}

count_tracked_apps() {
    local sf="$HOME/.config/${REPO_NAME}/sources.conf"
    if [ -s "$sf" ]; then
        local count
        count=$(grep -cEv '^\s*(#|$)' "$sf" 2>/dev/null) || count=0
        echo "${count:-0}"
    else
        echo 0
    fi
}

show_config_summary_table() {
    local mode_label="$1"
    local shells_str
    shells_str="$(detect_shells_summary)"
    local tracked_count
    tracked_count="$(count_tracked_apps)"
    local app_word="apps"
    [ "$tracked_count" -eq 1 ] && app_word="app"

    local deps_display="${REQUIRED_PKGS[*]}"
    local term_cols
    term_cols="$(tput cols 2>/dev/null || echo 120)"
    if [ "${#deps_display}" -gt $((term_cols - 34)) ] && [ "$term_cols" -lt 180 ]; then
        deps_display="curl, base-devel, chafa, python, python-dbus, libsecret (+10 more)"
    fi

    render_table \
        "Target OS" "${OS_NAME}" \
        "Setup Mode" "${mode_label}" \
        "Pacman Repository" "[${REPO_NAME}] (${REPO_DIR})" \
        "Binary Location" "${BIN_PATH}" \
        "Apps Install Path" "${APP_BASE_DIR}/[app-name]" \
        "Tracked Sources" "~/.config/${REPO_NAME}/sources.conf (${tracked_count} ${app_word})" \
        "Pacman Dependencies" "${deps_display}" \
        "Shell & Hooks" "${shells_str}"
}

# ==============================================================================
# Interactive Customizer (Used for Custom Install & Edit/Migrate)
# ==============================================================================
customize_settings_interactive() {
    local title="$1"
    while true; do
        render_header "$title"
        show_config_summary_table "Custom Configuration"

        echo -e "  ${C_SUBTEXT}Select a parameter to customize:${C_RESET}"
        echo -e "    ${C_CYAN}[1]${C_RESET} Repository Name      ${C_DIM}(Current: ${REPO_NAME})${C_RESET}"
        echo -e "    ${C_CYAN}[2]${C_RESET} Repository Cache Dir ${C_DIM}(Current: ${REPO_DIR})${C_RESET}"
        echo -e "    ${C_CYAN}[3]${C_RESET} Binary Install Path  ${C_DIM}(Current: ${BIN_PATH})${C_RESET}"
        echo -e "    ${C_CYAN}[4]${C_RESET} Apps Base Directory  ${C_DIM}(Current: ${APP_BASE_DIR})${C_RESET}"
        echo ""
        prompt_buttons "Are you ready to apply these settings?" "1-4 edit field • s Save & Apply • b Back" "Save & Apply" "Edit a Field (1-4)" "Back / Cancel"

        if [ "$SELECTED_INDEX" -eq 0 ]; then
            return 0
        elif [ "$SELECTED_INDEX" -eq 2 ]; then
            return 1
        else
            local fnum="$DIRECT_FIELD_CHOICE"
            if [ -z "$fnum" ]; then
                echo -e "  ${C_CYAN}::${C_RESET} Enter field number to edit [1-4]: "
                read -rp "  > " fnum < "$TTY_IN" || true
            fi
            case "$fnum" in
                1)
                    local in_repo=""
                    read -rp "  Enter new Pacman repository name [${REPO_NAME}]: " in_repo < "$TTY_IN" || true
                    if [ -n "$in_repo" ]; then
                        REPO_NAME=$(echo "$in_repo" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9_-]+/-/g; s/^-+|-+$//g')
                        [ -z "$REPO_NAME" ] && REPO_NAME="myapps"
                        if [ "$REPO_DIR" = "/var/cache/${OLD_REPO_NAME}" ] || [ "$REPO_DIR" = "$DEFAULT_REPO_DIR" ]; then
                            REPO_DIR="/var/cache/${REPO_NAME}"
                        fi
                    fi
                    ;;
                2)
                    local in_dir=""
                    read -e -rp "  Enter new repository directory [${REPO_DIR}]: " in_dir < "$TTY_IN" || true
                    [ -n "$in_dir" ] && REPO_DIR="${in_dir%/}"
                    ;;
                3)
                    local in_bin=""
                    read -e -rp "  Enter new binary path [${BIN_PATH}]: " in_bin < "$TTY_IN" || true
                    [ -n "$in_bin" ] && BIN_PATH="$in_bin"
                    ;;
                4)
                    local in_app=""
                    read -e -rp "  Enter new apps installation base dir [${APP_BASE_DIR}]: " in_app < "$TTY_IN" || true
                    [ -n "$in_app" ] && APP_BASE_DIR="${in_app%/}"
                    ;;
            esac
        fi
    done
}

# ==============================================================================
# Core Actions: Install, Migrate, Clean & Uninstall
# ==============================================================================
ensure_sudo_tty() {
    if [ "$TTY_IN" = "/dev/tty" ]; then
        sudo -v < /dev/tty 2>/dev/null || sudo -v || true
    else
        sudo -v 2>/dev/null || true
    fi
}

write_global_conf() {
    ensure_sudo_tty
    local conf_dir
    conf_dir="$(dirname "$GLOBAL_CONF")"
    if [ ! -d "$conf_dir" ]; then
        sudo mkdir -p "$conf_dir" < "$TTY_IN" 2>/dev/null || mkdir -p "$conf_dir"
    fi
    printf '%s\n' \
        "REPO_NAME=\"${REPO_NAME}\"" \
        "REPO_DIR=\"${REPO_DIR}\"" \
        "BIN_PATH=\"${BIN_PATH}\"" \
        "APP_BASE_DIR=\"${APP_BASE_DIR}\"" \
        | sudo tee "$GLOBAL_CONF" >/dev/null
}

install_dependencies() {
    local missing=()
    local pkg
    for pkg in "${REQUIRED_PKGS[@]}"; do
        if ! pacman -Qi "$pkg" &>/dev/null && ! pacman -Qg "$pkg" &>/dev/null; then
            missing+=("$pkg")
        fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        echo -e "  ${C_CYAN}::${C_RESET} Installing missing dependencies: ${C_YELLOW}${missing[*]}${C_RESET}..."
        sudo pacman -S --needed --noconfirm "${missing[@]}" < "$TTY_IN"
    fi
}

install_pkgapps_binary() {
    echo -e "  ${C_CYAN}::${C_RESET} Installing pkgapps binary to ${C_CYAN}${BIN_PATH}${C_RESET}..."
    sudo mkdir -p "$(dirname "$BIN_PATH")" < "$TTY_IN"

    if [ -f "${SCRIPT_SOURCE_DIR}/pkgapps" ]; then
        sudo install -Dm755 "${SCRIPT_SOURCE_DIR}/pkgapps" "$BIN_PATH" < "$TTY_IN"
    elif [ -f "./pkgapps" ]; then
        sudo install -Dm755 "./pkgapps" "$BIN_PATH" < "$TTY_IN"
    else
        sudo curl -fsSL "$REPO_RAW_URL" -o "$BIN_PATH" < "$TTY_IN"
        sudo chmod +x "$BIN_PATH" < "$TTY_IN"
    fi

    # Remove stale duplicate binaries in other standard PATH locations (without deleting BIN_PATH itself)
    if [ "$GLOBAL_CONF" = "/etc/pkgapps.conf" ]; then
        local other_bin
        for other_bin in "/usr/bin/pkgapps" "/usr/local/bin/pkgapps" "$HOME/.local/bin/pkgapps"; do
            if [ "$other_bin" != "$BIN_PATH" ] && [ -f "$other_bin" ]; then
                sudo rm -f "$other_bin" < "$TTY_IN" 2>/dev/null || rm -f "$other_bin" 2>/dev/null || true
            fi
        done
    elif [ "$HOME/.local/bin/pkgapps" != "$BIN_PATH" ] && [ -f "$HOME/.local/bin/pkgapps" ]; then
        rm -f "$HOME/.local/bin/pkgapps" 2>/dev/null || true
    fi
    hash -r 2>/dev/null || true
}

cleanup_legacy_omarchy_hooks() {
    # Clean legacy sed injection in older Omarchy 1.x-3.x script if present
    if [ -f "$HOME/.local/share/omarchy/bin/omarchy-update" ]; then
        sed -i '/# pkgapps auto-updater integration/d; /pkgapps --update/d; /pkgapps --sync-repo/d' "$HOME/.local/share/omarchy/bin/omarchy-update" 2>/dev/null || true
    fi

    # Clean legacy ~/.config/omarchy/hooks/pre-update safely without harming custom user hooks
    local legacy_pre="$HOME/.config/omarchy/hooks/pre-update"
    if [ -f "$legacy_pre" ] && grep -q "pkgapps" "$legacy_pre" 2>/dev/null; then
        local non_pkgapps_lines=0
        non_pkgapps_lines=$(grep -cvE '^\s*(#.*|$|.*pkgapps.*)$' "$legacy_pre" 2>/dev/null) || non_pkgapps_lines=0
        if [ "${non_pkgapps_lines:-0}" -eq 0 ]; then
            rm -f "$legacy_pre" 2>/dev/null || true
        else
            sed -i '/pkgapps/d' "$legacy_pre" 2>/dev/null || true
        fi
    fi
}

configure_shells_and_omarchy() {
    echo -e "  ${C_CYAN}::${C_RESET} Configuring Bash, Zsh, Fish completions & Omarchy updater hooks..."

    local zsh_comp_dir="${PKGAPPS_ZSH_COMP_DIR:-/usr/share/zsh/site-functions}"
    local bash_comp_dir="${PKGAPPS_BASH_COMP_DIR:-/usr/share/bash-completion/completions}"

    # 1. Bash & Zsh sudo pacman -Syu hook (strict flag parser: zero false positives on package names)
    inject_posix_hook() {
        local rc="$1"
        [ -f "$rc" ] || return 0
        sed -i '/# >>> pkgapps auto-updater >>>/,/# <<< pkgapps auto-updater <<</d' "$rc" 2>/dev/null || true
        sed -i '/# --- pkgapps auto-updater start ---/,/# --- pkgapps auto-updater end ---/d' "$rc" 2>/dev/null || true
        cat <<EOF >> "$rc"

# --- pkgapps auto-updater start ---
sudo() {
    local _pkgapps_cmd="" _pkgapps_expect_arg=0
    local _has_S=0 _has_y=0 _has_u=0 _arg
    for _arg in "\$@"; do
        if [ "\$_pkgapps_expect_arg" -eq 1 ]; then
            _pkgapps_expect_arg=0
            continue
        fi
        if [ -z "\$_pkgapps_cmd" ]; then
            case "\$_arg" in
                --) continue ;;
                -u|-g|-C|-D|-h|-p|-R|-T|-U) _pkgapps_expect_arg=1 ;;
                -*) continue ;;
                *) _pkgapps_cmd="\$_arg" ;;
            esac
        else
            case "\$_arg" in
                --) break ;;
                --sync) _has_S=1 ;;
                --refresh) _has_y=1 ;;
                --sysupgrade) _has_u=1 ;;
                --*) continue ;;
                -*)
                    [[ "\$_arg" == *S* ]] && _has_S=1
                    [[ "\$_arg" == *y* ]] && _has_y=1
                    [[ "\$_arg" == *u* ]] && _has_u=1
                    ;;
            esac
        fi
    done
    if [[ ( "\$_pkgapps_cmd" == "pacman" || "\$_pkgapps_cmd" == */pacman ) && "\$_has_S" -eq 1 && "\$_has_y" -eq 1 && "\$_has_u" -eq 1 ]]; then
        if [ -x "${BIN_PATH}" ]; then
            "${BIN_PATH}" --sync-repo
        elif command -v pkgapps &>/dev/null; then
            pkgapps --sync-repo
        fi
    fi
    command sudo "\$@"
}
# --- pkgapps auto-updater end ---
EOF
    }

    [ -f "$HOME/.bashrc" ] && inject_posix_hook "$HOME/.bashrc"
    [ -f "$HOME/.zshrc" ] && inject_posix_hook "$HOME/.zshrc"

    # 2. Zsh Autocompletion
    if [ -d "$zsh_comp_dir" ] || command -v zsh &>/dev/null; then
        sudo mkdir -p "$zsh_comp_dir" < "$TTY_IN"
        cat <<'EOF' | sudo tee "${zsh_comp_dir}/_pkgapps" >/dev/null
#compdef pkgapps

_pkgapps_tracked_apps() {
    local repo_conf="${PKGAPPS_CONF:-/etc/pkgapps.conf}"
    local REPO_NAME="myapps"
    [[ -f "$repo_conf" ]] && source "$repo_conf"
    local sources_file="$HOME/.config/${REPO_NAME}/sources.conf"
    if [[ -f "$sources_file" ]]; then
        local -a app_list
        app_list=(${(f)"$(grep -Ev '^\s*(#|$)' "$sources_file" 2>/dev/null | cut -d'|' -f1)"})
        (( ${#app_list[@]} > 0 )) && _describe 'tracked apps' app_list
    fi
}

_pkgapps_completion() {
    local curcontext="$curcontext" state line
    _arguments -C \
        '(-h --help)'{-h,--help}'[Show detailed help and CLI usage examples]' \
        '(-l --list)'{-l,--list}'[List tracked applications in repository]' \
        '(-i --install)'{-i,--install}'[Install package from URL or local file]' \
        '(-u --update)'{-u,--update}'[Check and install updates for tracked apps]' \
        '(-d --delete -r --remove)'{-d,--delete,-r,--remove}'[Uninstall application(s) from system and repo]' \
        '(-k --keep --keep-data -kd)'{-k,--keep,--keep-data,-kd}'[Keep user data when deleting]' \
        '(-p --purge --reset --factory-reset -fr)'{-p,--purge,--reset,--factory-reset,-fr}'[Wipe all user data (Factory Reset) when deleting]' \
        '(-a --all)'{-a,--all}'[Select all applicable tracked apps]' \
        '(-y --yes)'{-y,--yes}'[Skip interactive confirmation prompts]' \
        '*:target:->targets'

    if [[ "$state" == "targets" ]]; then
        if (( ${words[(I)(-d|--delete|-r|--remove|-u|--update)]} )); then
            _pkgapps_tracked_apps
        else
            _alternative 'files:package archive:_files' 'urls:download URL:_urls'
        fi
    fi
}

_pkgapps_completion "$@"
EOF
    fi

    # 3. Fish Shell Integration (Autocompletion + sudo pacman -Syu hook)
    if command -v fish &>/dev/null || [ -d "$HOME/.config/fish" ]; then
        mkdir -p "$HOME/.config/fish/conf.d" "$HOME/.config/fish/completions"

        cat <<EOF > "$HOME/.config/fish/conf.d/pkgapps.fish"
# --- pkgapps auto-updater (Fish) start ---
function sudo --wraps=sudo --description 'pkgapps auto-updater hook for pacman -Syu'
    set -l _cmd ""
    set -l _expect_arg 0
    set -l _has_S 0
    set -l _has_y 0
    set -l _has_u 0
    for _arg in \$argv
        if test \$_expect_arg -eq 1
            set _expect_arg 0
            continue
        end
        if test -z "\$_cmd"
            switch "\$_arg"
                case '--'
                    continue
                case '-u' '-g' '-C' '-D' '-h' '-p' '-R' '-T' '-U'
                    set _expect_arg 1
                case '-*'
                    continue
                case '*'
                    set _cmd "\$_arg"
            end
        else
            switch "\$_arg"
                case '--'
                    break
                case '--sync'
                    set _has_S 1
                case '--refresh'
                    set _has_y 1
                case '--sysupgrade'
                    set _has_u 1
                case '--*'
                    continue
                case '-*'
                    string match -q '*S*' -- "\$_arg"; and set _has_S 1
                    string match -q '*y*' -- "\$_arg"; and set _has_y 1
                    string match -q '*u*' -- "\$_arg"; and set _has_u 1
            end
        end
    end
    if begin; test "\$_cmd" = "pacman"; or string match -qr '/pacman\$' -- "\$_cmd"; end
        if test \$_has_S -eq 1 -a \$_has_y -eq 1 -a \$_has_u -eq 1
            if test -x "${BIN_PATH}"
                "${BIN_PATH}" --sync-repo
            else if command -sq pkgapps
                pkgapps --sync-repo
            end
        end
    end
    command sudo \$argv
end
# --- pkgapps auto-updater (Fish) end ---
EOF

        cat <<'EOF' > "$HOME/.config/fish/completions/pkgapps.fish"
function __fish_pkgapps_tracked_apps
    set -l repo_conf "/etc/pkgapps.conf"
    if set -q PKGAPPS_CONF; and test -n "$PKGAPPS_CONF"
        set repo_conf "$PKGAPPS_CONF"
    end
    set -l repo_name "myapps"
    if test -f "$repo_conf"
        set -l parsed (grep '^REPO_NAME=' "$repo_conf" | cut -d'"' -f2)
        if test -n "$parsed"
            set repo_name "$parsed"
        end
    end
    set -l sources_file "$HOME/.config/$repo_name/sources.conf"
    if test -f "$sources_file"
        grep -Ev '^\s*(#|$)' "$sources_file" 2>/dev/null | cut -d'|' -f1
    end
end

function __fish_pkgapps_using_app_action
    set -l cmd (commandline -opc)
    for w in $cmd[2..-1]
        switch "$w"
            case '-d' '--delete' '-r' '--remove' '-u' '--update'
                return 0
        end
    end
    return 1
end

complete -c pkgapps -s h -l help -d "Show detailed help and CLI usage examples"
complete -c pkgapps -s l -l list -d "List tracked applications in repository"
complete -c pkgapps -s i -l install -r -d "Install package from URL or local file"
complete -c pkgapps -s u -l update -d "Check and install updates for tracked apps"
complete -c pkgapps -s d -l delete -d "Uninstall tracked application(s)"
complete -c pkgapps -s r -l remove -d "Uninstall tracked application(s) (alias)"
complete -c pkgapps -s k -l keep -l keep-data -o kd -d "Keep user data when deleting"
complete -c pkgapps -s p -l purge -l reset -l factory-reset -o fr -d "Factory Reset (wipe user data) when deleting"
complete -c pkgapps -s a -l all -d "Select all applicable tracked apps"
complete -c pkgapps -s y -l yes -d "Skip interactive confirmation prompts"
complete -c pkgapps -n '__fish_pkgapps_using_app_action' -f -a '(__fish_pkgapps_tracked_apps)' -d "Tracked application"
EOF
    fi

    # 4. Bash Completion
    if [ -d "$bash_comp_dir" ]; then
        cat <<'EOF' | sudo tee "${bash_comp_dir}/pkgapps" >/dev/null
_pkgapps_bash() {
    local cur prev
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"

    local main_opts="-h --help -l --list -i --install -u --update -d --delete -r --remove -k --keep --keep-data -kd -p --purge --reset --factory-reset -fr -a --all -y --yes"
    local del_mods="-k --keep --keep-data -kd -p --purge --reset --factory-reset -fr -a --all -y --yes"
    local upd_mods="-a --all -y --yes"

    local mode=""
    local idx word
    for ((idx=1; idx < COMP_CWORD; idx++)); do
        word="${COMP_WORDS[idx]}"
        case "$word" in
            -d|--delete|-r|--remove) mode="delete" ;;
            -u|--update) mode="update" ;;
            -i|--install) mode="install" ;;
        esac
    done

    if [[ "$mode" == "delete" || "$mode" == "update" ]]; then
        if [[ "$cur" == -* ]]; then
            if [[ "$mode" == "delete" ]]; then
                COMPREPLY=( $(compgen -W "$del_mods" -- "$cur") )
            else
                COMPREPLY=( $(compgen -W "$upd_mods" -- "$cur") )
            fi
            return 0
        fi
        local repo_conf="${PKGAPPS_CONF:-/etc/pkgapps.conf}"
        local REPO_NAME="myapps"
        [ -f "$repo_conf" ] && source "$repo_conf"
        local sf="$HOME/.config/${REPO_NAME}/sources.conf"
        if [ -f "$sf" ]; then
            local apps
            apps=$(grep -Ev '^\s*(#|$)' "$sf" 2>/dev/null | cut -d'|' -f1 | tr '\n' ' ')
            COMPREPLY=( $(compgen -W "$apps" -- "$cur") )
        fi
        return 0
    fi

    if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "$main_opts" -- "$cur") )
        return 0
    fi

    if [[ "$mode" == "install" || "$prev" == "pkgapps" ]]; then
        COMPREPLY=( $(compgen -f -- "$cur") )
        return 0
    fi

    COMPREPLY=( $(compgen -W "$main_opts" -- "$cur") )
}
complete -F _pkgapps_bash pkgapps
EOF
    fi

    # 5. Omarchy 4+ Updater Integration (Modular post-update.d hook, zero git tree pollution)
    cleanup_legacy_omarchy_hooks
    if is_omarchy_system; then
        mkdir -p "$HOME/.config/omarchy/hooks/post-update.d"
        cat <<EOF > "$HOME/.config/omarchy/hooks/post-update.d/pkgapps"
#!/usr/bin/env bash
# pkgapps automatic updater hook for Omarchy 4+
if [ -x "${BIN_PATH}" ]; then
    "${BIN_PATH}" --hook-upgrade || true
elif command -v pkgapps &>/dev/null; then
    pkgapps --hook-upgrade || true
fi
EOF
        chmod +x "$HOME/.config/omarchy/hooks/post-update.d/pkgapps"
    fi
}

# Safely remove ONLY the [target_repo] section from pacman.conf up to the next [section]
remove_pacman_repo_section() {
    local repo_section="$1"
    local conf_file="${2:-$PACMAN_CONF}"
    [ -f "$conf_file" ] || return 0
    grep -q "^[[:space:]]*\[${repo_section}\][[:space:]]*$" "$conf_file" 2>/dev/null || return 0

    local tmp_pconf
    tmp_pconf="$(mktemp "/tmp/pkgapps-pacman-conf-XXXXXX")"
    awk -v target="[${repo_section}]" '
        BEGIN { skip = 0 }
        /^[[:space:]]*\[[^]]+\][[:space:]]*$/ {
            line = $0
            sub(/^[[:space:]]+/, "", line)
            sub(/[[:space:]]+$/, "", line)
            if (line == target) {
                skip = 1
                next
            } else {
                skip = 0
            }
        }
        !skip { print }
    ' "$conf_file" | cat -s > "$tmp_pconf"

    if [ -w "$conf_file" ]; then
        cat "$tmp_pconf" > "$conf_file"
    else
        sudo cp "$tmp_pconf" "$conf_file" < "$TTY_IN" 2>/dev/null || sudo tee "$conf_file" < "$tmp_pconf" >/dev/null
    fi
    rm -f "$tmp_pconf"
}

# Delegates app auditing, process blocking, Factory Reset / Keep Data & package removal to pkgapps
run_pkgapps_uninstall_all() {
    local target_repo="$1"
    local target_dir="$2"
    local target_app_base="$3"
    shift 3 2>/dev/null || true

    local runner=""
    local tmp_runner=""
    local tmp_conf=""

    if [ -f "${SCRIPT_SOURCE_DIR}/pkgapps" ] && grep -q -- '--uninstall-all' "${SCRIPT_SOURCE_DIR}/pkgapps" 2>/dev/null; then
        runner="${SCRIPT_SOURCE_DIR}/pkgapps"
    elif [ -f "./pkgapps" ] && grep -q -- '--uninstall-all' "./pkgapps" 2>/dev/null; then
        runner="./pkgapps"
    elif [ -n "${OLD_BIN_PATH:-}" ] && [ -f "$OLD_BIN_PATH" ] && grep -q -- '--uninstall-all' "$OLD_BIN_PATH" 2>/dev/null; then
        runner="$OLD_BIN_PATH"
    elif [ -f "$DEFAULT_BIN_PATH" ] && grep -q -- '--uninstall-all' "$DEFAULT_BIN_PATH" 2>/dev/null; then
        runner="$DEFAULT_BIN_PATH"
    else
        tmp_runner="$(mktemp "/tmp/pkgapps-uninstaller-XXXXXX")"
        if ! curl -fsSL "$REPO_RAW_URL" -o "$tmp_runner" 2>/dev/null || [ ! -s "$tmp_runner" ]; then
            rm -f "$tmp_runner"
            echo -e "  ${C_RED}Error: Unable to locate or download updated pkgapps uninstaller helper.${C_RESET}" >&2
            return 1
        fi
        chmod +x "$tmp_runner"
        runner="$tmp_runner"
    fi

    local effective_conf="$GLOBAL_CONF"
    if [ ! -f "$effective_conf" ]; then
        tmp_conf="$(mktemp "/tmp/pkgapps-conf-XXXXXX")"
        printf '%s\n' \
            "REPO_NAME=\"${target_repo}\"" \
            "REPO_DIR=\"${target_dir}\"" \
            "BIN_PATH=\"${OLD_BIN_PATH}\"" \
            "APP_BASE_DIR=\"${target_app_base}\"" \
            > "$tmp_conf"
        effective_conf="$tmp_conf"
    fi

    local rc=0
    PKGAPPS_CONF="$effective_conf" bash "$runner" --uninstall-all "$@" < "$TTY_IN" || rc=$?

    [ -n "$tmp_runner" ] && rm -f "$tmp_runner"
    [ -n "$tmp_conf" ] && rm -f "$tmp_conf"

    return "$rc"
}

cleanup_repo_infrastructure() {
    local target_repo="$1"
    local target_dir="$2"

    ensure_sudo_tty

    # Refresh desktop database and icon cache
    sudo update-desktop-database /usr/share/applications < /dev/null 2>/dev/null || true
    if [ -d "$HOME/.local/share/applications" ]; then
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
    fi
    sudo gtk-update-icon-cache -f -t /usr/share/icons/hicolor < /dev/null 2>/dev/null || true

    # Safely remove [target_repo] block from pacman.conf
    remove_pacman_repo_section "$target_repo" "$PACMAN_CONF"

    sudo rm -f "${PACMAN_HOOKS_DIR}/${target_repo}-cleanup.hook" < /dev/null 2>/dev/null || true
    sudo rm -rf "$target_dir" < /dev/null 2>/dev/null || true
    rm -rf "$HOME/.config/${target_repo}" 2>/dev/null || true
}

perform_full_uninstall() {
    render_header "Uninstalling pkgapps from your ${OS_NAME}..."
    cleanup_repo_infrastructure "$OLD_REPO_NAME" "$OLD_REPO_DIR"

    echo -e "  ${C_CYAN}::${C_RESET} Cleaning shell hooks, completions, and binaries..."
    if [ -f "$HOME/.bashrc" ]; then
        sed -i '/# >>> pkgapps auto-updater >>>/,/# <<< pkgapps auto-updater <<</d' "$HOME/.bashrc" 2>/dev/null || true
        sed -i '/# --- pkgapps auto-updater start ---/,/# --- pkgapps auto-updater end ---/d' "$HOME/.bashrc" 2>/dev/null || true
    fi
    if [ -f "$HOME/.zshrc" ]; then
        sed -i '/# >>> pkgapps auto-updater >>>/,/# <<< pkgapps auto-updater <<</d' "$HOME/.zshrc" 2>/dev/null || true
        sed -i '/# --- pkgapps auto-updater start ---/,/# --- pkgapps auto-updater end ---/d' "$HOME/.zshrc" 2>/dev/null || true
    fi
    rm -f "$HOME/.config/fish/conf.d/pkgapps.fish" "$HOME/.config/fish/completions/pkgapps.fish" 2>/dev/null || true

    rm -f "$HOME/.config/omarchy/hooks/post-update.d/pkgapps" 2>/dev/null || true
    rmdir "$HOME/.config/omarchy/hooks/post-update.d" 2>/dev/null || true
    cleanup_legacy_omarchy_hooks

    local zsh_comp_dir="${PKGAPPS_ZSH_COMP_DIR:-/usr/share/zsh/site-functions}"
    local bash_comp_dir="${PKGAPPS_BASH_COMP_DIR:-/usr/share/bash-completion/completions}"
    sudo rm -f "${zsh_comp_dir}/_pkgapps" "${bash_comp_dir}/pkgapps" < /dev/null 2>/dev/null || true

    if [ "$GLOBAL_CONF" = "/etc/pkgapps.conf" ]; then
        sudo rm -f "$OLD_BIN_PATH" "$BIN_PATH" "$DEFAULT_BIN_PATH" "/usr/bin/pkgapps" "$HOME/.local/bin/pkgapps" "$GLOBAL_CONF" < /dev/null 2>/dev/null || true
    else
        sudo rm -f "$OLD_BIN_PATH" "$BIN_PATH" "$HOME/.local/bin/pkgapps" "$GLOBAL_CONF" < /dev/null 2>/dev/null || true
    fi
    rm -f "$HOME/.local/bin/pkgapps" 2>/dev/null || true
    sudo pacman -Sy < /dev/null >/dev/null 2>&1 || true

    echo ""
    echo -e "  ${C_GREEN}✓ pkgapps, all tracked applications, repositories, and shell hooks have been completely removed.${C_RESET}"
    echo ""
}

perform_fresh_install() {
    render_header "Installing pkgapps on your ${OS_NAME}..."
    write_global_conf
    install_dependencies
    install_pkgapps_binary
    configure_shells_and_omarchy

    echo -e "  ${C_CYAN}::${C_RESET} Initializing local Pacman repository [${REPO_NAME}]..."
    PKGAPPS_CONF="$GLOBAL_CONF" "$BIN_PATH" --init < "$TTY_IN"

    echo ""
    echo -e "  ${C_GREEN}✓ pkgapps setup completed successfully!${C_RESET}"
    echo -e "  ${C_DIM}Restart your terminal or reload your shell to activate autocompletions.${C_RESET}"
    echo ""
}

perform_migration() {
    render_header "Migrating pkgapps installation & packages..."
    ensure_sudo_tty

    # 1. Move repository directory & database if changed
    if [ "$OLD_REPO_DIR" != "$REPO_DIR" ] || [ "$OLD_REPO_NAME" != "$REPO_NAME" ]; then
        echo -e "  ${C_CYAN}::${C_RESET} Migrating repository [${OLD_REPO_NAME}] (${OLD_REPO_DIR}) -> [${REPO_NAME}] (${REPO_DIR})..."
        sudo mkdir -p "$REPO_DIR" < "$TTY_IN"
        sudo chown -R "$USER:$USER" "$REPO_DIR" < "$TTY_IN"
        chmod 755 "$REPO_DIR"

        if [ -d "$OLD_REPO_DIR" ] && [ "$OLD_REPO_DIR" != "$REPO_DIR" ]; then
            cp -a "$OLD_REPO_DIR"/*.pkg.tar.zst* "$REPO_DIR/" 2>/dev/null || true
        fi

        # Rebuild DB under new repo name
        tar -czf "${REPO_DIR}/${REPO_NAME}.db.tar.gz" -T /dev/null
        ln -sf "${REPO_NAME}.db.tar.gz" "${REPO_DIR}/${REPO_NAME}.db"
        shopt -s nullglob
        local pkgs=("$REPO_DIR"/*.pkg.tar.zst)
        if [ "${#pkgs[@]}" -gt 0 ]; then
            repo-add -R "${REPO_DIR}/${REPO_NAME}.db.tar.gz" "${pkgs[@]}" >/dev/null
        fi
        shopt -u nullglob

        remove_pacman_repo_section "$OLD_REPO_NAME" "$PACMAN_CONF"
        sudo rm -f "${PACMAN_HOOKS_DIR}/${OLD_REPO_NAME}-cleanup.hook" < "$TTY_IN" 2>/dev/null || true
        [ "$OLD_REPO_DIR" != "$REPO_DIR" ] && sudo rm -rf "$OLD_REPO_DIR" < "$TTY_IN" 2>/dev/null || true
    fi

    # 2. Move user sources.conf if repo name changed
    if [ "$OLD_REPO_NAME" != "$REPO_NAME" ]; then
        mkdir -p "$HOME/.config/${REPO_NAME}"
        if [ -f "$HOME/.config/${OLD_REPO_NAME}/sources.conf" ]; then
            mv "$HOME/.config/${OLD_REPO_NAME}/sources.conf" "$HOME/.config/${REPO_NAME}/sources.conf"
        else
            touch "$HOME/.config/${REPO_NAME}/sources.conf"
        fi
        rm -rf "$HOME/.config/${OLD_REPO_NAME}" 2>/dev/null || true
    fi

    # 3. Move installed apps base directory & sync Pacman local DB if changed
    if [ "$OLD_APP_BASE_DIR" != "$APP_BASE_DIR" ]; then
        echo -e "  ${C_CYAN}::${C_RESET} Migrating installed applications from ${OLD_APP_BASE_DIR} to ${APP_BASE_DIR}..."
        sudo mkdir -p "$APP_BASE_DIR" < "$TTY_IN"
        local sf="$HOME/.config/${REPO_NAME}/sources.conf"
        local old_rel="${OLD_APP_BASE_DIR#/}"
        local new_rel="${APP_BASE_DIR#/}"

        if [ -f "$sf" ]; then
            while IFS='|' read -r app_slug _rest || [ -n "$app_slug" ]; do
                [[ -z "$app_slug" || "$app_slug" =~ ^[[:space:]]*# ]] && continue
                if [ -d "${OLD_APP_BASE_DIR}/${app_slug}" ]; then
                    sudo rm -rf "${APP_BASE_DIR}/${app_slug}" < /dev/null 2>/dev/null || true
                    sudo mv "${OLD_APP_BASE_DIR}/${app_slug}" "${APP_BASE_DIR}/${app_slug}" < /dev/null
                    # Update symlink in /usr/bin and .desktop file
                    if [ -L "/usr/bin/${app_slug}" ]; then
                        local old_target
                        old_target=$(readlink "/usr/bin/${app_slug}")
                        local new_target="${old_target/#$OLD_APP_BASE_DIR/$APP_BASE_DIR}"
                        sudo ln -sf "$new_target" "/usr/bin/${app_slug}" < /dev/null
                    fi
                    if [ -f "/usr/share/applications/${app_slug}.desktop" ]; then
                        sudo sed -i "s|${OLD_APP_BASE_DIR}/${app_slug}|${APP_BASE_DIR}/${app_slug}|g" "/usr/share/applications/${app_slug}.desktop" < /dev/null
                    fi
                    # Sync Pacman local database files list so pacman -Ql and pacman -Rns track the new path
                    shopt -s nullglob
                    local db_files=("${PACMAN_LOCAL_DB_DIR}/${app_slug}-bin-"*/files)
                    if [ "${#db_files[@]}" -gt 0 ]; then
                        sudo sed -i "s|^${old_rel}/${app_slug}|${new_rel}/${app_slug}|g" "${db_files[@]}" < /dev/null 2>/dev/null || true
                    fi
                    shopt -u nullglob
                fi
            done < "$sf"
        fi
    fi

    # 4. Move binary if changed
    if [ "$OLD_BIN_PATH" != "$BIN_PATH" ] && [ -f "$OLD_BIN_PATH" ]; then
        sudo rm -f "$OLD_BIN_PATH" < "$TTY_IN"
    fi

    write_global_conf
    install_dependencies
    install_pkgapps_binary
    configure_shells_and_omarchy
    PKGAPPS_CONF="$GLOBAL_CONF" "$BIN_PATH" --init < "$TTY_IN"

    echo ""
    echo -e "  ${C_GREEN}✓ Migration completed! All settings, packages, and Pacman DB paths have been updated.${C_RESET}"
    echo ""
}

# ==============================================================================
# Main Entry Flow
# ==============================================================================
if [ "$IS_INSTALLED" -eq 0 ]; then
    # --------------------------------------------------------------------------
    # STATE A: Fresh Installation
    # --------------------------------------------------------------------------
    while true; do
        render_header "Lets setup pkgapps on your ${OS_NAME}..."
        show_config_summary_table "New Installation (Default Settings)"

        prompt_buttons \
            "Would you like to install pkgapps on your ${OS_NAME}?" \
            "y Yes • n No • c Custom Installation" \
            "Yes" "No" "Custom Installation"

        case "$SELECTED_INDEX" in
            0)
                perform_fresh_install
                exit 0
                ;;
            1)
                echo -e "  ${C_YELLOW}==> Installation cancelled by user.${C_RESET}"
                exit 0
                ;;
            2)
                if customize_settings_interactive "Customize pkgapps installation parameters..."; then
                    perform_fresh_install
                    exit 0
                fi
                ;;
        esac
    done
else
    # --------------------------------------------------------------------------
    # STATE B: Existing Installation Detected
    # --------------------------------------------------------------------------
    while true; do
        render_header "An existing pkgapps installation was detected on your ${OS_NAME}."
        show_config_summary_table "Installed & Active"

        prompt_buttons \
            "What would you like to do?" \
            "u Update / Refresh • r Clean Reinstall • e Edit pkgapps • d Delete • c Cancel" \
            "Update / Refresh" "Reinstall (Clean)" "Edit pkgapps" "Delete" "Cancel / Abort"

        case "$SELECTED_INDEX" in
            0)
                # Update / Refresh binary and shell hooks (preserves existing apps & repo)
                perform_fresh_install
                exit 0
                ;;
            1)
                # Confirmation for Clean Overwrite / Reinstall
                render_header "Confirm Clean Reinstallation on ${OS_NAME}"
                show_config_summary_table "Overwrite / Reset to Defaults"
                prompt_buttons \
                    "Are you sure you want to overwrite? All settings will reset to defaults." \
                    "y Yes, overwrite • n No, go back" \
                    "Yes" "No"

                if [ "$SELECTED_INDEX" -eq 0 ]; then
                    if ! run_pkgapps_uninstall_all "$OLD_REPO_NAME" "$OLD_REPO_DIR" "$OLD_APP_BASE_DIR"; then
                        continue
                    fi

                    cleanup_repo_infrastructure "$OLD_REPO_NAME" "$OLD_REPO_DIR"
                    REPO_NAME="$DEFAULT_REPO_NAME"
                    REPO_DIR="$DEFAULT_REPO_DIR"
                    BIN_PATH="$DEFAULT_BIN_PATH"
                    APP_BASE_DIR="$DEFAULT_APP_DIR"
                    perform_fresh_install
                    exit 0
                fi
                ;;
            2)
                # Edit & Migrate existing installation
                if customize_settings_interactive "Edit pkgapps paths & migrate installed applications..."; then
                    render_header "Confirm Migration of pkgapps Environment"
                    show_config_summary_table "Migrate Existing Installation"
                    prompt_buttons \
                        "Apply new paths and automatically move all existing packages, configs, and apps?" \
                        "y Yes, migrate now • n No, go back" \
                        "Yes" "No"

                    if [ "$SELECTED_INDEX" -eq 0 ]; then
                        perform_migration
                        exit 0
                    fi
                fi
                ;;
            3)
                # Confirmation for Complete Deletion
                render_header "Confirm Complete Uninstallation from ${OS_NAME}"
                show_config_summary_table "Complete Removal (Uninstall & Purge)"
                prompt_buttons \
                    "Are you sure you want to completely delete pkgapps, tracked applications, and shell hooks?" \
                    "y Yes, delete • n No, go back" \
                    "Yes" "No"

                if [ "$SELECTED_INDEX" -eq 0 ]; then
                    if ! run_pkgapps_uninstall_all "$OLD_REPO_NAME" "$OLD_REPO_DIR" "$OLD_APP_BASE_DIR"; then
                        continue
                    fi

                    perform_full_uninstall
                    exit 0
                fi
                ;;
            4)
                echo -e "  ${C_DIM}==> No changes made. Exiting.${C_RESET}"
                exit 0
                ;;
        esac
    done
fi

}

main "$@" < "$TTY_IN"
