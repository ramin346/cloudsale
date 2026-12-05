# CloudDock | کلادداک

ربات تلگرام فروش VPS. مشتری دیتاسنتر، شهر، پلن و سیستم‌عامل را با دکمه‌های شیشه‌ای انتخاب می‌کند و قیمت را قبل از ثبت سفارش می‌بیند. بعد از ثبت شماره پیگیری، مدیر پرداخت را از چت خصوصی تأیید می‌کند. ربات سفارش تأییدشده را می‌سازد و پس از آماده‌شدن، IP و اطلاعات ورود را در چت خصوصی مشتری تحویل می‌دهد. هر مشتری سفارش‌ها و سرورهای خودش را می‌بیند و می‌تواند درخواست روشن‌کردن، خاموش‌کردن یا ری‌استارت بفرستد.

دیتاسنترها شامل Hetzner، Vultr، Linode، Kamatera، Cherry Servers، Amazon AWS، Doprax و NoctHost هستند. مدیر از **مدیریت فروش** ظرفیت هر دیتاسنتر را روشن یا خاموش می‌کند. گزینهٔ دیتاسنتر غیرفعال در منوی خرید دیده می‌شود و پیام «ظرفیت فعلاً تمام شده» می‌دهد. ظرفیت اولیهٔ همه غیرفعال است. سفارش‌هایی که قبلاً ثبت شده‌اند از منوی سفارش‌ها قابل پیگیری‌اند.

## راه‌اندازی

Python 3.11 یا جدیدتر، Git و یک توکن اختصاصی تلگرام برای CloudDock لازم است. اسم نمایشی **CloudDock** را برای ربات فروش و **Hermes Agent** را برای ربات مدیریت از BotFather تنظیم کن.

```bash
sudo useradd --system --home-dir /var/lib/clouddock --shell /usr/sbin/nologin clouddock
sudo install -d -o clouddock -g clouddock /opt/clouddock
sudo -u clouddock git clone https://github.com/ramin346/cloudsale.git /opt/clouddock
cd /opt/clouddock
sudo -u clouddock python3 -m venv .venv
sudo -u clouddock .venv/bin/python -m pip install -r requirements.txt
sudo install -m 600 .env.example /etc/clouddock.env
sudoedit /etc/clouddock.env
sudo install -m 644 clouddock.service /etc/systemd/system/clouddock.service
sudo systemctl daemon-reload
sudo systemctl enable --now clouddock
```

در فایل `/etc/clouddock.env` فقط `CLOUDDOCK_BOT_TOKEN` و `CLOUDDOCK_ADMIN_ID` را وارد کن. مدیر یک‌بار در چت خصوصی ربات `/start` می‌زند و از **مدیریت فروش ← تنظیمات فروشگاه** کلید دیتاسنتر، متن پرداخت و تعرفه را ثبت می‌کند. پس از ثبت تعرفه، ظرفیت دیتاسنتر را از **مدیریت فروش** روشن کن.

- کلید کاماترا در دو خط Access Key و Secret Key است. برای AWS همین دو مقدار و در صورت موقت‌بودن کلید، Session Token در خط سوم لازم است. AWS به مجوزهای EC2 برای ساخت، خواندن، مدیریت توان، وارد کردن و حذف Key Pair نیاز دارد. NoctHost برای ساخت و عملیات توان به دسترسی deploy و برای مشاهده به read نیاز دارد.
- ربات کلید رمزگذاری را برای نصب جدید خودش می‌سازد و در فایل `/var/lib/clouddock/data.key` نگه می‌دارد. فایل کلید و دیتابیس را با هم به‌صورت امن بکاپ بگیر. در نصب قدیمی، یک‌بار با تنظیمات قبلی آپدیت کن تا کلید و اتصال‌های قبلی منتقل شوند. بعد از شروع موفق نسخهٔ جدید می‌توانی مقدارهای قدیمی را از فایل محیط حذف کنی.
- متن پرداخت در تلگرام تنظیم می‌شود. مشتری شمارهٔ پیگیری را می‌فرستد و مدیر باید دریافت مبلغ را مستقلاً تأیید کند.
- دستور `/update` برای مدیر اصلی فعال است. نسخه را با Git fast-forward می‌گیرد و بعد از اجرای نسخهٔ جدید، پیشرفت به ۱۰۰٪ می‌رسد.

## تعرفه‌ها

هر ترکیب قابل فروش از دکمهٔ **ثبت یا تغییر تعرفه**، یا با دستور `/plan` و JSON یک‌خطی در چت خصوصی مدیر ثبت می‌شود. نمونه:

```text
/plan {"sku":"hel-small-u24","provider":"hetzner","city":"Helsinki","label":"2 vCPU / 4 GB","os":"Ubuntu 24.04","price":"10.00","currency":"USD","form":{"location":"hel1","server_type":"cx23","image":"ubuntu-24.04"}}
```

شناسه‌های نمونه را با گزینه‌های واقعی حساب خودت بررسی کن. `/plans` تعرفه‌های فعال را نشان می‌دهد و `/unplan hel-small-u24` آن تعرفه را از خرید خارج می‌کند. ثبت دوبارهٔ SKU قیمت و مشخصات خریدهای بعدی را عوض می‌کند. مبلغ ثبت‌شدهٔ سفارش قبلی حفظ می‌شود. سیستم‌عامل‌های فروش فعلاً لینوکسی‌اند.

| provider | فیلدهای فرم ساخت | فیلدهای بیرون form |
| --- | --- | --- |
| hetzner | location, server_type, image | |
| vultr | region, plan, os_id | |
| linode | region, type, image | |
| kamatera | datacenter, disk_src_0, cpu, ram, disk_size_0 | |
| cherry | region, plan, image, cycle | project_id |
| aws | image (AMI), type, subnet, group | region_id, user برای ایمیج غیر Ubuntu |
| doprax | plan, location | |
| nocthost | providerId, regionId, planId, osId, publicIpv4 اختیاری | |

سرورها بعد از تأیید پرداخت با حساب و هزینهٔ مدیر ساخته می‌شوند. مدت فروش، تمدید و جمع‌کردن سرورهای منقضی در نسخهٔ اول به‌صورت دستی مدیریت می‌شود. برای AWS کلید ورود اختصاصی سفارش ساخته و به‌صورت فایل PEM به خریدار تحویل داده می‌شود. برای سایر دیتاسنترها رمز از مسیر ساخت یا API ارائه‌دهنده دریافت می‌شود.

اگر پاسخ ساخت مبهم باشد، سفارش به بررسی مدیر می‌رود. ابتدا وجود سرور را با نام `cd-ACCOUNT_TAG-ORDER_ID` در پنل ارائه‌دهنده کنترل کن. `/attach ORDER_ID REMOTE_ID` بررسی یک سرور از قبل ساخته‌شده را برای سفارش ارجاع‌شده ادامه می‌دهد و خرید جدیدی ایجاد نمی‌کند. برای کاماترا `REMOTE_ID` شناسهٔ فرمان ساخت است. اگر ارائه‌دهنده رمز را فقط یک بار داده باشد و پاسخ گم شده باشد، ممکن است بازیابی رمز در پنل ارائه‌دهنده لازم باشد.
