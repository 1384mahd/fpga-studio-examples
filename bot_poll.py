#!/usr/bin/env python3
"""Poll Bale and/or Telegram bots for admin messages.

Two independent paths, chosen by the keyboard buttons:

1. "افزودن مثال جدید"  -> admin sends a project ZIP -> published into
   index.json + examples/ (unchanged behaviour).
2. "شبیه‌سازی و پروگرام" -> admin sends .v (and optionally .vh) + .ucf files
   -> a job is created under jobs/<id>/request.json and queued. A laptop-side
   agent picks jobs up, runs the interactive simulation and writes
   results/<id>/result.json (plus optional result ZIP and live panel link).
   This script only acts as the post office: it never touches index.json
   for simulation jobs.

Design notes (so every part can be disabled/removed independently):
- Simulation feature lives in clearly marked "SIM" sections below.
- State: state/sessions.json (per chat upload session, 20 min TTL).
- Jobs:   jobs/<id>/request.json + jobs/<id>/files/*
- Results: results/<id>/result.json (+ result.zip)
- Nothing here is required by the examples path; deleting the SIM sections
  and the two buttons restores the previous behaviour.

Usage: bot_poll.py [bale|telegram|all]   (default: all)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import sys
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_here = Path(__file__).resolve().parent
ROOT = _here if (_here / "index.json").exists() else _here.parent
EXAMPLES_DIR = ROOT / "examples"
INDEX_FILE = ROOT / "index.json"
STATE_DIR = ROOT / "state"
MAX_ZIP_BYTES = 30 * 1024 * 1024  # Bale bot download limit is 20 MB; keep margin

# ---------------------------------------------------------------------------
# SIM: configuration
# ---------------------------------------------------------------------------
JOBS_DIR = ROOT / "jobs"
RESULTS_DIR = ROOT / "results"
SESSIONS_FILE = STATE_DIR / "sessions.json"
SESSION_TTL = 20 * 60          # seconds a user has to finish sending files
MAX_SIM_FILE_BYTES = 2 * 1024 * 1024
MAX_SIM_FILES = 12
VERILOG_EXTS = {".v", ".vh", ".sv"}
UCF_EXTS = {".ucf"}
# SIM: Bale rejects .v/.ucf uploads, so a ZIP with the sources is accepted too.
MAX_SIM_ZIP_BYTES = 2 * 1024 * 1024
MAX_SIM_ZIP_ENTRIES = 20
LIVE_YES = "✅ بله، پنل زنده"
LIVE_NO = "▶️ بدون پنل زنده"
QUEUE_STATUSES = ("queued", "running")
JOB_RETENTION_DAYS = 7
MAX_JOBS_PER_USER_DAY = 0      # 0 = بدون سقف روزانه
MAX_QUEUE_TOTAL = 10
LIVE_PROBE_GRACE = 90          # seconds to wait for the agent to publish live_url

ADD_BUTTON = "➕ افزودن مثال جدید"
SIM_BUTTON = "🧪 شبیه‌سازی و پروگرام"

ADD_KEYBOARD = {
    "keyboard": [[{"text": ADD_BUTTON}]],
    "resize_keyboard": True,
    "is_persistent": True,
}

SIM_KEYBOARD = {
    "keyboard": [[{"text": ADD_BUTTON}], [{"text": SIM_BUTTON}]],
    "resize_keyboard": True,
    "is_persistent": True,
}

LIVE_KEYBOARD = {
    "keyboard": [[{"text": LIVE_YES}], [{"text": LIVE_NO}]],
    "resize_keyboard": True,
    "is_persistent": True,
}


class Platform:
    def __init__(self, name: str, token: str, admin: str, api_base: str, file_base: str, state_file: Path):
        self.name = name
        self.token = token
        self.admin = admin
        self.api_base = api_base
        self.file_base = file_base
        self.state_file = state_file

    def api(self, method: str, http_timeout: int = 60, **params):
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(f"{self.api_base}/bot{self.token}/{method}", data=data)
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_updates(self, offset: int, long_timeout: int = 0):
        # SIM: long polling (Phase 3) - wait up to long_timeout seconds on the server.
        return self.api("getUpdates", http_timeout=long_timeout + 15,
                        offset=offset, timeout=long_timeout)

    def send(self, chat_id: str, text: str, keyboard: bool = False, markup: dict | None = None):
        params = {"chat_id": chat_id, "text": text[:4000]}
        if markup is not None:
            params["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        elif keyboard:
            params["reply_markup"] = json.dumps(SIM_KEYBOARD, ensure_ascii=False)
        try:
            self.api("sendMessage", **params)
        except Exception as exc:  # noqa: BLE001
            print(f"[{self.name}] sendMessage failed: {exc}", file=sys.stderr)

    def send_document(self, chat_id: str, filename: str, raw: bytes, caption: str = ""):
        """Upload a small file (result ZIP) using multipart/form-data."""
        boundary = "----fpga" + uuid.uuid4().hex
        parts: list[bytes] = []

        def field(name: str, value: str):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())

        field("chat_id", str(chat_id))
        if caption:
            field("caption", caption[:1000])
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{filename}\"\r\n"
             "Content-Type: application/zip\r\n\r\n").encode()
            + raw + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        req = urllib.request.Request(
            f"{self.api_base}/bot{self.token}/sendDocument",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                resp.read()
        except Exception as exc:  # noqa: BLE001
            print(f"[{self.name}] sendDocument failed: {exc}", file=sys.stderr)

    def download_file(self, file_id: str) -> bytes:
        info = self.api("getFile", file_id=file_id)
        path = (info.get("result") or {}).get("file_path")
        if not path:
            raise RuntimeError(f"getFile returned no file_path: {info}")
        url = f"{self.file_base}/bot{self.token}/{path}"
        with urllib.request.urlopen(url, timeout=120) as resp:
            return resp.read()


def platforms() -> list[Platform]:
    found = []
    bale_token = os.environ.get("BALE_TOKEN", "").strip()
    if bale_token:
        found.append(Platform(
            "bale", bale_token, os.environ.get("ADMIN_CHAT_ID", "").strip(),
            "https://tapi.bale.ai", "https://tapi.bale.ai/file",
            STATE_DIR / "offset.json",
        ))
    tg_token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    tg_admin = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()
    if tg_token and not tg_admin:
        print("[telegram] TELEGRAM_ADMIN_CHAT_ID is empty; skipping Telegram", file=sys.stderr)
    elif tg_token:
        found.append(Platform(
            "telegram", tg_token, tg_admin,
            "https://api.telegram.org", "https://api.telegram.org/file",
            STATE_DIR / "offset_telegram.json",
        ))
    return found


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(text: str) -> float:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


# ---------------------------------------------------------------------------
# Examples path (unchanged)
# ---------------------------------------------------------------------------
def validate_zip(raw: bytes) -> tuple[dict, str, str]:
    """Return (project_json, readme_text, top_module) or raise ValueError."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValueError("فایل ZIP معتبر نیست.") from exc
    names = archive.namelist()
    project_name = next((n for n in names if n.endswith("fpga-project.json")), None)
    if not project_name:
        raise ValueError("این ZIP یک پروژهٔ FPGA Studio نیست (project.fpga-project.json پیدا نشد).")
    try:
        project = json.loads(archive.read(project_name).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("فایل project.fpga-project.json خوانده نشد.") from exc
    readme = ""
    readme_name = next((n for n in names if n.lower().endswith("readme.txt")), None)
    if readme_name:
        readme = archive.read(readme_name).decode("utf-8", "replace").strip()
    return project, readme, str(project.get("top_module") or "")


def split_readme(readme: str, fallback_title: str):
    """README.txt built by the app has: title, blank line, summary, blank line, guide."""
    if not readme:
        return fallback_title, "", ""
    readme = readme.replace("\r\n", "\n").replace("\r", "\n")
    blocks = [b.strip() for b in readme.split("\n\n") if b.strip()]
    if len(blocks) >= 3:
        return blocks[0], blocks[1], "\n\n".join(blocks[2:])
    if len(blocks) == 2:
        return blocks[0], blocks[1], ""
    return blocks[0], "", ""


def slug(text: str) -> str:
    keep = [c.lower() if c.isalnum() else "_" for c in text.strip()]
    out = "".join(keep).strip("_")
    while "__" in out:
        out = out.replace("__", "_")
    return out[:40] or "example"


def publish(raw: bytes, caption: str):
    project, readme, top = validate_zip(raw)
    title, summary, guide = split_readme(readme, caption.strip() or top or "Example")
    if caption.strip():
        title = caption.strip().splitlines()[0][:80]
    sha = hashlib.sha256(raw).hexdigest()
    index = load_json(INDEX_FILE, {"version": 1, "examples": []})
    examples = index.setdefault("examples", [])
    existing = next((e for e in examples if e.get("sha256") == sha), None)
    if existing:
        return None, existing
    example_id = "c" + sha[:8]
    filename = f"cloud_{example_id}_{slug(title)}.zip"
    EXAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    (EXAMPLES_DIR / filename).write_bytes(raw)
    entry = {
        "id": example_id,
        "filename": filename,
        "title": title,
        "summary": summary,
        "guide": guide,
        "top": top,
        "sha256": sha,
        "size": len(raw),
        "updated_at": now_iso(),
        "hidden": False,
    }
    examples.append(entry)
    save_json(INDEX_FILE, index)
    return entry, None


# ---------------------------------------------------------------------------
# SIM: sessions (per-chat upload state)
# ---------------------------------------------------------------------------
def load_sessions() -> dict:
    sessions = load_json(SESSIONS_FILE, {})
    now = time.time()
    fresh = {k: v for k, v in sessions.items() if now - float(v.get("updated") or 0) < SESSION_TTL}
    if fresh != sessions:
        save_json(SESSIONS_FILE, fresh)
    return fresh


def save_sessions(sessions: dict):
    save_json(SESSIONS_FILE, sessions)


def session_for(chat_id: str) -> dict | None:
    return load_sessions().get(chat_id)


def set_session(chat_id: str, data: dict | None):
    sessions = load_sessions()
    if data is None:
        sessions.pop(chat_id, None)
    else:
        data["updated"] = time.time()
        sessions[chat_id] = data
    save_sessions(sessions)


def new_job_id() -> str:
    return "j" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(2)


# ---------------------------------------------------------------------------
# SIM: jobs & queue
# ---------------------------------------------------------------------------
def job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def load_jobs() -> list[dict]:
    jobs = []
    if JOBS_DIR.is_dir():
        for path in sorted(JOBS_DIR.glob("*/request.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            data["_path"] = str(path)
            jobs.append(data)
    jobs.sort(key=lambda j: (parse_iso(j.get("created_at", "")), j.get("id", "")))
    return jobs


def save_job(job: dict):
    job = {k: v for k, v in job.items() if not k.startswith("_")}
    save_json(job_dir(job["id"]) / "request.json", job)


def active_job_for(chat_id: str) -> dict | None:
    for job in load_jobs():
        if str(job.get("chat_id")) == str(chat_id) and job.get("status") in QUEUE_STATUSES:
            return job
    return None


def queue_position(job_id: str) -> tuple[int, int]:
    """Return (position, total) among queued/running jobs, 1-based."""
    waiting = [j for j in load_jobs() if j.get("status") in QUEUE_STATUSES]
    ids = [j["id"] for j in waiting]
    if job_id not in ids:
        return 0, len(waiting)
    return ids.index(job_id) + 1, len(waiting)


def create_job(bot: Platform, chat_id: str, sender_id: str, files: list[str], live_view: bool) -> dict:
    job_id = new_job_id()
    job = {
        "id": job_id,
        "platform": bot.name,
        "chat_id": chat_id,
        "sender_id": sender_id,
        "title": "",
        "action": "simulate",
        "files": files,
        "live_view": bool(live_view),
        "created_at": now_iso(),
        "status": "queued",
        "notified": False,
        "notified_start": False,
    }
    save_job(job)
    return job


def cancel_job(job: dict) -> dict:
    job["status"] = "cancelled"
    job["cancelled_at"] = now_iso()
    save_job(job)
    return job


def job_files(job_id: str) -> list[Path]:
    folder = job_dir(job_id) / "files"
    return sorted(p for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []


def job_summary_line(job: dict) -> str:
    names = ", ".join(job.get("files") or [])
    state = {"queued": "در صف", "running": "در حال اجرا", "done": "انجام شد",
             "error": "خطا", "cancelled": "لغو شد"}.get(job.get("status", ""), job.get("status", ""))
    return f"{job['id']} — {state} — {names}"


# ---------------------------------------------------------------------------
# SIM: upload flow
# ---------------------------------------------------------------------------
def sim_start(bot: Platform, chat_id: str, sender_id: str):
    existing = active_job_for(chat_id)
    if existing:
        pos, total = queue_position(existing["id"])
        bot.send(chat_id, f"شما یک درخواست فعال دارید: {existing['id']}\n"
                          f"وضعیت: {existing.get('status')} (نفر {pos} از {total})\n"
                          "برای شروع درخواست جدید اول /cancel را بزنید.", keyboard=True)
        return
    set_session(chat_id, {"mode": "sim", "step": "files", "files": [], "started": time.time(),
                          "sender_id": sender_id})
    bot.send(chat_id, "🧪 شبیه‌سازی FPGA\n\n"
                      "فایل‌های پروژه را بفرستید (یکی‌یکی یا همه در یک ZIP):\n"
                      "• فایل‌های Verilog با پسوند .v (یا .vh/.sv)\n"
                      "• فایل قیدها با پسوند .ucf\n\n"
                      "اگر بله اجازهٔ ارسال .v/.ucf را نداد، هر دو را در یک ZIP بگذارید و همان ZIP را بفرستید.\n"
                      "هر دو نوع لازم است. بعد از رسیدن هر دو، می‌پرسم پنل زنده می‌خواهید یا نه.\n"
                      "مهلت ارسال: ۲۰ دقیقه. لغو: /cancel", keyboard=True)


def sim_extract_zip(raw: bytes) -> tuple[dict, list]:
    """SIM: pull .v/.vh/.sv/.ucf members out of an uploaded ZIP."""
    found = {}
    skipped = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except Exception:  # noqa: BLE001
        return {}, ["فایل ZIP معتبر نیست."]
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_SIM_ZIP_ENTRIES:
            return {}, [f"تعداد فایل‌های داخل ZIP بیش از {MAX_SIM_ZIP_ENTRIES} است."]
        for info in infos:
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or ".." in parts:
                skipped.append(name)
                continue
            base = parts[-1]
            ext = Path(base).suffix.lower()
            if ext not in VERILOG_EXTS and ext not in UCF_EXTS:
                skipped.append(name)
                continue
            if info.file_size > MAX_SIM_FILE_BYTES:
                skipped.append(name)
                continue
            try:
                data = zf.read(info)
            except Exception:  # noqa: BLE001
                skipped.append(name)
                continue
            if len(data) > MAX_SIM_FILE_BYTES:
                skipped.append(name)
                continue
            found[base] = data
    return found, skipped


def sim_receive_document(bot: Platform, chat_id: str, sender_id: str, document: dict) -> bool:
    """Handle a document while a sim session is open. Returns True if consumed."""
    session = session_for(chat_id)
    if not session or session.get("mode") != "sim":
        return False
    name = str(document.get("file_name") or "").strip()
    ext = Path(name).suffix.lower()
    is_zip = ext == ".zip"
    if not is_zip and ext not in VERILOG_EXTS and ext not in UCF_EXTS:
        bot.send(chat_id, f"❌ پسوند «{ext or 'بدون پسوند'}» پشتیبانی نمی‌شود. فقط .v/.vh/.sv و .ucf (یا یک ZIP شامل آن‌ها).")
        return True
    limit = MAX_SIM_ZIP_BYTES if is_zip else MAX_SIM_FILE_BYTES
    size = int(document.get("file_size") or 0)
    if size and size > limit:
        bot.send(chat_id, "❌ حجم این فایل بیش از ۲ مگابایت است.")
        return True
    files = list(session.get("files") or [])
    if len(files) >= MAX_SIM_FILES:
        bot.send(chat_id, "❌ تعداد فایل‌ها بیش از حد مجاز است. /cancel و دوباره شروع کنید.")
        return True
    try:
        raw = bot.download_file(document.get("file_id"))
    except Exception as exc:  # noqa: BLE001
        bot.send(chat_id, f"دانلود فایل ناموفق بود: {exc}")
        return True
    if len(raw) > limit:
        bot.send(chat_id, "❌ حجم این فایل بیش از ۲ مگابایت است.")
        return True
    if is_zip:
        extracted, skipped = sim_extract_zip(raw)
        if not extracted:
            detail = ("\n" + "\n".join("• " + s for s in skipped[:5])) if skipped else ""
            bot.send(chat_id, "❌ در این ZIP فایل .v یا .ucf پیدا نشد." + detail, keyboard=True)
            return True
        added = []
        for base, data in extracted.items():
            if base in files:
                files.remove(base)
            (JOBS_DIR / f"draft_{slug(chat_id)}").mkdir(parents=True, exist_ok=True)
            (JOBS_DIR / f"draft_{slug(chat_id)}" / base).write_bytes(data)
            files.append(base)
            added.append(base)
            if len(files) >= MAX_SIM_FILES:
                break
        session["files"] = files
        skipped_note = ("\nنادیده گرفته شد: " + "، ".join(skipped[:5])) if skipped else ""
        bot.send(chat_id, "📦 از ZIP برداشته شد:\n" + "\n".join("• " + f for f in added) + skipped_note, keyboard=True)
    else:
        safe = Path(name).name
        if safe in files:
            bot.send(chat_id, f"فایل {safe} قبلاً فرستاده شده؛ نسخهٔ جدید جایگزین می‌شود.")
            files.remove(safe)
        # Files are staged in the session folder until the job is created.
        stage = JOBS_DIR / f"draft_{slug(chat_id)}"
        stage.mkdir(parents=True, exist_ok=True)
        (stage / safe).write_bytes(raw)
        files.append(safe)
        session["files"] = files
    have_v = any(Path(f).suffix.lower() in VERILOG_EXTS for f in files)
    have_ucf = any(Path(f).suffix.lower() in UCF_EXTS for f in files)
    if have_v and have_ucf:
        session["step"] = "live"
        set_session(chat_id, session)
        bot.send(chat_id, "✅ فایل‌ها دریافت شد:\n" + "\n".join("• " + f for f in files) +
                          "\n\nپنل زنده (نمایش تعاملی LED/سگمنت/سوییچ) فعال باشد؟",
                 markup=LIVE_KEYBOARD)
    else:
        missing = "فایل .ucf" if have_v else "فایل .v"
        set_session(chat_id, session)
        got = "، ".join(added) if is_zip else safe
        bot.send(chat_id, f"دریافت شد: {got}\nحالا {missing} را بفرستید.", keyboard=True)
    return True


def sim_finish(bot: Platform, chat_id: str, sender_id: str, live_view: bool):
    session = session_for(chat_id)
    if not session or session.get("step") != "live":
        bot.send(chat_id, "ابتدا دکمهٔ «شبیه‌سازی و پروگرام» را بزنید.", keyboard=True)
        return
    files = list(session.get("files") or [])
    existing = active_job_for(chat_id)
    if existing:
        bot.send(chat_id, f"شما یک درخواست فعال دارید: {existing['id']}", keyboard=True)
        return
    if MAX_JOBS_PER_USER_DAY and jobs_today_for(chat_id) >= MAX_JOBS_PER_USER_DAY:
        bot.send(chat_id, f"سقف روزانهٔ شما ({MAX_JOBS_PER_USER_DAY} درخواست) پر شده. فردا دوباره تلاش کنید.",
                 keyboard=True)
        return
    waiting = sum(1 for j in load_jobs() if j.get("status") in QUEUE_STATUSES)
    if waiting >= MAX_QUEUE_TOTAL:
        bot.send(chat_id, f"صف شبیه‌سازی پر است ({waiting} درخواست). کمی بعد دوباره تلاش کنید.",
                 keyboard=True)
        return
    job = create_job(bot, chat_id, sender_id, files, live_view)
    stage = JOBS_DIR / f"draft_{slug(chat_id)}"
    target = job_dir(job["id"]) / "files"
    target.mkdir(parents=True, exist_ok=True)
    for name in files:
        src = stage / name
        if src.is_file():
            (target / name).write_bytes(src.read_bytes())
            src.unlink()
    try:
        stage.rmdir()
    except OSError:
        pass
    set_session(chat_id, None)
    pos, total = queue_position(job["id"])
    bot.send(chat_id, f"✅ درخواست ثبت شد.\nشناسه: {job['id']}\n"
                      f"صف: نفر {pos} از {total}\n"
                      f"پنل زنده: {'بله' if live_view else 'خیر'}\n\n"
                      "وقتی نوبت شما شد، همین‌جا اطلاع می‌دهم. /status برای پیگیری.",
             keyboard=True)


def sim_status(bot: Platform, chat_id: str, text: str):
    parts = text.split()
    jobs = load_jobs()
    if len(parts) > 1:
        target = parts[1].strip()
        job = next((j for j in jobs if j.get("id") == target), None)
        if not job:
            bot.send(chat_id, f"درخواستی با شناسهٔ {target} پیدا نشد.", keyboard=True)
            return
    else:
        mine = [j for j in jobs if str(j.get("chat_id")) == str(chat_id)]
        if not mine:
            bot.send(chat_id, "هنوز درخواست شبیه‌سازی نداده‌اید.", keyboard=True)
            return
        job = mine[-1]
    pos, total = queue_position(job["id"])
    lines = [job_summary_line(job), f"ساخته‌شده: {job.get('created_at', '')}"]
    if job.get("status") == "queued":
        lines.append(f"جایگاه در صف: نفر {pos} از {total}")
    if job.get("live_url"):
        lines.append(f"پنل زنده: {job['live_url']}")
    result = load_json(RESULTS_DIR / job["id"] / "result.json", None)
    if result:
        if result.get("message"):
            lines.append(str(result["message"])[:1500])
        if result.get("live_url"):
            lines.append(f"پنل زنده: {result['live_url']}")
    bot.send(chat_id, "\n".join(lines), keyboard=True)


def sim_jobs(bot: Platform, chat_id: str):
    jobs = load_jobs()
    waiting = [j for j in jobs if j.get("status") in QUEUE_STATUSES]
    recent = [j for j in jobs if j.get("status") not in QUEUE_STATUSES][-5:]
    lines = ["در صف / در حال اجرا:"]
    lines += [f"{i + 1}. {job_summary_line(j)}" for i, j in enumerate(waiting)] or ["—"]
    if recent:
        lines.append("")
        lines.append("اخیر:")
        lines += [job_summary_line(j) for j in recent]
    bot.send(chat_id, "\n".join(lines), keyboard=True)


def sim_cancel(bot: Platform, chat_id: str):
    session = session_for(chat_id)
    if session and session.get("mode") == "sim":
        stage = JOBS_DIR / f"draft_{slug(chat_id)}"
        if stage.is_dir():
            for p in stage.iterdir():
                p.unlink()
            stage.rmdir()
        set_session(chat_id, None)
    job = active_job_for(chat_id)
    if job:
        cancel_job(job)
        bot.send(chat_id, f"درخواست {job['id']} لغو شد.", keyboard=True)
    else:
        bot.send(chat_id, "درخواست فعالی برای لغو نبود.", keyboard=True)


# ---------------------------------------------------------------------------
# SIM: housekeeping (retention, quotas, stats)
# ---------------------------------------------------------------------------
def cleanup_old_jobs():
    """Delete finished/cancelled jobs and their results older than N days."""
    cutoff = time.time() - JOB_RETENTION_DAYS * 86400
    for job in load_jobs():
        if job.get("status") in QUEUE_STATUSES:
            continue
        stamp = (parse_iso(job.get("finished_at") or job.get("cancelled_at") or "")
                 or parse_iso(job.get("created_at", "")))
        if not stamp or stamp > cutoff:
            continue
        for folder in (job_dir(job["id"]), RESULTS_DIR / job["id"]):
            if folder.is_dir():
                for f in sorted(folder.rglob("*"), reverse=True):
                    try:
                        f.unlink() if f.is_file() else f.rmdir()
                    except OSError:
                        pass
                try:
                    folder.rmdir()
                except OSError:
                    pass
        print(f"[sim] cleanup: removed old job {job['id']}")


def jobs_today_for(chat_id: str) -> int:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return sum(1 for j in load_jobs()
               if str(j.get("chat_id")) == str(chat_id)
               and str(j.get("created_at", "")).startswith(day))


def sim_stats(bot: Platform, chat_id: str):
    jobs = load_jobs()
    counts = {}
    for j in jobs:
        counts[j.get("status", "?")] = counts.get(j.get("status", "?"), 0) + 1
    lines = ["📊 آمار شبیه‌سازی",
             f"کل: {len(jobs)}",
             f"در صف: {counts.get('queued', 0)} — در حال اجرا: {counts.get('running', 0)}",
             f"انجام‌شده: {counts.get('done', 0)} — خطا: {counts.get('error', 0)} — لغو: {counts.get('cancelled', 0)}",
             (f"سقف صف: {MAX_QUEUE_TOTAL} — سقف روزانهٔ هر کاربر: {MAX_JOBS_PER_USER_DAY}"
              if MAX_JOBS_PER_USER_DAY else
              f"سقف صف: {MAX_QUEUE_TOTAL} — سقف روزانه: بدون محدودیت"),
             f"نگهداری نتایج: {JOB_RETENTION_DAYS} روز"]
    bot.send(chat_id, "\n".join(lines), keyboard=True)


# ---------------------------------------------------------------------------
# SIM: result delivery (runs on every poll)
# ---------------------------------------------------------------------------
def deliver_results(bot: Platform):
    """Notify about started jobs and send finished results once."""
    for job in load_jobs():
        job_id = job["id"]
        if str(job.get("platform")) != bot.name:
            continue
        chat_id = str(job.get("chat_id") or "")
        if not chat_id:
            continue
        if job.get("status") == "running" and not job.get("notified_start"):
            started = parse_iso(job.get("started_at", "")) or parse_iso(job.get("created_at", ""))
            waited = time.time() - started
            if job.get("live_url"):
                pass
            elif job.get("live_view") and waited < LIVE_PROBE_GRACE:
                continue  # wait a little for the agent to publish the live URL
            lines = [f"🚀 نوبت شماست! شبیه‌سازی {job_id} شروع شد."]
            if job.get("live_url"):
                lines.append(f"پنل زنده: {job['live_url']}")
            elif job.get("live_view"):
                lines.append("پنل زنده باز نشد، جاب ادامه دارد.")
            lines.append("مهلت: ۲۰ دقیقه از شروع.")
            bot.send(chat_id, "\n".join(lines), keyboard=True)
            job["notified_start"] = True
            save_job(job)
        if job.get("notified"):
            continue
        result = load_json(RESULTS_DIR / job_id / "result.json", None)
        if not result:
            continue
        if result.get("live_url") and not job.get("live_url"):
            job["live_url"] = result["live_url"]
        ok = bool(result.get("success"))
        message = str(result.get("message") or ("شبیه‌سازی موفق" if ok else "شبیه‌سازی ناموفق"))
        zip_rel = result.get("zip")
        zip_path = (ROOT / zip_rel) if zip_rel else None
        if ok and zip_path and zip_path.is_file():
            bot.send_document(chat_id, zip_path.name, zip_path.read_bytes(),
                              caption=f"✅ نتیجهٔ شبیه‌سازی {job_id}\n{message}"[:1000])
        else:
            head = "✅" if ok else "❌"
            bot.send(chat_id, f"{head} نتیجهٔ شبیه‌سازی {job_id}\n{message}"[:4000], keyboard=True)
        job["status"] = "done" if ok else "error"
        job["notified"] = True
        job["finished_at"] = result.get("finished_at") or now_iso()
        save_job(job)


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------
def handle(bot: Platform, message: dict):
    chat_id = str((message.get("chat") or {}).get("id") or "")
    sender_id = str((message.get("from") or {}).get("id") or "")
    text = (message.get("text") or message.get("caption") or "").strip()
    document = message.get("document") or {}

    is_admin = (not bot.admin) or chat_id == bot.admin or sender_id == bot.admin
    if not is_admin:
        # SIM: non-admins may only use the simulation service.
        if text.startswith("/start") or text.startswith("/help"):
            bot.send(chat_id, "ربات FPGA Studio — شبیه‌سازی آنلاین\n\n"
                              f"{SIM_BUTTON} — ارسال فایل‌های .v و .ucf (یا یک ZIP) برای شبیه‌سازی زنده\n"
                              "/status — وضعیت آخرین شبیه‌سازی\n/jobs — صف شبیه‌سازی\n"
                              "/cancel — لغو\n/info <id> — جزئیات یک درخواست\n"
                              "/whoami — نمایش شناسهٔ چت",
                     keyboard=True)
            return
        if document and not (session_for(chat_id) or {}).get("mode") == "sim":
            bot.send(chat_id, f"برای ارسال پروژه اول دکمهٔ «{SIM_BUTTON}» را بزنید.", keyboard=True)
            return
        if text == ADD_BUTTON or text.startswith(("/list", "/delete", "/hide", "/show")):
            bot.send(chat_id, "این بخش فقط برای مدیر است.", keyboard=True)
            return

    # --- SIM commands -----------------------------------------------------
    if text == SIM_BUTTON:
        sim_start(bot, chat_id, sender_id)
        return
    if text.startswith("/cancel"):
        sim_cancel(bot, chat_id)
        return
    if text.startswith("/status"):
        sim_status(bot, chat_id, text)
        return
    if text.startswith("/info"):
        sim_status(bot, chat_id, "/status" + text[len("/info"):])
        return
    if text.startswith("/jobs"):
        sim_jobs(bot, chat_id)
        return
    if text.startswith("/stats"):
        if not is_admin:
            bot.send(chat_id, "این بخش فقط برای مدیر است.", keyboard=True)
            return
        sim_stats(bot, chat_id)
        return
    if text in (LIVE_YES, LIVE_NO):
        sim_finish(bot, chat_id, sender_id, text == LIVE_YES)
        return

    if document:
        if sim_receive_document(bot, chat_id, sender_id, document):
            return
        file_id = document.get("file_id")
        size = int(document.get("file_size") or 0)
        if not file_id:
            bot.send(chat_id, "فایل قابل دریافت نیست.")
            return
        if size and size > MAX_ZIP_BYTES:
            bot.send(chat_id, "حجم فایل بیشتر از حد مجاز (۳۰ مگابایت) است.")
            return
        try:
            raw = bot.download_file(file_id)
        except Exception as exc:  # noqa: BLE001
            bot.send(chat_id, f"دانلود فایل ناموفق بود: {exc}")
            return
        if len(raw) > MAX_ZIP_BYTES:
            bot.send(chat_id, "حجم فایل بیشتر از حد مجاز است.")
            return
        try:
            entry, duplicate = publish(raw, text)
        except ValueError as exc:
            bot.send(chat_id, f"❌ {exc}")
            return
        if duplicate:
            bot.send(chat_id, f"این مثال قبلاً منتشر شده: {duplicate['title']} ({duplicate['id']})")
        else:
            bot.send(chat_id, f"✅ منتشر شد: {entry['title']}\nشناسه: {entry['id']}\nفایل: {entry['filename']}")
        return

    if text.startswith("/list"):
        index = load_json(INDEX_FILE, {"examples": []})
        lines = [f"{e['id']} — {e['title']}{' (پنهان)' if e.get('hidden') else ''}"
                 for e in index.get("examples", [])]
        bot.send(chat_id, "\n".join(lines) if lines else "هنوز مثالی منتشر نشده.")
        return

    if text.startswith("/delete") or text.startswith("/hide") or text.startswith("/show"):
        parts = text.split()
        if len(parts) < 2:
            bot.send(chat_id, "شناسه را بدهید: مثلاً /delete c1234abcd")
            return
        target = parts[1].strip()
        index = load_json(INDEX_FILE, {"examples": []})
        examples = index.get("examples", [])
        entry = next((e for e in examples if e.get("id") == target), None)
        if not entry:
            bot.send(chat_id, f"مثالی با شناسهٔ {target} پیدا نشد.")
            return
        if text.startswith("/delete"):
            examples.remove(entry)
            path = EXAMPLES_DIR / entry.get("filename", "")
            if path.is_file():
                path.unlink()
            save_json(INDEX_FILE, index)
            bot.send(chat_id, f"🗑 حذف شد: {entry['title']}")
        else:
            entry["hidden"] = text.startswith("/hide")
            entry["updated_at"] = now_iso()
            save_json(INDEX_FILE, index)
            bot.send(chat_id, f"{'پنهان' if entry['hidden'] else 'نمایش'} شد: {entry['title']}")
        return

    if text == ADD_BUTTON:
        bot.send(chat_id, "فایل ZIP پروژه را بفرستید.\n"
                          "در کپشن فایل، عنوان مثال را بنویسید (اختیاری).",
                 keyboard=True)
        return

    if text.startswith("/start") or text.startswith("/help") or text.startswith("/whoami"):
        if text.startswith("/whoami"):
            bot.send(chat_id, f"chat id: {chat_id}\nuser id: {sender_id}")
            return
        bot.send(chat_id, "ربات FPGA Studio\n\n"
                          f"{ADD_BUTTON} — انتشار ZIP مثال در برنامه\n"
                          f"{SIM_BUTTON} — ارسال .v و .ucf برای شبیه‌سازی زنده\n\n"
                          "/list — فهرست مثال‌ها\n/hide <id> — پنهان کردن\n/show <id> — نمایش دوباره\n"
                          "/delete <id> — حذف کامل مثال\n"
                          "/status — وضعیت آخرین شبیه‌سازی\n/jobs — صف شبیه‌سازی\n/cancel — لغو\n"
                          "/info <id> — جزئیات یک درخواست\n/stats — آمار\n"
                          "/whoami — نمایش شناسهٔ چت",
                 keyboard=True)
        return


def poll(bot: Platform, long_timeout: int = 0) -> bool:
    state = load_json(bot.state_file, {"offset": 0})
    offset = int(state.get("offset") or 0)
    result = bot.get_updates(offset, long_timeout)
    updates = result.get("result") or []
    for update in updates:
        message = update.get("message") or update.get("edited_message") or {}
        if message:
            try:
                handle(bot, message)
            except Exception as exc:  # noqa: BLE001
                print(f"[{bot.name}] handle error: {exc}", file=sys.stderr)
        offset = max(offset, int(update.get("update_id", 0)) + 1)
    if updates:
        save_json(bot.state_file, {"offset": offset})
        print(f"[{bot.name}] processed {len(updates)} update(s), new offset {offset}")
    elif not long_timeout:
        print(f"[{bot.name}] no updates")
    try:
        cleanup_old_jobs()
    except Exception as exc:  # noqa: BLE001
        print(f"[{bot.name}] cleanup error: {exc}", file=sys.stderr)
    try:
        deliver_results(bot)
    except Exception as exc:  # noqa: BLE001
        print(f"[{bot.name}] deliver_results error: {exc}", file=sys.stderr)
    return True


def main(argv: list[str]) -> int:
    wanted = (argv[1] if len(argv) > 1 else "all").lower()
    bots = platforms()
    if wanted != "all":
        bots = [b for b in bots if b.name == wanted]
    if not bots:
        print("No bot token configured for: " + wanted, file=sys.stderr)
        return 1
    for bot in bots:
        try:
            poll(bot)
        except Exception as exc:  # noqa: BLE001
            print(f"[{bot.name}] poll failed: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
