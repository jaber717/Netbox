"""Probe Active Directory and write ldap_config.py. Run by enable-ldap.sh.

Nothing is written unless every DC passes TLS (certificate and hostname), the
service account binds, and the group is a single AD security group.
--plaintext skips TLS entirely and must be chosen explicitly.
"""
import argparse
import getpass
import re
import sys

import ldap
from ldap.filter import escape_filter_chars

AD_SECURITY_GROUP = 0x80000000
# Enabled accounts only. AD itself also refuses binds for locked and expired accounts.
USER_FILTER = "(&(sAMAccountName=%(user)s)(!(userAccountControl:1.2.840.113556.1.4.803:=2)))"


def fail(message):
    print(f"FAIL: {message}", file=sys.stderr)
    sys.exit(1)


parser = argparse.ArgumentParser()
for name in ("out", "port", "ca", "dcs", "base", "bind", "group", "access"):
    parser.add_argument(f"--{name}", required=True)
parser.add_argument("--plaintext", action="store_true")
args = parser.parse_args()

port = int(args.port)
scheme = "ldaps" if port == 636 else "ldap"
start_tls = port != 636 and not args.plaintext
uris = [f"{scheme}://{dc}:{port}" for dc in args.dcs.split()]

# Options applied to every NetBox LDAP connection. NEWCTX must stay last.
options = [
    ("OPT_REFERRALS", 0),
    ("OPT_NETWORK_TIMEOUT", 3),
    ("OPT_TIMEOUT", 5),
    ("OPT_X_TLS_REQUIRE_CERT", "OPT_X_TLS_DEMAND"),
    ("OPT_X_TLS_PROTOCOL_MIN", "OPT_X_TLS_PROTOCOL_TLS1_2"),
    ("OPT_X_TLS_CACERTFILE", args.ca),
    ("OPT_X_TLS_NEWCTX", 0),
]
if args.plaintext:  # no TLS context at all: a missing CA file must not matter
    options = [o for o in options if not o[0].startswith("OPT_X_TLS")]


def value(v):
    return getattr(ldap, v) if isinstance(v, str) and v.startswith("OPT_") else v


# AD puts the real reason in the diagnostic message: "... data 52e, v4563".
AD_BIND_ERRORS = {
    "525": "account not found (check the name format)",
    "52e": "wrong password",
    "530": "logon not allowed at this time",
    "531": "logon not allowed from this computer",
    "532": "password expired",
    "533": "account disabled",
    "701": "account expired",
    "773": "user must change password at next logon (clear that option)",
    "775": "account locked out",
}


def bind_reason(exc):
    info = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
    found = re.search(r"data ([0-9a-fA-F]+)", str(info.get("info", "")))
    if not found:
        return "wrong account or password (no AD reason code)"
    code = found.group(1).lower()
    return f"{AD_BIND_ERRORS.get(code, 'unknown reason')} [data {code}]"


password = getpass.getpass("Service account password: ")
if not password:
    fail("empty password")


def connect(uri):
    conn = ldap.initialize(uri)
    for name, v in options:
        conn.set_option(getattr(ldap, name), value(v))
    if start_tls:
        conn.start_tls_s()
    conn.simple_bind_s(args.bind, password)
    return conn


conn = None
for uri in uris:
    try:
        c = connect(uri)
    except ldap.INVALID_CREDENTIALS as exc:
        fail(f"{uri}: connected, but AD rejected the login: {bind_reason(exc)}\n  Sent as: {args.bind}")
    except ldap.STRONG_AUTH_REQUIRED:
        fail(f"{uri}: the DC refuses unencrypted logins (LDAP signing required). TLS is the only option.")
    except ldap.CONFIDENTIALITY_REQUIRED:
        fail(f"{uri}: the server requires encryption for logins. TLS is the only option.")
    except ldap.LDAPError as exc:
        info = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        hint = ("port open, name or IP correct." if args.plaintext
                else "name matches the DC certificate, port open, CA trusted (--ca FILE).")
        fail(f"{uri}: {info.get('desc', exc)} {info.get('info', '')}\n  Check: {hint}")
    print(f"OK: {'UNENCRYPTED' if args.plaintext else 'TLS +'} bind {uri}")
    conn = conn or c

try:
    conn.search_s(args.base, ldap.SCOPE_BASE, "(objectClass=*)", ["1.1"])
except ldap.LDAPError:
    fail(f"search base not found or not readable: {args.base}")

try:
    if "=" in args.group:
        found = conn.search_s(args.group, ldap.SCOPE_BASE, "(objectClass=group)", ["cn", "groupType"])
    else:
        safe = escape_filter_chars(args.group)
        found = conn.search_s(args.base, ldap.SCOPE_SUBTREE,
                              f"(&(objectClass=group)(|(cn={safe})(sAMAccountName={safe})))",
                              ["cn", "groupType"])
except ldap.NO_SUCH_OBJECT:
    found = []
found = [(dn, attrs) for dn, attrs in found if dn]
if len(found) != 1:
    fail(f"group '{args.group}': expected exactly 1 match, found {len(found)}")
group_dn, attrs = found[0]
group_cn = attrs["cn"][0].decode()
if group_cn.lower() == "ldap-managed":
    fail("the team group cannot be named ldap-managed (reserved)")
if not group_dn.lower().endswith(args.base.lower()):
    fail(f"group {group_dn} is outside the search base {args.base}")
group_type = int(attrs.get("groupType", [b"0"])[0])
if not group_type & AD_SECURITY_GROUP:
    fail(f"{group_dn} is not an AD security group (distribution group or not AD)")
print(f"OK: security group {group_dn}")

opts = ",\n    ".join(f"ldap.{name}: {('ldap.' + v) if isinstance(v, str) and v.startswith('OPT_') else repr(v)}"
                       for name, v in options)
config = f'''# Managed by ldap/enable-ldap.sh. Re-run the script instead of editing.
import sys

import ldap
from django.db.models.signals import post_save
from django_auth_ldap.backend import ldap_error, populate_user
from django_auth_ldap.config import LDAPSearch, NestedActiveDirectoryGroupType

sys.path.insert(0, '/opt/netbox-company/ldap')
import nb_ldap_policy as policy  # noqa: E402
from users.models import User  # noqa: E402

NB_TEAM_GROUP = {group_cn!r}
NB_TEAM_DN = {group_dn!r}
NB_ACCESS = {args.access!r}
NB_PLAINTEXT = {args.plaintext}
NB_URIS = {uris!r}

AUTH_LDAP_CONNECTION_OPTIONS = {{
    {opts},
}}
policy.configure(uris=NB_URIS, start_tls={start_tls}, options=AUTH_LDAP_CONNECTION_OPTIONS,
                 team=NB_TEAM_GROUP, team_dn=NB_TEAM_DN, access=NB_ACCESS)

# First DC that passes a bounded probe (hung, dropped, refused, unresolvable or bad-certificate DCs are skipped).
AUTH_LDAP_SERVER_URI = policy.server_uri
AUTH_LDAP_START_TLS = {start_tls}
{'' if args.plaintext else f'LDAP_CA_CERT_FILE = {args.ca!r}'}
AUTH_LDAP_BIND_DN = {args.bind!r}
AUTH_LDAP_BIND_PASSWORD = {password!r}

AUTH_LDAP_USER_SEARCH = LDAPSearch({args.base!r}, ldap.SCOPE_SUBTREE, {USER_FILTER!r})
AUTH_LDAP_USER_ATTR_MAP = {{"first_name": "givenName", "last_name": "sn", "email": "mail"}}
AUTH_LDAP_GROUP_SEARCH = LDAPSearch({args.base!r}, ldap.SCOPE_SUBTREE, "(objectClass=group)")
AUTH_LDAP_GROUP_TYPE = NestedActiveDirectoryGroupType()

# Only the team group (nested members included) may log in; membership is re-read at every login.
AUTH_LDAP_REQUIRE_GROUP = NB_TEAM_DN
AUTH_LDAP_USER_FLAGS_BY_GROUP = {{"is_active": NB_TEAM_DN}}
AUTH_LDAP_MIRROR_GROUPS = {{NB_TEAM_GROUP}}
# Off: when on, any AD group whose name matches a NetBox group would grant its permissions.
AUTH_LDAP_FIND_GROUP_PERMS = False
AUTH_LDAP_ALWAYS_UPDATE_USER = True
AUTH_LDAP_CACHE_TIMEOUT = 0

populate_user.connect(policy.on_populate, weak=False, dispatch_uid="netbox-ldap-populate")
post_save.connect(policy.on_user_saved, sender=User, weak=False, dispatch_uid="netbox-ldap-enforce")
ldap_error.connect(policy.forget_healthy, weak=False, dispatch_uid="netbox-ldap-failover")
'''
with open(args.out, "w", encoding="utf-8") as handle:
    handle.write(config)
