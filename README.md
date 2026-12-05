# سرویس Knowledge برای Exon

سرویس مستقل مدیریت اسناد JSON و جست‌وجوی معنایی برای Exon. ChromaDB اصل سند و بردار متن را ذخیره می‌کند. Knowledge Query از روی سؤال فارسی یا چندزبانه، اطلاعات کسب‌وکار، پزشک، تخصص یا خدمت و `Action` پیشنهادی را برمی‌گرداند.

## اجرای سریع با Docker

روی ویندوز، Docker Desktop را باز کنید و مطمئن شوید Linux containers فعال است. این دستورها را در پوشهٔ همین نسخه اجرا کنید.

```powershell
docker.exe compose up -d --build
docker.exe compose ps
```

[Swagger](http://127.0.0.1:8080/docs/knowledge) و [مشخصات OpenAPI](http://127.0.0.1:8080/api/v1/knowledge/openapi.json) روی سیستم اجراکننده در دسترس‌اند. در لینوکس و macOS از `docker` استفاده کنید.

ساخت اول اتصال به رجیستری ایمیج و دریافت وابستگی‌های پایتون را لازم دارد. پس از شروع کانتینر، سرویس مدل `intfloat/multilingual-e5-base` را در پس‌زمینه آماده می‌کند. سرویس کامل بودن فایل‌ها را قبل از بارگذاری بررسی می‌کند. وزن‌ها حدود ۱٫۱ گیگابایت‌اند و اگر از قبل در کش باشند، دوباره دانلود نمی‌شوند.

```powershell
docker.exe compose logs -f knowledge
```

وقتی خط `Embedding model ready` را دیدید و [مسیر `/readyz`](http://127.0.0.1:8080/readyz) مقدار `READY` را برگرداند، تست **Create** و **Query** را شروع کنید. هنگام آماده‌سازی این درخواست‌ها `503` با وضعیت `MODEL_LOADING` می‌دهند. `MODEL_UNAVAILABLE` یعنی آماده‌سازی شکست خورده و جزئیات در گزارش Docker است. اگر مدل ناقص باشد، گزارش نام فایل‌های ناقص یا موجودنبودن آن‌ها را نشان می‌دهد.

### استفاده از فایل‌های آمادهٔ مدل

اگر دانلود روی شبکهٔ Docker کامل نمی‌شود، فایل‌های [مدل E5](https://huggingface.co/intfloat/multilingual-e5-base/tree/d128750597153bb5987e10b1c3493a34e5a4502a) را در پوشهٔ `embedding-model` کنار `compose.yaml` بگذارید. فایل‌های `model.safetensors`، `config.json`، `tokenizer.json`، `tokenizer_config.json`، `special_tokens_map.json` و `sentencepiece.bpe.model` باید مستقیماً داخل این پوشه باشند. Compose این پوشه را خودکار در اختیار کانتینر می‌گذارد. برای اینکه اجرای آزمایشی فقط از همان پوشه استفاده کند، فایل تکمیلی Compose را هم بدهید.

```powershell
docker.exe compose -f compose.yaml -f compose.model.yaml up -d --build
docker.exe compose -f compose.yaml -f compose.model.yaml logs -f knowledge
```

ایمیج پایه به‌صورت پیش‌فرض از GitHub Container Registry دریافت می‌شود. در صورت نیاز می‌توانید رجیستری پایه را با `PYTHON_IMAGE` عوض کنید. نمونه با Docker Hub در PowerShell:

```powershell
$env:PYTHON_IMAGE = 'python:3.12-slim-bookworm'
docker.exe compose up -d --build
```

### خطای دریافت PyTorch

در مرحلهٔ اول ساخت، فقط بستهٔ CPU پایتورچ از شاخص PyTorch یا فایل محلی نصب می‌شود. در مرحلهٔ بعد، pip همهٔ وابستگی‌ها از جمله `setuptools` را از PyPI دریافت و با `pip check` بررسی می‌کند.

ساخت Docker به‌صورت پیش‌فرض شاخص CPU را از `download-r2.pytorch.org` می‌خواند و برای هر درخواست pip تا ۹۰ ثانیه فرصت می‌دهد. اگر مسیر پیش‌فرض روی شبکهٔ شما پاسخ نداد، می‌توانید `TORCH_INDEX_URL` را در `.env` تنظیم کنید. برای نمونه، جهت استفاده از آدرس اصلی PyTorch در PowerShell:

```powershell
$env:TORCH_INDEX_URL = 'https://download.pytorch.org/whl/cpu'
docker.exe compose up -d --build
```

پیام `ReadTimeoutError` پیش از `No matching distribution found` معمولاً یعنی pip نتوانسته فهرست بسته‌ها را دریافت کند. تنظیم پروکسی Docker Desktop و دسترسی شبکهٔ آن به شاخص انتخاب‌شده را بررسی کنید.

اگر شاخص PyTorch در دسترس نبود، فایل wheel نسخهٔ CPU متناسب با Python 3.12 و معماری کانتینر را در `wheelhouse/` بگذارید و فقط نام فایل را در `TORCH_WHEEL` تنظیم کنید. در این حالت نصب PyTorch از همان فایل انجام می‌شود و سایر وابستگی‌ها همچنان از PyPI دریافت می‌شوند. نمونه برای Docker لینوکسی روی x86-64:

```powershell
$env:TORCH_WHEEL = 'torch-2.15.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl'
docker.exe compose up -d --build
```

## تست با دادهٔ نمونه

1. در Swagger، `POST /api/v1/knowledge/create` را با **Try it out** باز کنید. سند [کلینیک مهر](examples/mehr-clinic.json) از قبل در بدنه آماده است. با **Execute** آن را ثبت کنید. پاسخ موفق `201` است. اگر قبلاً با همان شناسه ثبت کرده‌اید، `409` می‌گیرید.
2. `POST /api/v1/knowledge/query` را با `{"business_id":"business-1001","query":"محمدی","limit":1}` اجرا کنید. پاسخ نمونه `SHOW_DOCTOR` و «دکتر علی محمدی» است.
3. `GET /api/v1/knowledge/document` را با `id=business-1001` اجرا کنید تا JSON ذخیره‌شده را ببینید.
4. برای تمرین ویرایش و حذف، یک کپی از نمونه با `id` و `business_id` برابر `business-test-call` ثبت کنید. در `PUT /api/v1/knowledge/update` کل سند را با همان شناسه و یک توضیح تازه بفرستید. تغییر را با `GET` بررسی کنید. سپس در `DELETE /api/v1/knowledge/delete` فقط `business-test-call` را وارد کنید. `GET` با همین شناسه پس از حذف باید `404` بدهد.

## رزرو نوبت

Exon می‌تواند متن پیاده‌شدهٔ تماس را در فیلد `query` همان مسیر `POST /api/v1/knowledge/query` بفرستد. سؤال‌های واضح نوبت‌دهی مثل «اولین وقت خالی برای چه ساعتیه؟» به مکالمهٔ رزرو هدایت می‌شوند. اگر Exon نوع درخواست را از قبل می‌داند، `"mode":"reservation"` را بفرستد. جست‌وجوی پزشک، قیمت و خدمات همچنان پاسخ JSON با `results` دارد.

برای تست در Swagger، در بخش Knowledge Query نمونهٔ «رزرو | بررسی ساعت ۹» را اجرا کنید. در اولین پیام `session_id` را حذف کنید. مقدار هدر `X-Reservation-Session` را از پاسخ بردارید و در همهٔ درخواست‌های بعدی همین تماس در فیلد `session_id` بفرستید. مثلاً برای قبول ساعت پیشنهادی `{"query":"بله","session_id":"<شناسهٔ واقعی مکالمه>"}` را ارسال کنید. پاسخ را طبق هدر `Content-Type` بخوانید. `text/plain` متن آمادهٔ پخش است و `application/json` همراه با هدر `Content-Disposition` فایل درخواست رزرو است.

مسیر `POST /api/v1/reservation/turn` نیز برای همان مکالمه در دسترس است و متن را در `message` می‌گیرد. در هر دو مسیر می‌توان `business_id`، `doctor_id`، `date`، `time`، `slot_id` و `patient` با فیلدهای `full_name` و `mobile` را ساختاریافته فرستاد.

1. زمان یا پزشک مدنظر را بفرستید. سرویس اولین زمان خالی را پیشنهاد می‌دهد. اگر ساعت درخواستی پر باشد، زمان جایگزین را به صورت متن اعلام می‌کند.
2. بعد از پذیرش زمان، نام کامل و موبایل بیمار گرفته می‌شود. سپس خلاصهٔ نوبت و درخواست تأیید نهایی به صورت متن برمی‌گردد.
3. با «خیر»، مکالمه با پاسخ متنی تمام می‌شود. با «بله» در مرحلهٔ تأیید نهایی، `reservation.json` در پاسخ HTTP با `Content-Type: application/json` و `Content-Disposition: attachment` برمی‌گردد. فایل دارای `action: BOOK_APPOINTMENT`، `request_id`، شناسهٔ کسب‌وکار، پزشک، نوبت، تاریخ، ساعت، نام و موبایل بیمار است. سیستم مقصد می‌تواند `request_id` را برای جلوگیری از اجرای تکراری استفاده کند. ثبت نهایی نوبت در سیستم رزرو مقصد انجام می‌شود.

برنامهٔ نوبت‌دهی را از سیستم نوبت‌دهی خودتان در قالب `examples/appointment-slots.example.json` فراهم کنید. با `docker compose`، فایل را در `reservation-config/slots.json` قرار دهید و در `.env` کپی پروژه `CLINIC_RESERVATION_SCHEDULE=/opt/reservation-config/slots.json` را تنظیم کنید. زمان‌ها ISO 8601 با اختلاف زمانی‌اند و `available: false` وقت پر را مشخص می‌کند. فایل نمونه برای تمرین است. برای اجرای مستقیم Python، متغیر `CLINIC_RESERVATION_SCHEDULE` را به مسیر فایل خودتان تنظیم کنید. نشست‌ها در SQLite با مهلت ۲۴ ساعته نگهداری می‌شوند و فایل انتشار فقط حاوی کد، مستندات و دادهٔ نمونه است.

## قرارداد API پایگاه دانش

| روش | مسیر | ورودی و رفتار |
|---|---|---|
| POST | `/api/v1/knowledge/create` | سند کامل JSON با `id` یکتا. سند و Embedding ثبت می‌شوند و تأیید با HTTP 201 برمی‌گردد. |
| GET | `/api/v1/knowledge/document?id=…` | بازخوانی کل JSON ذخیره‌شده با شناسهٔ سند. |
| PUT | `/api/v1/knowledge/update` | نسخهٔ کامل سند با `id` قبلی. محتوا و Embedding همان رکورد جایگزین می‌شوند. |
| DELETE | `/api/v1/knowledge/delete?id=…` | حذف سند و Embedding متناظر با شناسه. |
| POST | `/api/v1/knowledge/query` | شناسهٔ اختیاری `business_id`، سؤال `query` و تعداد اختیاری `limit` از ۱ تا ۱۰. پیش‌فرض ۳ است. برای نوبت‌دهی به بخش رزرو نوبت مراجعه کنید. |

در ثبت و ویرایش، `id` باید رشته‌ای بین ۱ تا ۲۵۶ نویسه باشد. سند می‌تواند فیلدهای اضافی و ساختار تودرتو داشته باشد. Query تا ۱۰۰۰ نویسه متن می‌پذیرد. شناسهٔ موجود در عملیات ثبت، HTTP 409 و شناسهٔ غایب در بازخوانی، ویرایش و حذف، HTTP 404 برمی‌گرداند.

### محدودهٔ جست‌وجو و داده‌های کلینیک

Exon می‌تواند `business_id` درمانگاه یا بیمارستان را همراه سؤال بفرستد. اگر این فیلد حذف شود، کل ChromaDB جست‌وجو می‌شود. شناسهٔ معتبرِ ناشناخته با `NO_MATCH` پاسخ می‌گیرد و مقدار خالی، `null` یا نامعتبر `400` می‌گیرد. وقتی سؤال نام مشخص کلینیک دارد، فقط همان کسب‌وکار بررسی می‌شود. برای مثال، «کلینیک سعیدی» در مجموعه‌ای که تنها کلینیک مهر را دارد `NO_MATCH` برمی‌گرداند.

اسناد قدیمیِ فاقد فراداده هنگام بازشدن Collection دسته‌بندی می‌شوند. اگر سند `business_id` نداشته باشد، شناسهٔ همان سند محدودهٔ خودش است. در ورود مستقیم به ChromaDB نیز `business_id` را هم در بدنهٔ سند و هم در `metadatas` هر رکورد بگذارید.

| فیلد | کاربرد |
|---|---|
| `contract_parties` | فهرست طرف‌های قرارداد کسب‌وکار، شامل `id` و `name`. |
| `services[].price` | نرخ عمومی خدمت با دو مبلغ `IRR` و `USD`. ۳۰۰٬۰۰۰ تومان برابر ۳٬۰۰۰٬۰۰۰ ریال است. دلار به‌صورت مبلغ مستقل ثبت می‌شود. |
| `services[].contract_parties` | آرایهٔ طرف‌های قرارداد خودِ خدمت با `id` و `name`. شناسه‌های رشته‌ای در اسناد قدیمی هم پشتیبانی می‌شوند. |
| `staff[].supported_organizations` | شناسهٔ سازمان‌های پشتیبانی‌شده توسط همان پزشک. |
| `staff[].service_prices` | نرخ اختصاصی پزشک، شامل `service_id` و `price`. شناسه باید در `services` همان پزشک باشد. |
| `staff[].specialty` و `services[].specialty` | آرایهٔ نام تخصص‌ها. رشته‌های قدیمی هنگام نمایش Query به آرایه تبدیل می‌شوند. |
| `staff[].last_name` | نام خانوادگی برای جست‌وجوی مستقیم. در سندهای قدیمی، آخرین بخش نام نمایشی برای تطبیق استفاده می‌شود. |

مبلغ‌های ریال و دلار در `results[].asset.price` به‌صورت آرایهٔ عددی می‌آیند. «قیمت خدمات قلب و عروق» خدمات مرتبط با آن تخصص را همراه نرخشان برمی‌گرداند. «قیمت ویزیت دکتر محمدی چقدره؟» خدمت مرتبطِ همان پزشک و نرخ اختصاصی او را برمی‌گرداند و نرخ عمومی در صورت نبود تعرفهٔ اختصاصی استفاده می‌شود. آرایهٔ خالی یعنی قیمت ثبت نشده است. برای نتیجهٔ پزشک، `asset.services` قیمت، تخصص و طرف‌های قرارداد هر خدمت را دارد. قیمت‌های نمونه صرفاً برای تست هستند.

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

برای تغییر تنظیمات Compose، `.env.example` را در یک فایل به نام `.env` کپی کنید.

| متغیر | کاربرد |
|---|---|
| `KNOWLEDGE_PORT` | پورت میزبان؛ پیش‌فرض `8080`. |
| `CLINIC_API_KEY` | کلید اختیاری API. پس از فعال‌سازی، از **Authorize** در Swagger، هدر `X-API-Key` یا `Authorization: Bearer …` استفاده کنید. |
| `CLINIC_CHROMA_COLLECTION` | نام مجموعه؛ پیش‌فرض `clinic_knowledge`. |
| `HF_HUB_OFFLINE` | پس از دریافت کامل مدل، با مقدار `1` مدل از کش خوانده می‌شود. |
| `HF_HUB_DOWNLOAD_TIMEOUT` | مهلت خواندن پاسخ دانلود مدل، پیش‌فرض ۶۰ ثانیه. |
| `HF_HUB_DISABLE_XET` | با مقدار پیش‌فرض `1` دانلود از مسیر HTTP انجام می‌شود. |
| `PYTHON_IMAGE` | آدرس ایمیج پایه برای ساخت در صورت نیاز. |
| `TORCH_INDEX_URL` | آدرس شاخص بسته‌های CPU پای‌تورچ. |

Docker volume به نام `knowledge-data` داده‌های ChromaDB و `model-cache` کش Hugging Face را نگه می‌دارد. `docker compose down` کانتینر را متوقف و داده‌ها را حفظ می‌کند. گزینهٔ `-v` این volumeها و داده‌های آن‌ها را حذف می‌کند.

برای اجرا بدون Docker با Python 3.12، `python -m pip install -r requirements-knowledge.txt` و سپس `python knowledge_server.py` را اجرا کنید. برای انتخاب جای ذخیرهٔ این حالت، از `CLINIC_CHROMA_PATH` استفاده کنید. مسیر پیش‌فرض `knowledge.chroma` است.

## تست مشترک از شبکهٔ دیگر

- اگر هر نفر روی سیستم خودش تست می‌کند، همین سورس را روی هر دو سیستم اجرا کنید. هر نفر Swagger محلی و دیتابیس خودش را دارد.
- برای تست روی **یک دیتابیس مشترک**، Swagger را روی یک میزبان اجرا کنید و از ابزار دسترسی خصوصی تیم یا سرور آزمایشی HTTPS استفاده کنید. Compose پورت را روی `127.0.0.1` منتشر می‌کند. برای نمونه اگر هر دو به یک شبکهٔ Tailscale دسترسی دارید، روی میزبان `tailscale serve 8080` را بزنید و لینک HTTPS خروجی را همراه `/docs/knowledge` در اختیار همکار قرار دهید. هنگام دسترسی از راه دور `CLINIC_API_KEY` را تنظیم کنید و از دادهٔ نمونه برای دمو استفاده کنید.
- برای تماس فوری، یک نفر Swagger محلی را اجرا کند و صفحه‌اش را به اشتراک بگذارد. نفر دوم می‌تواند سؤال و ورودی تست را در لحظه پیشنهاد بدهد.

## فایل‌های سرویس

| فایل | نقش |
|---|---|
| `knowledge_server.py` | ورودی HTTP مستقل و Swagger UI |
| `knowledge_store.py` | ذخیرهٔ سند، تولید بردار و بازیابی از ChromaDB |
| `knowledge_query.py` و `knowledge_text.py` | رتبه‌بندی نتایج، عادی‌سازی متن و انتخاب Action |
| `knowledge_assets.py` | اعتبارسنجی ارز، قیمت خدمات و شناسهٔ طرف‌های قرارداد |
| `dashboard/swagger/` | رابط Swagger و مشخصات API |
| `examples/mehr-clinic.json` | دادهٔ نمونه برای ثبت و آزمایش |
| `Dockerfile` و `compose.yaml` | ساخت و اجرای سرویس همراه با فضای ماندگار داده و مدل |
