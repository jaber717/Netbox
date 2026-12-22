# Checks the running LDAP setup, including the effective permissions of every AD account.
# Runs inside NetBox. Exit 1 on any FAIL.
import importlib
import os
import stat
import sys

import ldap
from django.conf import settings
from django_auth_ldap.backend import populate_user

from netbox.authentication import LDAPBackend, ObjectPermissionBackend
from users.models import User

sys.path.insert(0, '/opt/netbox-company/ldap')
import nb_ldap_policy as policy  # noqa: E402

failures = 0


def check(name, ok, detail=''):
    global failures
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}: {name}{' - ' + str(detail) if detail and not ok else ''}")


s = LDAPBackend().settings
team, access, opts = policy.cfg('team'), policy.cfg('access'), s.CONNECTION_OPTIONS

check('anonymous access disabled (LOGIN_REQUIRED)', settings.LOGIN_REQUIRED is True)
check('no view permission exempted for everyone', not settings.EXEMPT_VIEW_PERMISSIONS, settings.EXEMPT_VIEW_PERMISSIONS)
not_self = [p for p in settings.DEFAULT_PERMISSIONS
            if p.split('_', 1)[-1] not in ('bookmark', 'notification', 'subscription', 'token', 'userconfig')]
check('default permissions are self-service only', not not_self, not_self)
check('header-based remote auth disabled', settings.REMOTE_AUTH_ENABLED is False)
check('LDAP backend active', 'netbox.authentication.LDAPBackend' in settings.REMOTE_AUTH_BACKEND)
check('sessions expire within 8h', settings.SESSION_COOKIE_AGE <= 28800, settings.SESSION_COOKIE_AGE)
check('sessions stored in the database (revocable)',
      settings.SESSION_ENGINE == 'django.contrib.sessions.backends.db', settings.SESSION_ENGINE)
if getattr(importlib.import_module('netbox.ldap_config'), 'NB_PLAINTEXT', False):
    print('WARN  LDAP is NOT encrypted (--plaintext): AD passwords cross the network in clear text')
else:
    check('TLS on every DC', s.START_TLS or all(u.startswith('ldaps://') for u in policy.cfg('uris')))
    check('certificate + hostname validation enforced', opts.get(ldap.OPT_X_TLS_REQUIRE_CERT) == ldap.OPT_X_TLS_DEMAND)
check('connection timeouts bounded',
      0 < opts.get(ldap.OPT_NETWORK_TIMEOUT, 0) <= 5 and 0 < opts.get(ldap.OPT_TIMEOUT, 0) <= 10)
check('DC failover selector in use', s.SERVER_URI is policy.server_uri)
check('login limited to the team group', s.REQUIRE_GROUP == policy.cfg('team_dn'))
check('only the team group is mirrored', s.MIRROR_GROUPS == {team}, s.MIRROR_GROUPS)
check('AD group names grant no permissions (FIND_GROUP_PERMS off)', s.FIND_GROUP_PERMS is False)
check('no AD-driven superuser', 'is_superuser' not in s.USER_FLAGS_BY_GROUP)
check('group cache disabled', s.CACHE_TIMEOUT == 0)
receivers = ' '.join(str(r[0]) for r in populate_user.receivers)
check('identity guard connected', 'netbox-ldap-populate' in receivers)
problems = policy.permission_problems(team, access)
check(f'managed permissions exactly match {access} (actions, types, constraints, assignment)',
      not problems, '; '.join(problems))
if os.path.exists(policy.BLOCK_FILE):
    st = os.stat(policy.BLOCK_FILE)
    check('block list owned by root, not writable by netbox', st.st_uid == 0 and not st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))

# Effective permissions of every AD account, computed the way NetBox does.
expected = set(settings.DEFAULT_PERMISSIONS)
for actions, types in policy.expected_permissions(team, access).values():
    expected |= {f'{app}.{a}_{model}' for a in actions for app, model in types}
backend = ObjectPermissionBackend()
wrong = []
for user in User.objects.filter(groups__name=policy.MARKER):
    if user.is_superuser:
        wrong.append(f'{user.username}: superuser')
    if user.has_usable_password():
        wrong.append(f'{user.username}: has a local password')
    if user.groups.exclude(name__in=[team, policy.MARKER]).exists():
        wrong.append(f'{user.username}: in other groups')
    if user.object_permissions.exists():
        wrong.append(f'{user.username}: direct permissions')
    if not user.is_active:
        continue
    got = set(backend.get_object_permissions(user))
    want = expected if user.groups.filter(name=team).exists() else set(settings.DEFAULT_PERMISSIONS)
    if got != want:
        wrong.append(f'{user.username}: +{sorted(got - want)[:5]} -{sorted(want - got)[:5]}')
check('every AD account has exactly the intended effective permissions', not wrong, '; '.join(wrong))

sys.exit(1 if failures else 0)
