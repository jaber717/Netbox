#!/usr/bin/env bash
# AD login for NetBox, limited to one AD security group.
#
#   sudo ./ldap/enable-ldap.sh [--ldaps] [--ca FILE]   enable or reconfigure
#   sudo ./ldap/enable-ldap.sh --test                   test one AD login (exit 0 = allowed)
#   sudo ./ldap/enable-ldap.sh --status                 last sync result (exit 1 = alert)
#   sudo ./ldap/enable-ldap.sh --revoke USER            emergency: block and revoke now, no AD needed
#   sudo ./ldap/enable-ldap.sh --unblock USER           allow a blocked user to log in again
#   sudo ./ldap/enable-ldap.sh --disable                turn LDAP off, revoke all AD accounts
#
# Changes are staged and health-checked. On failure the previous files, helper scripts,
# systemd units, timer state and (if newly installed) libraries are restored, and the managed
# permissions are rebuilt from the previous configuration. Database steps that revoke users run
# last, in one transaction, so a failed run never leaves users half-revoked.
set -Eeuo pipefail
umask 027

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
ETC=/etc/netbox
APP=/opt/netbox/netbox
PY=/opt/netbox/venv/bin/python
CONF="${ETC}/configuration.py"
LDAPCONF="${ETC}/ldap_config.py"
FLAG="${ETC}/auth.py"            # LDAP is enabled exactly while this file exists
BLOCK="${ETC}/ldap_blocked"
LINK="${APP}/netbox/ldap_config.py"
LIB=/opt/netbox-company/ldap
STATE=/var/lib/netbox-ldap      # status.json (world-readable, no secrets) and the shared lock
BACKUPS="${ETC}/ldap-backup"    # root-only; holds the bind password; purged on --disable
KEEP_BACKUPS=3
UNITDIR=/etc/systemd/system
UNITS=(netbox-ldap-sync.service netbox-ldap-sync.timer)
HELPERS=(nb_ldap_policy.py grant.py sync.py verify.py test_login.py)
ETC_FILES=(configuration.py ldap_config.py auth.py ldap_blocked)
PORT=389
PLAINTEXT=0
TLSOPT=0             # --ldaps or --ca given
CA=/etc/pki/tls/certs/ca-bundle.crt
MODE=enable
TARGET=""

usage() {
  echo "Usage: sudo $0 [--ldaps] [--ca FILE] [--plaintext] | --test | --status | --revoke USER | --unblock USER | --disable" >&2
  exit 2
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ldaps) PORT=636; TLSOPT=1 ;;
    --plaintext) PLAINTEXT=1 ;;
    --ca) [[ $# -ge 2 ]] || usage; CA="$(realpath -e -- "$2")"; TLSOPT=1; shift ;;
    --test) MODE="test" ;;
    --status) MODE="status" ;;
    --disable) MODE="disable" ;;
    --revoke|--unblock) [[ $# -ge 2 && "$2" =~ ^[A-Za-z0-9._@-]+$ ]] || usage; MODE="${1#--}"; TARGET="$2"; shift ;;
    *) usage ;;
  esac
  shift
done

die() { echo "FAIL: $*" >&2; exit 1; }
say() { echo "== $*"; }

(( PLAINTEXT && TLSOPT )) && die "--plaintext cannot be combined with --ldaps or --ca"

[[ ${EUID} -eq 0 ]] || die "run with sudo"
[[ -x "${PY}" && -f "${CONF}" && -d /opt/netbox-company ]] || die "managed NetBox install not found"

# One lock for this script and the sync timer.
install -d -o netbox -g netbox -m 0755 "${STATE}"
[[ -e "${STATE}/lock" ]] || install -o netbox -g netbox -m 0644 /dev/null "${STATE}/lock"
if [[ "${MODE}" != status ]]; then
  exec 9<"${STATE}/lock"
  flock -w 300 9 || die "another LDAP operation or the sync timer is still running"
fi

# ---------- state handling ----------
SNAP=""
STAGED=0      # 0 nothing changed, 1 helper files changed, 2 NetBox configuration changed
LIBS_NEW=0    # LDAP libraries were installed by this run
WORK="$(mktemp -d "${ETC}/.ldap-work.XXXXXX")"
RB_ERRORS=()

on_exit() {
  local rc=$?
  trap - EXIT
  rm -rf -- "${WORK}"
  if [[ ${rc} -ne 0 && ${STAGED} -ge 1 ]]; then
    echo "ROLLBACK: restoring files, helpers, units and timer state from ${SNAP}" >&2
    restore
    if [[ ${STAGED} -ge 2 ]]; then
      if ! { systemctl restart netbox netbox-rq && healthy any; }; then
        RB_ERRORS+=("NetBox is not healthy after restoring the previous files (journalctl -u netbox)")
      elif ! nb grant.py >/dev/null; then
        RB_ERRORS+=("managed permissions could not be rebuilt from the previous configuration")
      fi
    fi
  fi
  if [[ ${rc} -ne 0 && ${LIBS_NEW} -eq 1 ]]; then
    "${PY}" -m pip uninstall -y -q django-auth-ldap python-ldap pyasn1 pyasn1-modules \
      || RB_ERRORS+=("could not uninstall the LDAP libraries installed by this run")
  fi
  if [[ ${rc} -ne 0 && ( ${STAGED} -ge 1 || ${LIBS_NEW} -eq 1 ) ]]; then
    if [[ ${#RB_ERRORS[@]} -eq 0 && ${STAGED} -ge 2 ]]; then
      echo "ROLLBACK OK: previous files restored, NetBox healthy, managed permissions rebuilt from the previous configuration (same content, new IDs)." >&2
    elif [[ ${#RB_ERRORS[@]} -eq 0 ]]; then
      echo "ROLLBACK OK: NetBox configuration was not changed; helper files and libraries restored." >&2
    else
      printf 'ROLLBACK FAILED: %s\n' "${RB_ERRORS[@]}" >&2
      rc=3
    fi
  fi
  [[ -d "${BACKUPS}" ]] && prune_backups
  exit "${rc}"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

tmp() { mktemp "${WORK}/f.XXXXXX"; }

# put SRC DEST [MODE]: atomic replace, root:netbox
put() {
  local t; t="$(mktemp "${ETC}/.ldap-put.XXXXXX")"
  cat -- "$1" > "${t}"
  chown root:netbox "${t}"; chmod "${3:-0640}" "${t}"
  mv -f -- "${t}" "$2"
}

link_state() { if [[ -e "${LDAPCONF}" ]]; then ln -sfn "${LDAPCONF}" "${LINK}"; else rm -f "${LINK}"; fi; }
libs_ok() { runuser -u netbox -- "${PY}" -c 'import ldap, django_auth_ldap.backend' 2>/dev/null; }
timer_on() { systemctl is-enabled --quiet netbox-ldap-sync.timer 2>/dev/null; }

snapshot() {
  SNAP="${BACKUPS}/$(date +%Y%m%dT%H%M%S)-$$"
  install -d -m 0700 -o root -g root "${BACKUPS}" "${SNAP}" "${SNAP}/units"
  local f
  for f in "${ETC_FILES[@]}"; do
    if [[ -e "${ETC}/${f}" ]]; then cp -p -- "${ETC}/${f}" "${SNAP}/${f}"; fi
  done
  if [[ -d "${LIB}" ]]; then tar -C "$(dirname "${LIB}")" -cpf "${SNAP}/lib.tar" "$(basename "${LIB}")"; fi
  for f in "${UNITS[@]}"; do
    if [[ -e "${UNITDIR}/${f}" ]]; then cp -p -- "${UNITDIR}/${f}" "${SNAP}/units/${f}"; fi
  done
  if timer_on; then echo enabled > "${SNAP}/timer"; else echo disabled > "${SNAP}/timer"; fi
}

restore() {
  local f t
  for f in "${ETC_FILES[@]}"; do
    if [[ -e "${SNAP}/${f}" ]]; then
      t="$(mktemp "${ETC}/.ldap-put.XXXXXX")" && cp -p -- "${SNAP}/${f}" "${t}" && mv -f -- "${t}" "${ETC}/${f}" \
        || RB_ERRORS+=("restore ${ETC}/${f}")
    else
      rm -f -- "${ETC:?}/${f}" || RB_ERRORS+=("remove ${ETC}/${f}")
    fi
  done
  link_state || RB_ERRORS+=("ldap_config.py link")
  rm -rf -- "${LIB}" || RB_ERRORS+=("remove ${LIB}")
  if [[ -e "${SNAP}/lib.tar" ]]; then
    tar -C "$(dirname "${LIB}")" -xpf "${SNAP}/lib.tar" || RB_ERRORS+=("restore ${LIB}")
  fi
  for f in "${UNITS[@]}"; do
    if [[ -e "${SNAP}/units/${f}" ]]; then
      cp -p -- "${SNAP}/units/${f}" "${UNITDIR}/${f}" || RB_ERRORS+=("restore unit ${f}")
    else
      rm -f -- "${UNITDIR:?}/${f}" || RB_ERRORS+=("remove unit ${f}")
    fi
  done
  systemctl daemon-reload || RB_ERRORS+=("systemctl daemon-reload")
  if [[ "$(cat "${SNAP}/timer")" == enabled ]]; then
    systemctl enable --now netbox-ldap-sync.timer || RB_ERRORS+=("re-enable sync timer")
  elif timer_on; then
    systemctl disable --now netbox-ldap-sync.timer || RB_ERRORS+=("disable sync timer")
  fi
}

prune_backups() {
  local old
  old="$(find "${BACKUPS}" -mindepth 1 -maxdepth 1 -type d | sort | head -n -"${KEEP_BACKUPS}")" || true
  [[ -z "${old}" ]] || echo "${old}" | xargs -r rm -rf --
}

# ---------- helpers ----------
code() { curl -ks --connect-timeout 3 --max-time 5 -o /dev/null -w '%{http_code}' "https://127.0.0.1$1" || true; }

# Login page served, both services active and stable. Unless called with "any", anonymous
# UI and API must also be refused. Bounded to about two minutes.
healthy() {
  local anon=302 deadline=$((SECONDS + 120))
  [[ "${1:-}" == any ]] && anon='[0-9]+'
  while (( SECONDS < deadline )); do
    if [[ "$(code /login/)" == 200 && "$(code /)" =~ ^${anon}$ && "$(code /api/dcim/devices/)" == 403 ]] \
        && systemctl is-active --quiet netbox netbox-rq; then
      sleep 5
      systemctl is-active --quiet netbox netbox-rq && return 0
    fi
    sleep 2
  done
  return 1
}

# Run a helper from ${LIB} inside NetBox as the netbox user. stdin stays free for getpass.
nb() { runuser -u netbox -- "${PY}" "${APP}/manage.py" shell -v 0 -c "exec(open('${LIB}/$1').read())"; }

install_helpers() {
  install -d -m 0750 -o root -g netbox "${LIB}"
  local f
  for f in "${HELPERS[@]}"; do install -m 0640 -o root -g netbox "${HERE}/${f}" "${LIB}/${f}"; done
}

install_units() {
  local f
  for f in "${UNITS[@]}"; do install -m 0644 -o root -g root "${HERE}/${f}" "${UNITDIR}/${f}"; done
  systemctl daemon-reload
  systemctl enable --now netbox-ldap-sync.timer
}

ensure_libs() {
  libs_ok && return 0
  grep -qF 'libldap.so.2 ' <<< "$(ldconfig -p)" || die "OpenLDAP client library missing: install the 'openldap' RPM"
  [[ -f "${HERE}/wheels/requirements.txt" ]] || die "no wheels in ${HERE}/wheels (run the ldap-wheels GitHub Action)"
  say "Installing pinned, hash-checked LDAP libraries"
  LIBS_NEW=1
  (umask 022; "${PY}" -m pip install -q --no-index --no-deps --require-hashes \
    --find-links "${HERE}/wheels" -r "${HERE}/wheels/requirements.txt")
  "${PY}" -m pip check >/dev/null || die "pip check failed after installing the LDAP libraries"
  libs_ok || die "LDAP libraries installed but not importable by the netbox user"
}

# configuration.py without anonymous access and with the LDAP hook (idempotent).
new_configuration() {
  local out; out="$(tmp)"
  grep -vE '^LOGIN_REQUIRED[[:space:]]*=[[:space:]]*False[[:space:]]*$' "${CONF}" > "${out}" || true
  if ! grep -q '^# netbox-ldap$' "${out}"; then
    printf '%s\n' '' '# netbox-ldap' 'import os' \
      "if os.path.exists('/etc/netbox/auth.py'):" \
      "    exec(open('/etc/netbox/auth.py').read())" >> "${out}"
  fi
  echo "${out}"
}

team_of() {
  "${PY}" -c 'import ast, sys
for line in open(sys.argv[1]):
    if line.startswith("NB_TEAM_GROUP = "): print(ast.literal_eval(line.split(" = ", 1)[1]))' "$1"
}

check_config() {
  runuser -u netbox -- "${PY}" "${APP}/manage.py" check -v 0 >/dev/null
  if [[ -e "${LDAPCONF}" ]]; then
    runuser -u netbox -- "${PY}" "${APP}/manage.py" shell -v 0 \
      -c "from netbox.authentication import LDAPBackend; LDAPBackend()"
  fi
}

# ---------- modes ----------
do_test() {
  [[ -e "${FLAG}" ]] || die "LDAP is not enabled"
  local user
  read -rp "AD username to test: " user
  [[ -n "${user}" ]] || die "empty username"
  NB_USER="${user}" nb test_login.py
}

do_status() {
  local f="${STATE}/status.json"
  [[ -e "${FLAG}" ]] || { echo "LDAP is disabled"; exit 0; }
  [[ -s "${f}" ]] || die "no sync has run yet"
  cat "${f}"; echo
  if grep -q '^NB_PLAINTEXT = True$' "${LDAPCONF}" 2>/dev/null; then
    echo "WARNING: LDAP is not encrypted (--plaintext)"
  fi
  "${PY}" - "${f}" <<'EOF'
import json, sys
from datetime import datetime, timezone
s = json.load(open(sys.argv[1]))
age = (datetime.now(timezone.utc) - datetime.fromisoformat(s['last_success'])).total_seconds() if s.get('last_success') else None
bad = s.get('result') != 'ok' or age is None or age > 3600 or s.get('warning')
print(f"ALERT: result={s.get('result')} last_success_age={None if age is None else int(age)}s {s.get('warning', '')}" if bad
      else f"OK: last successful sync {int(age)}s ago")
sys.exit(1 if bad else 0)
EOF
  timer_on || die "sync timer is not enabled"
}

do_enable() {
  ensure_libs
  snapshot
  STAGED=1
  install_helpers

  local dcs domain base bind group access input
  local mode=()
  if (( PLAINTEXT )); then
    mode=(--plaintext)
    say "NetBox AD setup (port ${PORT}, NO ENCRYPTION)"
    echo "WARNING: AD passwords, including the service account, cross the network in clear text." >&2
  else
    say "NetBox AD setup (port ${PORT}, TLS required, CA ${CA})"
  fi
  read -rp "Domain controller FQDNs, most reliable first, space separated: " dcs
  read -rp "AD domain (example: corp.local): " domain
  [[ -n "${dcs}" && -n "${domain}" ]] || die "empty value"
  base="DC=${domain//./,DC=}"
  read -rp "Search base [${base}]: " input; base="${input:-${base}}"
  read -rp "Service account [svc-netbox@${domain}]: " input; bind="${input:-svc-netbox@${domain}}"
  read -rp "Network team AD group (name or DN): " group
  read -rp "Team access ro / rw / rwd (rwd adds delete) [ro]: " input; access="${input:-ro}"
  [[ -n "${group}" ]] || die "empty group"
  [[ "${access}" =~ ^(ro|rw|rwd)$ ]] || die "access must be ro, rw or rwd"

  # Probe every DC with TLS, bind and group checks. Prompts for the password itself.
  local new_ldap; new_ldap="$(tmp)"
  "${PY}" "${HERE}/ldap_setup.py" --out "${new_ldap}" --port "${PORT}" --ca "${CA}" \
    --dcs "${dcs}" --base "${base}" --bind "${bind}" --group "${group}" --access "${access}" "${mode[@]}" \
    || die "nothing was changed"
  NB_CHECK_TEAM="$(team_of "${new_ldap}")" nb grant.py || die "nothing was changed"

  local new_conf new_flag
  new_conf="$(new_configuration)"
  new_flag="$(tmp)"
  printf '%s\n' "# LDAP is enabled while this file exists. Managed by ldap/enable-ldap.sh." \
    "REMOTE_AUTH_ENABLED = False" \
    "REMOTE_AUTH_BACKEND = 'netbox.authentication.LDAPBackend'" \
    "LOGIN_TIMEOUT = 28800" > "${new_flag}"

  STAGED=2
  put "${new_ldap}" "${LDAPCONF}"
  put "${new_flag}" "${FLAG}"
  put "${new_conf}" "${CONF}"
  link_state

  say "Validating the new configuration before restart"
  check_config
  say "Restarting netbox and netbox-rq"
  systemctl restart netbox netbox-rq
  healthy || die "NetBox did not come back healthy"

  say "Applying NetBox permissions"
  nb grant.py
  install_units
  say "Checking every AD account against AD now"
  nb sync.py || echo "WARN: first sync did not finish cleanly (see ${STATE}/status.json); the timer retries every 15 minutes" >&2
  say "Verifying"
  nb verify.py
  timer_on || die "sync timer is not enabled"

  STAGED=0
  echo "PASS: LDAP enabled. Test a login with: sudo $0 --test"
}

do_disable() {
  snapshot
  STAGED=1
  install_helpers
  local new_conf; new_conf="$(new_configuration)"

  STAGED=2
  if timer_on; then systemctl disable --now netbox-ldap-sync.timer; fi
  rm -f -- "${FLAG}" "${LDAPCONF}"
  put "${new_conf}" "${CONF}"
  link_state
  check_config
  systemctl restart netbox netbox-rq
  healthy || die "NetBox did not come back healthy"
  # Last step, one transaction: deactivate AD accounts, disable their tokens,
  # delete their sessions, remove managed permissions.
  NB_SYNC_MODE=off nb sync.py
  STAGED=0
  rm -rf -- "${BACKUPS}"
  echo "PASS: LDAP disabled. AD accounts revoked, stored bind password removed. Local accounts only."
}

do_block() {
  local next; next="$(tmp)"
  if [[ -e "${BLOCK}" ]]; then grep -vixF -- "${TARGET}" "${BLOCK}" > "${next}" || true; fi
  [[ "${MODE}" == revoke ]] && echo "${TARGET}" >> "${next}"
  put "${next}" "${BLOCK}"
  if [[ "${MODE}" == revoke ]]; then
    install_helpers
    NB_SYNC_MODE=revoke NB_USER="${TARGET}" nb sync.py
    echo "PASS: ${TARGET} is blocked. Undo with: sudo $0 --unblock ${TARGET}"
  else
    echo "PASS: ${TARGET} can log in again (old tokens stay disabled)."
  fi
}

case "${MODE}" in
  enable) do_enable ;;
  test) do_test ;;
  status) do_status ;;
  disable) do_disable ;;
  revoke|unblock) do_block ;;
esac
