# Server Monitor

A small self-hosted dashboard that shows the live status of the **host** machine it runs on, even though the app itself runs inside a Docker container.

- CPU: total and per-core usage, frequency, load average, and per-socket usage on multi-socket hosts
- Memory: used, available, swap
- GPU: every NVIDIA (via `nvidia-smi`) and AMD (via `/sys`) card individually — VRAM, temperature, power, fan, clocks, and the compute processes running on each one
- Temperatures: every sensor the kernel exposes (CPU, NVMe, motherboard, GPU, and so on)
- Disks: usage, available space and capacity per mounted filesystem, plus total read/write speed
- Network: per-interface address, link state, speed, throughput, totals, errors and drops
- Docker: per-container CPU and memory for every running container, read from the host's cgroup files — the same numbers `docker stats` reports, with no Docker socket involved

The server works on machines with one or more NVIDIA GPUs, AMD GPUs, or no GPU at all — multi-GPU and multi-socket hosts are fully supported. The GPU section is hidden when no supported GPU is found.

On the single-server status view, cards can be moved and resized on a 12-column GridStack layout. Layouts are saved in the browser; GridStack.js 12.3.3 is bundled locally, so the view does not depend on a third-party CDN.

## How it works

```
Browser  --polls every 2 s-->  GET /api/stats  -->  FastAPI + psutil (container)
                                                      |-- /proc, /sys            (CPU, memory, sensors, AMD GPU)
                                                      |-- /hostfs (host / :ro)   (real disk list and usage,
                                                      |                           Docker container stats via
                                                      |                           the host's cgroup files)
                                                      |-- host network namespace (NIC counters)
                                                      '-- nvidia-smi             (NVIDIA GPU, optional)
```

All page and API access is gated behind a password login (`MONITOR_PASSWORD`). Unauthenticated requests are redirected to a login screen; the API answers `401` until the browser holds a valid session cookie. Clients that cannot do the password login (scripts, other app instances calling the API from JavaScript, the aggregator dashboard polling other servers) can authenticate with an optional `API_KEY` instead — see [API](#api).

A background thread samples the host every `INTERVAL` seconds (default 2) and keeps the latest result in memory. Network and disk speeds are calculated from the difference between two samples; container CPU usage works the same way, from the difference between two reads of each container's cgroup CPU counter. Nothing is written to disk and there is no database.

To see the host instead of the container, `docker-compose.yml` uses:

| Setting | Why |
|---|---|
| `network_mode: host` | Reads the host's network interfaces and counters. The UI is served directly on the host's port. |
| `pid: host` | Gives a host-wide view of CPU and processes. |
| `cap_add: SYS_PTRACE` | Lets the app read the host's `/proc/1/mounts` to list the real disks. |
| `/:/hostfs:ro,rslave` | Mounts the host filesystem read-only so disk usage reflects the host, not Docker's overlay. |

## Requirements

- Linux host with Docker and Docker Compose v2
- NVIDIA GPU only: [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/) installed on the host
- AMD GPU: the `amdgpu` kernel driver (the default on modern Linux). No ROCm needed.

## Quick start

Set a password first (minimum 8 characters). The app **refuses to start** without one, so it can never be exposed unauthenticated by accident. Put it in a `.env` file next to the compose file, or export it in your shell:

```bash
cp .env.example .env
# then edit .env and set MONITOR_PASSWORD to something long and unique
```

`.env` is git-ignored, so your real password never lands in the repo.

### Server with no GPU, or with an AMD GPU

```bash
docker compose up -d --build
```

### Server with an NVIDIA GPU

```bash
docker compose -f docker-compose.nvidia.yml up -d --build
```

Use one file or the other, not both. Then open `http://<server-ip>:8787` and sign in with the password from `MONITOR_PASSWORD`.

To stop it: `docker compose down` (add `-f docker-compose.nvidia.yml` if you used that file).

## Configuration

Set these as environment variables (a `.env` file next to the compose file, or Coolify's Environment Variables tab).

| Variable | Default | Description |
|---|---|---|
| `MONITOR_PASSWORD` | — (required) | Password for the login screen. Minimum 8 characters; the app refuses to start if it is missing or too short. Keep it out of Git — use a `.env` file or your platform's environment variables. |
| `MONITOR_PORT` | `8787` | Port the dashboard listens on. Because the container uses host networking, this must be free on the host. |
| `INTERVAL` | `2` | Seconds between samples. The browser polls every 2 seconds regardless. |
| `HOST_ROOT` | `/hostfs` | Where the host filesystem is mounted inside the container. Change only if you change the volume. |
| `DRM_PATH` | `/sys/class/drm` | Where AMD GPUs are read from. Mainly useful for testing. |
| `DOCKER_ROOT` | `/var/lib/docker` | Where the host's Docker metadata (container names) lives, on the host filesystem. Only change it if your Docker daemon uses a non-default data root; container stats are always read from the host's cgroup files under `/sys/fs/cgroup`. |
| `DASHBOARD_ORIGIN` | `*` | CORS: which origins may call the API from JavaScript. A comma-separated list of exact origins (e.g., `http://100.97.13.76:8787,http://100.97.13.76:3000`) or `*` for any origin. Set it to your dashboard/app origins in production. |
| `API_KEY` | — (optional) | API access key for `GET /api/stats` (min 8 chars). When set, clients without a login session must send it as `Authorization: Bearer <key>` or `X-API-Key: <key>`. Used by the aggregator dashboard and external apps. The app refuses to start if it is set but shorter than 8 characters. Leave empty to disable. |

## Deploying on Coolify

1. Create a new resource of type **Docker Compose** from your Git repository.
2. Set **Docker Compose Location** to `/docker-compose.yml`, or `/docker-compose.nvidia.yml` on NVIDIA servers.
3. Add `MONITOR_PASSWORD` under Environment Variables (required, minimum 8 characters), `API_KEY` if other apps or the aggregator dashboard should access the API (optional, minimum 8 characters), and `MONITOR_PORT` if 8787 is taken.
4. Deploy, then open `http://<server-ip>:<MONITOR_PORT>` and sign in.

Notes:
- Host networking bypasses Coolify's proxy, so a domain set in the Coolify UI will not route to this app. Use the IP and port, or add your own Traefik/Caddy route to `host-ip:port`.
- Coolify may rewrite or ignore `pid: host` or `cap_add`. If the disk list is empty or the container fails to start, check the deployment log.
- Docker Swarm does not support `pid: host` or `network_mode: host`, so run this with plain Docker Compose, not as a Swarm service.

## API

`GET /api/stats` returns the latest sample as JSON. It returns `{"ready": false}` for the first couple of seconds after start. Useful keys: `hostname`, `uptime`, `cpu`, `mem`, `gpus`, `temps`, `disks`, `disk_io`, `net`, `docker`. You can use it for your own scripts or alerting. `gpus` holds one entry per GPU, each with its own `procs` list (NVIDIA compute apps mapped by GPU UUID; empty for AMD GPUs). `cpu.sockets` groups per-core usage by physical socket and is non-empty only on multi-socket hosts.

`docker` is present whenever the host has Docker installed (`available: true/false`). When available, `containers` lists every running container with `id`, `name`, `cpu_pct` (share of one CPU core, like `docker stats` — `null` on the first sample after start, and it can exceed 100), `mem_used` (excluding reclaimable page cache) and `mem_limit` (`null` when the container has no memory limit), plus `cpu_pct` and `mem_used` totals across all containers. Container stats come from the host's cgroup files, so they work with cgroup v1 and v2 and with both the systemd and cgroupfs cgroup drivers — no Docker socket or CLI is involved.

### Authentication

When `MONITOR_PASSWORD` is set, the API accepts either of these:

1. **Session cookie** (browser login): send `POST /login` with a form body `password=<password>` first (it sets the `sm_session` cookie), then call `/api/stats` with that cookie.
2. **API key** (for apps and scripts that can't do the login): when `API_KEY` is set, send it as a header — `Authorization: Bearer <key>` or `X-API-Key: <key>`:

   ```bash
   curl -H "Authorization: Bearer $API_KEY" http://server:8787/api/stats
   ```

   ```js
   // From any other app, CORS permitting (see DASHBOARD_ORIGIN)
   const res = await fetch('http://server:8787/api/stats', {
     headers: { Authorization: `Bearer ${apiKey}` }
   });
   ```

Without either you get `401 {"detail": "Not authenticated"}`. The API key is never accepted in the URL — headers only, so it doesn't leak into logs or browser history.

## Project structure

```
server-monitor/
├── docker-compose.yml          # no GPU or AMD GPU
├── docker-compose.nvidia.yml   # NVIDIA GPU
├── Dockerfile
├── app/
│   ├── main.py                 # FastAPI backend and host sampling
│   └── static/                 # dashboard files
│       ├── index.html          # single-server status view
│       ├── dashboard.html      # multi-server aggregator dashboard
│       └── vendor/             # locally bundled GridStack.js and MIT license
```

## Security

- **Password login.** The app is protected by a password set with `MONITOR_PASSWORD` (minimum 8 characters). Unauthenticated visitors are redirected to a login screen, and `GET /api/stats` returns `401` until they sign in. Signing in sets a 7-day session cookie (HttpOnly, SameSite=Lax); the session secret is random per process, so restarting the container signs everyone out. Login is rate-limited to 20 attempts per 15 minutes per IP.
  - The password is compared in constant time and never logged.
  - The app **fails closed**: if `MONITOR_PASSWORD` is missing or shorter than 8 characters, it exits instead of starting unprotected. (Unset it deliberately only if you want to run without a login screen — not recommended.)
  - This is a single shared password, not user accounts. Anyone with it sees everything. Rotate it by changing the env var and restarting.
- **Still keep it off the public internet.** The dashboard exposes hardware details, IP addresses, mount points and (on NVIDIA) GPU process names. The password protects access, but a strong password plus a private network (Tailscale, LAN, firewall, or a reverse proxy with TLS) is the right setup. Note the app serves plain HTTP, so passwords and session cookies are not encrypted in transit — put it behind TLS if it must cross a network you don't control.
- **Aggregator dashboard:** the multi-server dashboard fetches each server's `/api/stats` from the browser. When you add a server you can enter its API key (the `API_KEY` env var on that server); the dashboard then authenticates with an `Authorization: Bearer <key>` header, which works cross-origin even when the server requires a key. Without a key it falls back to the session cookie (`credentials: 'include'`), so a server signed into in the same browser works automatically. A server with a different password shows "Password required" until you open it in a tab and sign in there (cookies are per-origin).
- **API keys live in the browser:** keys entered in the Add Server popup are stored in the browser's localStorage and are included in the file downloaded via **Export** — treat an exported settings file as a secret.
- The container runs as root with the host filesystem mounted read-only, the host PID namespace, the host network, and `SYS_PTRACE`. This access is what makes host monitoring possible, but it is broad. Do not expose the container to the internet, and do not add other services to it.
- The app only reads data. It does not write to the host filesystem or run commands from user input.
- **Docker container stats add no new access.** Per-container CPU and memory are read from the host's cgroup files (`/sys/fs/cgroup`) and container names from Docker's metadata files, both through the same read-only `/:/hostfs:ro` mount the monitor already uses. The Docker socket (`/var/run/docker.sock`) is deliberately **not** mounted — it would grant root-equivalent control of the host — and no Docker CLI is installed in the container.
- **CORS Configuration:** The backend allows cross-origin requests from the dashboard. In production, set `DASHBOARD_ORIGIN` to your dashboard's exact origin (e.g., `http://100.97.13.76:8787`) instead of the wildcard `*`. This prevents unauthorized servers from accessing your monitoring data.

## Troubleshooting

| Problem | Likely cause and fix |
|---|---|
| Container exits immediately with `MONITOR_PASSWORD must be at least 8 characters` | Set `MONITOR_PASSWORD` in a `.env` file next to the compose file, or in your platform's environment variables. |
| `required variable MONITOR_PASSWORD is missing a value` from `docker compose config`/`up` | Same as above: the compose file requires `MONITOR_PASSWORD` to be set. |
| Login screen loops back to itself | Cookies are blocked for the site, or you are mixing HTTP/HTTPS. Try a private window or check browser cookie settings. |
| Aggregator card shows "Password required" | That server has a different password. Open it in a new tab (`http://<ip>:<port>`), sign in there, then reload the dashboard. Or add its `API_KEY` instead — see the API section. |
| Aggregator card shows "Invalid API key" | The key entered for that server doesn't match its `API_KEY` env var. Remove the card (×) and add the server again with the correct key. |
| Port already in use | Another service has the port. Check with `ss -tlnp \| grep <port>` and change `MONITOR_PORT`. |
| `could not select device driver "nvidia"` | You used the NVIDIA file on a server without nvidia-container-toolkit, or without an NVIDIA GPU. Use `docker-compose.yml` or install the toolkit. |
| GPU section missing on an NVIDIA server | You are using `docker-compose.yml` instead of `docker-compose.nvidia.yml`, or `nvidia-smi` fails on the host. |
| GPU section missing on an AMD server | The card is not using `amdgpu`, or `/sys/class/drm/card*/device/mem_info_vram_total` does not exist on the host. |
| Few or no temperatures | The kernel is not exposing sensors. On the host, run `sudo sensors-detect` (lm-sensors) and load the suggested modules. |
| Disk list empty or shows container disks | `pid: host`, `cap_add: SYS_PTRACE` or the `/hostfs` mount was removed or ignored by your platform. |
| Docker card missing on a server that runs Docker | The `/:/hostfs:ro` mount was removed or ignored, the host's cgroup tree isn't reachable under `/hostfs/sys/fs/cgroup`, or Docker uses a non-default data root (set `DOCKER_ROOT`). Note: only Docker-managed containers are listed — containerd/Kubernetes workloads are not. |
| Wrong network numbers | `network_mode: host` is not applied, so you are seeing the container's own network. |

## Limitations

- Linux only.
- AMD support covers the `amdgpu` driver. Intel GPUs are not supported.
- On AMD integrated graphics (APUs), VRAM is a small reserved slice of system RAM and does not reflect total graphics memory.
- AMD GPUs expose no process list, so their `procs` is always empty.
- Docker stats cover containers managed by the Docker daemon (cgroup v1 and v2, systemd and cgroupfs drivers). Containers run directly by containerd or Kubernetes are not listed, and a Docker daemon with a custom `cgroup-parent` outside the usual slices may be missed.
- Available sensors, labels and limits depend on the hardware and kernel drivers.
- There is no history, alerting or persistence. Graphs show roughly the last two minutes in the open browser tab.

## Disclaimer

This software is provided **"as is"**, without warranty of any kind, express or implied. Use it at your own risk. The authors are not liable for any damage, data loss, downtime or security incident arising from its use.

- Readings come from the operating system and hardware drivers and may be inaccurate, delayed or missing. Do not rely on this dashboard for safety-critical decisions, thermal protection, or as your only monitoring.
- The default configuration grants the container broad read access to the host. Review it against your own security requirements before deploying, especially on shared or production servers.
- It has not been tested on every hardware or distribution combination.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
