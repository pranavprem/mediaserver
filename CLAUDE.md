# CLAUDE.md

## Project Overview
This is Pranav's self-hosted media server stack running on a UGREEN NAS. It uses Docker Compose to orchestrate all services. The NAS deployment tracks GitHub `master`.

## Architecture
- **VPN:** Gluetun (all download clients route through VPN via `network_mode: service:gluetun`)
- **Download Clients:** qBittorrent + SABnzbd (behind Gluetun)
- **Arr Stack:** Sonarr, Radarr, Prowlarr, Bazarr (media automation)
- **Cloudflare solver:** Byparr (FlareSolverr-compatible API, behind Gluetun) for Prowlarr indexers behind Cloudflare's browser check
- **Media Servers:** Jellyfin + Plex
- **Request UI:** Seerr (drives Sonarr/Radarr; Docker service/container name remains `jellyseerr` for compatibility)
- **Photos:** Immich (Google Photos replacement)
- **Self-repair:** gluetun-healer restarts containers stranded on an old gluetun network namespace (label `gluetun-healer.enable=true`)
- **Management:** Portainer is now a separate bootstrap compose stack (HTTP only, port 9443 removed — conflicts with NAS); Watchtower auto-updates every container on the host except gluetun
- **Monitoring:** Dozzle (:9999), Prometheus (:9090), Grafana (:3333), cAdvisor, node-exporter on `monitoring` network
- **Git:** GitHub `master` for deployment; Gitea remains a Git service in the stack (:41234)
- **Security:** Vaultwarden (tunnel-only, signups disabled), Cloudflare Tunnel for external access
- **Backups:** config-backup snapshots `CONFIG_ROOT` nightly into `CONFIG_BACKUP_ROOT` (opt-in; idles while that is empty)
- **Other:** Recyclarr (TRaSH quality profiles — still needs proper setup)

## Repo Structure
```
docker-compose.yaml   # Full stack definition (~27KB, ~600 lines), project name pinned to mediaserver
portainer-compose.yaml # Standalone Portainer bootstrap stack
.env                  # Secrets (NOT committed, copy from example.env)
example.env           # Template with all variables
Makefile              # Operational targets (sync configs, update gluetun)
prometheus.yml        # Prometheus scrape config (synced to NAS via make)
recyclarr.yml         # TRaSH quality profiles (synced to NAS via make)
tests/gluetun-healer/ # run.sh (end-to-end, needs only Docker) + unit_test.py for the gluetun recovery
tests/config-backup/  # unit_test.py (script loaded from the compose file) + run.sh (end-to-end, needs only Docker) for the config snapshots
tests/grafana/        # unit_test.py + run.sh (end-to-end, needs only Docker, about 10 minutes) for the Grafana datasource, dashboard and alerts embedded in the compose file
README.md             # Comprehensive setup guide
CLAUDE.md             # This file
```

## Remotes
- **github (deployment source):** `https://github.com/pranavprem/mediaserver.git`
- **origin (stale Gitea mirror):** LAN Gitea — URL in `CLAUDE.local.md`
- **Branch:** `master`

## Key Operational Commands
```bash
make sync-configs      # Sync prometheus.yml + render recyclarr.yml into CONFIG_ROOT, refresh services
make sync-prometheus   # Sync just prometheus config
make sync-recyclarr    # Render recyclarr.yml with live Arr API keys, ensure Recyclarr is running
make recyclarr-preview # Preview Recyclarr adoption + sync without changing Sonarr/Radarr
make setup-recyclarr   # One-shot Recyclarr setup, adopt existing Arr state, and sync TRaSH profiles
make setup-bazarr      # Start Bazarr, wire Sonarr/Radarr, and seed default English+Spanish subtitles
make update-seerr      # Backup Jellyseerr config, fix ownership, pull Seerr, recreate request UI
make update-gluetun    # Safe gluetun update: pull → stop dependents → recreate → wait healthy → restart dependents
```

The Makefile reads `CONFIG_ROOT` from `.env` (via `include .env`). Prometheus is copied from repo to `$CONFIG_ROOT/prometheus/`. Recyclarr is rendered from the repo template plus live API keys read from `$CONFIG_ROOT/{sonarr,radarr}/config.xml`.

## Network Architecture (isolated by function)
| Network | Purpose | Key containers |
|---------|---------|----------------|
| `downloads` | VPN-tunneled traffic | gluetun, qbittorrent, sabnzbd, prowlarr, byparr, radarr, sonarr, bazarr, recyclarr |
| `media` | Media streaming | jellyfin, jellyseerr (Seerr), plex, recyclarr |
| `proxy` | Cloudflare tunnel → media servers | cloudflared, jellyfin, jellyseerr (Seerr), plex |
| `proxy-vault` / `proxy-photos` / `proxy-docs` / `proxy-git` | Cloudflare tunnel → one sensitive backend each | cloudflared + vaultwarden / immich-server / paperless-webserver / gitea |
| `paperless` | Document stack (isolated DB/Redis) | paperless-webserver, paperless-ai, paperless-ai-2, paperless-postgres, paperless-redis, paperless-gotenberg, paperless-tika |
| `socket-proxy` | Read-only Docker API for Dozzle (internal, no route out) | docker-socket-proxy, dozzle |
| `healer-proxy` | Docker API for gluetun-healer (internal, no route out) | healer-read-proxy, healer-write-proxy, gluetun-healer |
| `immich` | Photo stack (isolated DB/Redis) | immich-server, immich-ml, immich-postgres, immich-redis |
| `management` | Git + auto-updates | watchtower, gitea |
| `monitoring` | Observability | prometheus, grafana, cadvisor, node-exporter, dozzle |

## Key Configuration Notes
- **Gluetun dependents** (qbittorrent, sabnzbd, prowlarr, byparr, radarr, sonarr, bazarr) use `network_mode: service:gluetun` — they share gluetun's network namespace and CANNOT publish their own ports
- Byparr listens on `127.0.0.1:8191` inside gluetun's namespace and is not published: Prowlarr reaches it at `http://localhost:8191` (indexer proxy of type FlareSolverr, applied by tag). It must share Prowlarr's outgoing address, because Cloudflare ties the clearance to it. No mounts, no capabilities, 2 GB memory ceiling; its healthcheck uses `/docs` because the image's own check starts a browser. `tests/byparr/unit_test.py` guards the wiring and that the Makefile's `GLUETUN_DEPS` matches the compose file
- Byparr's browser sits on the same loopback as the download apps. Measured on v3.1.1: a page's fetch/image/frame/script requests to loopback and private addresses are refused, but a navigation or an auto-submitted form POST gets through (blind, the page cannot read the answer), also to private addresses allowed by `FIREWALL_OUTBOUND_SUBNETS`. Hence: no login bypass for local addresses in any app behind gluetun, and the solver's tag only on indexers that need it
- **gluetun-healer** (Python inline in `docker-compose.yaml`, tested by `tests/gluetun-healer/`): polls every 15s and, once gluetun is healthy, restarts labelled containers that started before gluetun did (they are on a dead namespace) and starts labelled ones whose last start failed. It decides by start times, never by healthchecks, gives up after 3 attempts per gluetun start, and reports unhealthy when anything stays unrecovered for 5 minutes (including gluetun being stopped). It reads through `healer-read-proxy` and writes through `healer-write-proxy` (start/stop/restart/kill of any container, nothing else)
- Docker stores `network_mode: service:gluetun` / `container:gluetun` as gluetun's container ID. A gluetun *restart* is fixed by restarting the dependents; a gluetun *replacement* (any deploy that recreates it) needs them recreated. Compose does that for this stack; for another project's container it takes `GLUETUN_HEALER_RECREATE=1` (stack env, 0 or 1, off by default because it lets the write proxy create containers, which is root on the host) or a redeploy of that project
- Dependent healthchecks also `grep eth0 /proc/net/dev`: on a stranded container `curl localhost` still succeeds, `eth0` is gone
- Watchtower: maintained `nickfedor/watchtower:1.26.0` fork, pinned for review because it has Docker socket access. Negotiates the Docker API automatically; the old API pin is not passed. Updates everything on the host except gluetun (labelled `watchtower.enable=false`) and the names in `WATCHTOWER_DISABLE_CONTAINERS` (stack env; for locally built images, kept out of the repo). Rolling restarts, startup/container-start updates, per-container schedules, and Compose `depends_on` detection DISABLED; explicit Watchtower labels and network dependencies remain honored.
- No extra login layer (no Cloudflare Access / forward-auth) in front of the tunneled apps: each app's own login is the gate, because the phone apps cannot pass one. Prompt updates and the per-backend networks are what compensate
- Deployment is Portainer-only: stack env lives in Portainer, nothing needs pulling on the NAS. The NAS checkout and `.env` matter only for `make` targets
- Tunneled backends each get their own `proxy-*` network so a compromised media server cannot reach Vaultwarden or Paperless at all (Immich and Gitea still publish LAN ports, reachable through the host). A new tunneled service needs its own network added to `cloudflared`
- `docker.sock:ro` does NOT make the Docker API read-only. Dozzle goes through `docker-socket-proxy` (blocks writes, but container env is still readable through it); only Watchtower, cAdvisor and the three socket proxies (Dozzle's, and the healer's read and write ones) touch the socket
- Secrets fail closed: required passwords use `${VAR:?}` so a missing value stops the deploy instead of falling back to a default
- config-backup: inline Python like gluetun-healer, root with only DAC_OVERRIDE/CHOWN/FOWNER/FSETID, `network_mode: none`, source mounted read-only. `CONFIG_BACKUP_ROOT` must be an absolute path to a new, empty folder on another disk, used only for this (a bare word breaks the whole deploy; a folder holding anything else is refused and never written to). Snapshots under `snapshots/<local time>` hardlink unchanged files to the previous one, so a snapshot is never written to after it is published and never used as a live folder; restore with `cp -a`, one app at a time with the live folder moved aside. Unhealthy: the log's `UNHEALTHY:` or `SETTINGS:` line names cause and fix, and no `PUBLISHED:` or `FAILED:` line after the last `STARTED:` (with neither of those) means a run is stuck; `DISABLED` and exited both mean no backup
- Storage placement is per-variable so write-heavy data can sit on a different disk from the media: `CONFIG_ROOT` (app config and databases), `INCOMPLETE_ROOT` (download scratch; defaults to `${DOWNLOADS_ROOT}/incomplete`), `PROMETHEUS_DATA` / `GRAFANA_DATA` (default to Docker named volumes; a host path must be pre-created and writable by uid 65534 / 472). Finished downloads stay under `DOWNLOADS_ROOT`, on the same filesystem as the libraries, so hardlinks keep working
- Portainer: standalone bootstrap stack using `${CONFIG_ROOT}/portainer`; healthcheck disabled (no tools in container), port 9443 removed (conflicts with NAS)
- Portainer should not be part of the stack it manages. Use `make portainer-up` once, then import `mediaserver` as a Git-backed stack named `mediaserver`.
- qBit: password persistence was an issue (fixed 2026-03-03) — must set password via WebUI on first run
- Immich: ML networking fixed by removing `internal: true` from immich network. Face detection + facial recognition running. Use the Immich-maintained Postgres image with VectorChord/pgvector; Watchtower updates the server and ML images within their shared `v4` tag; change both tags together for a reviewed major upgrade. PostgreSQL 14 / VectorChord 0.4.3 still meets v4 requirements; PostgreSQL 19 needs a separate planned migration. Keep media and database mounts intact; the server cache is separate from the ML model cache.
- Cloudflare Tunnel routes: vault.yourdomain.com, photos.yourdomain.com, jellyfin, etc.
- Vaultwarden: signups disabled, tunnel-only access (no LAN port exposed), HTTP internally (TLS at Cloudflare edge)
- Prometheus: runs as user `nobody` — config files must be `chmod 644`
- Grafana: the datasource, dashboard provider and dashboard JSON live inline in the `grafana` service's command (written at each start, then `exec /run.sh`). Never mount a path relative to the repo: under Portainer it resolves to `/data/compose/<id>/...` on the host, which Docker creates empty. They are in the command, not top-level `configs`, because Compose does not recreate a container when only a config's content changes. Every `$` in them is written `$$`
- Grafana alerts: eight rules in the same inline block (RAID, data volume missing, disk space, SSD temperature, memory, unhealthy container, target down, cAdvisor blind). They are sent only when `GRAFANA_ALERT_WEBHOOK_URL` (stack env, optional, a secret) is set; the command picks Slack, Discord or plain webhook from the address and refuses anything else. The provisioning file only names the variable, but Grafana keeps the address in its database and can log it when a send fails. Grafana also replaces `$name` inside provisioning files, so the rules hold no `$`. A removed rule needs a `deleteRules:` entry. They cannot report the NAS itself being down
- Recyclarr uses official TRaSH guide templates (`trash_id` quality profiles + `custom_format_groups`), and `make setup-recyclarr` auto-renders live API keys, adopts existing Arr state with `recyclarr state repair --adopt`, then syncs
- Recyclarr reaches Arr services via `http://gluetun:<port>` because Sonarr/Radarr share gluetun's network namespace
- Bazarr is bootstrapped by `scripts/setup_bazarr.py` plus `make setup-bazarr`, which wires live Sonarr/Radarr API keys, seeds a default English + Spanish subtitle profile, and enables `embeddedsubtitles` + `podnapisi` by default

## Cross-Compose Monitoring
Other Docker Compose projects can be scraped by connecting their container to the `mediaserver_monitoring` network:
```bash
docker network connect mediaserver_monitoring <container_name>
```
Then add a scrape job to `prometheus.yml`.

## Pending Work
- [ ] Verify live Recyclarr sync on the NAS after the next `make setup-recyclarr` run
- [ ] Tune the Grafana dashboard's safe-window thresholds against real use
- [ ] Alerts: an outside check for "the NAS is down", and hard-disk health (SMART) metrics
- [ ] Verify current state of arr services on gluetun network (was reverted at one point)

## Important Lessons (Hard-Won)
- `sudo apt update && apt install` on UGREEN NAS **broke Docker app** — NEVER run apt on the NAS. Reinstall Docker app to fix.
- Watchtower rolling restarts caused restart spam — disabled
- A gluetun restart strands every container sharing its network (ports refuse connections while Docker shows everything healthy). gluetun-healer repairs that, but Watchtower replacing gluetun would change the container ID the others are tied to — still never let Watchtower update it
- Portainer "Pull and redeploy" force-recreates EVERY container in the stack, gluetun included, even when nothing changed. Portainer's automatic Git update re-pulls EVERY image on each change to `master`. After either, containers from other compose projects that share gluetun must be recreated (redeploy that project, or `GLUETUN_HEALER_RECREATE=1`)
- Immich ML needs explicit DNS config (`8.8.8.8`, `1.1.1.1`) to download models from huggingface.co
- Prometheus config must be world-readable or it silently fails

## Environment
- **Host:** UGREEN NAS (address in `CLAUDE.local.md`)
- **Orchestration:** Docker Compose
- **External access:** Cloudflare Tunnel
- **LAN access:** Services available on `<NAS_IP>:<port>`
- **VPN:** ProtonVPN (WireGuard, Switzerland servers)

## Public Repo Hygiene
- `master` is public. Private context (real domain, addresses, household names, other projects, pending security work) lives in gitignored `CLAUDE.local.md` and `docs/private/` — never in tracked files or commit messages.
- Run `make leak-scan` before every push; it scans each unpushed commit against the gitignored `.leak-terms` list and fails closed if the list is missing.

## Owner
Pranav Prem
