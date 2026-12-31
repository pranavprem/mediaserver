# Very NAS Media Server

I got a NAS and then decided to use it as a media server. In the process, I ended up orchestrating a rather cool stack of docker containers. So here it is. I'm told it's "Very NAS"

---- The readme beyond this point is written by AI ----

Clone this repo onto a fresh NAS, follow the steps in order, and end up with the same working setup.

---

## What this stack does

- Routes **download traffic** through ProtonVPN using `gluetun` + WireGuard
- Uses both **torrents** (qBittorrent) and **Usenet** (SABnzbd) for downloads
- Automates TV + Movies with Sonarr/Radarr, indexers managed by Prowlarr
- **Byparr** solves Cloudflare's browser check for the indexers that need it (FlareSolverr-compatible, used by Prowlarr only)
- Adds **Bazarr** for subtitle automation, with a default English + Spanish profile bootstrap
- **Recyclarr** auto-syncs quality profiles from TRaSH guides
- Request UI with **Seerr** driving Sonarr/Radarr (service/container kept as `jellyseerr` for compatibility)
- Streams via **Jellyfin** and **Plex**
- Self-hosted password manager (**Vaultwarden**) via Cloudflare tunnel
- Self-hosted photos (**Immich**) with ML-powered face recognition and smart search
- Self-hosted documents (**Paperless-ngx**) with OCR (Tesseract), Tika + Gotenberg for Office/PDF parsing
- **Portainer** as a standalone bootstrap stack for central stack management
- **Watchtower** for automatic container updates (everything except gluetun — see below)
- **Gitea** for self-hosted Git
- **Observability stack**: Dozzle (logs), Prometheus + Grafana + cAdvisor + node-exporter (metrics)
- **Config snapshots** (`config-backup`, opt-in): a nightly copy of the config folder onto another disk, 7 daily and 4 weekly versions

---

## Architecture

### Network Isolation

| Network | Purpose | Containers |
|---------|---------|------------|
| `downloads` | VPN-tunneled traffic | gluetun, qbittorrent, sabnzbd, prowlarr, byparr, radarr, sonarr, bazarr, recyclarr |
| `media` | Media streaming & management | jellyfin, jellyseerr (Seerr), plex, recyclarr |
| `proxy` | Cloudflare tunnel → media servers | cloudflared, jellyfin, jellyseerr (Seerr), plex |
| `proxy-vault`, `proxy-photos`, `proxy-docs`, `proxy-git` | Cloudflare tunnel → one sensitive backend each | cloudflared plus vaultwarden / immich-server / paperless-webserver / gitea |
| `immich` | Photo stack (DB/Redis isolated) | immich-server, immich-machine-learning, immich-postgres, immich-redis |
| `paperless` | Document stack (DB/Redis/Gotenberg/Tika isolated) | paperless-webserver, paperless-ai, paperless-ai-2, paperless-postgres, paperless-redis, paperless-gotenberg, paperless-tika |
| `management` | Git + auto-updates | watchtower, gitea |
| `monitoring` | Observability stack | prometheus, grafana, cadvisor, node-exporter, dozzle |
| `socket-proxy` | Read-only Docker API for Dozzle (internal, no route out) | docker-socket-proxy, dozzle |
| `healer-proxy` | Docker API for gluetun-healer: one read-only proxy, one that only starts/stops/restarts (internal, no route out) | healer-read-proxy, healer-write-proxy, gluetun-healer |
| none | No network at all (`network_mode: none`) | config-backup |

Each sensitive backend has its own tunnel network. The media servers are the most exposed apps in the stack, and on a shared network a compromised one could call Vaultwarden, Immich, Paperless or Gitea directly, skipping every control at the Cloudflare edge. When you add a tunneled service, give it its own network and add that network to `cloudflared`.

Network isolation only covers ports that are **not** published. Anything under `ports:` is reachable from the LAN and, through the Docker host gateway, from every container. Vaultwarden and Paperless publish nothing, so they are fully cut off from the media servers; Immich (`2283`) and Gitea (`41234`) publish LAN ports and are not.

### Security Features

- ✅ All containers have `security_opt: no-new-privileges`
- ✅ VPN kill switch (gluetun firewall)
- ✅ One tunnel network per sensitive backend (see above); full isolation for the ones that publish no host port
- ✅ Required secrets fail closed: a missing password stops the deploy instead of falling back to a default
- ✅ Watchtower keeps every image current except gluetun, so fixes for internet-facing apps land without waiting for you
- ✅ Dozzle reads the Docker API through `docker-socket-proxy`, which rejects every write. It can still read container environments, so it is not a secrets boundary
- ✅ `gluetun-healer` repairs containers stranded by a gluetun restart without holding the Docker socket: it reads through one proxy and can only start, stop, restart or kill through a second. That still covers **every** container on the host, and like Dozzle it can read every container's environment
- ✅ `config-backup` runs as root, because a usable copy must read every owner's files and keep them, but with every capability dropped except the four that needs, no network, a read-only root filesystem, no Docker socket and the config folder mounted read-only. It can read every secret under `CONFIG_ROOT`, and so can anyone with root on the backup disk
- ✅ The Cloudflare tunnel token is passed by environment, so it stays out of process lists and command displays
- ✅ Services depend on healthy upstream containers

⚠️ Mounting `docker.sock` with `:ro` does **not** make the Docker API read-only — it only protects the socket file. Watchtower and cAdvisor (and Portainer, in its own stack) hold what amounts to root on the host, and so does `gluetun-healer` if `GLUETUN_HEALER_RECREATE` is turned on. Keep their ports off untrusted networks.

⚠️ A Cloudflare Tunnel hostname is public the moment it exists, and each app's own login is the only gate in front of it. Use long unique passwords, turn on two-factor wherever the app has it, and keep `VAULTWARDEN_ADMIN_TOKEN` empty so the `/admin` panel stays off.

### Gluetun & `network_mode: service:gluetun`

Services using `network_mode: "service:gluetun"` share gluetun's network namespace. This means:

- They **cannot publish their own ports** — ports must be exposed via gluetun's `ports:` section
- Every time gluetun restarts it gets a new network namespace. Containers sharing the old one are stranded: Docker still shows them running, but every published port refuses connections. `gluetun-healer` puts them back (next section)
- **Watchtower still cannot update gluetun** — it is the one container labelled out. See [Watchtower](#watchtower) for how it gets updated

### Automatic recovery after a gluetun restart (`gluetun-healer`)

`gluetun-healer` checks every 15 seconds and acts on containers that carry the label `gluetun-healer.enable=true`:

- A running container that **started before gluetun's current start** is on an earlier namespace, so it is restarted.
- A container that is **exited because its last start failed** (Docker does not retry a start that failed while gluetun was down) is started. A container you stopped yourself has no start error and stays stopped.

Nothing is touched until gluetun is running **and healthy**. Only label containers that share *this* gluetun; a labelled container that shares some other container's network is ignored.

| Situation | What happens |
|-----------|--------------|
| gluetun restarts or crashes | Every labelled container is restarted once gluetun is healthy |
| The NAS reboots or the Docker daemon restarts | Docker starts everything at once, and a container whose turn comes before gluetun is up fails to start and is not retried. The healer starts those once gluetun is healthy |
| A deploy replaces gluetun (new image, changed settings, Portainer's **Pull and redeploy**) | Compose recreates this stack's seven containers itself. A labelled container from *another* compose project has to be recreated too: see `GLUETUN_HEALER_RECREATE` below |
| gluetun never becomes healthy, or is stopped or missing | Nothing is restarted. The stranded containers report `unhealthy`, and after 5 minutes so does `gluetun-healer`; its log says what it is waiting for. It clears by itself when gluetun turns healthy |

**How long it takes.** At most one check interval (15 s) after gluetun reports healthy, plus the restart itself (Docker allows a container 10 s to stop). The containers are restarted in parallel. In the test suite, which uses a 3 s interval, everything was back 10 to 17 s after gluetun started.

**How restarts are bounded.** A container that was restarted is newer than gluetun and is not selected again, so each container is restarted once per gluetun start. If restarting does not help, a container gets at most 3 attempts per gluetun start, then the healer stops, says so in its log and reports unhealthy. A gluetun that keeps crashing *after* turning healthy still takes its dependents through one restart per crash; one that never turns healthy takes them through none. Selection never looks at a container's own healthcheck, so an app that is unhealthy for some other reason is not restarted.

Nothing sends a notification when a container reports unhealthy; it shows in Portainer and `docker ps`.

**Healthchecks.** qBittorrent, SABnzbd, Prowlarr, Byparr, Radarr, Sonarr and Bazarr also check that gluetun's `eth0` interface is present. On a stranded container the app still answers on `localhost`, which is why they used to report healthy while unreachable.

**A container from another compose project** that joins with `network_mode: "container:gluetun"` opts in with the label. The healthcheck line is optional and only makes its status honest:

```yaml
services:
  app:
    network_mode: "container:gluetun"
    labels:
      - "gluetun-healer.enable=true"
    healthcheck:
      test: ["CMD-SHELL", "grep -q 'eth0:' /proc/net/dev && curl -f http://localhost:<port>/"]
```

**`GLUETUN_HEALER_RECREATE` (off by default).** Docker ties a container to the gluetun *container* that existed when it was created, not to the name. A restart of gluetun keeps that container, so restarting the dependent is enough. A deploy that **replaces** gluetun does not: the dependent can no longer start at all and has to be recreated. Compose does that for this stack's own services, but nothing does it for a container in another project. With `GLUETUN_HEALER_RECREATE=1` in the stack environment the healer recreates such a container with the same settings, mounts and volumes.

The price: its write proxy then passes every container call, including create, and whoever can create containers is root on the host. Only `gluetun-healer` can reach that proxy, but with the switch on the healer's own limits (unprivileged user, read-only filesystem, no route out) no longer contain it, because it could create a container without them. You are then trusting the `python:3.13-alpine` and socket-proxy images, which Watchtower updates nightly, and the script in `docker-compose.yaml`, to the same degree as Watchtower itself. Use 0 or 1 only; the proxy reads any other number as 1.

What it does and does not do when on:

- It only recreates labelled containers from *another* compose project, and only when the gluetun container they are tied to no longer exists. This stack's own services are left to their deploy.
- The new container is created from the old one's settings as Docker reports them. If the image tag has been moved to a different image in the meantime it refuses, puts the original back and reports unhealthy: redeploy that project.
- Do not redeploy the other project by hand at the same moment, and do not combine the switch with `EXTRA_GLUETUN_STACK_DIR`: both would recreate the same containers within seconds of each other.

Left at 0, the healer never restarts such a container (that would leave it exited). It logs `BLOCKED`, reports unhealthy, and redeploying the other project fixes it, as before.

**Docker access.** The healer never mounts the socket. It sits alone with two proxies on an internal network: `healer-read-proxy` answers read-only container queries (which include every container's environment, so the healer can read every secret in the stack), and `healer-write-proxy` by default passes only start, stop, restart and kill, for any container on the host. It cannot create, exec into or remove a container, or touch images, volumes or networks. "No route out" relies on Docker's internal networks; Docker engines older than 23.0.11 / 25.0.4 / 26.0 could still leak DNS queries from them (CVE-2024-29018), so check the engine version in Portainer.

**Tests.** `tests/gluetun-healer/run.sh` brings up the real compose file inside a throwaway Docker-in-Docker container and replays each situation above, including a reboot. It needs only Docker.

---

## Repo structure

**In this repo (committed):**
- `docker-compose.yaml` — the full stack
- `portainer-compose.yaml` — standalone Portainer bootstrap stack
- `stack-ops-compose.yaml` — pasteable Portainer one-shot job for clean restarts
- `example.env` — template with all variables (no secrets)
- `prometheus.yml` — Prometheus scrape config
- `recyclarr.yml` — Recyclarr quality profiles (API key placeholders on public repo)
- `tests/grafana/` — checks for the Grafana datasource, dashboard and alerts embedded in `docker-compose.yaml`
- `tests/gluetun-healer/` — end-to-end and unit tests for the gluetun recovery (`run.sh` needs only Docker)
- `tests/config-backup/` — unit and end-to-end tests for the config snapshots (`unit_test.py` needs only Python, its header shows how to run every case as root in a container; `run.sh` needs only Docker)
- `Makefile` — operational targets (see below)
- `README.md`

**On the NAS (NOT committed):**
- `.env` — real secrets (copy from `example.env`)
- `${CONFIG_ROOT}/*` — service databases, tokens, settings
- Media/document directories (downloads, movies, tv, photos, documents)

---

## Makefile

The Makefile reads `CONFIG_ROOT` from `.env` — no hardcoded paths.

| Target | What it does |
|--------|-------------|
| `make up` | Starts the full mediaserver stack |
| `make down` | Brings the full mediaserver stack down |
| `make restart` | Restarts the full mediaserver stack |
| `make logs` | Tails logs for the full mediaserver stack |
| `make ps` | Shows status for the full mediaserver stack |
| `make portainer-up` | Starts standalone Portainer using `portainer-compose.yaml` |
| `make portainer-down` | Stops standalone Portainer |
| `make portainer-restart` | Restarts standalone Portainer |
| `make portainer-logs` | Tails standalone Portainer logs |
| `make portainer-ps` | Shows standalone Portainer status |
| `make update-seerr` | Backs up Jellyseerr config, fixes Seerr ownership, pulls the maintained Seerr image, and recreates the request UI |
| `make sync-configs` | Copies prometheus.yml + renders recyclarr.yml into CONFIG_ROOT, then refreshes affected services |
| `make sync-prometheus` | Syncs just prometheus.yml and restarts Prometheus |
| `make sync-recyclarr` | Renders recyclarr.yml with live Sonarr/Radarr API keys and ensures Recyclarr is running |
| `make recyclarr-preview` | Previews a TRaSH sync without changing Sonarr/Radarr |
| `make setup-recyclarr` | One-shot Recyclarr setup: render config and apply TRaSH profiles |
| `make setup-bazarr` | Starts Bazarr, wires Sonarr/Radarr using live API keys, and seeds default English + Spanish subtitles |
| `make setup-paperless` | Validates Paperless env vars, creates NAS directories, and starts the Paperless stack |
| `make paperless-up` | Starts the Paperless services |
| `make paperless-down` | Stops the Paperless services |
| `make paperless-restart` | Restarts the Paperless services |
| `make paperless-status` | Shows Paperless container status |
| `make paperless-health` | Shows runtime + health status for the Paperless containers |
| `make paperless-logs` | Tails logs for the Paperless stack |
| `make paperless-reset-perms` | Resets ownership for Paperless web/storage directories |
| `make paperless-backup` | Creates a timestamped Paperless backup under `DOCUMENTS_ROOT/backups/` |
| `make paperless-superuser` | Runs Paperless `createsuperuser` |
| `make paperless-shell` | Opens a shell in the Paperless web container |
| `make update-gluetun` | Pulls latest gluetun image, stops all gluetun dependents, recreates gluetun, waits for healthy, restarts dependents |
| `make leak-scan` | Scans every unpushed commit for private terms listed in the gitignored `.leak-terms` |
| `make help` | Shows available targets |

**General stack control:** prefer `make up`, `make down`, `make restart`, `make logs`, and `make ps` over raw `docker compose` commands.

**NAS deployment branch:** this stack is deployed from GitHub `master` on the NAS.

**Deploying:** Portainer deploys the stack from `master`; nothing has to be pulled on the NAS for that. The NAS checkout and its `.env` only matter if you run the `make` targets there (for example `make sync-configs` after changing `prometheus.yml`), and for those the `.env` must hold the same required secrets as the Portainer stack.

**If you're adding Bazarr to an existing deployment:** run `make setup-bazarr` once after pulling.

**Gluetun updates:** see [Watchtower](#watchtower) (never let Watchtower do it)

**Portainer bootstrap:** Portainer is intentionally not part of the main `mediaserver` stack. Start it with `make portainer-up`, then import this repo into Portainer as a Git-backed stack named `mediaserver`.

**Portainer stack migration:** see `docs/portainer-stack-migration.md`.

**Clean restart all stacks from Portainer:** create a Portainer stack from `stack-ops-compose.yaml`, then start the exited `stack-clean-restart` container when needed. See `docs/portainer-clean-restart-snippet.md`.

**Paperless bootstrap:** after filling the Paperless env vars in `.env`, run `make setup-paperless`

**Paperless separate scanner intake share:** set `PAPERLESS_INTAKE_PATH` in `.env` if you want the Paperless consume/inbox folder on a different NAS share than `DOCUMENTS_ROOT`.

**Paperless admin:** use `make paperless-superuser`, `make paperless-status`, `make paperless-health`, `make paperless-logs`, and `make paperless-backup` instead of raw `docker compose` commands

**Paperless OCR default:** this stack sets `PAPERLESS_OCR_MODE=redo` because mobile-scanner PDFs and app uploads can contain broken or partial text layers that `skip` mode will ignore.

**Paperless scanner share tuning:** if a scanner writing over SMB triggers `File not found` races in the consume folder, start with `PAPERLESS_CONSUMER_INOTIFY_DELAY=10`. If that is still flaky, switch to polling with `PAPERLESS_CONSUMER_POLLING`.

**Paperless document date = scan date:** this stack sets `PAPERLESS_NUMBER_OF_SUGGESTED_DATES=0`, which disables date-from-content guessing. Each consumed doc keeps its default `created` date (the consumption/scan date) instead of a date mis-parsed out of the content, so freshly scanned docs always sort to the top by date. Trade-off: Paperless no longer auto-fills the *real* printed document date — set it by hand when it matters, or set the value back to `3` and use `PAPERLESS_IGNORE_DATES` to blacklist bad guesses.

**Paperless on-disk layout:** `PAPERLESS_FILENAME_FORMAT` (set directly in `docker-compose.yaml`, not `.env` — its `{{ }}` syntax collides with Compose's `${VAR:-default}` parser) files documents under `media/documents/media/` as `<year>/<month>/<title>`. After changing it, re-organize existing files with `docker compose exec paperless-webserver document_renamer`.

### Paperless AI auto-classification (`paperless-ai`)

The `paperless-ai` container (clusterzx/paperless-ai) generates each document's **title, tags, correspondent, document type, and date** with an LLM instead of leaving the title as the scanner's raw filename. It polls Paperless over the REST API, sends each document's OCR text to a model, and writes the metadata back. Because the on-disk `PAPERLESS_FILENAME_FORMAT` ends in `{{ title }}`, the LLM title also drives the filename, and letting the LLM set the date supersedes the `PAPERLESS_NUMBER_OF_SUGGESTED_DATES=0` scan-date fallback with the real printed date.

**Secrets never touch this repo** — the OpenRouter key and Paperless API token are entered once in the wizard and live in the container's `/app/data` volume.

#### Provider and model

We route through **OpenRouter** (one account, model-agnostic, existing prepaid credit) using the wizard's **Custom (OpenAI-compatible)** provider — OpenRouter isn't a named provider but speaks the OpenAI API. Any OpenAI-compatible endpoint (OpenAI directly, a local Ollama, etc.) works the same way.

- **Default model: `google/gemini-2.5-flash`** — cheap, fast, strong at structured extraction, and available as a Zero-Data-Retention endpoint. Effective enough for this task (title/correspondent/type/date from clean OCR text); its accuracy depends more on OCR quality than model tier, and we already run `PAPERLESS_OCR_MODE=redo`.
- **Upgrade path: `anthropic/claude-sonnet-4.6`** — higher-quality extraction if too many titles/dates come out wrong. Swapping is a one-field change in the wizard (no redeploy). Overkill for most personal docs.
- **Security (do this):** in OpenRouter, **Settings → Privacy → enforce Zero Data Retention (ZDR)** for the provider group you use. ZDR means the provider stores nothing and cannot train on your document text — the real privacy lever, independent of model. (The strictly-more-private option is not using the cloud at all, i.e. a local Ollama model; ZDR is the most-secure cloud option.)

#### Setup

1. In Paperless: **top-right user menu → My Profile → API Token** (or Django admin) and copy the token.
2. Open the wizard at `http://NAS_IP:38427/setup` (host port `PAPERLESS_AI_HOST_PORT`; 3000 is taken on this NAS) and fill in:

   | Field | Value |
   |---|---|
   | App login (username + password) | new credentials you invent to protect the paperless-ai UI (store in Vaultwarden) |
   | Paperless URL | `http://paperless-webserver:8000` (internal Docker DNS, not the tunnel URL) |
   | Paperless API Token | from step 1 |
   | Paperless Username | the Paperless account the token belongs to — prefer a dedicated non-superuser account, so a leaked token cannot administer Paperless |
   | AI provider | **Custom (OpenAI-compatible)** |
   | Base URL | `https://openrouter.ai/api/v1` |
   | API Key | OpenRouter key (`sk-or-v1-...`) |
   | Model | `google/gemini-2.5-flash` |
   | Enable | **Title, Tags, Correspondents, Document Type** |
   | `tokenLimit` (input cap) | **128000** — whole doc always seen; it's a ceiling, not a fixed spend, and cost stays trivial at this volume. Lower to ~16000–32000 only to bound cost on rare giant docs. Must stay under the model's context window. |
   | `responseTokens` (output cap) | **1000** — metadata output is only ~100–300 tokens; this is safe headroom. Don't go below ~500 or long responses get truncated into invalid output. |

   System prompt (yields `Type — Correspondent — Subject` titles):
   > You are a document classifier. Return a concise, filesystem-safe title in the form `Type — Correspondent — Subject` (e.g. `Invoice — PG&E — November 2025`). Do not include a date in the title. Also extract tags, the correspondent, the document type, and the document's own printed date.

3. **Backfill existing docs:** click **Scan now** in the UI (or `POST /api/scan/now` with the app's API key). It processes every not-yet-seen document, which also renames + re-dates existing files on disk via `PAPERLESS_FILENAME_FORMAT`. Watch token usage on the dashboard.
4. To re-run after tuning the prompt, use the app's reset (`POST /api/reset-all-documents`) then scan again.

#### Cost (OpenRouter, prepaid credit)

Assumes ~3,000 input + ~200 output tokens per document. At **~200 docs/month**:

| Model | ~Monthly | Notes |
|---|---|---|
| `google/gemini-2.5-flash` | **~$0.30** | default; $75 credit effectively never runs out |
| `anthropic/claude-sonnet-4.6` | ~$2.60 | upgrade; still ~2.5 years on $75 |

One-time backfill of the existing library is separate: roughly (per-doc cost) × (docs already in Paperless) — e.g. 2,000 docs ≈ ~$3 on Flash, ~$25 on Sonnet.

#### RAG chat (conversational Q&A over your documents)

Enabled via `RAG_SERVICE_ENABLED=true` + `RAG_SERVICE_URL=http://localhost:8000` on the `paperless-ai` service. A Python sidecar bundled in the image (port 8000, internal only — not published) indexes your documents; the **Chat** tab in the paperless-ai UI then answers natural-language questions, using the configured AI provider (Gemini via OpenRouter) for the answers.

- **First start builds a full document index** — the chat has no context until indexing finishes. Watch the container logs; give it time proportional to library size.
- **Resource cost:** the sidecar adds CPU/RAM (embedding + a local vector index) and downloads an embedding model on first run. Monitor container memory via cAdvisor/Grafana; this is the main reason it was off by default.
- **Query cost:** each question is one LLM call to your provider — pennies on Gemini Flash.
- If the index fails to build, check the logs for embedding errors (`docker logs paperless-ai`); the retrieval step is the part most sensitive to provider/model availability.

#### Second Paperless user (`paperless-ai-2`)

A second Paperless user on the **same** `paperless-webserver` gets their own classifier via the `paperless-ai-2` service — its own wizard at `http://NAS_IP:38428` (`PAPERLESS_AI_2_HOST_PORT`), own `/app/data` volume, own token/prompt. Setup mirrors the first instance (`mkdir -p ${CONFIG_ROOT}/paperless-ai-2`, redeploy, run the wizard with that user's Paperless API token; the `Expiry Date` custom field is global, so it already exists).

**Critical — token scope prevents double-classification.** paperless-ai processes every document its token can *see*, and the two instances track processed docs in separate SQLite DBs (so the AI-processed tag does not stop cross-instance overlap). For clean separation each instance must use a **non-superuser** Paperless account scoped to that user's own documents:

- Each user's documents must be **owned by** that user (assign ownership on consume via a Paperless workflow, or by using per-user consume folders).
- Each `paperless-ai` uses that user's **non-superuser** API token. A superuser token sees everything, so both instances would classify the same documents.
- If the first instance currently uses a superuser token, switch it to a scoped account too, or the two will overlap.

RAG is left off on `paperless-ai-2` by default to avoid running two document indexers (double memory) on the NAS; enable it the same way as the first instance if wanted.

---

## Quick start

### Step 0 — Paths

This guide assumes:
- Compose project folder: `/volume1/docker/mediaserver`
- Config root: `/volume1/media/config`
- Media root: `/volume1/media`
- Documents root: `/volume1/media/documents`
- Paperless intake path: defaults to `/volume1/media/documents/consume` (or override with `PAPERLESS_INTAKE_PATH`, for example `/volume1/paperless/consume`)

If you're updating the existing NAS deployment, make sure you're on the deployed branch first:

```bash
cd /volume1/docker/mediaserver
git checkout master
git pull github master
```

### Step 1 — Create folders

```bash
mkdir -p /volume1/docker/mediaserver
mkdir -p /volume1/media/{downloads,downloads/incomplete,movies,tv,photos}
mkdir -p /volume1/media/documents/{media,consume,export,backups}
# If you want scanner intake on a separate shared folder instead:
# mkdir -p /volume1/media/documents/{media,export,backups}
# mkdir -p /volume1/paperless/consume
mkdir -p /volume1/media/config/{gluetun,qbittorrent,sabnzbd,prowlarr,sonarr,radarr,bazarr,jellyfin,jellyseerr,plex,vaultwarden,portainer,recyclarr,prometheus,gitea}
mkdir -p /volume1/media/config/immich/{postgres,redis,model-cache}
mkdir -p /volume1/media/config/paperless/{data,postgres,redis}
mkdir -p /volume1/media/config/paperless-ai
mkdir -p /volume1/media/config/paperless-ai-2   # second Paperless user's AI classifier
```

### Step 2 — Permissions

```bash
# Find your UID/GID
id

# Apply ownership (adjust UID:GID if yours differ from 1000:100)
chown -R 1000:100 /volume1/media
```

### Step 3 — Environment

```bash
cp example.env .env
nano .env
# Fill in all values — VPN creds, API keys, passwords
```

Generate secure passwords:
```bash
openssl rand -base64 32                                    # Immich + Paperless DB/Redis passwords
openssl rand -base64 50                                    # PAPERLESS_SECRET_KEY
docker run --rm -it vaultwarden/server /vaultwarden hash   # Vaultwarden admin token
```

### Step 4 — Deploy

```bash
cd /volume1/docker/mediaserver
make up
make ps
```

### Step 5 — Sync configs

```bash
make sync-configs
```

This copies `prometheus.yml` and `recyclarr.yml` to the right places under `CONFIG_ROOT` and restarts the services.

---

## First-run configuration

### qBittorrent — Set a permanent password!

⚠️ qBit generates a random temp password on every restart until you set one through the WebUI.

```bash
docker logs qbittorrent 2>&1 | grep "temporary password"
```

Log in at `http://NAS_IP:8888` → **Tools → Options → Web UI** → set username/password → **Save**.

### SABnzbd — Internal port

SABnzbd listens on internal port **8080**. Since it uses `network_mode: service:gluetun`, its UI port is published via gluetun's ports section.

### Prowlarr — What it syncs

Prowlarr syncs **indexers only** to Sonarr/Radarr. You must add download clients (qBit + SABnzbd) in Sonarr/Radarr manually.

### Prowlarr — Indexers behind Cloudflare's browser check

When an indexer fails with "Cloudflare protection detected", route it through `byparr`: in Prowlarr → Settings → Indexers, add an indexer proxy of type **FlareSolverr** with host `http://localhost:8191` and a tag, then put the same tag on each affected indexer and test it. `localhost` works because both containers share gluetun's network namespace; the port is not published anywhere else. Byparr raises the odds of getting through and promises nothing: an indexer can still refuse the VPN's address.

⚠️ Byparr runs a real browser on whatever those indexers serve, inside the namespace the download apps share. The browser refuses a page's background requests to loopback and private addresses, but a page can still send it there with a plain link or an auto-submitted form (it cannot read the answer). Before tagging any indexer, make sure every app behind gluetun asks for its login from local addresses as well: Authentication **Enabled** rather than "Disabled for Local Addresses" in Prowlarr, Sonarr and Radarr, "Bypass authentication for clients on localhost" off and CSRF protection on in qBittorrent, the API key required in SABnzbd, a login in Bazarr. Tag only the indexers that need the solver.

### Download client priority

In Sonarr/Radarr → Settings → Download Clients:
- **SABnzbd:** Priority **1** (preferred — faster, no seeding)
- **qBittorrent:** Priority **50** (fallback)

### Seerr

Point at Docker host gateway for Sonarr/Radarr URLs:
- Radarr: `http://172.17.0.1:7878`
- Sonarr: `http://172.17.0.1:8989`

This stack keeps the Docker service/container name and config path as `jellyseerr` so existing Cloudflare tunnel routes, monitoring, and automation shortcuts continue to work while the image runs Seerr.

Before the first Seerr start after migrating from Jellyseerr, run the migration/update target:

```bash
make update-seerr
```

Disable "Tag Requests" in Seerr's Radarr settings if requests aren't arriving.

### Bazarr

Bazarr is exposed on LAN at `http://NAS_IP:6767` by default (or whatever you set for `BAZARR_PORT` in `.env`).

Bootstrap it with:

```bash
make setup-bazarr
```

That target will:
- start `gluetun`, `sonarr`, `radarr`, and `bazarr`
- wire Bazarr to Sonarr/Radarr using the live API keys from their config files
- create or update a default `English + Spanish` language profile
- make that profile the default for new series and movies
- enable `embeddedsubtitles` and `podnapisi` by default as a no-credential baseline
- turn on Bazarr's form login when `BAZARR_AUTH_USERNAME` and `BAZARR_AUTH_PASSWORD` are set in `.env`

⚠️ Bazarr ships with **no login**, and without one its web page hands the API key to any visitor. Its settings include a custom post-processing command, so an open Bazarr is command execution for anyone on the LAN. Set the two variables before running the target; it warns if login is still off.

For better coverage, especially if you want more English + Spanish results, also add **OpenSubtitles.com**. You can either:
- enter it manually in the Bazarr UI, or
- set `BAZARR_OPENSUBTITLESCOM_USERNAME` and `BAZARR_OPENSUBTITLESCOM_PASSWORD` in `.env` before `make setup-bazarr`

Recommended provider stack for this setup:
- `embeddedsubtitles` for subtitles already bundled inside files
- `podnapisi` as a free no-login provider
- `opensubtitlescom` for broader coverage once you add an account

Important: Bazarr manages **subtitles only**. It does **not** download or swap audio tracks/dubs. It can use detected audio-language metadata to influence subtitle rules, but it does not change the audio stream itself.

### Vaultwarden

Accessible via Cloudflare tunnel at your configured domain. Use `http://vaultwarden:7777` as the tunnel target (HTTP, not HTTPS — TLS terminates at Cloudflare edge).

1. Set `VAULTWARDEN_SIGNUPS_ALLOWED=true` → create your account → set to `false` → redeploy
2. Enable 2FA in vault settings
3. Keep `VAULTWARDEN_ADMIN_TOKEN=` empty so the `/admin` panel is off. If you need it for a moment, set an Argon2id hash, do the work, then empty it again and redeploy — otherwise the panel's login page is on the internet
4. Verify from outside: `https://vault.yourdomain.com/admin` must say the admin panel is disabled

Vaultwarden is kept current by Watchtower.

### Immich

Accessible via Cloudflare tunnel and on LAN at `http://NAS_IP:2283`.

**External libraries:** Configure up to 5 via `IMMICH_EXTERNAL_1` through `IMMICH_EXTERNAL_5` in `.env`. Unset variables default to `/dev/null`. After adding, scan via **Administration → External Libraries** in Immich.

**ML container:** Has explicit DNS (`8.8.8.8`, `1.1.1.1`) configured to download models from huggingface.co on first run.

**Database image:** Immich Postgres uses the Immich-maintained `ghcr.io/immich-app/postgres` image with VectorChord/pgvector extensions. Keep the existing `${CONFIG_ROOT}/immich/postgres` volume mounted; do not recreate it during upgrades.

**Updates:** The server and machine-learning containers both track `v4` (v4.0.1 when this channel was selected). Watchtower can pick up point releases within that major version without automatically crossing into v5. For a major update, read the [Immich upgrade guide](https://docs.immich.app/install/upgrading/), verify a current database and media backup and update both tags together in `docker-compose.yaml`. The existing PostgreSQL 14 / VectorChord 0.4.3 image meets the v4 minimum; PostgreSQL 19 is a separate migration, not a simple tag replacement. See the [v4 migration guide](https://immich.app/blog/v4-migration). The server's `/cache` is persisted separately from the ML model cache. v4 may download new ML models on first use.

**Mobile app:** Use your tunnel URL as server, or `http://NAS_IP:2283` for faster LAN uploads.

### Paperless-ngx

Accessible via Cloudflare tunnel at your configured domain. Use `http://paperless-webserver:8000` as the tunnel target (HTTP, not HTTPS — TLS terminates at Cloudflare edge).

Recommended first-run flow:
1. Fill in the Paperless env vars in `.env`
2. Run:
   ```bash
   make setup-paperless
   ```
3. Add a public hostname in Cloudflare Tunnel pointing to `http://paperless-webserver:8000`
4. Create your admin account:
   ```bash
   make paperless-superuser
   ```
5. In Paperless, create a separate login for each additional user instead of sharing credentials
6. Check health or logs if needed:
   ```bash
   make paperless-status
   make paperless-health
   make paperless-logs
   ```
7. If web uploads ever hit ownership weirdness, run:
   ```bash
   make paperless-reset-perms
   ```
8. Create manual backups any time with:
   ```bash
   make paperless-backup
   ```
9. Test mobile upload from your phone over the tunnel URL before adding any extra Cloudflare Access rules

If existing uploads still are not searchable after changing OCR settings, reprocess them from the Paperless UI after the stack restart. The current document actions use the active OCR settings, so changing the mode first matters.

**Mobile capture while away from home:** the simplest first version is using the Paperless web UI over the tunnel URL and uploading scans/photos there. Once that works, you can optionally add mail ingestion or a phone-friendly app flow.

### Recyclarr

Portainer deploys `docker-compose.yaml` alone. When Recyclarr starts, it reads the
API key from Radarr's read-only `config.xml` and syncs movies through Gluetun.
The daily job uses that same embedded movie policy, then runs the existing
Sonarr configuration from `/config` (WEB-1080p). This keeps the previous
on-disk Radarr template from undoing the change.

The movie policy keeps the names `Any` and `HD Bluray + WEB` to preserve
existing movie, list and Seerr assignments. Both use the UHD guide with
Blu-ray and WEB at 2160p above their 1080p fallbacks. Upgrades target
`Bluray-2160p`. Other profiles and monitoring flags are left alone. A profile
sync does not start a library search.

Keep the embedded profile and `recyclarr.yml` aligned. Run
`python3 tests/recyclarr/unit_test.py` to check them. For local Compose
setups, `make recyclarr-preview` renders the template and previews both
services without starting the scheduler. `make setup-recyclarr` applies both
and starts the scheduler. The Portainer movie sync needs neither command.

---

## Observability

### Dozzle — Container logs
`http://NAS_IP:9999` — real-time log viewer for all containers. It has no login by default and container logs often contain secrets; enable Dozzle's own auth (`DOZZLE_AUTH_PROVIDER`) or keep the port off any network you do not fully trust.

### Prometheus — Metrics
`http://NAS_IP:9090` — scrapes cAdvisor (container metrics), node-exporter (host metrics), and itself. Additional compose projects can be added as scrape targets (see below).

- Config: `prometheus.yml` in repo → synced to `CONFIG_ROOT/prometheus/` via `make sync-prometheus`
- Retention: 30 days or 5 GB (whichever is hit first)
- ⚠️ Prometheus runs as user `nobody` — config file must be world-readable (`chmod 644`)

### Grafana — Dashboards and Alerts
`http://NAS_IP:3333` — the Prometheus datasource, the "VeryNAS Media Server" dashboard (container resources, host metrics, disk usage, NVMe temperature, each with its safe window drawn in) and the alert rules are provisioned automatically.

They all live inline in the `grafana` service in `docker-compose.yaml`, because that file is all Portainer deploys: a mount relative to the repo would be an empty folder on the host. To change one, edit it there (write every `$` as `$$`), run the checks, and merge; the redeploy recreates Grafana with the new files.

```bash
python3 tests/grafana/unit_test.py   # the embedded files are well-formed
tests/grafana/run.sh                 # a real Grafana provisions them and delivers a real alert (needs only Docker, about 10 minutes)
```

**Alerts** (folder "NAS alerts" in Grafana):

| Alert | Fires when |
|-------|-----------|
| RAID array degraded | an array has fewer working disks than it needs, or has stopped, for 5 minutes |
| Data volume missing | a data volume that was mounted a day ago is not mounted now (clears by itself after a day) |
| Disk almost full | a data volume or the NAS's system disk has under 10% free, for 15 minutes |
| SSD too hot | an NVMe drive stays above 80 °C for 10 minutes |
| Memory almost used up | under 10% of memory is available for 15 minutes |
| Container unhealthy | any container's own health check fails for 10 minutes |
| Monitoring target down | Prometheus cannot read one of its targets for 5 minutes |
| Container metrics missing | cAdvisor reports no containers for 15 minutes |

A query that cannot run at all (Prometheus down) is reported as an alert too. To be told about them, set `GRAFANA_ALERT_WEBHOOK_URL` in the stack's variables to a Slack or Discord webhook address (or any http(s) address that takes Grafana's webhook JSON) and redeploy; the kind is picked from the address. A firing alert is repeated once a day until it clears. With the variable empty the alerts only show inside Grafana, and emptying it again removes the contact point and the route.

The address is a secret. The compose file's script never prints it and the provisioning file only names the variable, but Grafana keeps the contact point in its database (a plain webhook address unencrypted) and its log can show the address when a send fails or the address is malformed, so treat Grafana's data folder and its log (Dozzle shows it) accordingly. A value that is not one http(s) address without spaces keeps Grafana from starting: the container restarts in a loop and its log names the variable.

Limits:
- The alerts run on the NAS, so they cannot report the NAS itself being off or cut off from the internet; that needs a check from outside.
- Hard-disk health (SMART) is not collected yet, and no rule covers a container that is stopped or restarting in a loop (only one whose health check fails).
- Notification policies made by hand in Grafana are reset at each start: the compose file is the source. A rule made by hand that names the `nas-alerts` contact point directly keeps Grafana from starting once the address is emptied; route by label instead.
- A rule removed from the compose file stays in Grafana, and Grafana does not let a provisioned rule be deleted in its pages. To remove one, take it out of the rules file and list it there once:

  ```yaml
  deleteRules:
    - orgId: 1
      uid: nas-ssd-hot
  ```

`GRAFANA_ADMIN_PASSWORD` only applies when Grafana first creates its database; `example.env` shows how to reset the password later.

### Cross-compose monitoring

To scrape metrics from containers in other compose projects, connect their network-parent container to the `monitoring` network:

```bash
docker network connect mediaserver_monitoring <container_name>
```

Then add a scrape job to `prometheus.yml` targeting that container.

---

## Config snapshots (`config-backup`)

`CONFIG_ROOT` holds every app's settings and databases. If it sits on a single disk with no redundancy, losing that disk loses all of it. `config-backup` copies the whole folder every night into dated snapshots on another disk while the apps keep running. Files unchanged since the previous night are hardlinked to the previous snapshot instead of copied again, so each extra snapshot costs only the space of what changed.

### Turning it on

Set `CONFIG_BACKUP_ROOT` in the stack environment (Portainer, or `.env`) to an **absolute** path of a **new, empty folder** on a **different disk** from `CONFIG_ROOT`, used for nothing else, for example `/path/to/config-snapshots`, and redeploy. Docker creates the folder if it is missing. The service makes it root-only (owner root, mode 0700). If the folder holds anything the service did not make, every run is refused, the container is unhealthy, and nothing at all is written there. So use a folder inside a disk, not the root of a disk or a share: system folders such as `lost+found`, or files a desktop file browser leaves behind, get it refused. Optionally set `CONFIG_BACKUP_TIME` (local `HH:MM`, default `05:30`).

- Left empty (the default), the container idles: it logs `DISABLED`, reports healthy and copies nothing. It is still a root container with read access to `CONFIG_ROOT` and no network, plus an empty named volume `config-backup`.
- A bare word such as `backups` makes Compose reject the whole stack. A relative path such as `./backups` would land inside the deploy's checkout, so the service refuses it and stays unhealthy with a `SETTINGS` line.
- The backup disk needs a Linux filesystem such as ext4 or btrfs, which keeps owners, modes and times. Each run checks its copy and fails if any of them got lost.
- Do not put `CONFIG_BACKUP_ROOT` inside the config folder (it is left out of the copy, with a log line; the config folder itself, or a folder above it, is refused), inside a folder another container mounts (that container could change the snapshots), or on a network share (owners, modes and hardlinks may not survive).
- After changing the stack environment, check the first log line. If the variable ever drops out of the environment, the container goes back to `DISABLED` and **healthy**, and nothing tells you.

### When it runs

A snapshot is due once `CONFIG_BACKUP_TIME` has passed and no snapshot has been taken since. The default 05:30 is after Watchtower's 04:00 updates and the usual nightly maintenance of the apps. After any start of the container (a redeploy restarts every app at once) a due snapshot waits 15 minutes. A run that fails before publishing its snapshot is tried again every hour until one succeeds; one that fails after publishing (while pruning, say) has its snapshot, so nothing runs again before the next scheduled time, and the log's "Next attempt at" says when. A run still going after 6 hours is stopped and counts as failed. A run cut short by a kill or by running out of memory counts as failed at the next start (an `INTERRUPTED` line), unless it had already published, in which case a `COMPLETED` line finishes its bookkeeping. A clean stop (a redeploy, `docker stop`) is not a failure: the next start just waits the 15 minutes. If the clock is ever set back behind the newest snapshot, nothing runs until it catches up; if instead that snapshot was named while the clock ran ahead, move its folder out of `snapshots/` (needs root).

### Where the versions live

```
/path/to/config-snapshots/          0700, root only
  snapshots/2026-12-03_053000/      one complete copy per night, named by its local start time
    .config-backup.json             what that run copied: counts per top-level folder, and what was unsettled, shrunk or left out
  state.json                        holds and alerts; losing it never loses a snapshot
  .partial/  .trash/                a run in progress, and trees being deleted
```

Each snapshot is a plain folder tree with every owner, group, mode, time and symlink of the original, and its hardlinks (with one exception under known limits), so a restore is a plain `cp -a`. Because the folder is root only, reading a snapshot needs root. Retention keeps the newest 7 snapshots plus the newest one of each of the last 4 ISO weeks. Only the rename of `.partial` to its dated name makes a snapshot exist, and a delete moves a tree to `.trash` first, so a container killed at any moment never leaves a half-made or half-deleted snapshot under a dated name.

**Shrink protection.** If a night's copy has lost more than half of the entries or bytes of the previous one, as a whole or in a top-level folder (counted from 50 entries, and from 10 MiB for its size, `SHRINK_MIN_BYTES`), the previous snapshot is held for 30 days, so retention cannot rotate the last good copy away. If the whole folder shrank, the container is also unhealthy for 7 days and the log names the snapshot with the last full copy. Both release on their own; a deliberate big clean-up costs a month of one extra snapshot and, for the whole folder, a week of unhealthy.

### What its health means

| State | Meaning |
|-------|---------|
| healthy, log says `ENABLED` | The newest snapshot is under 36 hours old and nothing below applies |
| healthy, log says `DISABLED` | `CONFIG_BACKUP_ROOT` is empty: **no backup is being taken** |
| unhealthy, with an `UNHEALTHY:` line | That line gives the cause and what to do: no snapshot for 36 hours; the last run failed (disk full, read-only, I/O error, verification, a backup folder that holds anything else); the backup folder is on the same filesystem as the config folder; a folder kept changing throughout the copy three nights in a row; the whole folder shrank; the clock is behind; or the previous run never finished (killed, or out of memory: raise `mem_limit` if it repeats) |
| unhealthy, last line `SETTINGS:` | A setting is invalid (for example a relative `CONFIG_BACKUP_ROOT`); the line says which and how to fix it |
| unhealthy, no `PUBLISHED:` or `FAILED:` line after the last `STARTED:`, and no `UNHEALTHY:` line | A run is stuck, usually in a disk operation that does not return. Check both disks, then restart the container; the run is tried again |
| exited | Docker could not mount `CONFIG_ROOT` (for example the disk or the folder a link points to is missing). **No backup is being taken**; treat it like unhealthy |

Nothing sends a notification; the state shows in Portainer and `docker ps`, the reason in the container's log (Dozzle).

### Copying databases while the apps run

Each file is copied only while it is not changing: the copy is checked against the file before and after reading it, and any file modified within 2 seconds of being read is read again. After a top-level folder is copied, it is walked again, with growing pauses, until a whole walk finds nothing changed. A folder that settles is copied as it was at one moment: what you would have if every app had been killed then. SQLite and Postgres recover from that state by replaying their logs, so the copy opens as a crashed database would.

A folder that never goes quiet (up to five walks) is kept anyway and named `UNSETTLED` in the log and the summary; its databases may need an earlier night's version. Three nights in a row of that for the same folder turns the container unhealthy until it settles once. Changes SQLite makes through its memory-mapped `-shm` file can be missed; that file is rebuilt when the database is opened. The kept versions, and the database dumps some apps make themselves (Immich dumps its database nightly), are the safety net.

### Known limits

- Between nights, a file whose size, modification time, mode, owner and group are all unchanged is linked to the previous copy without being read, so a change that keeps size and modification time is not picked up.
- If the backup disk is not mounted, Docker creates `CONFIG_BACKUP_ROOT` on whatever lies underneath, possibly the system disk. Runs stop when free space there drops under 2 GB (`MIN_FREE_MB`); the same-filesystem check only catches it when that is also where `CONFIG_ROOT` lives. The check proves a different filesystem, not a different physical disk: on btrfs, two subvolumes of one filesystem look like different filesystems to it.
- Fifos, sockets and device files are skipped (and counted), as are extended attributes and ACLs. Sparse files are copied in full.
- Folders nested more than 1000 levels deep make the run fail, with a log line naming the top-level folder they are in. The walk holds three open files per level, so a host whose open-file limit for containers is low fails sooner, with a `FAILED:` line that names the folder and says "Too many open files (EMFILE)".
- A file hardlinked between two different top-level folders that changes after the first of them was copied is stored as two files, each as it was when its folder was copied; a `SPLIT` line says so. The next quiet night joins them again.
- A run keeps about half a kilobyte of memory per entry in the config folder, so the 512 MB `mem_limit` covers about 750,000 entries.
- The snapshots are unencrypted and stay on the same machine; they do not replace an off-site backup.
- Disabled and exited both mean no protection, and neither notifies.

### Restoring

All of this needs root on the host. Never point an app at a snapshot folder itself: its files are shared with the other snapshots.

**One app**, for example after it corrupted its database:

```bash
# 1. Stop the app (and its database containers, if it has them).
# 2. Move its live folder aside. Never copy a snapshot over a live folder: an
#    old database next to a newer write-ahead log is how SQLite gets corrupted.
mv /path/to/config/sonarr /path/to/config/sonarr.broken
# 3. Copy the version you want back with cp -a, which keeps owners, modes,
#    times and links. Some NAS vendors ship an rsync that drops owners and
#    permissions; check yours before using it for this.
cp -a /path/to/config-snapshots/snapshots/2026-12-03_053000/sonarr /path/to/config/sonarr
# 4. Start the app. Delete sonarr.broken once it works.
```

**The whole folder**, when the disk under `CONFIG_ROOT` is gone: stop every stack that mounts the config folder (Portainer included, so this is done from a root shell), copy the newest snapshot to a fresh folder **outside** the backup folder, point `CONFIG_ROOT` (or the link it goes through) at the copy, and start the stacks again. A `CONFIG_ROOT` that points into the backup folder is refused.

```bash
cp -a /path/to/config-snapshots/snapshots/2026-12-03_053000 /path/to/new-config
rm /path/to/new-config/.config-backup.json
```

If that last step is forgotten, the next runs leave the file out and log that it can be deleted.

**Tests.** `tests/config-backup/unit_test.py` loads the script straight out of `docker-compose.yaml` and covers the schedule, the copy rules, publishing, retention, holds, state and health against real temporary folders. As an ordinary user it skips the cases that need root; its header shows how to run all of them as root in a container with the service's own flags. `tests/config-backup/run.sh` starts the service exactly as defined here, alone, against throwaway Docker volumes, and tries to break it: writers during the copy, kills at each step, a folder swapped for a symlink, a wiped or emptied config folder, a busy folder, a full disk, a stalled run, bad settings, a backup folder that is not its own. It judges every copy with its own manifests and checksums, needs only Docker, and takes about ten minutes.

---

## Watchtower

Checks for updates at 4 AM daily and updates **every container on the host**, including ones from other compose projects, with two exceptions:

- **Gluetun** carries `com.centurylinklabs.watchtower.enable=false`. Recreating it strands every container that shares its network namespace, so it is never updated unattended.
- **Containers named in `WATCHTOWER_DISABLE_CONTAINERS`** (comma-separated, set in the stack's environment, empty by default). Use it for locally built images, which Watchtower cannot pull and would otherwise complain about every night. Keeping the names in the environment keeps other projects' container names out of this repository.

Any other container can opt out by carrying the same `enable=false` label in its own compose file.

**How gluetun gets updated.** Either run `make update-gluetun` on the host, or let a stack redeploy do it:

- Portainer's automatic Git update re-pulls **every** image each time `master` changes, gluetun included, whatever the stack's own re-pull setting says. Compose then recreates gluetun and the services in this stack that share its network.
- A manual **Pull and redeploy** in Portainer recreates every container in the stack, changed or not, and updates the images too if **Re-pull image** is on.

After either one, containers from *other* compose projects that join gluetun with `network_mode: container:gluetun` are tied to a gluetun container that no longer exists and have no connectivity until they are recreated. Redeploy that project too, or set `GLUETUN_HEALER_RECREATE=1` to have [gluetun-healer](#automatic-recovery-after-a-gluetun-restart-gluetun-healer) do it.

The archived `containrrr/watchtower` image has been replaced with the maintained [Nicholas Fedor fork](https://github.com/nicholas-fedor/watchtower), pinned to `nickfedor/watchtower:1.26.0`. It negotiates the Docker API version automatically (upstream tests API v1.43 and later), rather than forcing the obsolete `DOCKER_API_VERSION=1.40` setting. The old Portainer environment variable is no longer used by this service. Review future Watchtower releases and bump its pinned tag in Git.

The existing 04:00 schedule, disable list, `enable=false` labels, explicit dependency labels, network dependencies, cleanup settings, notification URL and legacy notification type are retained. Rolling restarts, updates on startup/container start, per-container schedules, and automatic detection of Compose `depends_on` labels are disabled. This prevents the replacement from adding updates outside the established schedule or expanding the restart set simply because of Compose dependencies. Legacy notification types still work in v1 but are deprecated; prefer `WATCHTOWER_NOTIFICATION_URL` with a Shoutrrr URL.

After deployment, check the `watchtower` container logs in Portainer for successful Docker API negotiation, the next scheduled run, and a completed scan. Watchtower only checks the configured image tag; it cannot change a tag in Git or perform dependency migrations. The fork can recover from container create/start failures, but a successful Docker start does not guarantee the application or its data migrations are healthy. Automatic image updates can still cause app-level regressions.

Update gluetun manually:
```bash
make update-gluetun
```

---

## Verification

```bash
# VPN is working
docker exec qbittorrent curl ifconfig.me
# Should show a ProtonVPN IP, not your ISP

# All containers healthy
make ps

# Logs
make logs
```

---

## Gitea

Git server at `http://NAS_IP:41234`. Set `GITEA_DISABLE_REGISTRATION=true` after creating your admin account. Anonymous browsing is off (`REQUIRE_SIGNIN_VIEW=true`).

Gitea is attached to the `proxy-git` tunnel network and its `ROOT_URL` is `https://git.${DOMAIN}`. It is only LAN-only if no tunnel hostname points at it — if you do not want it public, delete that hostname and remove `proxy-git` from the service.

For this stack, the NAS deployment tracks GitHub `master`; Gitea is just the Git service running in the stack.

```bash
git remote add github https://github.com/pranavprem/mediaserver.git
git pull github master
```
