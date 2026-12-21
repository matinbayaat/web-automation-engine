# Smart Web Automation Engine (`swae`)

فریم‌ورک async برای اجرای workflowهای پیچیده‌ی وب با Playwright — چند مرورگر هم‌زمان، فرم‌های چندمرحله‌ای،
Session پایدار، ذخیره/بازیابی وضعیت، تشخیص تغییر DOM، Retry هوشمند و گزارش کامل.

## نصب و اجرا

```bash
pip install -r requirements.txt
playwright install chromium
python -m pytest tests -q            # تست‌های بدون مرورگر
python -m examples.run_demo          # دمو روی سایت محلی (--headed برای دیدن مرورگر)
python -m swae run workflow.example.json --concurrency 3
python -m swae runs                  # فهرست اجراها
python -m swae resume <run_id> workflow.json
```

## معماری

```
WorkflowSpec (Pydantic)  ──►  Engine.run_many()
                                 │  Semaphore(max_concurrency)
                                 ▼
                          BrowserPool (N پروسه مرورگر، lazy) ── هر run = یک BrowserContext ایزوله
                                 │
        ┌────────────────────────┼─────────────────────────┐
   SessionManager           Step loop                  Reporter
 (storage_state در DB)   render → action → retry     JSON + HTML + trace
                           ▲   │         │
                  checkpoint   │   _recover (reload/stabilize)
                  (RunState)   └─ DOM resolve + drift check
                                 ▼
                       Storage (SQLite؛ قابل‌تعویض با PostgreSQL)
```

| ماژول | مسئولیت |
|---|---|
| `models.py` | مدل‌های Pydantic: `WorkflowSpec`, `StepSpec`, `RunState`, `RunReport` (+اعتبارسنجی هر action) |
| `engine.py` | pool مرورگر، هم‌زمانی، حلقه‌ی step، checkpoint، restart بعد از crash |
| `actions.py` | `goto, click, fill, select, check, press, wait_for, wait_url, extract, assert_text, screenshot, set_var, form, custom` |
| `dom.py` | resolve چندگزینه‌ای selector، self-healing، fingerprint ساختاری، انتظار تا پایداری DOM |
| `retry.py` / `errors.py` | طبقه‌بندی خطا (`ErrorKind`) + backoff نمایی با jitter |
| `session.py` / `storage.py` | ذخیره‌ی cookie/localStorage و وضعیت اجرا در SQLite (WAL) |
| `reporting.py` / `logging_setup.py` | گزارش JSON/HTML، لاگ ساخت‌یافته با `run_id` به‌ازای هر task |

## تصمیم‌های طراحی مهم

- **هم‌زمانی:** `Semaphore` تعداد workflowهای فعال را محدود می‌کند؛ `browser_pool_size` تعداد پروسه‌های واقعی مرورگر است. هر run یک Context ایزوله دارد (cookie مشترک نمی‌شود).
- **Retry هوشمند نه کورکورانه:** خطا طبقه‌بندی می‌شود. `AssertionFailed`/`ConfigError` هرگز retry نمی‌شوند؛ Timeout در هر تلاش صبر بیشتری می‌گیرد (`timeout_growth`)؛ پاسخ 5xx یا خطای شبکه ⇒ reload؛ crash مرورگر ⇒ context جدید و ادامه از آخرین checkpoint.
- **Reload فقط برای stepهای امن** (`wait_for, wait_url, extract, assert_text`). برای `form/click/...` هرگز reload نمی‌شود، چون ممکن است POST را دوباره ارسال کند.
- **Checkpoint:** پس از هر step موفق، `next_step`، متغیرهای استخراج‌شده، URL و cookieها ذخیره می‌شود. `engine.run(spec, run_id=...)` اجرای ناتمام را ادامه می‌دهد. مقادیر ورودی (`variables`) و `{{env:X}}` **هرگز** در DB ذخیره نمی‌شوند.
- **Session:** `session_id` ⇒ `storage_state` ذخیره/بازیابی می‌شود (با TTL). با `auth_check` + `login_steps` اگر session منقضی شده باشد خودکار دوباره لاگین می‌شود.
- **تشخیص تغییر DOM (دو لایه):**
  1. *Self-healing:* `selector` می‌تواند فهرست باشد؛ با `text_hint` هم role/text/aria fallback ساخته می‌شود. استفاده از fallback در گزارش به‌عنوان warning می‌آید.
  2. *Fingerprint ساختاری:* اسکلت DOM (tag/id/role/name، بدون متن) با baseline ذخیره‌شده با Jaccard مقایسه می‌شود؛ زیر `dom_drift_threshold` هشدار (یا با `fail_on_drift` خطا).
- **انتظار برای عناصر داینامیک:** polling روی چند candidate + `MutationObserver` برای «DOM آرام شد»؛ سقف مطلق (`wait_for`) مانع گیر کردن run می‌شود.
- **خطا = مدرک:** screenshot + HTML + Playwright trace (`trace.zip`) فقط هنگام شکست ذخیره می‌شود.

## نمونه Workflow (چندمرحله‌ای)

```python
StepSpec(id="details", action="form", text_hint="Next", submit="#next1",
         fields=[FieldSpec(selector=["#name", "input[name=name]"], value="{{user}}"),
                 FieldSpec(selector="#email", value="{{user}}@example.com")])
StepSpec(id="wait-confirm", action="wait_for", selector="#summary")      # dynamic content
StepSpec(id="grab", action="extract", selector="#order-id", save_as="order_id")
```
`{{var}}` از `variables` یا مقادیر استخراج‌شده پر می‌شود؛ `{{env:APP_PASSWORD}}` از محیط.
Handler سفارشی: `@engine.register_handler("name")` و `StepSpec(action="custom", handler="name")`.

## توسعه
- **PostgreSQL:** `Storage` را (۱۱ coroutine) با asyncpg پیاده کنید و به `Engine(storage=...)` بدهید.
- **Proxy/Stealth/CAPTCHA:** عمداً بیرون از scope؛ از `launch_args` و `new_context` قابل افزودن است.
- **محدودیت:** resume، صفحه را با `last_url` (GET) بازمی‌گرداند؛ وضعیتی که فقط در حافظه‌ی صفحه‌ی بین-مرحله‌ای فرم نگه داشته می‌شود بازیابی نمی‌شود. برای چنین سایت‌هایی `checkpoint: false` بگذارید تا از ابتدای wizard تکرار شود.
