function __fish_pkgapps_tracked_apps
    set -l repo_conf "/etc/pkgapps.conf"
    if set -q PKGAPPS_CONF; and test -n "$PKGAPPS_CONF"
        set repo_conf "$PKGAPPS_CONF"
    end
    set -l repo_name "myapps"
    if test -f "$repo_conf"
        set -l parsed (sed -nE 's/^REPO_NAME="?([a-z0-9][a-z0-9._-]*)"?[[:space:]]*$/\1/p' "$repo_conf" | head -n 1)
        if test -n "$parsed"
            set repo_name "$parsed"
        end
    end
    set -l cfg_base "$HOME/.config"
    if set -q XDG_CONFIG_HOME; and test -n "$XDG_CONFIG_HOME"
        set cfg_base "$XDG_CONFIG_HOME"
    end
    set -l state_file "$cfg_base/$repo_name/state.json"
    set -l sources_file "$cfg_base/$repo_name/sources.conf"
    if test -f "$state_file"; and test -x /usr/bin/python3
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
    else if test -f "$sources_file"
        grep -Ev '^[[:space:]]*(#|$)' "$sources_file" | cut -d'|' -f1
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

complete -c pkgapps -s h -l help -d "Show help and CLI usage"
complete -c pkgapps -s l -l list -d "List tracked applications"
complete -c pkgapps -s i -l install -r -d "Install package from URL or local file"
complete -c pkgapps -s u -l update -d "Check and update tracked apps"
complete -c pkgapps -s d -l delete -d "Uninstall tracked application(s)"
complete -c pkgapps -s r -l remove -d "Uninstall tracked application(s) (alias)"
complete -c pkgapps -s k -l keep -l keep-data -o kd -o dk -d "Keep user data when deleting"
complete -c pkgapps -s p -l purge -l reset -l factory-reset -l wipe -o fr -o dp -o pd -d "Factory Reset user data when deleting"
complete -c pkgapps -s a -l all -d "Select all tracked apps"
complete -c pkgapps -s y -l yes -l noconfirm -d "Skip interactive confirmation prompts"
complete -c pkgapps -l init -d "Verify dependencies and migrate legacy config"
complete -c pkgapps -l sync-db -d "Reconcile local DB and sync only repo"
complete -c pkgapps -l sync-repo -d "Reconcile local DB and sync only repo (alias)"
complete -c pkgapps -l refresh-icon -d "Re-detect icon instead of reusing pinned cache"
complete -c pkgapps -l force-check -d "Re-inspect unversioned/remote artifacts"
complete -c pkgapps -l allow-http -d "Permit plain http:// URLs and redirects"
complete -c pkgapps -l suid-sandbox -d "Apply 4755 SUID to verified ELF chrome-sandbox"
complete -c pkgapps -l debug -d "Enable debug logging"
complete -c pkgapps -l verbose -d "Enable verbose info logging"
complete -c pkgapps -n '__fish_pkgapps_using_app_action' -f -a '(__fish_pkgapps_tracked_apps)' -d "Tracked application"
