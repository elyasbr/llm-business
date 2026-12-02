# کلینیک سلامت | پایگاه دانش معنایی برای Exon

این پروژه رابط ثبت و مدیریت اسناد JSON و جست‌وجوی معنایی برای Exon را ارائه می‌کند. اسناد و بردارهای چندزبانه در **ChromaDB** ذخیره می‌شوند. سرویس **Knowledge Query** سؤال را دریافت می‌کند و اطلاعات کسب‌وکار، پزشک، تخصص یا خدمت را همراه با Action پیشنهادی برمی‌گرداند. داشبورد و رزروهای نسخهٔ اولیه نیز با SQLite در دسترس‌اند.

## راه‌اندازی سریع در ویندوز

پیش‌نیاز اجرای نمونه، **Python 3.12** است. دستورات زیر را در PowerShell و از پوشهٔ پروژه اجرا کنید.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-knowledge.txt
.\.venv\Scripts\python.exe -c "from knowledge_store import embedding_model; embedding_model()"
.\.venv\Scripts\python.exe web_dashboard.py --port 8080 --db-path clinic-demo.db
```

آماده‌سازی اول مدل، وزن‌های `intfloat/multilingual-e5-base` را از Hugging Face دریافت می‌کند. مدل پس از آن روی CPU اجرا می‌شود. در Linux یا macOS می‌توانید با `python3.12 -m venv .venv` محیط بسازید و در دستورهای نصب و اجرا از `.venv/bin/python` استفاده کنید.

| صفحه | آدرس محلی |
|---|---|
| Swagger پایگاه دانش و Exon | [`/docs/knowledge`](http://127.0.0.1:8080/docs/knowledge) |
| فایل OpenAPI پایگاه دانش | [`/api/v1/knowledge/openapi.json`](http://127.0.0.1:8080/api/v1/knowledge/openapi.json) |
| داشبورد کلینیک | [`/`](http://127.0.0.1:8080/) |
| Swagger رزرو و داشبورد | [`/docs`](http://127.0.0.1:8080/docs) |
| Swagger نمونهٔ پاسخ مبتنی بر کلیدواژه | [`/docs/assistant`](http://127.0.0.1:8080/docs/assistant) |

اگر پورت انتخاب‌شده اشغال باشد، آدرس واقعی در خروجی دستور اجرا چاپ می‌شود.

## تست با اطلاعات کلینیک مهر

فایل [`examples/mehr-clinic.json`](examples/mehr-clinic.json) یک سند کامل نمونه با خدمات، کارکنان، تخصص‌ها و کلیدواژه‌ها دارد. همین نمونه در Swagger آمادهٔ اجراست.

1. در Swagger، عملیات `POST /api/v1/knowledge/create` را باز کنید و با **Try it out** و **Execute** نمونه را ثبت کنید. شناسهٔ نمونه `business-1001` است.
2. برای بازخوانی کامل، `GET /api/v1/knowledge/document` را با `id=business-1001` اجرا کنید.
3. مسیر `POST /api/v1/knowledge/query` را با سؤال «کجا اکو قلب انجام می‌دهند؟» اجرا کنید. نتیجهٔ نمونه خدمت اکوکاردیوگرافی با Action برابر `SHOW_SERVICE` است.
4. برای ویرایش، نسخهٔ کامل سند را با همان `id` به `PUT /api/v1/knowledge/update` بدهید. برای حذف سند آزمایشی، `DELETE /api/v1/knowledge/delete` را با همان `id` اجرا کنید.

همین ثبت و جست‌وجو در PowerShell

```powershell
$root = 'http://127.0.0.1:8080/api/v1/knowledge'

Invoke-RestMethod -Method Post -Uri "$root/create" `
  -ContentType 'application/json; charset=utf-8' `
  -InFile './examples/mehr-clinic.json'

$body = @{
  query = 'کجا اکو قلب انجام می‌دهند؟'
  limit = 1
} | ConvertTo-Json -Compress

Invoke-RestMethod -Method Post -Uri "$root/query" `
  -ContentType 'application/json; charset=utf-8' -Body $body |
  ConvertTo-Json -Depth 10
```

## قرارداد API پایگاه دانش

| روش | مسیر | ورودی و رفتار |
|---|---|---|
| POST | `/api/v1/knowledge/create` | سند کامل JSON با `id` یکتا. سند و Embedding ثبت می‌شوند و تأیید با HTTP 201 برمی‌گردد. |
| GET | `/api/v1/knowledge/document?id=…` | بازخوانی کل JSON ذخیره‌شده با شناسهٔ سند. |
| PUT | `/api/v1/knowledge/update` | نسخهٔ کامل سند با `id` قبلی. محتوا و Embedding همان رکورد جایگزین می‌شوند. |
| DELETE | `/api/v1/knowledge/delete?id=…` | حذف سند و Embedding متناظر با شناسه. |
| POST | `/api/v1/knowledge/query` | سؤال `query` و تعداد اختیاری `limit` از ۱ تا ۱۰. پیش‌فرض ۳ است. |

در ثبت و ویرایش، `id` باید رشته‌ای بین ۱ تا ۲۵۶ نویسه باشد. سند می‌تواند فیلدهای اضافی و ساختار تودرتو داشته باشد. Query تا ۱۰۰۰ نویسه متن می‌پذیرد. شناسهٔ موجود در عملیات ثبت، HTTP 409 و شناسهٔ غایب در بازخوانی، ویرایش و حذف، HTTP 404 برمی‌گرداند.

### پاسخ Knowledge Query

خروجی شامل `action` و `results` است. هر نتیجه شناسه و نوع موجودیت، `document_id` سند منبع، زمینهٔ کسب‌وکار، دادهٔ مرتبط و `score` را دارد. امتیاز، شباهت کسینوسی است. Action پیشنهاد نمایش برای مصرف‌کنندهٔ API است.

| Action | کاربرد |
|---|---|
| `SHOW_BUSINESS` | اطلاعات کسب‌وکار یا کلینیک |
| `SHOW_DOCTOR` | پزشک یا متخصص مرتبط |
| `SHOW_SPECIALTY` | تخصص و شناسهٔ موارد مرتبط |
| `SHOW_SERVICE` | خدمت مرتبط |
| `NO_MATCH` | جست‌وجو با HTTP 200 انجام شده و `results` خالی است |

[نمونه‌های کامل درخواست، پاسخ و خطا در OpenAPI](dashboard/swagger/knowledge.openapi.json)

## تنظیمات و ماندگاری

| متغیر محیطی | کاربرد |
|---|---|
| `CLINIC_DB_PATH` | مسیر SQLite برای داشبورد و رزرو. گزینهٔ خط فرمان `--db-path` مسیر اجرای نمونه را تعیین می‌کند. |
| `CLINIC_CHROMA_PATH` | پوشهٔ ماندگار ChromaDB. پیش‌فرض کنار فایل SQLite با پسوند `.chroma` است. |
| `CLINIC_CHROMA_COLLECTION` | نام مجموعهٔ ChromaDB. پیش‌فرض `clinic_knowledge` است. |
| `CLINIC_API_KEY` | کلید دسترسی به API. پس از تنظیم آن، در Swagger گزینهٔ **Authorize** یا در برنامه هدر `X-API-Key` یا `Authorization: Bearer …` را به‌کار ببرید. |
| `CLINIC_DISABLE_AI_CHAT` | مقدار `1` بخش گفت‌وگوی مدل بیرونی را برای اجرای محلی داشبورد غیرفعال می‌کند. پایگاه دانش با مدل Embedding محلی اجرا می‌شود. |

در ChromaDB، هر سند با همان شناسه و محتوای کامل JSON حفظ می‌شود. Query ابتدا سندهای نزدیک را از Collection بازیابی می‌کند، سپس موارد درون سند مانند پزشک و خدمت را رتبه‌بندی می‌کند. برای اتصال به مجموعهٔ موجود، فرادادهٔ `embedding_model` مجموعه باید `intfloat/multilingual-e5-base` باشد. داده‌های زمان اجرا و کلیدهای دسترسی را در محیط اجرا نگه دارید.

## ساختار پروژه

| فایل یا پوشه | نقش |
|---|---|
| [`web_dashboard.py`](web_dashboard.py) | سرور HTTP، داشبورد و مسیرهای API |
| [`knowledge_store.py`](knowledge_store.py) | ذخیرهٔ JSON، تولید بردار و جست‌وجوی اسناد در ChromaDB |
| [`knowledge_query.py`](knowledge_query.py) | رتبه‌بندی موجودیت‌ها و تعیین Action پیشنهادی |
| [`clinic_db.py`](clinic_db.py) | اطلاعات و منطق رزرو در SQLite |
| [`dashboard/swagger/`](dashboard/swagger/) | Swagger UI و مشخصات OpenAPI |
| [`examples/mehr-clinic.json`](examples/mehr-clinic.json) | سند نمونه برای ثبت و آزمایش |

برای اجرای نسخه‌های صوتی و راه‌اندازی گسترده‌تر، [راهنمای Gemini](README_GEMINI.md)، [راهنمای تماس صوتی محلی](README_LOCAL.md) و [راهنمای فارسی پروژه](README_FA.md) را ببینید.
