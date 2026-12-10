import glob, hashlib, hmac, json, os, re, secrets, shlex, shutil, subprocess, threading, time
from urllib.parse import parse_qs

import psutil
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

HOST = os.environ.get("HOST_ROOT", "/hostfs")
INTERVAL = float(os.environ.get("INTERVAL", "2"))
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "vfat", "exfat", "ntfs", "ntfs3",
            "f2fs", "fuseblk", "nfs", "nfs4", "cifs"}
SKIP_NIC = ("veth", "br-", "docker", "lo")
DRM = os.environ.get("DRM_PATH", "/sys/class/drm")
# Host cgroup tree and Docker metadata, both reached through the read-only /hostfs
# mount - no Docker socket, CLI or extra privileges are involved.
CGROUPS = f"{HOST}/sys/fs/cgroup"
DOCKER_ROOT = os.environ.get("DOCKER_ROOT", "/var/lib/docker")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

# ---- Password protection ----
# The password is read from the MONITOR_PASSWORD environment variable (set it in
# docker-compose.yml / the platform's environment settings). If it is missing or
# shorter than 8 characters, the app refuses to start so it can never be exposed
# unauthenticated by accident.
PASSWORD = os.environ.get("MONITOR_PASSWORD", "")
AUTH_ENABLED = bool(PASSWORD)
AUTH_MIN_LEN = 8
if AUTH_ENABLED and len(PASSWORD) < AUTH_MIN_LEN:
    raise SystemExit(
        f"MONITOR_PASSWORD must be at least {AUTH_MIN_LEN} characters. "
        "Set it in docker-compose.yml or the platform's environment variables, or "
        "unset it to run without a login screen (not recommended).")

# ---- API key (optional) ----
# Access key for GET /api/stats aimed at clients that cannot do the password
# login: the aggregator dashboard, other app instances calling the API from
# JavaScript, scripts, etc. If set, such clients must send it as
# "Authorization: Bearer <key>" or "X-API-Key: <key>". Clients holding a valid
# session cookie are unaffected. Leave unset/empty to disable key auth.
API_KEY = os.environ.get("API_KEY", "")
API_KEY_MIN_LEN = 8
if API_KEY and len(API_KEY) < API_KEY_MIN_LEN:
    raise SystemExit(
        f"API_KEY must be at least {API_KEY_MIN_LEN} characters when set. "
        "Use a longer key in docker-compose.yml / .env, or unset API_KEY to "
        "disable API key authentication.")

# Cookie session: the cookie value is HMAC(secret, expiry); the secret is random
# per process, so sessions die on restart. Sessions last 7 days.
COOKIE_NAME = "sm_session"
SESSION_TTL = 7 * 24 * 3600
_SESSION_SECRET = secrets.token_hex(32)
_PASSWORD_DIGEST = hashlib.sha256(PASSWORD.encode()).digest()


def session_cookie_value():
    exp = int(time.time()) + SESSION_TTL
    sig = hmac.new(_SESSION_SECRET.encode(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def session_valid(request):
    cookie = request.cookies.get(COOKIE_NAME, "")
    exp, _, sig = cookie.partition(".")
    if not exp.isdigit():
        return False
    expected = hmac.new(_SESSION_SECRET.encode(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected) and int(exp) > time.time()


# Login rate limiting: at most 20 attempts per 15 minutes per client IP.
_login_attempts = {}
_login_lock = threading.Lock()


def login_allowed(ip):
    now = time.time()
    with _login_lock:
        hits = [t for t in _login_attempts.get(ip, []) if now - t < 900]
        _login_attempts[ip] = hits
        if len(hits) >= 20:
            return False
        hits.append(now)
        return True


app = FastAPI()

# CORS middleware - which origins may call the API from JavaScript. Comma-separated
# list of exact origins, or "*" for any origin (default; no credentials allowed then).
_allowed_origins = [o.strip() for o in os.environ.get("DASHBOARD_ORIGIN", "*").split(",") if o.strip()]
_cors_wildcard = "*" in _allowed_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=not _cors_wildcard,
    allow_methods=["*"],
    allow_headers=["*"],
)
state = {"ready": False}


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def cpu_model():
    for line in (read(f"{HOST}/proc/cpuinfo") or read("/proc/cpuinfo")).splitlines():
        if line.startswith("model name"):
            return line.split(":", 1)[1].strip()
    return "CPU"


def cpu_socket_map():
    """Socket (physical package) id per logical CPU, in /proc/stat CPU order.

    Returns [] when 'physical id' is missing or unusable (ARM, some VMs), so the
    per-socket view is skipped rather than guessed.
    """
    text = read(f"{HOST}/proc/cpuinfo") or read("/proc/cpuinfo")
    ids, n = [], -1
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("processor"):
            parts = line.split(":", 1)
            if len(parts) == 2 and parts[1].strip().isdigit():
                n = int(parts[1].strip())
                while len(ids) <= n:
                    ids.append(0)
        elif n >= 0 and line.startswith("physical id"):
            parts = line.split(":", 1)
            if len(parts) == 2 and parts[1].strip().isdigit():
                ids[n] = int(parts[1].strip())
    return ids


def cpu_sockets(sock_map, cores):
    """Group per-core usage samples by physical socket.

    Returns [] when the topology is unknown, when the map doesn't line up with
    the per-core samples, or when there is only one socket - the UI shows
    per-socket rows only on multi-socket hosts.
    """
    if not sock_map or len(sock_map) != len(cores):
        return []
    agg = {}
    for sid, pct in zip(sock_map, cores):
        a = agg.setdefault(sid, [0.0, 0])
        a[0] += pct
        a[1] += 1
    if len(agg) < 2:
        return []
    return [{"id": sid, "pct": round(v[0] / v[1], 1), "cores": v[1]}
            for sid, v in sorted(agg.items())]


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None  # nvidia-smi prints "[N/A]"


def nvidia_gpus():
    if not shutil.which("nvidia-smi"):
        return []
    q = "index,gpu_uuid,name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,power.limit,fan.speed,clocks.sm,clocks.mem"
    try:
        out = subprocess.check_output(
            ["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"], text=True, timeout=5)
        procs = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    keys = ["index", "uuid", "name", "temp", "util", "vram_used", "vram_total", "power", "power_limit", "fan_pct", "clk_sm", "clk_mem"]
    res, by_uuid = [], {}
    for line in out.strip().splitlines():
        g = dict(zip(keys, [x.strip() for x in line.split(",")]))
        uuid = g.pop("uuid")
        for k in keys[3:]:  # temp..clk_mem are numeric; index and name stay strings
            g[k] = num(g[k])
        g["vendor"] = "NVIDIA"
        g["procs"] = []
        by_uuid[uuid] = g
        res.append(g)
    for line in procs.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 4 and p[0] in by_uuid:
            by_uuid[p[0]]["procs"].append({"pid": p[1], "name": p[2].split()[0], "vram": num(p[3])})
    return res


def pci_name(slot):
    try:
        out = subprocess.check_output(["lspci", "-mm", "-s", slot], text=True, timeout=3)
        return shlex.split(out.splitlines()[0])[3]
    except Exception:
        return None


def scaled(path, div, nd=1):
    v = num(read(path).strip())
    return None if v is None else round(v / div, nd)


def amd_gpus():
    """AMD (amdgpu driver) via sysfs only: no ROCm or extra devices needed."""
    res = []
    for dev in sorted(glob.glob(f"{DRM}/card*/device")):
        if not re.fullmatch(r"card\d+", os.path.basename(os.path.dirname(dev))):
            continue
        if read(f"{dev}/vendor").strip() != "0x1002" or not os.path.exists(f"{dev}/mem_info_vram_total"):
            continue
        hw = (glob.glob(f"{dev}/hwmon/hwmon*") or [None])[0]
        slot = next((l.split("=", 1)[1] for l in read(f"{dev}/uevent").splitlines()
                     if l.startswith("PCI_SLOT_NAME=")), "")
        h = (lambda f, d, nd=1: scaled(f"{hw}/{f}", d, nd)) if hw else (lambda *a, **k: None)
        power = h("power1_average", 1e6) if hw and os.path.exists(f"{hw}/power1_average") else h("power1_input", 1e6)
        res.append({
            "vendor": "AMD", "index": re.search(r"card(\d+)", dev).group(1),
            "name": read(f"{dev}/product_name").strip() or (pci_name(slot) if slot else None) or "AMD GPU",
            "temp": h("temp1_input", 1000, 0), "util": scaled(f"{dev}/gpu_busy_percent", 1, 0),
            "vram_used": scaled(f"{dev}/mem_info_vram_used", 1048576, 0),
            "vram_total": scaled(f"{dev}/mem_info_vram_total", 1048576, 0),
            "power": power, "power_limit": h("power1_cap", 1e6),
            "fan_pct": None, "fan_rpm": h("fan1_input", 1, 0),
            "clk_sm": h("freq1_input", 1e6, 0), "clk_mem": h("freq2_input", 1e6, 0),
            "procs": [],  # sysfs exposes no per-GPU process list
        })
    return res


def gpus():
    return nvidia_gpus() + amd_gpus()


def temps():
    out = []
    try:
        for chip, items in psutil.sensors_temperatures().items():
            for i, t in enumerate(items):
                out.append({"chip": chip, "label": t.label or f"sensor {i + 1}", "cur": t.current,
                            "high": t.high, "crit": t.critical})
    except Exception:
        pass
    return out


def disks():
    mounts = read(f"{HOST}/proc/1/mounts") or read("/proc/mounts")
    seen, res = set(), []
    for line in mounts.splitlines():
        p = line.split()
        if len(p) < 3:
            continue
        dev, mp, fs = p[0], p[1].replace("\\040", " "), p[2]
        if fs not in REAL_FS or dev in seen or mp.startswith("/var/lib/docker"):
            continue
        seen.add(dev)
        try:
            u = psutil.disk_usage(os.path.join(HOST, mp.lstrip("/")))
        except OSError:
            continue
        res.append({"dev": dev, "mount": mp, "fs": fs, "total": u.total, "used": u.used,
                    "free": u.free, "pct": round(u.used / (u.used + u.free) * 100, 1) if u.used + u.free else 0})
    return res


DOCKER_ID = re.compile(r"[0-9a-f]{64}")
_docker_names = {}  # container id -> display name; names don't change, cache across samples


def docker_cgroup_map():
    """Map container id -> host cgroup directories, by scanning the host cgroup
    tree once. Covers the systemd cgroup driver (docker-<id>.scope under any
    .slice, including custom cgroup parents) and the cgroupfs driver
    (.../docker/<id>), on both cgroup v1 and v2.
    """
    by_id = {}
    for root, dirs, _ in os.walk(CGROUPS):
        for name in dirs:
            if name.startswith("docker-") and name.endswith(".scope"):
                cid = name[len("docker-"):-len(".scope")]
                if DOCKER_ID.fullmatch(cid):
                    by_id.setdefault(cid, []).append(os.path.join(root, name))
        if os.path.basename(root) == "docker":  # cgroupfs driver layout
            for name in dirs:
                if DOCKER_ID.fullmatch(name):
                    by_id.setdefault(name, []).append(os.path.join(root, name))
    return by_id


def docker_container_name(cid, containers_dir):
    """Container name from the host's Docker metadata, cached (names don't change)."""
    if cid in _docker_names:
        return _docker_names[cid]
    name = cid[:12]
    try:
        with open(f"{containers_dir}/{cid}/config.v2.json") as f:
            name = (json.load(f).get("Name") or "").lstrip("/") or cid[:12]
    except Exception:
        pass
    if len(_docker_names) > 512:
        _docker_names.clear()
    _docker_names[cid] = name
    return name


def docker_stats(prev, dt):
    """CPU and memory usage of running Docker containers.

    Everything is read from the host through the mounts the monitor already has:
    container names from the Docker metadata under DOCKER_ROOT, and usage from
    the host's cgroup files (same numbers `docker stats` reports). `prev` maps
    container id -> last CPU-usage counter (ns) for rate calculation; returns
    (result, next_prev). cpu_pct is None until the second sample (no delta yet)
    and can exceed 100 - it is a percentage of one core, like `docker stats`.
    """
    res = {"available": False, "containers": [], "cpu_pct": None, "mem_used": 0}
    containers_dir = f"{HOST}{DOCKER_ROOT}/containers"
    if not os.path.isdir(containers_dir) or not os.path.isdir(CGROUPS):
        return res, prev
    res["available"] = True
    cg_map = docker_cgroup_map()
    rows, nxt = [], {}
    for cid in sorted(cg_map):
        if cid not in _docker_names and not os.path.isdir(f"{containers_dir}/{cid}"):
            continue  # not a Docker-managed container (e.g. containerd/Kubernetes)
        try:
            cpu_ns = mem_used = mem_limit = None
            for d in cg_map[cid]:
                if cpu_ns is None:  # cgroup v2 usage_usec (us), else v1 cpuacct.usage (ns)
                    m = re.search(r"^usage_usec\s+(\d+)", read(f"{d}/cpu.stat"), re.M)
                    if m:
                        cpu_ns = int(m.group(1)) * 1000
                    else:
                        v = num(read(f"{d}/cpuacct.usage").strip())
                        if v is not None:
                            cpu_ns = int(v)
                if mem_used is None:
                    cur = num(read(f"{d}/memory.current").strip())
                    if cur is None:
                        cur = num(read(f"{d}/memory.usage_in_bytes").strip())
                    if cur is not None:
                        # like `docker stats`: exclude reclaimable page cache
                        inactive = 0
                        stat = read(f"{d}/memory.stat")
                        for k in ("inactive_file", "total_inactive_file"):
                            m = re.search(rf"^{k}\s+(\d+)", stat, re.M)
                            if m:
                                inactive = int(m.group(1))
                                break
                        mem_used = max(int(cur) - inactive, 0)
                        lim = num(read(f"{d}/memory.max").strip())  # v2: "max" = unlimited
                        if lim is None:
                            lim = num(read(f"{d}/memory.limit_in_bytes").strip())
                            if lim is not None and lim >= 2 ** 62:
                                lim = None  # v1 "unlimited" is a huge sentinel value
                        mem_limit = lim
            if cpu_ns is None and mem_used is None:
                continue
            if cpu_ns is not None:
                nxt[cid] = cpu_ns
                if cid in prev:
                    cpu_pct = round(max(cpu_ns - prev[cid], 0) / 1e9 / dt * 100, 1)
                else:
                    cpu_pct = None
            else:
                cpu_pct = None
            rows.append({"id": cid, "name": docker_container_name(cid, containers_dir),
                         "cpu_pct": cpu_pct, "mem_used": mem_used, "mem_limit": mem_limit})
        except OSError:
            continue  # container went away mid-sample
    rows.sort(key=lambda r: r["mem_used"] or 0, reverse=True)
    cpus = [r["cpu_pct"] for r in rows if r["cpu_pct"] is not None]
    res["containers"] = rows
    res["cpu_pct"] = round(sum(cpus), 1) if cpus else None
    res["mem_used"] = sum(r["mem_used"] or 0 for r in rows)
    return res, nxt


def sampler():
    try:
        prev_net = psutil.net_io_counters(pernic=True)
        prev_io = psutil.disk_io_counters()
        prev_t = time.time()
        prev_docker = {}
        psutil.cpu_percent(percpu=True)
        model = cpu_model()
        sock_map = cpu_socket_map()
        hostname = read(f"{HOST}/etc/hostname").strip() or os.uname().nodename
        while True:
            time.sleep(INTERVAL)
            now = time.time()
            dt = max(now - prev_t, 0.1)
            net, cur_net = [], psutil.net_io_counters(pernic=True)
            stats, addrs = psutil.net_if_stats(), psutil.net_if_addrs()
            for nic, c in cur_net.items():
                if nic.startswith(SKIP_NIC):
                    continue
                p = prev_net.get(nic, c)
                ip = next((a.address for a in addrs.get(nic, []) if a.family.name == "AF_INET"), "")
                st = stats.get(nic)
                net.append({"name": nic, "ip": ip, "up": bool(st and st.isup), "speed": st.speed if st else 0,
                            "rx_bps": (c.bytes_recv - p.bytes_recv) / dt, "tx_bps": (c.bytes_sent - p.bytes_sent) / dt,
                            "rx_total": c.bytes_recv, "tx_total": c.bytes_sent,
                            "errs": c.errin + c.errout, "drops": c.dropin + c.dropout})
            io, io_rate = psutil.disk_io_counters(), {}
            if io and prev_io:
                io_rate = {"read_bps": (io.read_bytes - prev_io.read_bytes) / dt,
                           "write_bps": (io.write_bytes - prev_io.write_bytes) / dt}
            vm, sw = psutil.virtual_memory(), psutil.swap_memory()
            freq = psutil.cpu_freq()
            cores = psutil.cpu_percent(percpu=True)
            docker_res, prev_docker = docker_stats(prev_docker, dt)
            state.update({
                "ready": True, "ts": now, "hostname": hostname, "uptime": now - psutil.boot_time(),
                "cpu": {"model": model, "pct": psutil.cpu_percent(), "cores": cores,
                        "sockets": cpu_sockets(sock_map, cores),
                        "load": os.getloadavg(), "freq": freq.current if freq else None,
                        "threads": psutil.cpu_count(), "physical": psutil.cpu_count(logical=False)},
                "mem": {"total": vm.total, "used": vm.total - vm.available, "available": vm.available,
                        "pct": vm.percent, "swap_total": sw.total, "swap_used": sw.used},
                "gpus": gpus(), "temps": temps(), "disks": disks(), "disk_io": io_rate, "net": net,
                "docker": docker_res,
            })
            prev_net, prev_io, prev_t = cur_net, io, now
    except Exception as e:
        print(f"Sampler error: {e}")


threading.Thread(target=sampler, daemon=True).start()


LOGIN_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Server Monitor - Login</title>
<style>
:root{color-scheme:dark;--bg:#0e1319;--panel:#161d26;--line:#243040;--text:#d9e2ec;--muted:#7f90a3;--accent:#4cc3d9;--crit:#ef6b5f}
body[data-theme="light"]{--bg:#eef2f6;--panel:#fff;--line:#d5dde6;--text:#17212b;--muted:#5d6e80;--accent:#0e8aa3;--crit:#c53030;color-scheme:light}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
     display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:32px;width:min(340px,90vw)}
h1{font-size:18px;margin:0 0 4px;font-weight:650}
p{color:var(--muted);margin:0 0 20px;font-size:13px}
input{width:100%;padding:10px 12px;border-radius:6px;border:1px solid var(--line);background:var(--bg);
      color:var(--text);outline:none;font-size:14px}
input:focus{border-color:var(--accent)}
button{width:100%;margin-top:12px;padding:10px;border-radius:6px;border:none;background:var(--accent);
       color:#fff;font-weight:600;font-size:14px;cursor:pointer}
button:hover{filter:brightness(1.1)}
#err{color:var(--crit);font-size:13px;margin-top:12px;display:none}
</style>
</head>
<body>
<div class="card">
  <h1>Server Monitor</h1>
  <p>This dashboard is password protected.</p>
  <form method="post" action="/login">
    <input type="password" name="password" placeholder="Password" autofocus required autocomplete="current-password">
    <button type="submit">Unlock</button>
  </form>
  <div id="err" style="display:__ERR__">Incorrect password.</div>
</div>
<script>
if (new URLSearchParams(location.search).get('error')) document.getElementById('err').style.display = 'block';
</script>
</body>
</html>"""


def login_page(error=False):
    html = LOGIN_HTML.replace('__ERR__', 'block' if error else 'none')
    return HTMLResponse(html)


@app.get("/login")
def login_form(request: Request):
    if AUTH_ENABLED and session_valid(request):
        return RedirectResponse("/", status_code=303)
    return login_page(error=request.query_params.get("error") == "1")


@app.post("/login")
async def login(request: Request):
    ip = request.client.host if request.client else "?"
    if not login_allowed(ip):
        return HTMLResponse("Too many login attempts. Try again later.", status_code=429)
    body = await request.body()
    form = parse_qs(body.decode("utf-8", "replace"))
    submitted = form.get("password", [""])[0]
    if len(submitted) > 1024:  # absurdly long input: reject without hashing
        return login_page(error=True)
    ok = AUTH_ENABLED and hmac.compare_digest(
        hashlib.sha256(submitted.encode()).digest(), _PASSWORD_DIGEST)
    if not ok:
        return RedirectResponse("/login?error=1", status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE_NAME, session_cookie_value(), max_age=SESSION_TTL,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp


def _require_auth(request):
    """Redirect page loads to the login screen; answer 401 JSON for API/fetch calls."""
    if not AUTH_ENABLED or session_valid(request):
        return None
    if request.url.path.startswith("/api/") or request.headers.get("accept", "").startswith("application/json"):
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    return RedirectResponse("/login", status_code=302)


def api_key_valid(request):
    """True when the request carries the configured API key.

    Accepted as "Authorization: Bearer <key>" or "X-API-Key: <key>".
    Headers only on purpose - a key in the URL would leak into logs/history.
    """
    if not API_KEY:
        return False
    provided = request.headers.get("authorization", "")
    if provided[:7].lower() == "bearer ":
        provided = provided[7:].strip()
    else:
        provided = request.headers.get("x-api-key", "")
    return bool(provided) and provided.isascii() and hmac.compare_digest(provided, API_KEY)


@app.get("/api/stats")
def stats(request: Request):
    # API key first (machine access), then the session cookie (browser login).
    if api_key_valid(request):
        # Return current state directly - sampler already sets ready=True and all fields
        return state
    err = _require_auth(request)
    if err:
        return err
    return state


@app.get("/dashboard")
def dashboard(request: Request):
    err = _require_auth(request)
    if err:
        return err
    return FileResponse(os.path.join(STATIC_DIR, "dashboard.html"))

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/")
def index(request: Request):
    err = _require_auth(request)
    if err:
        return err
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))
