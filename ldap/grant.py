# Grants the AD team group its NetBox permissions (or removes them when LDAP is off). Runs inside NetBox (manage.py shell).
# Explicit allowlist. Plugins are not included: add a plugin's app label to PLUGIN_APPS.
import os
import runpy
import sys

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from users.models import Group, ObjectPermission

DATA_APPS = ['circuits', 'dcim', 'ipam', 'tenancy', 'virtualization', 'vpn', 'wireless']
PLUGIN_APPS = []
VIEW_EXTRA = [('core', 'objectchange'), ('extras', 'tag'), ('extras', 'journalentry'),
              ('extras', 'imageattachment')]
EDIT_EXTRA = [('extras', 'journalentry'), ('extras', 'imageattachment')]
ACTIONS = {
    'ro': {'view': ['view']},
    'rw': {'view': ['view'], 'edit': ['add', 'change']},
    'rwd': {'view': ['view'], 'edit': ['add', 'change'], 'delete': ['delete']},
}


def types(extra):
    data = list(ContentType.objects.filter(app_label__in=DATA_APPS + PLUGIN_APPS))
    found = []
    for app, model in extra:
        try:
            found.append(ContentType.objects.get(app_label=app, model=model))
        except ContentType.DoesNotExist:
            sys.exit(f'FAIL: allowlisted model {app}.{model} does not exist')
    return data + found



def foreign_permissions(group):
    names = list(group.object_permissions.exclude(name__startswith='ldap:').values_list('name', flat=True))
    return names + [f'legacy:{p.codename}' for p in group.permissions.all()]


if os.environ.get('NB_CHECK_TEAM'):
    # Pre-flight only, no changes: the team group must not carry hand-made permissions.
    group = Group.objects.filter(name=os.environ['NB_CHECK_TEAM']).first()
    if group and foreign_permissions(group):
        sys.exit(f'FAIL: NetBox group "{group.name}" already has permissions not managed by this script: '
                 f'{foreign_permissions(group)}. Remove them or pick another AD group.')
    sys.exit(0)

if not os.path.exists('/etc/netbox/ldap_config.py'):
    # LDAP is off: remove every managed permission (used by --disable and rollback).
    deleted = ObjectPermission.objects.filter(name__startswith='ldap:').delete()[0]
    print(f'OK: LDAP off, removed {deleted} managed permission records')
    sys.exit(0)

config = runpy.run_path('/etc/netbox/ldap_config.py')
team, access = config['NB_TEAM_GROUP'], config['NB_ACCESS']

with transaction.atomic():
    group, _ = Group.objects.get_or_create(name=team)
    foreign = foreign_permissions(group)
    if foreign:
        sys.exit(f'FAIL: NetBox group "{team}" already has permissions not managed by this script: '
                 f'{foreign}. Remove them or pick another AD group. Nothing was changed.')
    # Managed permissions are rebuilt from scratch, including those of a previous team group.
    ObjectPermission.objects.filter(name__startswith='ldap:').delete()
    for suffix, actions in ACTIONS[access].items():
        permission = ObjectPermission.objects.create(
            name=f'ldap:{team}:{suffix}'[:100], actions=actions,
            description='Managed by ldap/enable-ldap.sh',
        )
        permission.object_types.set(types(VIEW_EXTRA if suffix == 'view' else EDIT_EXTRA))
        group.object_permissions.add(permission)
print(f'OK: NetBox group "{team}" has {access} access')
