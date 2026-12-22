#!/usr/bin/env bash
# Connect Grafana to Active Directory: only members of one AD group can log in.
#   bash gl.sh        set up (asks questions)
#   bash gl.sh off    put the previous configuration back
# Contains no site data. The bind password is stored in ldap.toml (root:grafana 640).
set -euo pipefail

CONF="${GF_CONF_DIR:-/etc/grafana}"
LOG="${GF_LOG:-/var/log/grafana/grafana.log}"
INI="$CONF/grafana.ini"
TOML="$CONF/ldap.toml"
BK="$CONF/ldap-backup"

die() { echo "FAIL: $*" >&2; exit 1; }

[[ "${1:-}" == "" || "${1:-}" == "off" ]] || die "usage: bash gl.sh [off]"
[[ $EUID -eq 0 || -n "${GF_CONF_DIR:-}" ]] || die "run as root"
[[ -f "$INI" ]] || die "$INI not found. Is this the Grafana server?"

restart_grafana() {
  systemctl restart grafana-server || return 1
  sleep "${GF_WAIT:-10}"
  systemctl is-active --quiet grafana-server
}

restore() {
  cp -p "$BK/grafana.ini" "$INI"
  if [[ -f "$BK/ldap.toml" ]]; then cp -p "$BK/ldap.toml" "$TOML"; else rm -f "$TOML"; fi
}

if [[ "${1:-}" == "off" ]]; then
  [[ -f "$BK/grafana.ini" ]] || die "no backup in $BK"
  restore
  restart_grafana || die "Grafana did not start. Check: journalctl -u grafana-server"
  echo "PASS: previous configuration restored"
  exit 0
fi

ask() { # ask VAR "question" [default]
  local answer
  read -r -p "$2${3:+ [$3]}: " answer
  answer="${answer:-${3:-}}"
  [[ -n "$answer" ]] || die "empty answer"
  printf -v "$1" '%s' "$answer"
}

ask DC    "Domain controller IP or name"
ask DOM   "AD domain (like corp.local)"
ask BIND  'Service account (like DOMAIN\name)'
ask GROUP "AD group allowed to log in"
ask ROLE  "Grafana role for the group (Viewer/Editor/Admin)" Editor
read -r -s -p "Service account password (hidden): " PASS
echo
[[ -n "$PASS" ]] || die "empty password"

[[ "$DC" =~ ^[A-Za-z0-9.-]+$ ]] || die "bad domain controller"
[[ "$DOM" =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] || die "bad AD domain"
[[ "$GROUP" =~ ^[A-Za-z0-9\ ._-]+$ ]] || die "group name: letters, digits, space . _ - only"
[[ "$ROLE" =~ ^(Viewer|Editor|Admin)$ ]] || die "role must be Viewer, Editor or Admin"
[[ "$BIND" != *"'"* && "$BIND" != *'${'* ]] || die "unsupported character in account name"
# Grafana expands ${...} and $__x{...} in ldap.toml, and ''' ends the TOML string.
if [[ "$PASS" == *"'''"* || "$PASS" == "'"* || "$PASS" == *"'" || "$PASS" =~ \$(__[A-Za-z0-9_]+)?\{ ]]; then
  die "password has a quote or \${ that Grafana cannot read safely. Change it."
fi
BASE="DC=${DOM//./,DC=}"
RULE="1.2.840.113556.1.4.1941"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
umask 077

# Check AD first, so a wrong password or group changes nothing.
if command -v ldapsearch >/dev/null; then
  printf '%s' "$PASS" > "$WORK/p"
  search() {
    LDAPNETWORK_TIMEOUT=10 ldapsearch -x -LLL -o ldif-wrap=no -H "ldap://$DC:389" \
      -D "$BIND" -y "$WORK/p" -b "$BASE" "$@"
  }
  out="$(search "(&(objectClass=group)(cn=$GROUP))" dn 2>"$WORK/err")" || {
    cat "$WORK/err" >&2
    die "AD check failed. Nothing was changed. Do not retry a wrong password many times."
  }
  found="$(grep -c '^dn:' <<<"$out" || true)"
  [[ "$found" == 1 ]] || die "expected 1 group named '$GROUP', found $found. Nothing was changed."
  echo "OK: AD login and group"
else
  echo "NOTE: ldapsearch is not installed, AD was not checked"
fi

mkdir -p "$BK"
# Keep the first backup: it is the configuration from before LDAP.
if [[ ! -f "$BK/grafana.ini" ]]; then
  cp -p "$INI" "$BK/grafana.ini"
  [[ ! -f "$TOML" ]] || cp -p "$TOML" "$BK/ldap.toml"
fi
cp -p "$INI" "$WORK/ini.prev"
[[ ! -f "$TOML" ]] || cp -p "$TOML" "$WORK/toml.prev"
rollback() {
  cp -p "$WORK/ini.prev" "$INI"
  if [[ -f "$WORK/toml.prev" ]]; then cp -p "$WORK/toml.prev" "$TOML"; else rm -f "$TOML"; fi
}
trap 'rollback; rm -rf "$WORK"; echo "FAIL: previous configuration restored" >&2' ERR
trap 'rollback; rm -rf "$WORK"; exit 130' INT TERM HUP

cat > "$WORK/ldap.toml" <<TOML
# Written by gl.sh. Run the script again instead of editing.
[[servers]]
host = "$DC"
port = 389
bind_dn = '$BIND'
bind_password = '''$PASS'''
search_filter = "(sAMAccountName=%s)"
search_base_dns = ["$BASE"]
group_search_filter = "(&(cn=$GROUP)(member:$RULE:=%s))"
group_search_filter_user_attribute = "dn"
group_search_base_dns = ["$BASE"]
[servers.attributes]
username = "sAMAccountName"
email = "mail"
member_of = "cn"
[[servers.group_mappings]]
group_dn = "$GROUP"
org_role = "$ROLE"
TOML

# Set enabled and config_file inside [auth.ldap], leave everything else alone.
awk -v toml="$TOML" '
  function add() { print "enabled = true"; print "config_file = " toml }
  /^[ \t]*\[/ {
    inside = ($0 ~ /^[ \t]*\[auth\.ldap\][ \t\r]*$/)
    print
    if (inside) { add(); seen = 1 }
    next
  }
  inside && /^[ \t]*(enabled|config_file)[ \t]*=/ { next }
  { print }
  END { if (!seen) { print ""; print "[auth.ldap]"; add() } }
' "$INI" > "$WORK/grafana.ini"

cat "$WORK/grafana.ini" > "$INI"
cat "$WORK/ldap.toml" > "$TOML"
chmod 640 "$TOML"
chgrp grafana "$TOML" 2>/dev/null || [[ -n "${GF_CONF_DIR:-}" ]]

before=0
[[ ! -f "$LOG" ]] || before="$(wc -l < "$LOG")"
ok=1
restart_grafana || ok=0
new=""
[[ ! -f "$LOG" ]] || new="$(tail -n "+$((before + 1))" "$LOG")"
if grep -qiE 'failed to (load ldap|expand variables|validate search)|failed to read ldap' <<<"$new"; then
  ok=0
fi
if [[ $ok == 0 ]]; then
  trap - ERR
  rollback
  restart_grafana || echo "Check: journalctl -u grafana-server" >&2
  die "Grafana rejected the configuration. Previous configuration restored."
fi
trap - ERR INT TERM HUP
echo "PASS: LDAP enabled. Only members of '$GROUP' can log in, role $ROLE."
echo "Now test in a private browser window. Problem? grep -i ldap $LOG | tail"
