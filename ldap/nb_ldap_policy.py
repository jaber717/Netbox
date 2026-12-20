"""Runtime policy for NetBox AD login.

Imported by /etc/netbox/ldap_config.py (inside NetBox) and by the helper scripts.
One place defines who is an AD account, what it may do, and how it is revoked.

Invariants enforced at every AD authentication (web login, token provisioning,
NetBox's token re-check of inactive users) and by the sync timer:
  * An AD account is a NetBox user in the MARKER group. AD can never log in to
    any other existing account, whatever its password state or name case.
  * An AD account belongs only to the team group and the MARKER group, has no
    direct permissions and is never a superuser.
  * Blocked users (BLOCK_FILE) cannot authenticate, with or without AD.
  * A revoked account has its tokens disabled and sessions deleted, so
    reactivation never revives old credentials.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone

import ldap

MARKER = 'ldap-managed'
BLOCK_FILE = '/etc/netbox/ldap_blocked'
STATE_DIR = '/var/lib/netbox-ldap'
PERM_PREFIX = 'ldap:'
PROBE_TIMEOUT = 3
HEALTHY_TTL = 60
NEVER_EXPIRES = (0, 0x7FFFFFFFFFFFFFFF)

# Explicit allowlist. Plugins without models (netbox-subnet-map) need nothing extra:
# they reuse ipam/dcim/virtualization permissions.
DATA_APPS = ('circuits', 'dcim', 'ipam', 'tenancy', 'virtualization', 'vpn', 'wireless')
VIEW_EXTRA = (('core', 'objectchange'), ('extras', 'tag'), ('extras', 'journalentry'),
              ('extras', 'imageattachment'))
EDIT_EXTRA = (('extras', 'journalentry'), ('extras', 'imageattachment'))
LEVELS = {
    'ro': {'view': ('view',)},
    'rw': {'view': ('view',), 'edit': ('add', 'change')},
    'rwd': {'view': ('view',), 'edit': ('add', 'change'), 'delete': ('delete',)},
}

log = logging.getLogger('netbox.ldap')
_cfg = {}
_healthy = {'uri': None, 'until': 0.0}
_lock = threading.Lock()


def configure(**settings):
    """Called once by ldap_config.py with the generated settings."""
    _cfg.update(settings)


def cfg(name):
    return _cfg[name]


# ---------------------------------------------------------------- DC failover

def new_connection(uri, timeout=None):
    conn = ldap.initialize(uri)
    for option, value in cfg('options').items():
        conn.set_option(option, value)
    if timeout:
        conn.set_option(ldap.OPT_NETWORK_TIMEOUT, timeout)
        conn.set_option(ldap.OPT_TIMEOUT, timeout)
    if cfg('start_tls'):
        conn.start_tls_s()
    return conn


def probe(uri):
    """Connect, TLS with full certificate checks, read the rootDSE. Returns None or the error."""
    try:
        conn = new_connection(uri, PROBE_TIMEOUT)
        conn.search_s('', ldap.SCOPE_BASE, '(objectClass=*)', ['1.1'])
        conn.unbind_s()
        return None
    except ldap.LDAPError as exc:
        info = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        return f"{info.get('desc', exc)} {info.get('info', '')}".strip()


def server_uri(request=None):
    """AUTH_LDAP_SERVER_URI callable: first DC that passes a bounded probe, cached briefly.

    libldap only fails over when TCP connect fails. A DC that hangs after connect,
    or presents a bad certificate, would otherwise block or deny every login.
    """
    with _lock:
        if _healthy['uri'] and time.monotonic() < _healthy['until']:
            return _healthy['uri']
        for uri in cfg('uris'):
            error = probe(uri)
            if error is None:
                _healthy.update(uri=uri, until=time.monotonic() + HEALTHY_TTL)
                return uri
            log.warning('LDAP DC %s skipped: %s', uri, error)
        _healthy.update(uri=None, until=0.0)
        return cfg('uris')[0]


def forget_healthy(**kwargs):
    with _lock:
        _healthy.update(uri=None, until=0.0)


# ------------------------------------------------------------- identity rules

def blocked_users():
    try:
        with open(BLOCK_FILE, encoding='utf-8') as handle:
            return {line.strip().lower() for line in handle if line.strip() and not line.startswith('#')}
    except FileNotFoundError:
        return set()


def is_ad_account(user):
    return user.pk is not None and user.groups.filter(name=MARKER).exists()


def _guid(ldap_user):
    value = (ldap_user.attrs or {}).get('objectGUID', [None])[0]
    if value is None:
        return None
    if isinstance(value, str):  # django-auth-ldap decodes when the bytes happen to be valid UTF-8
        value = value.encode('utf-8')
    return value.hex()


def _expired(ldap_user):
    try:
        value = int((ldap_user.attrs or {}).get('accountExpires', ['0'])[0])
    except (TypeError, ValueError):
        return False
    if value in NEVER_EXPIRES:
        return False
    return (value - 116444736000000000) / 10_000_000 < time.time()


def on_populate(sender, user, ldap_user, **kwargs):
    """django-auth-ldap populate_user receiver: runs before the user is saved."""
    if user.username.lower() in blocked_users():
        raise ldap_user.AuthenticationFailed('user is blocked in NetBox')
    if user.pk is not None and not is_ad_account(user):
        raise ldap_user.AuthenticationFailed('a local NetBox account with this name exists')
    if _expired(ldap_user):
        user.is_active = False
    user.is_superuser = False
    user._nb_ldap = {'guid': _guid(ldap_user)}


def on_user_saved(sender, instance, **kwargs):
    """post_save receiver: enforce membership and identity for AD accounts."""
    info = getattr(instance, '_nb_ldap', None)
    if info is None:
        return
    instance._nb_ldap = None
    enforce(instance, info.get('guid'))


def enforce(user, guid=None):
    from django.db import transaction
    from users.models import Group, UserConfig

    with transaction.atomic():
        marker, _ = Group.objects.get_or_create(name=MARKER)
        user.groups.add(marker)
        extra = user.groups.exclude(name__in=[MARKER, cfg('team')])
        if extra.exists():
            log.warning('LDAP: removed %s from groups %s', user.username, list(extra.values_list('name', flat=True)))
            user.groups.remove(*extra)
        if user.object_permissions.exists():
            log.warning('LDAP: removed direct permissions from %s', user.username)
            user.object_permissions.clear()
        if guid:
            config, _ = UserConfig.objects.get_or_create(user=user)
            stored = config.get('ldap.guid')
            if stored and stored != guid:
                log.warning('LDAP: %s is a different AD identity than before; old credentials revoked', user.username)
                revoke_credentials(user)
            if stored != guid:
                config.set('ldap.guid', guid, commit=True)


# ----------------------------------------------------------------- revocation

def revoke_credentials(user):
    """Disable every token and delete every session of the user."""
    from django.contrib.sessions.models import Session
    from django.utils import timezone as dj_tz

    from users.models import Token

    tokens = Token.objects.filter(user=user, enabled=True).update(enabled=False)
    sessions = 0
    for session in Session.objects.filter(expire_date__gt=dj_tz.now()).iterator():
        if session.get_decoded().get('_auth_user_id') == str(user.pk):
            session.delete()
            sessions += 1
    return tokens, sessions


def revoke(user, reason):
    from django.db import transaction

    from users.models import User

    with transaction.atomic():
        User.objects.filter(pk=user.pk).update(is_active=False)
        tokens, sessions = revoke_credentials(user)
    log.warning('LDAP: revoked %s (%s): %d tokens disabled, %d sessions deleted', user.username, reason, tokens, sessions)
    return tokens, sessions


# ---------------------------------------------------------------- permissions

def expected_permissions(team, access):
    """{name: (sorted actions, frozenset of (app_label, model))}."""
    from django.contrib.contenttypes.models import ContentType

    data = {(ct.app_label, ct.model) for ct in ContentType.objects.filter(app_label__in=DATA_APPS)}
    result = {}
    for suffix, actions in LEVELS[access].items():
        extra = VIEW_EXTRA if suffix == 'view' else EDIT_EXTRA
        result[f'{PERM_PREFIX}{team}:{suffix}'[:100]] = (tuple(sorted(actions)), frozenset(data | set(extra)))
    return result


def permission_problems(team, access):
    """Compare the stored managed permissions with the expected ones. [] = exact match."""
    from users.models import Group, ObjectPermission

    problems = []
    expected = expected_permissions(team, access)
    actual = {p.name: p for p in ObjectPermission.objects.filter(name__startswith=PERM_PREFIX)}
    for name in sorted(set(actual) - set(expected)):
        problems.append(f'unexpected managed permission {name}')
    for name, (actions, types) in expected.items():
        perm = actual.get(name)
        if perm is None:
            problems.append(f'missing {name}')
            continue
        got_types = frozenset(perm.object_types.values_list('app_label', 'model'))
        if tuple(sorted(perm.actions)) != actions:
            problems.append(f'{name}: actions {sorted(perm.actions)} != {list(actions)}')
        if got_types != types:
            problems.append(f'{name}: object types differ (+{sorted(got_types - types)} -{sorted(types - got_types)})')
        if perm.constraints:
            problems.append(f'{name}: has constraints {perm.constraints}')
        if not perm.enabled:
            problems.append(f'{name}: disabled')
        if set(perm.groups.values_list('name', flat=True)) != {team}:
            problems.append(f'{name}: assigned to groups {list(perm.groups.values_list("name", flat=True))}')
        if perm.users.exists():
            problems.append(f'{name}: assigned directly to users')
    for name in (team, MARKER):
        group = Group.objects.filter(name=name).first()
        if group is None:
            problems.append(f'group {name} missing')
            continue
        foreign = group.object_permissions.exclude(name__startswith=PERM_PREFIX)
        if name == MARKER:
            foreign = group.object_permissions.all()
        if foreign.exists() or group.permissions.exists():
            problems.append(f'group {name} has unmanaged permissions {list(foreign.values_list("name", flat=True))}')
    return problems


def apply_permissions(team, access):
    """Rebuild the managed permissions in one transaction. Refuses to touch unmanaged ones."""
    from django.contrib.contenttypes.models import ContentType
    from django.db import transaction

    from users.models import Group, ObjectPermission

    if team == MARKER:
        raise SystemExit(f'FAIL: the team group cannot be named {MARKER}')
    with transaction.atomic():
        group, _ = Group.objects.get_or_create(name=team)
        marker, _ = Group.objects.get_or_create(name=MARKER)
        for g in (group, marker):
            foreign = g.object_permissions.all() if g == marker else \
                g.object_permissions.exclude(name__startswith=PERM_PREFIX)
            if foreign.exists() or g.permissions.exists():
                raise SystemExit(f'FAIL: NetBox group "{g.name}" has permissions not managed by this script: '
                                 f'{list(foreign.values_list("name", flat=True))}. Nothing was changed.')
        ObjectPermission.objects.filter(name__startswith=PERM_PREFIX).delete()
        for name, (actions, types) in expected_permissions(team, access).items():
            perm = ObjectPermission.objects.create(name=name, actions=list(actions),
                                                   description='Managed by ldap/enable-ldap.sh')
            cts = [ContentType.objects.get(app_label=a, model=m) for a, m in types]
            perm.object_types.set(cts)
            group.object_permissions.add(perm)


def enforce_all():
    """Strip memberships and direct permissions from every AD account (no AD needed).
    Used after the team group changes; AD membership is re-read at the next login or sync."""
    from users.models import User

    for user in User.objects.filter(groups__name=MARKER):
        enforce(user)
        if user.is_superuser:
            User.objects.filter(pk=user.pk).update(is_superuser=False)


def remove_permissions():
    from users.models import ObjectPermission
    return ObjectPermission.objects.filter(name__startswith=PERM_PREFIX).delete()[0]


def write_status(**fields):
    import json
    fields['time'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
    path = os.path.join(STATE_DIR, 'status.json')
    previous = {}
    try:
        with open(path, encoding='utf-8') as handle:
            previous = json.load(handle)
    except (OSError, ValueError):
        pass
    fields['last_success'] = fields['time'] if fields.get('result') == 'ok' else previous.get('last_success')
    tmp = f'{path}.tmp'
    with open(tmp, 'w', encoding='utf-8') as handle:
        json.dump(fields, handle, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
