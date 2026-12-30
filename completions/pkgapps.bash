# Bash completion for pkgapps v2 (reads state.json with sources.conf fallback).

_pkgapps_tracked_apps() {
    local repo_conf="${PKGAPPS_CONF:-/etc/pkgapps.conf}"
    local repo_name="myapps"
    if [ -f "$repo_conf" ]; then
        local parsed
        parsed="$(sed -nE 's/^REPO_NAME="?([a-z0-9][a-z0-9._-]*)"?[[:space:]]*$/\1/p' "$repo_conf" | head -n 1)"
        [ -n "$parsed" ] && repo_name="$parsed"
    fi
    local cfg_dir="${XDG_CONFIG_HOME:-$HOME/.config}/${repo_name}"
    local state_file="${cfg_dir}/state.json"
    local sources_file="${cfg_dir}/sources.conf"

    if [ -f "$state_file" ] && [ -x /usr/bin/python3 ]; then
        /usr/bin/python3 -c '
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    apps = data.get("apps", {}) if isinstance(data, dict) else {}
    for slug in sorted(apps):
        print(slug)
except (OSError, ValueError):
    pass
' "$state_file"
    elif [ -f "$sources_file" ]; then
        grep -Ev '^[[:space:]]*(#|$)' "$sources_file" | cut -d'|' -f1
    fi
}

_pkgapps_bash() {
    local cur prev
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"

    local main_opts="-h --help -l --list -i --install -u --update -d --delete -r --remove -k --keep --keep-data -kd -dk -p --purge --reset --factory-reset --wipe -fr -dp -pd -a --all -y --yes --noconfirm --init --sync-db --sync-repo --refresh-icon --force-check --allow-http --suid-sandbox --debug --verbose"
    local del_mods="-k --keep --keep-data -kd -dk -p --purge --reset --factory-reset --wipe -fr -dp -pd -a --all -y --yes --noconfirm --debug --verbose"
    local upd_mods="-a --all -y --yes --noconfirm --refresh-icon --force-check --allow-http --suid-sandbox --debug --verbose"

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
        local apps
        apps="$(_pkgapps_tracked_apps | tr '\n' ' ')"
        COMPREPLY=( $(compgen -W "$apps" -- "$cur") )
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
