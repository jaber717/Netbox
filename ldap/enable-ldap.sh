#!/usr/bin/env bash
# AD login for NetBox, limited to one AD security group.
#
#   sudo ./ldap/enable-ldap.sh [--ldaps] [--ca FILE]   enable or reconfigure
#   sudo ./ldap/enable-ldap.sh --test                   test one AD login (exit 0 = allowed)
#   sudo ./ldap/enable-ldap.sh --disable                turn LDAP off, revoke AD users
#
# Every change is staged, validated and health-checked. On any failure the exact
# previous files are restored and NetBox is restarted on them.
set -Eeuo pipefail
umask 027

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
ETC=/etc/netbox
APP=/opt/netbox/netbox
PY=/opt/netbox/venv/bin/python
CONF="${ETC}/configuration.py"
LDAPCONF="${ETC}/ldap_config.py"
FLAG="${ETC}/auth.py"            # LDAP is enabled exactly while this file exists
LINK="${APP}/netbox/ldap_config.py"
LIB=/opt/netbox-company/ldap     # helpers readable by the netbox user
BACKUPS="${ETC}/ldap-backup"     # root-only; holds the bind password; purged on --disable
KEEP_BACKUPS=3
UNIT=/etc/systemd/system
PORT=389
CA=/etc/pki/tls/certs/ca-bundle.crt
MODE=enable

usage() { echo "Usage: sudo $0 [--ldaps] [--ca FILE] | --test | --disable" >&2; exit 2; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ldaps) PORT=636 ;;
    --ca) [[ $# -ge 2 ]] || usage; CA="$(realpath -e -- "$2")"; shift ;;
    --test) MODE="test" ;;
    --disable) MODE="disable" ;;
    *) usage ;;
  esac
  shift
done

die() { echo "FAIL: $*" >&2; exit 1; }
say() { echo "== $*"; }

[[ ${EUID} -eq 0 ]] || die "run with sudo"
[[ -x "${PY}" && -f "${CONF}" && -d /opt/netbox-company ]] || die "managed NetBox install not found"
exec 9>/run/netbox-ldap.lock
flock -n 9 || die "another run of this script is in progress"

# ---------- state handling ----------
SNAP=""
STAGED=0
TIMER_WAS=disabled
WORK="$(mktemp -d "${ETC}/.ldap-work.XXXXXX")"   # root-only scratch, removed on exit

on_exit() {
  local rc=$?
  trap - EXIT
  rm -rf -- "${WORK}"
  if [[ ${rc} -ne 0 && ${STAGED} -eq 1 ]]; then
    echo "ROLLBACK: restoring the previous configuration from ${SNAP}" >&2
    restore
    if ! { systemctl restart netbox netbox-rq && healthy any; }; then
      echo "ROLLBACK FAILED: files were restored from ${SNAP}, but NetBox is not healthy: journalctl -u netbox" >&2
    elif ! nb grant.py >/dev/null 2>&1; then
      echo "ROLLBACK PARTIAL: NetBox runs on the previous files; re-applying permissions failed." >&2
    else
      echo "ROLLBACK OK: NetBox is running on the previous configuration and permissions." >&2
    fi
  fi
  [[ -d "${BACKUPS}" ]] && prune_backups
  exit "${rc}"
}
trap on_exit EXIT
trap 'exit 130' INT TERM

tmp() { mktemp "${WORK}/f.XXXXXX"; }

# put SRC DEST: atomic replace, root:netbox 0640
put() {
  local t; t="$(mktemp "${ETC}/.ldap-put.XXXXXX")"
  cat -- "$1" > "${t}"
  chown root:netbox "${t}"; chmod 0640 "${t}"
  mv -f -- "${t}" "$2"
}

link_state() { if [[ -e "${LDAPCONF}" ]]; then ln -sfn "${LDAPCONF}" "${LINK}"; else rm -f "${LINK}"; fi; }

snapshot() {
  SNAP="${BACKUPS}/$(date +%Y%m%dT%H%M%S)-$$"
  if systemctl is-enabled --quiet netbox-ldap-sync.timer 2>/dev/null; then TIMER_WAS=enabled; fi
  install -d -m 0700 -o root -g root "${BACKUPS}" "${SNAP}"
  local f
  for f in configuration.py ldap_config.py auth.py; do
    if [[ -e "${ETC}/${f}" ]]; then cp -p -- "${ETC}/${f}" "${SNAP}/${f}"; fi
  done
}

restore() {
  local f t
  for f in configuration.py ldap_config.py auth.py; do
    if [[ -e "${SNAP}/${f}" ]]; then
      t="$(mktemp "${ETC}/.ldap-put.XXXXXX")"; cp -p -- "${SNAP}/${f}" "${t}"; mv -f -- "${t}" "${ETC}/${f}"
    else
      rm -f -- "${ETC}/${f}"
    fi
  done
  link_state
  if [[ "${TIMER_WAS}" == enabled ]]; then
    systemctl enable --now netbox-ldap-sync.timer || true
  else
    systemctl disable --now netbox-ldap-sync.timer 2>/dev/null || true
  fi
}

prune_backups() {
  local old
  old="$(ls -1d "${BACKUPS}"/*/ 2>/dev/null | sort | head -n -"${KEEP_BACKUPS}")" || true
  [[ -z "${old}" ]] || echo "${old}" | xargs -r rm -rf --
}

# ---------- helpers ----------
code() { curl -ks -o /dev/null -w '%{http_code}' "https://127.0.0.1$1" || true; }

# NetBox up, login page served, both services stay active. Unless called with "any",
# anonymous access to the UI and the API must also be refused.
healthy() {
  local _ anon=302
  [[ "${1:-}" == any ]] && anon='[0-9]+'
  for _ in $(seq 1 45); do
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
  for f in sync.py grant.py verify.py test_login.py; do
    install -m 0640 -o root -g netbox "${HERE}/${f}" "${LIB}/${f}"
  done
}

ensure_libs() {
  runuser -u netbox -- "${PY}" -c 'import ldap, django_auth_ldap.backend' 2>/dev/null && return 0
  grep -qF 'libldap.so.2 ' <<< "$(ldconfig -p)" || die "OpenLDAP client library missing: install the 'openldap' RPM"
  [[ -f "${HERE}/wheels/requirements.txt" ]] || die "no wheels in ${HERE}/wheels (run the ldap-wheels GitHub Action)"
  say "Installing pinned, hash-checked LDAP libraries"
  # umask 022: the netbox user must be able to read the installed files.
  (umask 022; "${PY}" -m pip install -q --no-index --no-deps --require-hashes \
    --find-links "${HERE}/wheels" -r "${HERE}/wheels/requirements.txt")
  "${PY}" -m pip check >/dev/null || die "pip check failed after installing the LDAP libraries"
  runuser -u netbox -- "${PY}" -c 'import ldap, django_auth_ldap.backend' \
    || die "LDAP libraries installed but not readable by the netbox user"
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

install_timer() {
  install -m 0644 -o root -g root "${HERE}/netbox-ldap-sync.service" "${UNIT}/netbox-ldap-sync.service"
  install -m 0644 -o root -g root "${HERE}/netbox-ldap-sync.timer" "${UNIT}/netbox-ldap-sync.timer"
  systemctl daemon-reload
  systemctl enable --now netbox-ldap-sync.timer
}

# ---------- modes ----------
do_test() {
  [[ -e "${FLAG}" ]] || die "LDAP is not enabled"
  install_helpers
  local user
  read -rp "AD username to test: " user
  [[ -n "${user}" ]] || die "empty username"
  NB_USER="${user}" nb test_login.py
}

do_enable() {
  ensure_libs
  install_helpers

  local dcs domain base bind group access input
  say "NetBox AD setup (port ${PORT}, TLS required, CA ${CA})"
  read -rp "Domain controller FQDNs, space separated: " dcs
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
    --dcs "${dcs}" --base "${base}" --bind "${bind}" --group "${group}" --access "${access}" \
    || die "nothing was changed"

  local team
  team="$("${PY}" -c 'import ast, sys
for line in open(sys.argv[1]):
    if line.startswith("NB_TEAM_GROUP = "): print(ast.literal_eval(line.split(" = ", 1)[1]))' "${new_ldap}")"
  NB_CHECK_TEAM="${team}" nb grant.py || die "nothing was changed"

  local new_conf new_flag
  new_conf="$(new_configuration)"
  new_flag="$(tmp)"
  printf '%s\n' "# LDAP is enabled while this file exists. Managed by ldap/enable-ldap.sh." \
    "REMOTE_AUTH_ENABLED = False" \
    "REMOTE_AUTH_BACKEND = 'netbox.authentication.LDAPBackend'" \
    "LOGIN_TIMEOUT = 28800" > "${new_flag}"

  snapshot
  STAGED=1
  put "${new_ldap}" "${LDAPCONF}"
  put "${new_flag}" "${FLAG}"
  put "${new_conf}" "${CONF}"
  link_state

  say "Validating the new configuration before restart"
  runuser -u netbox -- "${PY}" "${APP}/manage.py" check -v 0 >/dev/null
  runuser -u netbox -- "${PY}" "${APP}/manage.py" shell -v 0 \
    -c "from netbox.authentication import LDAPBackend; LDAPBackend()"

  say "Restarting netbox and netbox-rq"
  systemctl restart netbox netbox-rq
  healthy || die "NetBox did not come back healthy"

  say "Applying NetBox permissions for the team group"
  nb grant.py
  install_timer
  say "Verifying"
  nb verify.py
  systemctl is-enabled --quiet netbox-ldap-sync.timer || die "revocation timer is not enabled"

  STAGED=0
  echo "PASS: LDAP enabled. Test a login with: sudo $0 --test"
}

do_disable() {
  local team=""
  if [[ -e "${LDAPCONF}" ]]; then
    team="$(runuser -u netbox -- "${PY}" -c \
      "import runpy; print(runpy.run_path('${LDAPCONF}').get('NB_TEAM_GROUP', ''))")"
  fi
  install_helpers
  local new_conf; new_conf="$(new_configuration)"

  snapshot
  STAGED=1
  systemctl disable --now netbox-ldap-sync.timer 2>/dev/null || true
  rm -f -- "${FLAG}" "${LDAPCONF}"
  put "${new_conf}" "${CONF}"
  link_state
  runuser -u netbox -- "${PY}" "${APP}/manage.py" check -v 0 >/dev/null
  systemctl restart netbox netbox-rq
  healthy || die "NetBox did not come back healthy"
  if [[ -n "${team}" ]]; then
    NB_SYNC_MODE=revoke-all NB_TEAM="${team}" nb sync.py
  fi
  nb grant.py
  STAGED=0
  rm -rf -- "${BACKUPS}"
  echo "PASS: LDAP disabled. AD users deactivated, stored bind password removed. Local accounts only."
}

case "${MODE}" in
  enable) do_enable ;;
  test) do_test ;;
  disable) do_disable ;;
esac
