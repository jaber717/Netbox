# AD login for NetBox

Only members of one AD security group (nested groups included) can log in.
TLS is the default (389 + StartTLS, or 636 with `--ldaps`). The local break-glass
admin and local service accounts (for example `svc-panos`) are never reachable through AD.

## Commands

    git clone -b ldap https://github.com/jaber717/Netbox
    sudo ./Netbox/ldap/enable-ldap.sh              # enable or reconfigure
    sudo ./Netbox/ldap/enable-ldap.sh --test       # test one AD login (exit 0 = allowed)
    sudo ./Netbox/ldap/enable-ldap.sh --status     # last sync (exit 1 = alert)
    sudo ./Netbox/ldap/enable-ldap.sh --revoke USER    # emergency, works with AD down
    sudo ./Netbox/ldap/enable-ldap.sh --unblock USER
    sudo ./Netbox/ldap/enable-ldap.sh --disable

Options: `--ldaps`, `--ca FILE` (default: system CA bundle), `--plaintext`.

`--plaintext` (port 389, no encryption) is for a directory that has no certificate.
Every AD password, including the service account's, is then readable on the
network path between NetBox and the DC. Get security approval first, and move to
TLS by re-running without the flag once the DC has a certificate. It does not work
if the DC requires LDAP signing.

## Who is an AD account

A NetBox user in the `ldap-managed` group (created at its first AD login). AD can
never log in to any other existing account, whatever its password state or
letter case. Every AD login and every sync enforces: only the team group plus
`ldap-managed`, no direct permissions, never superuser. The AD `objectGUID` is
recorded. If an AD account is deleted and recreated with the same name, the old
person's tokens and sessions are revoked.

## Access levels (explicit allowlist)

| Level | DCIM, IPAM, circuits, tenancy, virtualization, VPN, wireless |
|---|---|
| `ro` | view |
| `rw` | view, add, change |
| `rwd` | view, add, change, delete (separate permission) |

Also view: change log, tags. Journal entries and image attachments follow the
level. Nothing else: no scripts, webhooks, users or custom fields. netbox-subnet-map has no
models: `ro` can open the Subnet Map tab, and `rw` can allocate.

## Revocation

| Event | Effect |
|---|---|
| Removed from the group, disabled, expired, deleted in AD | new login refused immediately; sessions deleted and tokens **disabled** within 15 min |
| Back in the group | can log in again; old tokens stay disabled (create new ones) |
| `--revoke USER` | blocked at once, without AD; tokens disabled, sessions deleted |
| Team group deleted, renamed or moved in AD | all AD accounts revoked, sync exits 2. Re-run setup with the new group |
| AD unreachable (all DCs) | nothing changes; new AD logins fail; existing sessions (max 8 h) and tokens keep working; sync exits 1 |
| Someone edits a managed permission | repaired at the next sync, sync exits 3 |

## Monitoring

`/var/lib/netbox-ldap/status.json` (world-readable, no secrets): result, time,
`last_success`, per-DC probe result. Alert when `result` is not `ok`, when
`last_success` is older than 1 h, or when `warning` is present (a DC is failing
while another still works). `--status` applies those rules. The unit
`netbox-ldap-sync.service` also fails with exit codes 1/2/3.

## Rollback

Every run takes a snapshot: `/etc/netbox` files, the helper scripts, the systemd units, and the timer state.
On any failure all of that is restored, LDAP libraries installed by the run are
removed, NetBox is restarted and checked, and the managed permissions are
rebuilt from the previous configuration (same content, new IDs). Steps that
revoke users run last, in one database transaction. A rollback that cannot
bring NetBox back exits with code 3.

## Restore and upgrade

- `restore.sh` reconciles before NetBox starts. LDAP off on that server means
  AD accounts are revoked and managed permissions removed. LDAP on means permissions
  are re-applied and AD is checked.
- `backup.sh` does not include `ldap_config.py` (it holds the bind password).
  After a restore to a new server, run `enable-ldap.sh` again.
- `bootstrap.sh` and `upgrade.sh` reinstall the hash-checked libraries and
  helpers. Use a bundle that contains this `ldap/` directory.

## Known limits

- A login can fail once per NetBox worker within about 5 s of the cached DC
  dying. The retry fails over in about 3 s.
- Locked accounts: new logins are refused by AD, but existing sessions are not
  ended (a lockout is temporary). Expired passwords: same.
- During a full AD outage, revocation is impossible except with `--revoke`.
- Wheels are built for RHEL 9 / Python 3.12 by the `ldap-wheels` GitHub Action.
  The server also needs the `openldap` RPM.
