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
sudo -u clouddock .venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
sudo install -m 600 .env.example /etc/clouddock.env
sudoedit /etc/clouddock.env
sudo install -m 644 clouddock.service /etc/systemd/system/clouddock.service
sudo systemctl daemon-reload
sudo systemctl enable --now clouddock
```

- `CLOUDDOCK_BOT_TOKEN` توکن ربات فروش و `CLOUDDOCK_ADMIN_ID` آیدی عددی مدیر اصلی است. مدیر یک‌بار در چت خصوصی ربات `/start` می‌زند تا اعلان سفارش‌ها را دریافت کند.
- `CLOUDDOCK_DATA_KEY` کلید Fernet تولیدشده است و برای خواندن اطلاعات ورود رمزگذاری‌شده لازم است. از کلید و دیتابیس به‌صورت امن بکاپ بگیر.
- `CLOUDDOCK_ACCOUNT_TAG` شناسهٔ ثابت این فروشگاه است. برای چند فروشگاه روی یک حساب ابری، شناسهٔ متفاوت بگذار.
- `CLOUDDOCK_PAYMENT` متن دستور پرداخت خودت است. مبلغ هر سفارش از تعرفه‌اش نمایش داده می‌شود. شماره پیگیری صرفاً مرجع بررسی است و مدیر باید دریافت مبلغ را مستقلاً تأیید کند.
- کلید ارائه‌دهنده‌ها را در فایل محیط سرویس بگذار. کاماترا آرایهٔ JSON شامل Access Key و Secret Key می‌گیرد. AWS آرایهٔ دو عضوی یا دارای Session Token در عضو سوم می‌گیرد. AWS به مجوزهای EC2 برای ساخت، خواندن، مدیریت توان، وارد کردن و حذف Key Pair نیاز دارد. NoctHost برای ساخت و عملیات توان به دسترسی deploy و برای مشاهده به read نیاز دارد.
- `/update` برای مدیر اصلی فعال است اگر `CLOUDDOCK_ENABLE_UPDATE=1` باشد. با Git fast-forward آپدیت می‌کند و بعد از اجرای نسخهٔ جدید به ۱۰۰٪ می‌رسد. سرویس systemd نسخهٔ جدید را راه‌اندازی می‌کند.

## تعرفه‌ها

مدیر در چت خصوصی، هر ترکیب قابل فروش را با `/plan` و JSON یک‌خطی ثبت می‌کند. نمونه:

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
