#!/usr/bin/env python3
"""Poll Bale and/or Telegram bots for admin messages and publish example ZIPs.

Runs from GitHub Actions on a schedule. Only messages from the configured admin
chat id are accepted. Each platform keeps its own update offset in state/, and
both publish into the same index.json so examples appear in the app regardless
of which messenger the admin used.

Usage: bot_poll.py [bale|telegram|all]   (default: all)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_here = Path(__file__).resolve().parent
ROOT = _here if (_here / "index.json").exists() else _here.parent
EXAMPLES_DIR = ROOT / "examples"
INDEX_FILE = ROOT / "index.json"
STATE_DIR = ROOT / "state"
MAX_ZIP_BYTES = 30 * 1024 * 1024  # Bale bot download limit is 20 MB; keep margin

ADD_BUTTON = "➕ افزودن مثال جدید"

ADD_KEYBOARD = {
    "keyboard": [[{"text": ADD_BUTTON}]],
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

    def api(self, method: str, **params):
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(f"{self.api_base}/bot{self.token}/{method}", data=data)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send(self, chat_id: str, text: str, keyboard: bool = False):
        params = {"chat_id": chat_id, "text": text[:4000]}
        if keyboard:
            params["reply_markup"] = json.dumps(ADD_KEYBOARD, ensure_ascii=False)
        try:
            self.api("sendMessage", **params)
        except Exception as exc:  # noqa: BLE001
            print(f"[{self.name}] sendMessage failed: {exc}", file=sys.stderr)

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


def handle(bot: Platform, message: dict):
    chat_id = str((message.get("chat") or {}).get("id") or "")
    sender_id = str((message.get("from") or {}).get("id") or "")
    text = (message.get("text") or message.get("caption") or "").strip()
    document = message.get("document") or {}

    if bot.admin and chat_id != bot.admin and sender_id != bot.admin:
        bot.send(chat_id, "این ربات فقط برای مدیر است.")
        return

    if document:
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
        bot.send(chat_id, "ربات مثال‌های FPGA Studio\n\n"
                          "یک فایل ZIP پروژه را بفرستید تا منتشر شود (کپشن = عنوان مثال).\n"
                          "/list — فهرست مثال‌ها\n/hide <id> — پنهان کردن\n/show <id> — نمایش دوباره\n"
                          "/delete <id> — حذف کامل\n/whoami — نمایش شناسهٔ چت",
                 keyboard=True)
        return


def poll(bot: Platform) -> bool:
    state = load_json(bot.state_file, {"offset": 0})
    offset = int(state.get("offset") or 0)
    result = bot.api("getUpdates", offset=offset, timeout=0)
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
    else:
        print(f"[{bot.name}] no updates")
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
