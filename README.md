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

## شبیه‌سازی آنلاین (فاز ۲ — عامل روی لپ‌تاپ)

عامل روی لپ‌تاپ شما (همان لپ‌تاپی که FPGA Studio و Icarus Verilog رویش نصب است) هر ۳۰ ثانیه مخزن را نگاه می‌کند؛ اگر درخواستی با `status=queued` باشد آن را برمی‌دارد، شبیه‌سازی را با موتور خود برنامه اجرا می‌کند، پنل زنده را روی `127.0.0.1` بالا می‌آورد و با یک تونل رایگان Cloudflare لینک عمومی می‌سازد. نتیجه (ZIP یا متن خطا) را در `results/<id>/` می‌نویسد و ربات آن را به کاربر می‌فرستد.

فایل‌های جدید:

- `agent/agent.py` — حلقهٔ اصلی عامل (فقط کتابخانهٔ استاندارد پایتون).
- `agent/live_panel.py` — صفحهٔ وب پنل زنده (کلیدها، LEDها، سگمنت، لاگ سریال) که با `SandboxSession.advance()` گام برمی‌دارد.
- `agent/config.example.json` — نمونهٔ تنظیمات؛ کپی کنید به `agent/config.json` و مقدارها را پر کنید.

### راه‌اندازی روی لپ‌تاپ

1. در GitHub یک **Fine-grained token** بسازید: فقط برای مخزن `fpga-studio-examples`، دسترسی **Contents: Read and write**. توکن را جایی امن نگه دارید (در چت نفرستید).
2. در صفحهٔ GitHub مخزن، فایل‌های `agent/agent.py`، `agent/live_panel.py` و `agent/config.example.json` را (اگر در ZIP تحویلی هستند همان‌ها را) آپلود/جایگزین کنید. برای ساخت فایل جدید: `Add file → Create new file` و نام را با پیشوند `agent/` بنویسید.
3. در پوشهٔ پروژه روی لپ‌تاپ، `agent/config.example.json` را کپی کنید به `agent/config.json` و پر کنید:
   - `token` = توکن مرحلهٔ ۱
   - `app_dir` = مسیری که `fpga_extract.py` و `tools/iverilog` در آن است (مثلاً `C:/fpga-studio`)
4. برنامهٔ [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (`cloudflared`) را نصب کنید تا پنل زنده لینک عمومی بگیرد؛ اگر نصب نباشد شبیه‌سازی انجام می‌شود ولی لینک زنده ساخته نمی‌شود.
5. در پوشهٔ پروژه اجرا کنید:

```
python agent/agent.py --once     # یک بار بررسی و اجرا (برای آزمایش)
python agent/agent.py            # اجرای دائمی
```

### خروجی

- `results/<id>/result.json` — `{success, message, live_url, zip, finished_at}`
- `results/<id>/result.zip` — `summary.txt`، `log.txt`، `waveform.svg`، `simulation.vcd`
- در صورت خطا فقط `result.json` با پیام فارسی خطا نوشته می‌شود و ربات همان متن را می‌فرستد.

### حذف کامل فاز ۲

پوشهٔ `agent/` را از مخزن حذف کنید (یا فایل‌ها را پاک کنید). ربات بدون آن هم کار می‌کند؛ فقط درخواست‌ها در صف می‌مانند. برای برگشت به حالت قبل از فاز ۱، `scripts/bot_poll.py` نسخهٔ قبلی را جایگزین کنید.

## محدودیت‌ها

- تأخیر انتشار ۵ تا ۱۵ دقیقه (زمان‌بندی GitHub Actions).
- حداکثر حجم هر ZIP: ۳۰ مگابایت (سقف دانلود ربات بله ۲۰ مگابایت است؛ عملاً زیر ۲۰ مگابایت بفرستید).

## شبیه‌سازی آنلاین (فاز ۳ — polling روی لپ‌تاپ)

از این پس پاسخ‌های ربات آنی است: `agent/agent.py` خودش مستقیماً `getUpdates` را با long-poll (۲۵ ثانیه) از بله/تلگرام می‌گیرد، جاب را اجرا می‌کند و نتیجه را در گیت‌هاب آینه می‌کند.

- ورک‌فلو `.github/workflows/poll-bale.yml` فقط دستی (`workflow_dispatch`) است و دیگر زمان‌بندی ندارد.
- `agent/config.json` باید توکن‌های ربات را داشته باشد: `bale_token`، `admin_chat_id`، `telegram_token`، `telegram_admin_chat_id` (اختیاری). این فایل هرگز روی گیت‌هاب آپلود نمی‌شود.
- اجرا: دوبار کلیک روی `agent/start.bat` (پنجره باید باز بماند؛ minimize اشکالی ندارد). برای اجرای خودکار در استارتاپ، میان‌بر `start.bat` را در `shell:startup` کپی کنید.
- فقط یک نمونهٔ عامل هم‌زمان اجرا می‌شود (قفل روی پورت محلی).
- جاب‌های گیرکرده در `running` بیش از ۲۰ دقیقه خودکار `error` می‌شوند.
- تونل زنده فقط وقتی اعلام می‌شود که `GET /api/state` جواب ۲۰۰ بدهد؛ در غیر این صورت Serveo دو بار و سپس `localhost.run` امتحان می‌شود.
