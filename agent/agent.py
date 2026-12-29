#!/usr/bin/env python3
"""Laptop-side FPGA simulation agent (Phase 2).

Polls the GitHub repo for queued simulation jobs, runs the interactive
SandboxSession engine (from the FPGA Studio app) together with the local web
panel, and writes the result back into the repo.

Everything is plain stdlib + Icarus Verilog.  Nothing here touches the
examples path (index.json / examples/).

Config: agent/config.json (see agent/config.example.json)

Usage: python agent.py [--once] [--config path]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# Default: use the app's fpga_extract.py from the extracted package if present.
DEFAULT_APP_DIRS = [
    ROOT / "app",
    Path(r"C:\fpga-studio"),
    Path("/mnt/data/extracted/for gap"),
]


def load_config(path: Path) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("api", "https://api.github.com")
    cfg.setdefault("branch", "main")
    cfg.setdefault("poll_seconds", 30)
    cfg.setdefault("job_timeout_seconds", 1200)
    cfg.setdefault("step_ns", 1000.0)
    cfg.setdefault("step_interval", 0.02)
    cfg.setdefault("bot_poll", True)
    cfg.setdefault("bale_poll", True)
    cfg.setdefault("telegram_poll", True)
    cfg.setdefault("proxy", "")
    cfg.setdefault("mirror_seconds", 60)
    return cfg


# ---------------------------------------------------------------------------
# Minimal GitHub REST client (no git, no dependencies)
# ---------------------------------------------------------------------------
class GitHub:
    def __init__(self, cfg: dict):
        self.api = cfg["api"].rstrip("/")
        self.owner = cfg["owner"]
        self.repo = cfg["repo"]
        self.branch = cfg.get("branch", "main")
        self.token = cfg.get("token", "")

    def _req(self, method: str, url: str, data=None, raw=False):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "fpga-sim-agent")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        if data is not None and not raw:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                return resp.status, body
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def contents_url(self, path: str) -> str:
        q = urllib.parse.quote(path)
        return f"{self.api}/repos/{self.owner}/{self.repo}/contents/{q}?ref={self.branch}"

    def list_dir(self, path: str) -> list[dict]:
        code, body = self._req("GET", self.contents_url(path))
        if code == 404:
            return []
        if code != 200:
            raise RuntimeError(f"GitHub list {path}: HTTP {code} {body[:200]!r}")
        data = json.loads(body.decode("utf-8"))
        return data if isinstance(data, list) else []

    def get_file(self, path: str) -> bytes | None:
        code, body = self._req("GET", self.contents_url(path))
        if code != 200:
            return None
        data = json.loads(body.decode("utf-8"))
        if data.get("encoding") == "base64":
            return base64.b64decode(data.get("content") or "")
        return None

    def delete_file(self, path: str, sha: str, message: str):
        url = f"{self.api}/repos/{self.owner}/{self.repo}/contents/{urllib.parse.quote(path)}"
        data = json.dumps({"message": message, "sha": sha, "branch": self.branch}).encode("utf-8")
        self._req("DELETE", url, data=data)

    def get_sha(self, path: str) -> str | None:
        code, body = self._req("GET", self.contents_url(path))
        if code != 200:
            return None
        try:
            return json.loads(body.decode("utf-8")).get("sha")
        except Exception:  # noqa: BLE001
            return None

    def put_file(self, path: str, content: bytes, message: str, sha: str | None = None):
        payload = {
            "message": message,
            "content": base64.b64encode(content).decode("ascii"),
            "branch": self.branch,
        }
        if sha:
            payload["sha"] = sha
        data = json.dumps(payload).encode("utf-8")
        url = f"{self.api}/repos/{self.owner}/{self.repo}/contents/{urllib.parse.quote(path)}"
        code, body = self._req("PUT", url, data=data)
        if code not in (200, 201):
            raise RuntimeError(f"GitHub put {path}: HTTP {code} {body[:300]!r}")
        return json.loads(body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Job helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def job_files_local(gh: GitHub, job_id: str) -> list[Path]:
    folder = ROOT / "jobs" / job_id / "files"
    if folder.is_dir() and any(folder.iterdir()):
        return sorted(p for p in folder.iterdir() if p.is_file())
    # fall back to downloading from the repo
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for entry in gh.list_dir(f"jobs/{job_id}/files"):
        if entry.get("type") != "file":
            continue
        data = gh.get_file(f"jobs/{job_id}/files/{entry['name']}")
        if data is None:
            continue
        target = folder / entry["name"]
        target.write_bytes(data)
        out.append(target)
    return sorted(out)


def load_engine(app_dir: Path | None):
    """Import fpga_extract (SandboxSession, build_report, ...) from the app."""
    candidates = [app_dir] if app_dir else []
    candidates += DEFAULT_APP_DIRS
    for cand in candidates:
        if cand and (cand / "fpga_extract.py").is_file():
            sys.path.insert(0, str(cand))
            import fpga_extract  # type: ignore
            return fpga_extract
    raise RuntimeError("fpga_extract.py not found. Set app_dir in agent/config.json.")


# ---------------------------------------------------------------------------
# Widgets for the live panel
# ---------------------------------------------------------------------------
def build_widgets(fx, report: dict) -> list[dict]:
    widgets = []
    seen = set()
    for b in report.get("bindings", []):
        dev = b.get("device")
        sig = b.get("signal", "")
        m = re.fullmatch(r"([A-Za-z_$][A-Za-z0-9_$]*)(?:\[(-?\d+)\])?", sig)
        if not m:
            continue
        name, bit = m.group(1), m.group(2)
        port = next((p for p in report.get("ports", []) if p["name"] == name), None)
        if not port:
            continue
        width = fx.sandbox_width(port)
        ids = fx.sandbox_port_bits(port)
        pos = ids.index(int(bit)) if bit is not None and int(bit) in ids else None
        if dev == "clock":
            continue
        if dev in ("switch", "button", "input_pin"):
            kind = "button" if dev == "button" else "input"
            wname = sig
            if (wname, kind) in seen:
                continue
            seen.add((wname, kind))
            widgets.append({"name": wname, "port": name, "bit": int(bit) if bit is not None else None,
                            "pos": pos, "kind": kind, "label": sig, "width": 1})
        else:
            kind = "led" if dev == "led" else ("seg" if dev.startswith("seven_seg") else "out")
            wname = sig
            if (wname, kind) in seen:
                continue
            seen.add((wname, kind))
            widgets.append({"name": wname, "port": name, "bit": int(bit) if bit is not None else None,
                            "pos": pos, "kind": kind, "label": sig, "width": 1})
    return widgets


# ---------------------------------------------------------------------------
# Waveform SVG
# ---------------------------------------------------------------------------
def waveform_svg(trace: dict, time_ns: float, width: int = 900) -> str:
    rows = []
    names = [n for n in trace if trace[n]]
    if not names:
        return "<svg xmlns='http://www.w3.org/2000/svg' width='400' height='40'><text x='10' y='24'>no trace</text></svg>"
    row_h = 26
    left = 150
    plot_w = width - left - 20
    height = 30 + row_h * len(names)
    span = max(time_ns, 1.0)
    out = [f"<svg xmlns='http://www.w3.org/2000/svg' width='{width}' height='{height}' "
           f"font-family='monospace' font-size='11'>",
           f"<rect width='100%' height='100%' fill='#0b1220'/>"]
    for i, name in enumerate(names):
        y = 24 + i * row_h
        events = trace[name]
        out.append(f"<text x='6' y='{y + 4}' fill='#93c5fd'>{name[:22]}</text>")
        prev = None
        prev_t = 0.0
        for t, val in events:
            x = left + plot_w * (min(t, span) / span)
            if prev is not None and val != prev:
                out.append(f"<line x1='{x:.1f}' y1='{y - 8}' x2='{x:.1f}' y2='{y + 8}' stroke='#f472b6'/>")
            prev, prev_t = val, t
    out.append("</svg>")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Run one job
# ---------------------------------------------------------------------------
def run_job(gh: GitHub, cfg: dict, job: dict, fx) -> dict:
    job_id = job["id"]
    files = job_files_local(gh, job_id)
    v_files = [p for p in files if p.suffix.lower() in (".v", ".vh", ".sv")]
    ucf_files = [p for p in files if p.suffix.lower() == ".ucf"]
    if not v_files:
        return {"success": False, "message": "فایل Verilog (.v) پیدا نشد.", "finished_at": now_iso()}

    report = fx.build_report(v_files, ucf_files, [], None, 50)
    clock = None
    clock_mhz = 50.0
    for c in report.get("clocks", []):
        clock = c["signal"]
        clock_mhz = c.get("freq_mhz") or 50.0
        break
    if clock and "[" in clock:
        clock = clock.split("[")[0]

    session = fx.SandboxSession(report, [str(p) for p in v_files], clock=clock,
                                clock_mhz=clock_mhz, timeout=30)
    panel = None
    live_url = None
    log_lines = []
    try:
        session.start()
        from live_panel import LivePanel  # local module
        widgets = build_widgets(fx, report)
        panel = LivePanel(session, report, widgets, cfg["step_ns"],
                          interval=cfg.get("step_interval", 0.02),
                          max_seconds=cfg.get("job_timeout_seconds", 1200))
        port = panel.start_server("127.0.0.1", 0)
        live_url = start_tunnel(port, log_lines)
        job["live_url_checked"] = True
        if live_url:
            job["live_url"] = live_url
        raw = json.dumps(job, ensure_ascii=False, indent=2).encode("utf-8")
        _write_local(ROOT / "jobs" / job_id / "request.json", raw)
        gh.put_file(f"jobs/{job_id}/request.json", raw,
                    f"Simulation {job_id} started", gh.get_sha(f"jobs/{job_id}/request.json"))
        panel.run()
        log_lines.append(panel.log)
        # final sample with trace + VCD for the result archive
        try:
            final = session.advance(cfg["step_ns"], None, trace=True)
            trace = final.get("trace") or {}
            vcd_src = Path(session.td.name) / "session.vcd"
            vcd_bytes = vcd_src.read_bytes() if vcd_src.is_file() else b""
        except Exception:  # noqa: BLE001
            trace, vcd_bytes = {}, b""
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "message": f"خطا در شبیه‌سازی: {exc}"[:2000],
                "live_url": live_url, "finished_at": now_iso()}
    finally:
        stop_tunnels()
        if panel:
            panel.close()
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass

    # Build result ZIP
    result_dir = ROOT / "results" / job_id
    result_dir.mkdir(parents=True, exist_ok=True)
    summary = (f"job: {job_id}\n"
               f"top: {report.get('top')}\n"
               f"clock: {clock} @ {clock_mhz} MHz\n"
               f"simulated_ns: {panel.time_ns if panel else 0:.0f}\n"
               f"warnings:\n" + "\n".join("  - " + w for w in report.get("warnings", [])))
    zip_path = result_dir / "result.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("summary.txt", summary)
        zf.writestr("log.txt", "\n".join(log_lines)[-20000:])
        zf.writestr("waveform.svg", waveform_svg(trace, panel.time_ns if panel else 0))
        if vcd_bytes:
            zf.writestr("simulation.vcd", vcd_bytes)
    return {"success": True, "message": "شبیه‌سازی با موفقیت انجام شد.",
            "live_url": live_url, "zip": f"results/{job_id}/result.zip",
            "finished_at": now_iso()}


_TUNNEL_PROCS: list = []


def _probe(url: str, timeout: float = 10.0) -> bool:
    """Return True if the public live panel answers GET /api/state with 200."""
    orig = socket.getaddrinfo

    def patched(host, port, *args, **kwargs):  # noqa: ANN001, ANN002
        try:
            return orig(host, port, *args, **kwargs)
        except Exception:  # noqa: BLE001
            ip = _resolve(host)
            if not ip:
                raise
            return orig(ip, port, *args, **kwargs)

    socket.getaddrinfo = patched
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/state",
                                     headers={"User-Agent": "fpga-sim-agent"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False
    finally:
        socket.getaddrinfo = orig


def _open_tunnel(cmd: list[str], url_re: str, log_lines: list[str],
                 deadline_s: float = 40.0) -> tuple[object | None, str | None]:
    try:
        # stdin must stay open: Serveo ends the session (and the tunnel) as soon
        # as the SSH channel sends EOF, which happens immediately with DEVNULL.
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        log_lines.append(f"tunnel: {exc}")
        return None, None
    _TUNNEL_PROCS.append(proc)
    deadline = time.monotonic() + deadline_s
    url = None
    while time.monotonic() < deadline:
        line = proc.stdout.readline() if proc.stdout else ""
        if not line:
            break
        log_lines.append(line.rstrip())
        print(f"[tunnel] {line.rstrip()}", flush=True)
        m = re.search(url_re, line)
        if m:
            url = m.group(0)
            break
    if not url:
        log_lines.append("tunnel: no URL received")
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        return proc, None
    return proc, url


def _resolve(host: str) -> str | None:
    """Resolve a hostname, falling back to nslookup and DNS-over-HTTPS by IP."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        if infos:
            return infos[0][4][0]
    except Exception:  # noqa: BLE001
        pass
    # 1) nslookup against public resolvers (works even when Windows DNS is broken)
    for server in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
        try:
            out = subprocess.run(["nslookup", host, server], capture_output=True,
                                 text=True, timeout=10).stdout
            for line in out.splitlines():
                line = line.strip()
                if line.lower().startswith("address") or line.lower().startswith("addresses"):
                    val = line.split(":", 1)[-1].strip().split(",")[0].strip()
                    if val and val.count(".") == 3 and not val.startswith(server):
                        return val
        except Exception:  # noqa: BLE001
            continue
    # 2) DNS-over-HTTPS to an IP literal (no DNS needed)
    for url, hdr in ((f"https://1.1.1.1/dns-query?name={host}&type=A",
                      {"Accept": "application/dns-json", "Host": "cloudflare-dns.com"}),
                     (f"https://8.8.8.8/resolve?name={host}&type=A",
                      {"Host": "dns.google"})):
        try:
            req = urllib.request.Request(url, headers=hdr)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for ans in data.get("Answer") or []:
                if ans.get("type") == 1 and ans.get("data"):
                    return ans["data"]
        except Exception:  # noqa: BLE001
            continue
    return None


def start_tunnel(port: int, log_lines: list[str]) -> str | None:
    """Open a public tunnel and verify it actually serves the live panel."""
    exe = shutil.which("ssh") or shutil.which("ssh.exe")
    if not exe:
        log_lines.append("tunnel: ssh not found")
        return None
    base = [exe, "-T", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=30", "-o", "ExitOnForwardFailure=yes"]
    providers = [
        ("serveo", "serveo.net", None,
         r"https://[A-Za-z0-9.-]+serveousercontent\.com"),
        ("localhost.run", "localhost.run", "nokey@localhost.run",
         r"https://[A-Za-z0-9.-]+lhr\.life"),
    ]
    for name, host, target, pattern in providers:
        for attempt in (1, 2, 3):
            ip = _resolve(host)
            if ip:
                log_lines.append(f"tunnel: {host} -> {ip}")
                print(f"[tunnel] {host} -> {ip}", flush=True)
            else:
                log_lines.append(f"tunnel: cannot resolve {host}")
                print(f"[tunnel] cannot resolve {host}", flush=True)
                time.sleep(4)
                continue
            cmd = base + ["-o", f"HostKeyAlias={host}", "-p", "443",
                          "-R", f"80:127.0.0.1:{port}"]
            if target:
                user = target.split("@")[0]
                cmd += ["-l", user, ip]
            else:
                cmd += [ip]
            proc, url = _open_tunnel(cmd, pattern, log_lines)
            if not url:
                time.sleep(3)
                continue
            # Give the tunnel a moment, then verify the panel answers.
            ok = False
            for _ in range(6):
                if _probe(url):
                    ok = True
                    break
                time.sleep(3)
            if ok:
                log_lines.append(f"tunnel: {name} OK {url}")
                print(f"[tunnel] {name} OK {url}", flush=True)
                return url
            # The provider handed us a URL and the SSH session is alive.  The
            # self-probe can fail on networks that cannot reach the tunnel
            # domain (DNS or outbound filtering), so trust the URL instead of
            # throwing away a working tunnel.
            log_lines.append(f"tunnel: {name} OK (self-probe failed) {url}")
            print(f"[tunnel] {name} OK (self-probe failed) {url}", flush=True)
            return url
    log_lines.append("tunnel: all providers failed")
    print("[tunnel] all providers failed", flush=True)
    return None


def stop_tunnels() -> None:
    while _TUNNEL_PROCS:
        proc = _TUNNEL_PROCS.pop()
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def next_job(gh: GitHub) -> dict | None:
    jobs = []
    for entry in gh.list_dir("jobs"):
        if entry.get("type") != "dir":
            continue
        raw = gh.get_file(f"jobs/{entry['name']}/request.json")
        if not raw:
            continue
        try:
            job = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        job["_sha"] = entry.get("sha")
        jobs.append(job)
    queued = [j for j in jobs if j.get("status") == "queued"]
    if not queued:
        return None
    queued.sort(key=lambda j: (j.get("created_at", ""), j.get("id", "")))
    return queued[0]


def fail_stale_jobs(gh: GitHub, timeout_seconds: int) -> None:
    """Mark jobs stuck in 'running' longer than the limit as error."""
    cutoff = time.time() - timeout_seconds
    for entry in gh.list_dir("jobs"):
        if entry.get("type") != "dir":
            continue
        raw = gh.get_file(f"jobs/{entry['name']}/request.json")
        if not raw:
            continue
        try:
            job = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if job.get("status") != "running":
            continue
        started = job.get("started_at") or job.get("created_at") or ""
        try:
            ts = datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except Exception:  # noqa: BLE001
            continue
        if ts < cutoff:
            msg = "مهلت ۲۰ دقیقه‌ای تمام شد یا عامل قطع شد."
            gh.put_file(f"results/{job['id']}/result.json",
                        json.dumps({"success": False, "message": msg, "finished_at": now_iso()},
                                   ensure_ascii=False, indent=2).encode("utf-8"),
                        f"Result {job['id']}")
            update_job(gh, job, status="error", finished_at=now_iso())
            print(f"[agent] stale job {job['id']} -> error")


def acquire_lock() -> object | None:
    """Single-instance guard: bind a local port for the lifetime of the process."""
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 47653))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


def _write_local(path: Path, data: bytes) -> None:
    """Keep a local copy so the in-process bot poller sees the same state."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        print(f"[agent] local write {path} failed: {exc}", file=sys.stderr)


def update_job(gh: GitHub, job: dict, **fields):
    job = {k: v for k, v in job.items() if not k.startswith("_")}
    job.update(fields)
    raw = json.dumps(job, ensure_ascii=False, indent=2).encode("utf-8")
    sha = gh.get_sha(f"jobs/{job['id']}/request.json")
    gh.put_file(f"jobs/{job['id']}/request.json", raw,
                f"Simulation {job['id']} {job.get('status')}", sha)
    _write_local(ROOT / "jobs" / job["id"] / "request.json", raw)
    return job


# ---------------------------------------------------------------------------
# Phase 3: bot long-poll + mirror on the laptop
# ---------------------------------------------------------------------------
MIRROR_FILE = HERE / ".mirror.json"
MIRROR_DIRS = ("examples", "jobs", "results")


def _bot_poll_module(gh: GitHub | None = None):
    """Import scripts/bot_poll.py from the local repo clone (download if missing)."""
    import importlib.util
    path = ROOT / "scripts" / "bot_poll.py"
    if not path.is_file():
        alt = ROOT / "bot_poll.py"
        if alt.is_file():
            path = alt
    if not path.is_file():
        raw = None
        if gh is not None:
            for remote in ("scripts/bot_poll.py", "bot_poll.py"):
                try:
                    raw = gh.get_file(remote)
                except Exception as exc:  # noqa: BLE001
                    print(f"[agent] cannot download {remote}: {exc}", file=sys.stderr)
                if raw:
                    path = ROOT / remote
                    break
        if raw:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("bot_poll_local", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def local_bot_poll(cfg: dict, long_timeout: int = 25, gh: GitHub | None = None) -> None:
    """Run the bot poller in-process so replies are instant."""
    if not cfg.get("bot_poll", True):
        return
    env_map = {
        "bale_token": "BALE_TOKEN",
        "admin_chat_id": "ADMIN_CHAT_ID",
        "telegram_token": "TELEGRAM_TOKEN",
        "telegram_admin_chat_id": "TELEGRAM_ADMIN_CHAT_ID",
    }
    for key, env in env_map.items():
        val = str(cfg.get(key) or "").strip()
        if val:
            os.environ[env] = val
    proxy = str(cfg.get("proxy") or "").strip()
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
    mod = _bot_poll_module(gh)
    if mod is None:
        return
    # Force the poller to use the same repo root as the agent (bot_poll.py may
    # sit at the repo root without a local index.json, which would otherwise
    # make it fall back to the parent folder).
    mod.ROOT = ROOT
    mod.EXAMPLES_DIR = ROOT / "examples"
    mod.INDEX_FILE = ROOT / "index.json"
    mod.STATE_DIR = ROOT / "state"
    mod.JOBS_DIR = ROOT / "jobs"
    mod.RESULTS_DIR = ROOT / "results"
    mod.SESSIONS_FILE = mod.STATE_DIR / "sessions.json"
    for bot in mod.platforms():
        if bot.name == "bale" and not cfg.get("bale_poll", True):
            continue
        if bot.name == "telegram" and not cfg.get("telegram_poll", True):
            continue
        try:
            mod.poll(bot, long_timeout)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] bot {bot.name} poll error: {exc}", file=sys.stderr)


def pull_sync(gh: GitHub) -> None:
    """Download job/result JSONs that exist on GitHub but not locally."""
    for entry in gh.list_dir("jobs"):
        if entry.get("type") != "dir":
            continue
        jid = entry["name"]
        local = ROOT / "jobs" / jid / "request.json"
        if local.is_file():
            continue
        raw = gh.get_file(f"jobs/{jid}/request.json")
        if raw:
            _write_local(local, raw)
    for entry in gh.list_dir("results"):
        if entry.get("type") != "dir":
            continue
        jid = entry["name"]
        local = ROOT / "results" / jid / "result.json"
        if local.is_file():
            continue
        raw = gh.get_file(f"results/{jid}/result.json")
        if raw:
            _write_local(local, raw)


def _local_files() -> list[Path]:
    out = []
    idx = ROOT / "index.json"
    if idx.is_file():
        out.append(idx)
    for name in MIRROR_DIRS:
        base = ROOT / name
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file() and not p.name.startswith("."):
                out.append(p)
    return out


def mirror_sync(gh: GitHub) -> None:
    """Push local repo files (index, examples, jobs, results) to GitHub."""
    try:
        state = json.loads(MIRROR_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        state = {}
    changed = 0
    for path in _local_files():
        rel = path.relative_to(ROOT).as_posix()
        raw = path.read_bytes()
        digest = hashlib.sha1(raw).hexdigest()
        if state.get(rel) == digest:
            continue
        try:
            sha = gh.get_sha(rel)
            gh.put_file(rel, raw, f"Sync {rel}", sha)
            state[rel] = digest
            changed += 1
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] mirror {rel} failed: {exc}", file=sys.stderr)
    if changed:
        try:
            MIRROR_FILE.write_text(json.dumps(state, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        print(f"[agent] mirrored {changed} file(s)")


_JOB_THREAD: dict = {"t": None}


def _job_worker(gh: GitHub, cfg: dict, job: dict, fx) -> None:
    """Run one simulation job in the background so the bot keeps answering."""
    try:
        result = run_job(gh, cfg, job, fx)
        result_dir = ROOT / "results" / job["id"]
        result_dir.mkdir(parents=True, exist_ok=True)
        result_raw = json.dumps(result, ensure_ascii=False, indent=2).encode("utf-8")
        _write_local(result_dir / "result.json", result_raw)
        gh.put_file(f"results/{job['id']}/result.json", result_raw,
                    f"Result {job['id']}")
        if result.get("zip"):
            zp = ROOT / result["zip"]
            gh.put_file(result["zip"], zp.read_bytes(), f"Result ZIP {job['id']}")
        update_job(gh, job, status="done" if result.get("success") else "error",
                   finished_at=result.get("finished_at"),
                   live_url=result.get("live_url") or job.get("live_url"))
        print(f"[agent] job {job['id']} -> {result.get('success')}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[agent] job {job['id']} error: {exc}", file=sys.stderr, flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config(Path(args.config))
    lock = acquire_lock()
    if lock is None:
        print("[agent] another agent instance is already running", file=sys.stderr)
        return 1
    gh = GitHub(cfg)
    fx = load_engine(Path(cfg["app_dir"]) if cfg.get("app_dir") else None)
    print(f"[agent] polling {cfg['owner']}/{cfg['repo']} every {cfg['poll_seconds']}s")
    while True:
        try:
            pull_sync(gh)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] pull error: {exc}", file=sys.stderr)
        try:
            local_bot_poll(cfg, 0 if args.once else 25, gh)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] bot poll error: {exc}", file=sys.stderr)
        try:
            fail_stale_jobs(gh, int(cfg.get("job_timeout_seconds", 1200)))
            running = _JOB_THREAD.get("t")
            if running is None or not running.is_alive():
                job = next_job(gh)
                if job:
                    print(f"[agent] job {job['id']} -> running", flush=True)
                    job = update_job(gh, job, status="running", started_at=now_iso())
                    if args.once:
                        _job_worker(gh, cfg, job, fx)
                    else:
                        t = threading.Thread(target=_job_worker,
                                             args=(gh, cfg, job, fx), daemon=True)
                        _JOB_THREAD["t"] = t
                        t.start()
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] error: {exc}", file=sys.stderr)
        try:
            mirror_sync(gh)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] mirror error: {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
