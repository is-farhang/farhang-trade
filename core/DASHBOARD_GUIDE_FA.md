# راهنمای داشبورد کنترل کامل GOLD Demo/Real

این داشبورد فقط روی همان Mac و آدرس `127.0.0.1` اجرا می‌شود. حالت پیش‌فرض
`DEMO` با `Execution OFF` است. انتخاب Real به‌تنهایی هیچ سفارش واقعی نمی‌فرستد.

## شرط نصب

فقط وقتی نصب کنید که خروجی Runner نشان دهد پوزیشن بروکر و Agent صفر است. سپس:

```bash
pkill -TERM -f "agent_runner.py"
pgrep -fl "agent_runner.py"
```

دستور دوم نباید خروجی داشته باشد.

## نصب مرحله‌به‌مرحله

1. از پروژه فعلی بکاپ بگیرید:

   ```bash
   cp -R ~/Documents/etoro-trading-agent-clean ~/Documents/etoro-trading-agent-clean-before-dual-mode
   ```

2. فایل‌های بسته جدید را کپی کنید:

   ```bash
   cp -R ~/Downloads/gold-dual-mode-full-control-update-2026-09-04/* ~/Documents/etoro-trading-agent-clean/
   ```

3. اعتبارسنجی را اجرا کنید؛ خروجی باید `Ran 43 tests`، `OK` و `PASS` باشد:

   ```bash
   cd ~/Documents/etoro-trading-agent-clean
   source .venv/bin/activate
   python3 validate_clean_project.py
   ```

4. داشبورد را از Terminal خود Mac اجرا کنید:

   ```bash
   python3 -u dashboard_server.py
   ```

5. در مرورگر باز کنید: `http://127.0.0.1:8765`

## انتخاب Demo

1. در Control Center، ورودها را Pause و Runner را در صورت امن بودن Stop کنید.
2. دکمه Demo را بزنید و `SELECT DEMO` را دقیق وارد کنید.
3. Demo Execution روشن می‌شود؛ Runner را Start و سپس Demo Entries را Resume کنید.

## انتخاب و فعال‌سازی Real

1. Runner باید خاموش، Entry Pause، هر دو رجیستری Demo و Real بدون پوزیشن باز و
   هر دو Order State بدون سفارش Pending/Uncertain باشند.
2. دکمه Real را بزنید و `SELECT REAL` را وارد کنید.
3. داشبورد فقط Real Portfolio و Real P/L را می‌خواند تا کلیدها و دسترسی حساب را
   بررسی کند. در این مرحله Execution هنوز خاموش است.
4. سقف‌های مستقل Real را بررسی کنید. مقدار اولیه: مارجین حداکثر ۵۰ دلار، یک
   پوزیشن، زیان تحقق‌یافته روزانه ۳ دلار و مجوز ۱۲ ساعت.
5. تیک پذیرش ریسک پول واقعی را بزنید، Arm Real Trading را انتخاب کنید و عبارت
   `ENABLE REAL GOLD` را دقیق وارد کنید.
6. Runner را Start و سپس Real Entries را Resume کنید.

انقضای مجوز یا تغییر هر تنظیم `REAL_*` ورود جدید را می‌بندد. مدیریت پوزیشن باز
ادامه پیدا می‌کند. Demo و Real فایل‌های رجیستری، Order State، Trailing، History،
Gap و Risk Circuit جدا دارند.

## معنی کنترل‌ها

- **Pause new entries:** فقط ورود جدید را می‌بندد؛ مدیریت پوزیشن باز ادامه دارد.
- **Resume entries:** Pause اپراتور را باز می‌کند؛ همه Guardها همچنان فعال‌اند.
- **Disable all execution:** ورود را Pause، Execution را خاموش و مجوز Real را باطل
  می‌کند؛ پوزیشن باز رها نمی‌شود.
- **Start runner:** ابتدا کل پروژه را اعتبارسنجی و سپس یک Runner اجرا می‌کند.
- **Safe stop / Restart:** با پوزیشن Agent یا سفارش نامشخص رد می‌شوند.
- **Reset risk circuit:** فقط با Runner خاموش، ورود Pause و پوزیشن صفر انجام می‌شود.

## اخبار مهم

- زمان‌ها در داشبورد با دقیقه قابل تغییرند.
- پیش‌فرض: ورود ۳۰ دقیقه قبل تا ۳۰ دقیقه بعد بسته است و خروج اجباری از ۵ دقیقه
  قبل شروع می‌شود.
- تقویم باید UTC، غیرخالی و دارای `coverageThroughUTC` آینده باشد.
- تقویم خراب، مفقود یا منقضی ورود را Fail-Closed می‌بندد.

`CTRL+C` در ترمینال داشبورد فقط خود داشبورد را می‌بندد. Runner مستقل است. فعلاً
فقط GOLD پشتیبانی می‌شود؛ OIL یا دارایی دیگر به Asset Pack و تست مستقل نیاز دارد.
