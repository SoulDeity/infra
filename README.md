# souldeity/infra

This repo is my go at Infrastructure as Code for my Home Lab.

Massive credit to [Ironicbadger](https://github.com/IronicBadger/infra), [FuzzyMistborn](https://github.com/FuzzyMistborn/infra), and [TheOrangeOne](https://github.com/RealOrangeOne/infrastructure). A lot of this code is taken from their infra repos and adapted for my specific use.

## Pre-req's

Playbooks assume user has SSH with SSH Keys access from the Ansible Host to each VM/Host.

Ansible [integrates](https://theorangeone.net/posts/ansible-vault-bitwarden/) with Bitwarden through its [CLI](https://bitwarden.com/help/article/cli/).

## Playbooks

`run.yaml` - Main playbook that configures my servers (currently only SoulPMS and SoulBastion), reference the makefile for specific commands.

`update.yaml` - Updates ssh keys from GitHub and updates packages on all hosts in \[servers\] group.

`docker.yaml` - Updates docker-compose files and specific containers on chosen hosts.

`playbooks/core.yaml` / `playbooks/core-update.yaml` - Configure and patch the core edge nodes (see below).

## Core Edge Nodes (DNS + VIP)

Two Raspberry Pis run DNS and the local reverse proxy, sharing a floating VIP
through keepalived. Clients only ever use the VIP, so either Pi can go down
(or be patched) without losing DNS. Based on ironicbadger's core edge nodes.

| Host | IP | Role | Hardware |
|------|-----|------|----------|
| core-pi4-1 | 10.42.0.51 | MASTER, AdGuard sync origin | Raspberry Pi 4 (4GB) |
| core-pi4-2 | 10.42.0.52 | BACKUP, sync replica | Raspberry Pi 4 (4GB) |
| **VIP** | **10.42.0.53** | Floating | - |

DHCP is **not** on these nodes; it lives on the router (OPNsense Dnsmasq), which
hands out the VIP as the DNS server.

### Services

- **AdGuard Home** - local DNS and ad blocking (port 53, web UI on 3000)
- **Caddy** - reverse proxy with Cloudflare DNS-01 certificates
- **Keepalived** - VRRP failover for the VIP. The health check does a real DNS
  lookup against the local AdGuard, so a hung AdGuard fails over too
- **Chrony** - NTP
- **AdGuard Home Sync** - copies settings from pi4-1 to pi4-2 every 5 minutes
- **Tailscale** - DNS only (`tag:core`). Tailscale split DNS for the local
  domain points at both Pis' tailnet addresses, so remote devices query AdGuard
  directly. No routes; subnet routing stays on OPNsense

### Usage

```bash
make core-check                         # dry run with diff, changes nothing
make core                               # full playbook, BACKUP node first
make core ARGS="--tags adguard-config"  # just DNS rewrites/settings
make core ARGS="--tags caddy"           # just Caddy
make core-update                        # apt + AdGuard + Caddy updates, reboot if needed
make core-update ARGS="-e core_reboot=true"  # always reboot
```

Both playbooks run one node at a time, BACKUP first. `core-update` refuses to
start on a node unless the other one is answering DNS, and waits for DNS and
the VIP to come back before moving on.

`core-update` installs the latest AdGuard Home release, and the latest Caddy
build after validating the Caddyfile with it. `adguard_version` in
`group_vars/core.yaml` is only a minimum, so `make core` never downgrades.
adguardhome-sync stays pinned (`adguardhome_sync_version`); `core-update` says
when a newer release exists.

### Where things live

| What | Source of truth | Applied by |
|------|-----------------|------------|
| DHCP reservations + local DNS names | `group_vars/dns.yaml` | `make core` (DNS); entered by hand in OPNsense (DHCP) |
| Extra rewrites, upstreams, DNSSEC, query log | `group_vars/core.yaml` | `make core --tags adguard-config` |
| Reverse proxy routes | `caddy_endpoints` in `group_vars/core.yaml` | `make core --tags caddy` |
| Blocklists, allowlists, clients | AdGuard UI on pi4-1 | adguardhome-sync |

Rewrites in AdGuard are managed by Ansible: any rewrite added in the UI that
isn't in the repo is removed on the next `make core`. Change settings on
**pi4-1** only; anything changed on pi4-2 is overwritten by the sync.

### Adding a device

1. Add it to `dhcp_reservations` in `group_vars/dns.yaml` (MAC, IP, hostname)
2. Add the same reservation in OPNsense: Services > Dnsmasq DNS & DHCP > Hosts
3. `make core ARGS="--tags adguard-config"` to publish its DNS name

### Adding a reverse proxy route

Add an entry under the wildcard in `caddy_endpoints` (`group_vars/core.yaml`)
and run `make core ARGS="--tags caddy"`. The wildcard rewrite already points
every `*.<local domain>` name at the VIP. Names two levels deep (like
`proxmox.p.<local domain>`) aren't covered by the wildcard certificate, so they
need their own top-level entry plus an exact rewrite in `adguard_extra_rewrites`.

### Network backend

The `core-network` role supports `networkd` (Debian) and `networkmanager`
(Raspberry Pi OS, used here) via `network_backend`. On NetworkManager it only
changes and restarts the connection when the static settings differ.

## Dashboard (Homepage)

[Homepage](https://gethomepage.dev) on soulpms serves `dash.p.<local domain>`, the
browser's new-tab page. Its config is in
`services/soulpms/05-productivity/config-homepage/`. `make pcomp` templates it into
`<appdata>/homepage`, so changes made on the server are overwritten on the next run.

| What | File |
|------|------|
| Every tile (apps, hosts, network gear) | `services.yaml` |
| Tabs, group order, columns, group icons | `settings.yaml` (`layout`) |
| Header (CPU, storage, search, clock, weather) | `widgets.yaml` |
| Bookmarks | `bookmarks.yaml` |

### Adding an app

Add an entry to its group in `services.yaml`, then `make pcomp`. Homepage picks
up the change on the next page load; nothing needs restarting.

```yaml
    - Sonarr:
        icon: sonarr.svg       # dashboard-icons name, sh-<name> (selfh.st) or mdi-<name>
        href: "https://sonarr.p.{{ local_domain }}"
        description: TV
        siteMonitor: http://sonarr:8989   # status dot
        widget:                # optional live stats: https://gethomepage.dev/widgets/
          type: sonarr
          url: http://sonarr:8989
          key: "{{ secret_sonarr_api }}"
```

- For apps on soulpms, point `siteMonitor` and widget URLs at the container
  name and port, not the Traefik hostname: Homepage shares the
  `souldeity_default` network. For other hosts use their URL, or `ping: <ip>`.
- A status dot stays green for any answer up to HTTP 403 (login redirects and
  401s are fine); 404 and above, or no answer, turns it red.
- The group name must match one in `layout`. A group that isn't there shows on
  every tab, below the others.
- Keep keys in the vault and reference them as `{{ var }}`. Homepage keeps
  widget settings on the server; they never reach the browser.
- Ansible renders these files with Jinja first. To hand `{{ }}` to Homepage or
  Home Assistant as-is (a Home Assistant template in a `homeassistant` widget,
  say), wrap it: `"{% raw %}{{ states('sensor.x') }}{% endraw %}"`.

### More widgets

These tiles show a link and a status dot only, until they get a login or token.
Create it, add it to the vault, then add the widget (settings for each are at
`https://gethomepage.dev/widgets/services/<widget>/`).

| Tile | Create | Widget |
|------|--------|--------|
| Home Assistant, 3D Printer | Long-lived access token (HA profile > Security) | `homeassistant` |
| Frigate | A Frigate user | `frigate` |
| Immich | API key with the `server.statistics` permission | `immich`, `version: 2` |
| Mealie | API token | `mealie`, `version: 2` |
| Paperless-ngx | API token | `paperlessngx` |
| Karakeep | API key | `karakeep` |
| SparkyFitness | API key | `sparkyfitness` |
| RomM | Client token with `roms.read` | `romm` |
| Nextcloud | `occ config:app:set serverinfo token --value <token>` | `nextcloud` |
| Dockhand | A local Dockhand user | `dockhand` |
| soulpms, soulapps, soulnet | Proxmox API token for a user with the PVEAuditor role (one for the soulpms/soulapps cluster, one for soulnet) | `proxmox` |
| Healthchecks | Read-only API key (project settings) | `healthchecks` |
| Uptime Kuma | A status page; the widget takes its slug | `uptimekuma` |
| Calendar | An iCal link, like a shared family calendar | `ical` entry under the calendar's `integrations` |
