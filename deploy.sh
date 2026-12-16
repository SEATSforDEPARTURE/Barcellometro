#!/usr/bin/env bash
set -euo pipefail

# VPS_GLOBAL_DEPLOY_GUARD_V1: part of this native deploy entrypoint.
# All three projects run as the same VPS account. Never unlink the lock inode.
_vps_deploy_entry="$(realpath -- "${BASH_SOURCE[0]}")"
_vps_deploy_state="$HOME/.cache/vps-global-deploy"
_vps_deploy_lock="$_vps_deploy_state/deploy.lock"
_vps_deploy_resume=0
# BM's private candidate self-reexec inherits its existing project lock, not
# arbitrary descriptors. The outer native deploy retains the VPS lock; the
# Python resume code also validates the checkpoint, worktree and project lock.
if [[ bm == bm && $# == 4 && "${1:-}" == --resume-state && "${3:-}" == --resume-lock-fd && "${4:-}" =~ ^[0-9]+$ && -n "${BM_PROJECT_DIR:-}" ]]; then
  if [[ "$_vps_deploy_entry" == "$(dirname -- "$(realpath -- "$2")")/candidate/deploy.sh" && "/proc/$$/fd/$4" -ef "$BM_PROJECT_DIR/BM_snapshots/.deploy.lock" ]] && flock -n "$4"; then
    _vps_deploy_resume=1
  fi
fi
if [[ "${VPS_GLOBAL_DEPLOY_ENTRY:-}" == "$_vps_deploy_entry" && "${VPS_GLOBAL_DEPLOY_FD:-}" =~ ^[0-9]+$ && "/proc/$$/fd/${VPS_GLOBAL_DEPLOY_FD}" -ef "$_vps_deploy_lock" ]] && flock -n "$VPS_GLOBAL_DEPLOY_FD"; then
  _vps_deploy_resume=1
fi
if [[ "$_vps_deploy_resume" != 1 ]]; then
  # The parent survives native self-reexec, failures and native log finalization.
  # The global lock is held until restoration, not during the optional log tail.
  _vps_follow="${FOLLOW_LOGS:-1}"
  set +e
  (
    set -euo pipefail
    _vps_old_umask="$(umask)"
    umask 077
    mkdir -p -- "$_vps_deploy_state"
    chmod 700 -- "$_vps_deploy_state"
    exec {_vps_fd}>>"$_vps_deploy_lock"
    if ! flock -n "$_vps_fd"; then
      printf '❌ Deploy rifiutato: un altro deploy è in corso sul VPS.\n' >&2
      exit 75
    fi
    export VPS_GLOBAL_DEPLOY_FD="$_vps_fd" VPS_GLOBAL_DEPLOY_ENTRY="$_vps_deploy_entry"
    _vps_journal="$_vps_deploy_state/restore.units"
    _vps_unit_allowed() {
      [[ "$1" =~ ^(overlay[-@][[:alnum:]_.@-]+|barcellometro([-@][[:alnum:]_.@-]+)?|tiktok([-_]?live)?[-_]?recorder([-@][[:alnum:]_.@-]+)?|ollama([-@][[:alnum:]_.@-]+)?)\.(service|timer|socket|path)$ ]]
    }
    _vps_trigger() { [[ "$1" != *.service || "$1" == *watchdog* ]]; }
    _vps_native_owned() {
      # BM must observe its original instance/dashboard state and keep its
      # verified rollback semantics. Its own native stop precedes any update.
      [[ bm == bm ]] || return 1
      case "$1" in barcellometro@main.service|barcellometro@worker1.service|barcellometro@worker2.service|barcellometro-dashboard.service|barcellometro.service) return 0 ;; *) return 1 ;; esac
    }
    _vps_inventory() {
      local raw unit load active rest
      raw="$(systemctl list-units --all --type=service,timer,socket,path --plain --no-legend --no-pager)" || return 1
      while read -r unit load active rest; do
        if _vps_unit_allowed "$unit" && ! _vps_native_owned "$unit"; then printf '%s %s\n' "$unit" "$active"; fi
      done <<< "$raw"
    }
    _vps_restore() {
      [[ -f "$_vps_journal" ]] || return 0
      local unit pass state failed=0
      printf '\n== RIPRISTINO SERVIZI VPS ==\n'
      for pass in application trigger; do
        while IFS= read -r unit; do
          [[ -n "$unit" ]] || continue
          # TAM is hosted on Railway. Ignore only its obsolete local restore record.
          if [[ "$unit" == telegram-activity-manager.service ]]; then continue; fi
          if ! _vps_unit_allowed "$unit"; then failed=1; continue; fi
          if _vps_trigger "$unit"; then [[ "$pass" == trigger ]] || continue; else [[ "$pass" == application ]] || continue; fi
          state="$(systemctl show -p ActiveState --value "$unit")" || { failed=1; continue; }
          if [[ "$state" != active ]]; then
            printf 'START %s\n' "$unit"
            if [[ "$(systemctl show -p Result --value "$unit")" == start-limit-hit ]]; then
              sudo -n -- /usr/bin/systemctl reset-failed "$unit" || { failed=1; continue; }
            fi
            if ! sudo -n -- /usr/bin/systemctl start "$unit"; then
              if [[ "$(systemctl show -p Result --value "$unit")" == start-limit-hit ]]; then
                sudo -n -- /usr/bin/systemctl reset-failed "$unit" && sudo -n -- /usr/bin/systemctl start "$unit" || { failed=1; continue; }
              else failed=1; continue; fi
            fi
          fi
          state="$(systemctl show -p ActiveState --value "$unit")" || { failed=1; continue; }
          if [[ "$state" != active ]]; then printf '❌ Ripristino incompleto: %s (%s)\n' "$unit" "$state" >&2; failed=1; fi
        done < "$_vps_journal"
      done
      if [[ "$failed" == 0 ]]; then
        rm -f -- "$_vps_journal" || return 1
        printf '✅ Servizi sospesi ripristinati.\n'
      else return 1; fi
    }
    _vps_exit() {
      local rc=$?
      trap - EXIT
      trap '' INT TERM HUP
      if ! _vps_restore; then
        printf '❌ Ripristino incompleto. Il prossimo deploy tenterà il recupero prima di aggiornare.\n' >&2
        rc=1
      fi
      # Close, rather than unlock: surviving descendants retain the lock.
      exec {_vps_fd}>&- || rc=1
      exit "$rc"
    }
    trap '_vps_exit' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    if [[ -f "$_vps_journal" ]]; then
      printf '⚠️ Ripristino precedente pendente: recupero prima di ogni nuovo deploy.\n'
      # EXIT restores under the lock. A new invocation is required afterwards.
      exit 1
    fi
    printf '\n== LOCK GLOBALE VPS ACQUISITO ==\n'
    if [[ bm == bm ]]; then
      for _vps_arg in "$@"; do
        case "$_vps_arg" in --snapshot|--snapshot=*|--help|-h) umask "$_vps_old_umask"; FOLLOW_LOGS=0 bash "$_vps_deploy_entry" "$@"; exit $? ;; esac
      done
    fi
    _vps_before="$(_vps_inventory)"
    _vps_active=()
    while read -r _vps_unit _vps_status; do
      [[ -n "$_vps_unit" ]] || continue
      case "$_vps_status" in
        active) _vps_active+=("$_vps_unit") ;;
        inactive|failed) ;;
        *) printf '❌ Unità in transizione: %s (%s). Nessun aggiornamento.\n' "$_vps_unit" "$_vps_status" >&2; exit 1 ;;
      esac
    done <<< "$_vps_before"
    if (( ${#_vps_active[@]} )); then
      # Verify privilege for all stop/start operations before stopping anything.
      for _vps_unit in "${_vps_active[@]}"; do
        sudo -n -l -- /usr/bin/systemctl stop "$_vps_unit" >/dev/null
        sudo -n -l -- /usr/bin/systemctl start "$_vps_unit" >/dev/null
      done
      # Persist the original active set before any stop, including partial failures.
      _vps_tmp="$(mktemp "$_vps_deploy_state/restore.XXXXXX")"
      printf '%s\n' "${_vps_active[@]}" > "$_vps_tmp"
      mv -f -- "$_vps_tmp" "$_vps_journal"
      printf '\n== SOSPENSIONE SERVIZI VPS ==\n'
      for _vps_pass in trigger application; do
        for _vps_unit in "${_vps_active[@]}"; do
          if _vps_trigger "$_vps_unit"; then [[ "$_vps_pass" == trigger ]] || continue; else [[ "$_vps_pass" == application ]] || continue; fi
          printf 'STOP %s\n' "$_vps_unit"
          sudo -n -- /usr/bin/systemctl stop "$_vps_unit"
        done
      done
    fi
    _vps_after="$(_vps_inventory)"
    while read -r _vps_unit _vps_status; do
      [[ -n "$_vps_unit" ]] || continue
      case "$_vps_status" in inactive|failed) ;; *) printf '❌ Servizio ancora attivo: %s (%s)\n' "$_vps_unit" "$_vps_status" >&2; exit 1 ;; esac
    done <<< "$_vps_after"
    printf '✅ Sospensione globale completata (eventuali unità native BM gestite dal suo deploy); memoria disponibile:\n'
    free -h
    umask "$_vps_old_umask"
    FOLLOW_LOGS=0 bash "$_vps_deploy_entry" "$@"
  )
  _vps_rc=$?
  set -e
  printf '[vps-global-deploy] Esito complessivo (deploy + ripristino): exit %s\n' "$_vps_rc"
  if [[ "$_vps_rc" == 0 && "$_vps_follow" == 1 ]]; then
    _vps_tail=1; for _vps_arg in "$@"; do case "$_vps_arg" in --snapshot|--snapshot=*|--help|-h) _vps_tail=0 ;; esac; done; if [[ "$_vps_tail" == 1 ]]; then printf '\n== 📜 LOG LIVE ==\n'; exec sudo journalctl -u barcellometro@main.service -u barcellometro@worker1.service -u barcellometro@worker2.service -u barcellometro-dashboard.service -f; fi
  fi
  exit "$_vps_rc"
fi
unset _vps_deploy_resume _vps_deploy_entry _vps_deploy_state _vps_deploy_lock
# END VPS_GLOBAL_DEPLOY_GUARD_V1
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/tools/maintenance/bm_deploy.py" --root "${BM_PROJECT_DIR:-$HERE}" "$@"
