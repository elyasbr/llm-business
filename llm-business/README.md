# سرویس Knowledge برای Exon

سرویس مستقل مدیریت اسناد JSON و جست‌وجوی معنایی برای Exon. ChromaDB اصل سند و بردار متن را ذخیره می‌کند. Knowledge Query از روی سؤال فارسی یا چندزبانه، اطلاعات کسب‌وکار، پزشک، تخصص یا خدمت و `Action` پیشنهادی را برمی‌گرداند.

## اجرای دموی آماده با Docker

با Docker Desktop در حالت Linux containers یا Docker Engine همراه Compose، در پوشهٔ مخزن این دستور را اجرا کنید.

```bash
docker compose up -d --build --wait knowledge-demo
```

پس از پایان دستور، [Swagger دمو](http://127.0.0.1:8089/docs/knowledge) را باز کنید. سند کلینیک مهر و برنامهٔ نمونهٔ پزشکان خودکار بارگذاری می‌شوند. نمونه‌های **ساختاریافته ۱ و ۲** در `POST /api/v1/reservation/turn` پیشنهاد ساعت و تأیید را نشان می‌دهند. برای ذخیره در همان تب، نمونهٔ **۴ | ثبت نهایی نوبت با `request_id`** را در `POST /api/v1/reservation/bookings` اجرا کنید. در همین تب شناسهٔ آخرین مکالمه خودکار در نمونه‌ها جایگزین می‌شود.

دمو تنها روی همین سیستم باز می‌شود و دادهٔ آزمایشی آن با توقف کانتینر پاک می‌شود. در اجرای اول، دانلود وابستگی‌ها و مدل ممکن است چند دقیقه طول بکشد. کش مدل از اجرای قبلی دوباره استفاده می‌شود.

## اجرای سرویس Knowledge با E5 روی Ollama

از پوشهٔ `llm-business`، نسخهٔ آزمایشی API را با Ollama، ChromaDB و MongoDB بالا بیاورید.

```bash
docker compose -f compose.ollama.yaml --profile bundled-ollama up -d --build --wait --wait-timeout 2700
```

سرویس Ollama در اولین اجرا مدل `hf.co/tatsuyaaaaaaa/multilingual-e5-base-gguf:BF16` را می‌گیرد و آن را در volume `ollama_data` نگه می‌دارد. [Swagger رزرو](http://127.0.0.1:8091/docs/knowledge) روی همان میزبان در دسترس است. [آمادگی API](http://127.0.0.1:8091/readyz) پس از تولید بردار آزمایشی و آماده شدن کالکشن، پاسخ ۲۰۰ می‌دهد.

پورت پیش‌فرض Ollama کانتینری ۱۱۴۳۴ و پورت ChromaDB روی میزبان ۸۰۰۰ است. هر دو روی loopback میزبان منتشر می‌شوند. اگر پورتی اشغال است، `ELHAM_OLLAMA_PORT` یا `ELHAM_CHROMA_PORT` را تنظیم کنید. ایمیج پیش‌فرض ChromaDB نسخهٔ آزمایش‌شدهٔ `1.5.9` است و با `CHROMA_IMAGE` قابل تنظیم است.

روی ویندوز، از پوشهٔ `llm-business` و با Docker Desktop روشن، `.\Start-Elham.bat` را اجرا کنید. اگر Ollama محلی فعال باشد، همین فایل مدل را در صورت نیاز روی آن نصب می‌کند. اگر Ollama محلی در دسترس نباشد، پروفایل کانتینری مدل را آماده می‌کند.

### استفاده از Ollama نصب‌شده

یک‌بار این دستور را روی میزبان Ollama اجرا کنید.

```bash
ollama pull hf.co/tatsuyaaaaaaa/multilingual-e5-base-gguf:BF16
```

`CLINIC_OLLAMA_URL` را در محیط Compose روی آدرس داخلی قابل‌دسترسی از کانتینر API بگذارید. در Docker Desktop، اگر Ollama ویندوز از کانتینر در دسترس باشد، نمونهٔ PowerShell این است.

```powershell
$env:CLINIC_OLLAMA_URL = 'http://host.docker.internal:11434'
docker compose -f compose.ollama.yaml up -d --build --wait
```

این Compose به‌طور پیش‌فرض روی CPU و با دادهٔ نمونه و volume اختصاصی اجرا می‌شود. برای تعیین تعداد لایه‌های GPU، مقدار `CLINIC_OLLAMA_NUM_GPU` را روی میزبان سازگار تنظیم کنید. برای استفاده از اسناد واقعی، یک کالکشن تازه بسازید و سندها را با همین مدل دوباره وارد کنید. `ELHAM_OLLAMA_COLLECTION` نام کالکشن را تعیین می‌کند. مقدار خالی `ELHAM_OLLAMA_DEMO_SEED` بارگذاری دادهٔ دمو را غیرفعال می‌کند. `ELHAM_OLLAMA_SCHEDULE` فایل برنامهٔ واقعی و `ELHAM_OLLAMA_PATIENT_API_KEY` کلید پروندهٔ بیماران را مشخص می‌کنند.

## اجرای سرویس اصلی با Docker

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
2. `POST /api/v1/knowledge/query` را با `{"business_id":"business-1001","query":"محمدی","limit":1}` اجرا کنید. پاسخ نمونه `TEXT` با پیام «دکتر علی محمدی، تخصص قلب و عروق» است.
3. `GET /api/v1/knowledge/document` را با `id=business-1001` اجرا کنید تا JSON ذخیره‌شده را ببینید.
4. برای تمرین ویرایش و حذف، یک کپی از نمونه با `id` و `business_id` برابر `business-test-call` ثبت کنید. در `PUT /api/v1/knowledge/update` کل سند را با همان شناسه و یک توضیح تازه بفرستید. تغییر را با `GET` بررسی کنید. سپس در `DELETE /api/v1/knowledge/delete` فقط `business-test-call` را وارد کنید. `GET` با همین شناسه پس از حذف باید `404` بدهد.

## پروندهٔ مستقل بیماران

قبل از رزرو می‌توانید مشخصات بیمار را با **پروندهٔ بیماران → ثبت مشخصات بیمار پیش از رزرو** در Swagger وارد کنید. `POST /api/v1/patients` نام کامل، کد ملی و موبایل را ذخیره می‌کند و `patient_id` می‌دهد. `GET /api/v1/patients/{patient_id}` پرونده را با همان شناسه بازخوانی می‌کند.

در Docker اصلی، پرونده‌ها در `/data/patients/patients.sqlite3` داخل ولوم `patient-data` می‌مانند. اطلاعات نوبت در فایل SQLite و ولوم رزرو ذخیره می‌شود. وقتی پروندهٔ بیماران فعال است، سرویس هنگام ثبت نوبت جدید مشخصات را می‌گیرد و فقط شناسهٔ داخلی پرونده را به نوبت پیوند می‌دهد.

برای استفاده در سرویس اصلی، `CLINIC_PATIENT_API_KEY` را در `.env` تنظیم کنید و از بخش **Authorize** با کلید `PatientApiKeyAuth` وارد شوید. در Swagger دموی محلی، کلید آزمایشی خودکار تنظیم می‌شود. پرونده‌های دمو با توقف کانتینر پاک می‌شوند.

## رزرو نوبت

مسیر `POST /api/v1/knowledge/query` سؤال Exon را در فیلد `query` می‌گیرد. جست‌وجوی مستقیم با نام، نام خانوادگی یا شناسهٔ پزشک روی فیلدهای هویتی پزشکان انجام می‌شود. اگر تنها یک پزشک مطابقت داشته باشد، سرور در هدر `X-Reservation-Session` شناسهٔ مکالمهٔ همان پزشک را می‌دهد.

در مسیر `POST /api/v1/reservation/turn` از `message` یا ورودی ساختاریافتهٔ `appointment` استفاده کنید. در مسیر Query هم می‌توانید `query` یا همین ورودی ساختاریافته را بفرستید.

### تست مکالمه از «نوبت میخواستم»

در دستور `POST /api/v1/knowledge/query` نمونه‌های **۱، ۲ و ۳** را اجرا کنید. ابتدا سرویس نام پزشک را می‌پرسد و بعد وقت همان پزشک را پیشنهاد می‌دهد. اگر سرویس پروندهٔ بیمار فعال باشد، بعد از تأیید، نام و نام خانوادگی، کد ملی و شماره موبایل را با همان `session_id` در `query` با ویرگول یا در آبجکت `patient` بفرستید. سرویس پس از پذیرش مشخصات `request_id` می‌دهد. در همان تب Swagger، زیر عنوان **رزرو نوبت**، عملیات **ثبت نهایی نوبت** قرار دارد.

### پیشنهاد، تأیید و ثبت نوبت

۱. مشخصات نوبت را به `POST /api/v1/reservation/turn` بفرستید.

```json
{
  "appointment": {
    "business_id": "business-1001",
    "doctor_id": "person-501",
    "date": "2030-01-02",
    "time": "10:00"
  }
}
```

۲. سرویس وقت قابل رزرو را با `TEXT` پیشنهاد می‌دهد. برای تأیید، `confirmed: true` و `session_id` را از هدر `X-Reservation-Session` بفرستید. `confirmed: false` مکالمه را لغو می‌کند. اگر پروندهٔ بیماران فعال باشد، بعد از تأیید، مشخصات را در `message` با ویرگول یا در آبجکت `patient` با همان `session_id` بفرستید. `BOOK_APPOINTMENT` آرایهٔ نوبت و `request_id` را برای ثبت نهایی برمی‌گرداند.

۳. `POST /api/v1/reservation/bookings` را با `{"request_id":"<شناسه از پاسخ تأیید>"}` صدا بزنید. پاسخ `201` با وضعیت `BOOKED` یعنی نوبت در SQLite ثبت شده و پیام نهایی برای کاربر آماده است. تکرار شناسهٔ ثبت‌شده همان نتیجه را با `200` برمی‌گرداند. اگر وقت پیش از ثبت عوض شود یا قبلاً ثبت شده باشد، سرویس `409` برمی‌گرداند. در Compose اصلی، رزروها در ولوم `reservation-data` می‌مانند.

تاریخ‌ها در متن مکالمه و پیام ثبت نهایی با تقویم شمسی نمایش داده می‌شوند. فیلد `date` در ورودی ساختاریافته و آرایهٔ خروجی همچنان ISO میلادی است.

### اصلاح نوبت ثبت‌شده

اگر کاربر گفت «نوبت منو اشتباهی ثبت کردی»، سرویس با شناسهٔ همان مکالمه نوبت را پیدا می‌کند یا کد پیگیری را می‌پرسد. سامانه می‌تواند همین کار را با `POST /api/v1/reservation/reschedule` و `booking_id` انجام دهد. `booking_id` همان `request_id` نوبت ثبت‌شده است.

شناسهٔ مکالمهٔ جدید را از `X-Reservation-Session` بگیرید. روز یا ساعت جدید را در Query یا `POST /api/v1/reservation/turn` بفرستید و پس از پیشنهاد، وقت را تأیید کنید. برای ثبت جابه‌جایی، `request_id` جدید را به `POST /api/v1/reservation/bookings` بدهید. نتیجهٔ موفق `RESCHEDULED` است. نوبت و کد پیگیری قبلی تا ثبت موفق وقت تازه معتبرند و تکرار درخواست اصلاح، جابه‌جایی دوباره ایجاد نمی‌کند.

### قرارداد خروجی برای سامانهٔ مقصد

بعد از تأیید، مقدار `json` در پاسخ `BOOK_APPOINTMENT` به شکل زیر است. این آرایه یک آیتم برای نوبت تأییدشده دارد.

```json
[
  {
    "businessId": "business-1001",
    "date": "2030-01-02",
    "timeTemplate": {
      "timeId": "time-mehr-demo-1030",
      "time": 1030
    },
    "reserve": {
      "branchStaffId": "branch-staff-mehr-501",
      "serviceId": "service-101",
      "cost": [
        {
          "price": "3500000",
          "asset": "IRR"
        },
        {
          "price": "110",
          "asset": "USD"
        }
      ],
      "useVoucher": false
    }
  }
]
```

`businessId` و `date` از نوبت انتخاب‌شده می‌آیند. `timeTemplate` و `reserve` را در فیلد `strategy` همان ردیف برنامه تنظیم کنید. مقدار `time` بدون تبدیل از برنامه خوانده می‌شود و `1030` قرارداد دادهٔ نمونه است. شناسهٔ شعبهٔ پزشک، شناسهٔ خدمت، مقادیر قیمت و دارایی و وضعیت ووچر عین دادهٔ برنامه هستند. نوبت بدون این اطلاعات برای ثبت پیشنهاد نمی‌شود.

برنامهٔ نوبت‌دهی را از سیستم نوبت‌دهی خودتان در قالب `examples/appointment-slots.example.json` فراهم کنید. با `docker compose`، فایل را در `reservation-config/slots.json` قرار دهید و در `.env` کپی پروژه `CLINIC_RESERVATION_SCHEDULE=/opt/reservation-config/slots.json` را تنظیم کنید. زمان‌ها ISO 8601 با اختلاف زمانی‌اند و `available: false` وقت پر را مشخص می‌کند. فایل نمونه برای تمرین است. برای اجرای مستقیم Python، متغیر `CLINIC_RESERVATION_SCHEDULE` را به مسیر فایل خودتان تنظیم کنید. نشست‌های مکالمه در SQLite با مهلت ۲۴ ساعته نگهداری می‌شوند و فایل انتشار فقط حاوی کد، مستندات و دادهٔ نمونه است.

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

Exon می‌تواند `business_id` درمانگاه یا بیمارستان را همراه سؤال بفرستد. اگر این فیلد حذف شود، کل ChromaDB جست‌وجو می‌شود. شناسهٔ معتبرِ ناشناخته با پیام نبود نتیجه پاسخ می‌گیرد و مقدار خالی، `null` یا نامعتبر `400` می‌گیرد. وقتی سؤال نام مشخص کلینیک دارد، فقط همان کسب‌وکار بررسی می‌شود. برای مثال، «کلینیک سعیدی» در مجموعه‌ای که تنها کلینیک مهر را دارد `NO_MATCH` برمی‌گرداند.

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

در پاسخ متنی Exon قیمت‌های ریال و دلار با خط تیره از هم جدا می‌شوند. «قیمت خدمات قلب و عروق» خدمات مرتبط با آن تخصص را همراه نرخشان نمایش می‌دهد. «قیمت ویزیت دکتر محمدی چقدره؟» نرخ اختصاصی پزشک را در صورت وجود و در غیر این صورت نرخ عمومی خدمت را نمایش می‌دهد. برای انتخاب صریح جست‌وجو، `"mode":"knowledge"` را بفرستید.

[نمونه‌های کامل درخواست، پاسخ و خطا در OpenAPI](dashboard/swagger/knowledge.openapi.json)

### تاریخچهٔ گفت‌وگو در MongoDB

هر درخواست پذیرفته‌شده به `POST /api/v1/knowledge/query` و پاسخ JSON آن با همان `chat-id` در مجموعهٔ `conversation_turns` ثبت می‌شود. در Compass پایگاه `elham` را باز کنید، روی `chat_id` فیلتر بگذارید و `created_at` و سپس `_id` را صعودی مرتب کنید. `user_message` و `assistant_message` متن‌ها را نشان می‌دهند. `request_json` و `response` بدنه‌ها را نگه می‌دارند. اگر ذخیرهٔ تاریخچه ممکن نباشد، API خطای `503 CHAT_STORAGE_UNAVAILABLE` برمی‌گرداند. ردیف `pending` یعنی درخواست ثبت شده و ثبت پاسخ هنوز تأیید نشده است.

تاریخچه ممکن است اطلاعات بیمار داشته باشد. دسترسی مجموعه را به کاربران مجاز محدود کنید. نشست و وضعیت رزرو از مسیر فعلی SQLite خوانده می‌شوند.

تا پایان گفت‌وگو، هر نوبت در جدول `active_conversation_turns` در SQLite و مجموعه‌ای به نام `chat-<chat-id>` در نمونهٔ جداگانهٔ ChromaDB هم ثبت می‌شود. پس از دریافت آخرین پاسخ، مدیر `POST /api/v1/knowledge/chat/close` را با بدنهٔ `{"chat-id":"<شناسه>"}` می‌فرستد. پاسخ `CHAT_CLOSED` تأیید می‌کند که نسخه‌های فعال همان گفت‌وگو پاک شده‌اند و متن سؤال و جواب در MongoDB باقی مانده است. درخواست پایان قابل تکرار است. نشست عملیاتی، نوبت و پروندهٔ بیمار با پایان گفت‌وگو حذف نمی‌شوند.

### خروجی گفت‌وگو برای مدیر

در MongoDB، مجموعهٔ `conversations` برای هر `chat-id` یک سند گروه‌بندی‌شده با `business-id`، آرایهٔ `content` و `action` کلی دارد. هر سؤال و جواب در `content` یک عضو جدا با `role` و `action` خودش است. `BOOKED` پس از ثبت قطعی نوبت و `RESCHEDULED` پس از ثبت قطعی جابه‌جایی ثبت می‌شود. رد درخواست، `REJECTED` است و پایان گفت‌وگوی بدون نتیجهٔ دیگر، `NO_RESULT`. پیش از مشخص شدن نتیجه، مقدار `IN_PROGRESS` است.

مدیر نتیجه را از `GET /api/v1/management/conversations/{chat_id}` با هدر `X-Manager-API-Key` می‌خواند. مقدار کلید از `CLINIC_MANAGER_API_KEY` می‌آید. در نتیجهٔ رزرو، `patient` شامل مشخصات ثبت‌شده و تاریخ شمسی فارسی در `reservation_date` است. ورودی مشخصات می‌تواند نام، نام خانوادگی و نام پدر را در کلیدهای `first_name`، `last_name` و `father_name` بفرستد. درخواست‌های قدیمی با `full_name` هم پذیرفته می‌شوند و نام پدر واردنشده با `null` برمی‌گردد.

تاریخچهٔ کامل در `conversation_turns` هم نگهداری می‌شود. برای گفت‌وگویی که به حد اندازهٔ سند BSON نزدیک شود، API آرایهٔ کامل را از همین مجموعه می‌خواند.

### MongoDB مستقل برای توسعه

`compose.mongo.yaml` یک MongoDB مستقل با فضای دادهٔ ماندگار روی پورت محلی `27018` بالا می‌آورد. یک فایل محیط محلی با `ELHAM_MONGO_USER` و `ELHAM_MONGO_PASSWORD` به Compose بدهید و `docker compose --env-file <env-file> -f compose.mongo.yaml up -d` را اجرا کنید. در اجرای Python روی میزبان، `CLINIC_MONGODB_URI` را به `mongodb://<user>:<password>@127.0.0.1:27018/?authSource=admin` و در Docker Desktop، به آدرس `host.docker.internal:27018` با همان اعتبار ورود تنظیم کنید.

## تنظیمات و ماندگاری

برای تغییر تنظیمات Compose، `.env.example` را در یک فایل به نام `.env` کپی کنید.

| متغیر | کاربرد |
|---|---|
| `KNOWLEDGE_PORT` | پورت میزبان؛ پیش‌فرض `8080`. |
| `CLINIC_API_KEY` | کلید اختیاری API. پس از فعال‌سازی، از **Authorize** در Swagger، هدر `X-API-Key` یا `Authorization: Bearer …` استفاده کنید. |
| `CLINIC_CHROMA_COLLECTION` | نام مجموعه؛ پیش‌فرض `clinic_knowledge`. |
| `CLINIC_CONVERSATION_CHROMA_PATH` | مسیر نمونهٔ Chroma برای گفت‌وگوهای فعال. مسیر آن جدا از `CLINIC_CHROMA_PATH` است. پیش‌فرض اجرای مستقیم `conversation.chroma` و مسیر Compose برابر `/data/conversations` است. |
| `CLINIC_MONGODB_URI` | آدرس سرور تاریخچه. پیش‌فرض اجرای مستقیم `mongodb://127.0.0.1:27017` و پیش‌فرض Compose برابر `mongodb://host.docker.internal:27017` است. در Compose آدرس باید از داخل کانتینر قابل دسترسی باشد. |
| `CLINIC_MONGODB_DATABASE` | نام پایگاه تاریخچه، پیش‌فرض `elham`. سرویس دمو از `CLINIC_DEMO_MONGODB_DATABASE` با پیش‌فرض `elham_demo` استفاده می‌کند. |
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
