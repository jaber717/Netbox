# AD login for NetBox

Only members of one AD security group (nested groups included) can log in.
TLS is mandatory (389 + StartTLS, or 636 with `--ldaps`). The local break-glass
admin keeps working.

## Install

    git clone -b ldap https://github.com/jaber717/Netbox
    sudo ./Netbox/ldap/enable-ldap.sh

Options: `--ldaps`, `--ca FILE` (default: system CA bundle).
The script asks for the DCs, domain, search base, service account, team group,
and access level, then for the service account password (not echoed).

Then test a real account (exit 0 = allowed):

    sudo ./Netbox/ldap/enable-ldap.sh --test

## Access levels

| Level | Network data (DCIM, IPAM, circuits, tenancy, virtualization, VPN, wireless) |
|---|---|
| `ro` | view |
| `rw` | view, add, change |
| `rwd` | view, add, change, delete (separate permission) |

Also view-only: change log, tags. Journal entries and image attachments follow
the access level. Nothing else (no scripts, webhooks, users, plugins). To give a
plugin access, add its app label to `PLUGIN_APPS` in `grant.py`. AD users never
become superusers. Admins use the local account.

## Rollback and disable

- Every run snapshots `/etc/netbox` first. On any failure the exact previous
  files, permissions and timer state are restored automatically.
- Turn LDAP off: `sudo ./Netbox/ldap/enable-ldap.sh --disable`.
  This deactivates AD users (API tokens stop working), deletes their sessions,
  removes the managed permissions, and deletes the stored bind password and its backups.
  Anonymous access stays off.

## Revocation

| Event | Effect |
|---|---|
| Removed from the AD group, disabled, locked, expired, wrong password | New login refused immediately |
| Existing session and API tokens | Revoked within 15 minutes (`netbox-ldap-sync.timer`) |
| Maximum session length | 8 hours |

If AD is unreachable, the timer changes nothing.

## Where things live

| Path | Content |
|---|---|
| `/etc/netbox/auth.py` | LDAP on/off switch (present = on) |
| `/etc/netbox/ldap_config.py` | settings + bind password (root:netbox 0640) |
| `/etc/netbox/ldap-backup/` | last 3 snapshots (root 0700; contain the bind password) |
| `/opt/netbox-company/ldap/` | helper scripts used by NetBox and the timer |

## Bootstrap, upgrade, restore

- `bootstrap.sh` and `upgrade.sh` keep an enabled setup working: Ansible reinstalls
  the hash-checked libraries and the link. Run them only from a bundle that
  contains this `ldap/` directory. An older bundle drops the LDAP hook.
- `backup.sh` does not include `ldap_config.py` (it holds a secret, like
  `configuration.py`). After a restore to a new server, run `enable-ldap.sh` again.

## Known limits

- A DC that is down fails over within seconds. A DC that accepts the
  connection but never answers is not skipped: logins fail after about 15 s.
  List the most reliable DC first.
- A NetBox account with a local password is never reachable through AD, even
  with the same name (case-insensitive). If an admin sets a local password on an
  AD user, that user can no longer log in through AD.
- Wheels are built for RHEL 9 / Python 3.12 by the `ldap-wheels` GitHub Action
  and need the `openldap` RPM (client library) on the server.
