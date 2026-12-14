# Checks the running LDAP setup. Runs inside NetBox (manage.py shell). Exit 1 on any FAIL.
import runpy
import sys

import ldap
from django.conf import settings
from django_auth_ldap.backend import populate_user

from netbox.authentication import LDAPBackend
from users.models import Group, User

failures = 0


def check(name, ok, detail=''):
    global failures
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}: {name}{' - ' + detail if detail and not ok else ''}")


config = runpy.run_path('/etc/netbox/ldap_config.py')
team, access = config['NB_TEAM_GROUP'], config['NB_ACCESS']
s = LDAPBackend().settings
opts = s.CONNECTION_OPTIONS

check('anonymous access disabled (LOGIN_REQUIRED)', settings.LOGIN_REQUIRED is True)
check('header-based remote auth disabled', settings.REMOTE_AUTH_ENABLED is False)
check('LDAP backend active', 'netbox.authentication.LDAPBackend' in settings.REMOTE_AUTH_BACKEND)
check('sessions expire within 8h', settings.SESSION_COOKIE_AGE <= 28800, str(settings.SESSION_COOKIE_AGE))
uris = s.SERVER_URI.split()
check('TLS on every DC', s.START_TLS or all(u.startswith('ldaps://') for u in uris))
check('certificate + hostname validation enforced',
      opts.get(ldap.OPT_X_TLS_REQUIRE_CERT) == ldap.OPT_X_TLS_DEMAND
      and not config.get('LDAP_IGNORE_CERT_ERRORS'))
check('connection timeouts bounded', 0 < opts.get(ldap.OPT_NETWORK_TIMEOUT, 0) <= 10)
check('login limited to the team group', bool(s.REQUIRE_GROUP) and s.REQUIRE_GROUP == config['NB_TEAM_DN'])
check('only the team group is mirrored', s.MIRROR_GROUPS == {team}, str(s.MIRROR_GROUPS))
check('AD group names grant no permissions (FIND_GROUP_PERMS off)', s.FIND_GROUP_PERMS is False)
check('no AD-driven superuser/staff', not ({'is_superuser', 'is_staff'} & set(s.USER_FLAGS_BY_GROUP)))
check('group cache disabled (immediate revocation at login)', s.CACHE_TIMEOUT == 0)
check('local-account guard connected',
      any('netbox-ldap-local-guard' in str(r[0]) for r in populate_user.receivers))

group = Group.objects.filter(name=team).first()
check(f'NetBox group "{team}" exists', group is not None)
if group:
    names = sorted(group.object_permissions.values_list('name', flat=True))
    expected = sorted(f'ldap:{team}:{x}'[:100] for x in
                      {'ro': ['view'], 'rw': ['view', 'edit'], 'rwd': ['view', 'edit', 'delete']}[access])
    check(f'team group has exactly the managed {access} permissions', names == expected, str(names))
    check('team group has no legacy Django permissions', not group.permissions.exists())

    extra = []
    for user in User.objects.filter(groups=group):
        if user.has_usable_password():
            continue
        if user.is_superuser or getattr(user, 'is_staff', False):
            extra.append(f'{user.username}: superuser')
        if user.object_permissions.exists():
            extra.append(f'{user.username}: direct permissions')
        others = user.groups.exclude(pk=group.pk).filter(object_permissions__isnull=False).distinct()
        if others.exists():
            extra.append(f'{user.username}: also in {", ".join(others.values_list("name", flat=True))}')
    check('AD users have only the team permissions', not extra, '; '.join(extra))

sys.exit(1 if failures else 0)
