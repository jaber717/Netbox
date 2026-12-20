# AD revocation and enforcement. Runs inside NetBox.
#
#   (default)        every 15 min from netbox-ldap-sync.timer
#   NB_SYNC_MODE=off           LDAP off (disable, or restore onto a server without LDAP):
#                              revoke every AD account and remove managed permissions, one transaction
#   NB_SYNC_MODE=revoke NB_USER=x   emergency revocation of one account, no AD needed
#   NB_SYNC_MODE=reconcile     after a database restore: re-apply permissions, then sync
#
# Exit codes: 0 ok, 1 AD unreachable / AD error (nothing changed), 2 team group missing in AD
# (all AD accounts revoked), 3 drift repaired (managed permissions were changed by someone).
import os
import sys

import ldap
from django.db import transaction

from users.models import User

sys.path.insert(0, '/opt/netbox-company/ldap')
import nb_ldap_policy as policy  # noqa: E402

mode = os.environ.get('NB_SYNC_MODE', 'sync')
ad_accounts = User.objects.filter(groups__name=policy.MARKER).order_by('username')


def finish(code, result, **fields):
    policy.write_status(result=result, mode=mode, **fields)
    print(f"{'OK' if code == 0 else 'FAIL'}: {result} {fields or ''}".rstrip())
    sys.exit(code)


if mode == 'revoke':
    user = ad_accounts.filter(username__iexact=os.environ['NB_USER']).first()
    if user is None:
        sys.exit(f"FAIL: {os.environ['NB_USER']} is not an AD account in NetBox (local accounts are not touched)")
    tokens, sessions = policy.revoke(user, 'emergency revocation')
    print(f'OK: {user.username} revoked: {tokens} tokens disabled, {sessions} sessions deleted')
    sys.exit(0)

if mode == 'off' or (mode == 'reconcile' and not os.path.exists('/etc/netbox/auth.py')):
    with transaction.atomic():
        revoked = [u for u in ad_accounts if u.is_active or u.tokens.filter(enabled=True).exists()]
        for user in revoked:
            policy.revoke(user, 'LDAP is off')
        removed = policy.remove_permissions()
    finish(0, 'ok', ldap='off', revoked=[u.username for u in revoked], permissions_removed=removed)

if not os.path.exists('/etc/netbox/auth.py'):
    print('LDAP is off; nothing to do')
    sys.exit(0)

from django_auth_ldap.backend import ldap_error  # noqa: E402

from netbox.authentication import LDAPBackend  # noqa: E402

backend = LDAPBackend()
s = backend.settings
team, access = policy.cfg('team'), policy.cfg('access')

# 1. Every DC, reported separately, so a single bad DC raises an alert even when logins still work.
dcs = {uri: policy.probe(uri) or 'ok' for uri in policy.cfg('uris')}
healthy = [uri for uri, state in dcs.items() if state == 'ok']
if not healthy:
    finish(1, 'AD_UNREACHABLE', dcs=dcs, note='nothing changed; new AD logins fail; local admin works')

# 2. Team group must still exist. Missing means deleted, renamed or moved: logins already fail,
#    so existing sessions and tokens are revoked too.
try:
    conn = policy.new_connection(healthy[0])
    conn.simple_bind_s(s.BIND_DN, s.BIND_PASSWORD)
    conn.search_s(policy.cfg('team_dn'), ldap.SCOPE_BASE, '(objectClass=group)', ['1.1'])
except ldap.NO_SUCH_OBJECT:
    revoked = [u.username for u in ad_accounts if u.is_active]
    for user in ad_accounts.filter(is_active=True):
        policy.revoke(user, 'team group missing in AD')
    finish(2, 'TEAM_GROUP_MISSING', dcs=dcs, revoked=revoked,
           note='group deleted, renamed or moved: re-run enable-ldap.sh with the new group')
except ldap.LDAPError as exc:
    finish(1, 'AD_ERROR', dcs=dcs, error=str(exc), note='nothing changed')

# 3. Managed permissions must match exactly; repair drift (fail closed) and alert.
drift = policy.permission_problems(team, access)
if mode == 'reconcile' or drift:
    policy.apply_permissions(team, access)

# 4. Every AD account: re-read from AD. populate_user saves the user, which enforces
#    groups, direct permissions, superuser flag and identity (objectGUID).
errors = []
ldap_error.connect(lambda **kw: errors.append(kw.get('exception')), weak=False, dispatch_uid='netbox-ldap-sync')
blocked = policy.blocked_users()
revoked, checked = [], 0
for user in ad_accounts:
    if user.username.lower() in blocked:
        if user.is_active or user.tokens.filter(enabled=True).exists():
            policy.revoke(user, 'blocked')
            revoked.append(user.username)
        continue
    if not user.is_active:
        continue
    checked += 1
    result = backend.populate_user(user.username)
    if errors:
        finish(1, 'AD_ERROR', dcs=dcs, error=str(errors[0]), checked=checked, revoked=revoked,
               note='stopped; accounts already processed keep their result')
    user.refresh_from_db()
    if result is None or not user.is_active:  # deleted, disabled, expired, or left the team group
        policy.revoke(user, 'no longer allowed by AD')
        revoked.append(user.username)

local_in_team = list(User.objects.filter(groups__name=team).exclude(groups__name=policy.MARKER)
                     .values_list('username', flat=True))
fields = dict(dcs=dcs, checked=checked, revoked=revoked, local_accounts_in_team_group=local_in_team)
if drift and mode != 'reconcile':
    finish(3, 'PERMISSION_DRIFT_REPAIRED', drift=drift, **fields)
if len(healthy) < len(dcs):
    finish(0, 'ok', warning='some DCs failed the probe', **fields)
finish(0, 'ok', **fields)
