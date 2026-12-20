# Tests one AD login through NetBox's real authentication path. Exit 0 = allowed, 1 = denied.
import getpass
import os
import sys

from django.contrib.auth import authenticate
from django.test import RequestFactory

name = os.environ['NB_USER']
password = getpass.getpass(f'Password for {name}: ')
user = authenticate(RequestFactory().post('/login/'), username=name, password=password)
if user is None or not user.is_active:
    sys.exit('DENIED: wrong password, not in the team group, disabled/expired in AD, blocked, '
             'or the name belongs to a local NetBox account')
if getattr(user, 'backend', '') != 'netbox.authentication.LDAPBackend':
    sys.exit(f'DENIED via AD: "{name}" logged in as a local account, not through AD')
perms = {a: user.has_perm(f'dcim.{a}_device') for a in ('view', 'add', 'change', 'delete')}
print(f'ALLOWED: {user.username} groups={sorted(user.groups.values_list("name", flat=True))} '
      f'superuser={user.is_superuser} devices={perms}')
