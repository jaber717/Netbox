# Applies (or removes, when LDAP is off) the managed permissions. Runs inside NetBox.
#   NB_CHECK_TEAM=<group>   dry run only: would applying succeed? Changes nothing.
import os
import sys

from django.db import transaction

sys.path.insert(0, '/opt/netbox-company/ldap')
import nb_ldap_policy as policy  # noqa: E402


class DryRun(Exception):
    pass


if os.environ.get('NB_CHECK_TEAM'):
    try:
        with transaction.atomic():
            policy.apply_permissions(os.environ['NB_CHECK_TEAM'], 'ro')
            raise DryRun
    except DryRun:
        sys.exit(0)

if not os.path.exists('/etc/netbox/ldap_config.py'):
    print(f'OK: LDAP off, removed {policy.remove_permissions()} managed permission records')
    sys.exit(0)

from netbox.authentication import LDAPBackend  # noqa: E402

LDAPBackend()  # loads ldap_config.py, which configures the policy
team, access = policy.cfg('team'), policy.cfg('access')
policy.apply_permissions(team, access)
policy.enforce_all()
problems = policy.permission_problems(team, access)
if problems:
    sys.exit('FAIL: permissions differ after applying: ' + '; '.join(problems))
print(f'OK: NetBox group "{team}" has {access} access')
