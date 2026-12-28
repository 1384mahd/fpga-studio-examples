# FPGA Studio Examples

مخزن عمومی مثال‌های FPGA Studio که از طریق ربات بله (`@fpga_studio_examples_bot`) یا ربات تلگرام توسط مدیر منتشر می‌شوند. هر دو ربات مستقل کار می‌کنند و در همان `index.json` منتشر می‌کنند، پس نتیجه در برنامه یکی است.

## ساختار

- `examples/` — فایل‌های ZIP مثال‌ها (فرمت پروژهٔ خود برنامه: `project.fpga-project.json` + `sources/`)
- `index.json` — فهرست مثال‌ها (عنوان، توضیح، راهنما، sha256)
- `scripts/bot_poll.py` — خواندن پیام‌های ربات‌های بله و تلگرام و انتشار ZIP
- `.github/workflows/poll-bale.yml` — اجرای خودکار هر ۵ دقیقه
- `state/offset.json` — آخرین update_id پردازش‌شده
- `client/fpga_cloud_sync.py` — همگام‌سازی سمت برنامهٔ دسکتاپ

## راه‌اندازی

1. یک مخزن عمومی در GitHub بسازید (مثلاً `fpga-studio-examples`) و این پوشه را در آن push کنید.
2. در Settings → Secrets and variables → Actions دو Secret بسازید:
   - `BALE_TOKEN` — توکن ربات از BotFather
   - `ADMIN_CHAT_ID` — شناسهٔ چت شما در بله (مثلاً `1:1225020577`)
   - `TELEGRAM_TOKEN` — توکن ربات تلگرام (اختیاری)
   - `TELEGRAM_ADMIN_CHAT_ID` — شناسهٔ چت شما در تلگرام (اختیاری، عددی)
3. در تب Actions، ورک‌فلو `Poll Bale bot for new examples` را یک بار دستی اجرا کنید (Run workflow) تا مطمئن شوید کار می‌کند.
4. در `client/fpga_cloud_sync.py` مقدار `INDEX_URL` را به آدرس مخزن خودتان تغییر دهید:
   `https://raw.githubusercontent.com/<username>/fpga-studio-examples/main/index.json`

## استفاده از ربات (فقط مدیر)

- فایل ZIP پروژه را با کپشن (عنوان مثال) بفرستید → منتشر می‌شود.
- `/list` — فهرست مثال‌ها
- `/hide <id>` و `/show <id>` — پنهان/نمایش
- `/delete <id>` — حذف کامل
- `/whoami` — نمایش شناسهٔ چت (برای پر کردن Secretها)

## شبیه‌سازی آنلاین (فاز ۱ — سمت ربات)

دو دکمه در کیبورد ربات هست:

- `➕ افزودن مثال جدید` — همان مسیر قبلی انتشار مثال.
- `🧪 شبیه‌سازی و پروگرام` — کاربر فایل‌های `.v` (و اختیاری `.vh`/`.sv`) و `.ucf` را می‌فرستد، بعد پاسخ می‌دهد که پنل زنده می‌خواهد یا نه. یک درخواست در `jobs/<id>/request.json` ساخته می‌شود و در صف می‌نشیند.

ساختار جدید (کاملاً جدا از `index.json` و `examples/`):

- `jobs/<id>/request.json` — `{id, platform, chat_id, sender_id, action, files, live_view, created_at, status, notified, notified_start}`
- `jobs/<id>/files/` — فایل‌های `.v` و `.ucf` ارسالی
- `results/<id>/result.json` — `{success, message, live_url?, zip?, finished_at}` (عامل روی لپ‌تاپ می‌نویسد)
- `results/<id>/result.zip` — خروجی موفق (log.txt، waveform، simulation.vcd، summary.txt)
- `state/sessions.json` — نشست ارسال فایل هر چت (مهلت ۲۰ دقیقه)

دستورها: `/status [id]`، `/jobs`، `/cancel`. در هر poll، اگر درخواستی `status=running` باشد پیام «نوبت شماست» و لینک پنل زنده یک بار ارسال می‌شود؛ وقتی `result.json` موجود شد نتیجه (ZIP یا متن خطا) یک بار ارسال و وضعیت به `done`/`error` تغییر می‌کند.

برای حذف کامل این قابلیت: بخش‌های با نشان `SIM` در `scripts/bot_poll.py` و دو دکمهٔ کیبورد را بردارید؛ مسیر مثال‌ها دست‌نخورده می‌ماند.

## محدودیت‌ها

- تأخیر انتشار ۵ تا ۱۵ دقیقه (زمان‌بندی GitHub Actions).
- حداکثر حجم هر ZIP: ۳۰ مگابایت (سقف دانلود ربات بله ۲۰ مگابایت است؛ عملاً زیر ۲۰ مگابایت بفرستید).
