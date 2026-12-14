# Revokes NetBox access for AD users who left the team group, were disabled or deleted.
# Runs inside NetBox every 15 minutes (netbox-ldap-sync.timer) and on --disable.
# A revoked user is deactivated (API tokens stop working) and their sessions are deleted.
# If AD is unreachable nothing is changed.
import os
import sys

from django.conf import settings
from django.contrib.sessions.models import Session
from django.utils import timezone

from users.models import User


def kill_sessions(users):
    ids = {str(u.pk) for u in users}
    if not ids:
        return 0
    if settings.SESSION_ENGINE != 'django.contrib.sessions.backends.db':
        print(f'WARN: sessions are not in the database ({settings.SESSION_ENGINE}); not deleted')
        return 0
    killed = 0
    for session in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
        if session.get_decoded().get('_auth_user_id') in ids:
            session.delete()
            killed += 1
    return killed


def ad_users(team):
    # AD-backed users: mirrored into the team group, no local password.
    return [u for u in User.objects.filter(groups__name=team) if not u.has_usable_password()]


if os.environ.get('NB_SYNC_MODE') == 'revoke-all':
    users = ad_users(os.environ['NB_TEAM'])
    User.objects.filter(pk__in=[u.pk for u in users]).update(is_active=False)
    print(f'OK: deactivated {len(users)} AD users, deleted {kill_sessions(users)} sessions')
    sys.exit(0)

if not os.path.exists('/etc/netbox/auth.py'):
    print('LDAP is disabled; nothing to do')
    sys.exit(0)

import ldap  # noqa: E402
from django_auth_ldap.backend import ldap_error  # noqa: E402

from netbox.authentication import LDAPBackend  # noqa: E402

backend = LDAPBackend()
s = backend.settings
team_dn = s.REQUIRE_GROUP
team = next(iter(s.MIRROR_GROUPS))

try:
    conn = ldap.initialize(s.SERVER_URI)
    for option, value in s.CONNECTION_OPTIONS.items():
        conn.set_option(option, value)
    if s.START_TLS:
        conn.start_tls_s()
    conn.simple_bind_s(s.BIND_DN, s.BIND_PASSWORD)
    conn.search_s(team_dn, ldap.SCOPE_BASE, '(objectClass=group)', ['1.1'])
except ldap.LDAPError as exc:
    sys.exit(f'FAIL: AD check failed, nothing changed: {exc}')

errors = []
ldap_error.connect(lambda **kw: errors.append(kw.get('exception')), weak=False, dispatch_uid='netbox-ldap-sync')

revoked = []
checked = 0
for user in ad_users(team):
    if not user.is_active:
        continue
    checked += 1
    result = backend.populate_user(user.username)
    if errors:
        sys.exit(f'FAIL: AD error while checking {user.username}, stopping: {errors[0]}')
    if result is None:  # deleted or disabled in AD
        User.objects.filter(pk=user.pk).update(is_active=False)
    user.refresh_from_db()
    if not user.is_active:  # removed from the team group (is_active follows membership)
        revoked.append(user)

killed = kill_sessions(revoked)
names = ', '.join(u.username for u in revoked) or '-'
print(f'OK: checked {checked}, revoked {len(revoked)} [{names}], deleted {killed} sessions')
