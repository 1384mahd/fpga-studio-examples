# FPGA Studio Examples

مخزن عمومی مثال‌های FPGA Studio که از طریق ربات بله (`@fpga_studio_examples_bot`) توسط مدیر منتشر می‌شوند.

## ساختار

- `examples/` — فایل‌های ZIP مثال‌ها (فرمت پروژهٔ خود برنامه: `project.fpga-project.json` + `sources/`)
- `index.json` — فهرست مثال‌ها (عنوان، توضیح، راهنما، sha256)
- `scripts/bot_poll.py` — خواندن پیام‌های ربات و انتشار ZIP
- `.github/workflows/poll-bale.yml` — اجرای خودکار هر ۵ دقیقه
- `state/offset.json` — آخرین update_id پردازش‌شده
- `client/fpga_cloud_sync.py` — همگام‌سازی سمت برنامهٔ دسکتاپ

## راه‌اندازی

1. یک مخزن عمومی در GitHub بسازید (مثلاً `fpga-studio-examples`) و این پوشه را در آن push کنید.
2. در Settings → Secrets and variables → Actions دو Secret بسازید:
   - `BALE_TOKEN` — توکن ربات از BotFather
   - `ADMIN_CHAT_ID` — شناسهٔ چت شما در بله (مثلاً `1:1225020577`)
3. در تب Actions، ورک‌فلو `Poll Bale bot for new examples` را یک بار دستی اجرا کنید (Run workflow) تا مطمئن شوید کار می‌کند.
4. در `client/fpga_cloud_sync.py` مقدار `INDEX_URL` را به آدرس مخزن خودتان تغییر دهید:
   `https://raw.githubusercontent.com/<username>/fpga-studio-examples/main/index.json`

## استفاده از ربات (فقط مدیر)

- فایل ZIP پروژه را با کپشن (عنوان مثال) بفرستید → منتشر می‌شود.
- `/list` — فهرست مثال‌ها
- `/hide <id>` و `/show <id>` — پنهان/نمایش
- `/delete <id>` — حذف کامل

## محدودیت‌ها

- تأخیر انتشار ۵ تا ۱۵ دقیقه (زمان‌بندی GitHub Actions).
- حداکثر حجم هر ZIP: ۳۰ مگابایت (سقف دانلود ربات بله ۲۰ مگابایت است؛ عملاً زیر ۲۰ مگابایت بفرستید).
