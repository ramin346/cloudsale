"""CloudDock Telegram storefront."""

import asyncio
import hashlib
from decimal import Decimal
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from cryptography.fernet import InvalidToken
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

import providers
import pricing
import tariff_catalog
import nocthost
import store
import updater

NAME = "CloudDock | کلادداک"
STATUSES = {
    "payment": "در انتظار پرداخت", "submitted": "در انتظار تأیید پرداخت", "rejected": "پرداخت رد شد",
    "queued": "در صف ساخت", "creating": "در حال ارسال درخواست ساخت", "provisioning": "در حال آماده‌سازی",
    "ready": "آماده", "review": "در انتظار بررسی مدیر",
}
POWER = {"start": "روشن‌کردن", "stop": "خاموش‌کردن", "reboot": "راه‌اندازی مجدد"}
log = logging.getLogger(__name__)


def button(label, action):
    return InlineKeyboardButton(str(label)[:64], callback_data=action)


def keyboard(rows):
    return InlineKeyboardMarkup(rows)


MENU = [button("🏠 منوی اصلی", "home")]


def private(update):
    return update.effective_chat.type == "private"


def settings(context):
    return context.bot_data["shop"]


def provider_credential(shop, provider):
    encrypted = store.credential(shop["db"], provider)
    if encrypted is None:
        raise ValueError("Provider credential missing")
    return shop["cipher"].decrypt(encrypted).decode()


def money(offer):
    if offer.get("period") == "hourly" and "hours" not in offer:
        return f"{Decimal(offer['price']).normalize():f} {offer['currency']}/ساعت"
    return f"{Decimal(offer['price']):,.2f} {offer['currency']}"


def sale_setup_status(db, provider, count):
    if not store.credential(db, provider):
        return "کلید API ثبت نشده"
    if not count:
        return "تعرفه ثبت نشده"
    if not store.enabled(db, provider):
        return "ظرفیت خاموش است"
    return f"فعال · {count} تعرفه"


async def prepare_offer(shop, offer):
    offer = validate_offer(offer)
    cost = offer["base_price"]
    if str(cost).lower() == "auto":
        provider = offer["provider"]
        if provider not in pricing.LIVE_MONTHLY:
            raise ValueError("Live monthly price unavailable")
        if offer["currency"] != pricing.LIVE_MONTHLY[provider]:
            raise ValueError("Live pricing currency mismatch")
        try:
            cost = await pricing.monthly_cost(provider, offer["form"], provider_credential(shop, provider),
                                              offer.get("period", "monthly"))
        except (*providers.ERRORS, InvalidToken, KeyError, TypeError):
            cost = None
        if cost is None:
            raise ValueError("No price quote")
    return pricing.apply_markup(offer, cost)


def price_confirmation(offer):
    return (f"✅ تعرفهٔ {offer['sku']} ثبت شد.\nقیمت پایه: {offer['base_price']} {offer['currency']}"
            f"\nقیمت فروش با ۲۰٪ افزایش: {money(offer)}")


def order_text(row):
    offer = json.loads(row["offer"])
    duration = f"\nمدت خرید: {offer['hours']} ساعت" if offer.get("hours") else ""
    return (f"سفارش #{row['id']} · {offer['label']}\n"
            f"{providers.NAMES[offer['provider']]} · {offer['city']} · {offer['os']}\n"
            f"مبلغ: {money(offer)}{duration}\nوضعیت: {STATUSES[row['status']]}")


async def home(message, admin):
    rows = [[button("☁️ خرید سرور", "buy"), button("📋 سفارش‌ها", "orders:0")],
            [button("🖥 سرویس‌های من", "servers:0"), button("💳 کیف پول", "wallet")],
            [button("👤 پروفایل", "profile"), button("💬 پشتیبانی", "support")]]
    if admin:
        rows.append([button("⚙️ مدیریت فروش", "admin")])
    await message.reply_text(NAME, reply_markup=keyboard(rows))


async def start(update, context):
    if private(update):
        store.remember_customer(settings(context)["db"], update.effective_user, int(time.time()))
        context.user_data.clear()
        await home(update.message, update.effective_user.id == settings(context)["admin"])


async def best_effort(bot, chat, text, **kwargs):
    try:
        await bot.send_message(chat, text, **kwargs)
        return True
    except TelegramError:
        log.warning("CloudDock notification could not be delivered")
        return False


async def login_message(bot, row, cipher):
    login = json.loads(cipher.decrypt(row["login"]))
    address = row["address"]
    host = f"[{address}]" if ":" in address else address
    text = f"✅ سرور سفارش #{row['id']} آماده است.\nIP: {address}\nSSH: {login['user']}@{host}\nپورت: {login.get('port', 22)}"
    buttons = [[InlineKeyboardButton("📋 کپی IP", copy_text=CopyTextButton(address))]]
    if login.get("password"):
        text += f"\nرمز: {login['password']}"
        if len(login["password"]) <= 256:
            buttons.append([InlineKeyboardButton("📋 کپی رمز", copy_text=CopyTextButton(login["password"]))])
    await bot.send_message(row["customer"], text, protect_content=True, reply_markup=keyboard(buttons))
    if login.get("key"):
        await bot.send_document(row["customer"], BytesIO(login["key"].encode()),
                                filename=f"clouddock-{row['id']}.pem", protect_content=True)


async def order_worker(context):
    shop = settings(context)
    db, cipher = shop["db"], shop["cipher"]
    now = int(time.time())
    for row in db.execute("""
        SELECT * FROM orders WHERE status IN ('queued','provisioning') AND next_at<=?
        ORDER BY next_at, id LIMIT 8
    """, (now,)).fetchall():
        oid = row["id"]
        offer = json.loads(row["offer"])
        provider = offer["provider"]
        try:
            if row["status"] == "queued":
                login = await asyncio.to_thread(providers.new_login, provider, offer)
                login["name"] = f"cd-{shop['tag']}-{oid}"
                with db:
                    claim = db.execute("UPDATE orders SET status='creating', login=? WHERE id=? AND status='queued'",
                                       (cipher.encrypt(json.dumps(login).encode()), oid))
                if not claim.rowcount:
                    continue
                remote = await providers.provision(
                    provider, offer, oid, login, shop["tag"], provider_credential(shop, provider),
                )
                with db:
                    db.execute("""
                        UPDATE orders SET status='provisioning', remote_id=?, login=?, next_at=?, deadline=? WHERE id=?
                    """, (remote, cipher.encrypt(json.dumps(login).encode()), now + 15, now + 3600, oid))
                continue
            if now >= row["deadline"]:
                raise RuntimeError("Provisioning deadline reached")
            login = json.loads(cipher.decrypt(row["login"]))
            try:
                result = await providers.inspect(
                    provider, offer, row["remote_id"], login, provider_credential(shop, provider),
                )
            except providers.ERRORS:
                result = None
            if result is None:
                with db:
                    db.execute("UPDATE orders SET next_at=? WHERE id=?", (now + 30, oid))
                continue
            server_id, address = result
            with db:
                db.execute("""
                    UPDATE orders SET status='ready', server_id=?, address=?, login=?, notified=0 WHERE id=?
                """, (server_id, address, cipher.encrypt(json.dumps(login).encode()), oid))
        except Exception as error:
            log.warning("CloudDock order %s requires review (%s)", oid, type(error).__name__)
            with db:
                db.execute("UPDATE orders SET status='review', notified=0 WHERE id=?", (oid,))
    for row in db.execute("""
        SELECT * FROM orders WHERE status IN ('submitted','ready','review') AND notified=0
        AND next_at<=? ORDER BY id LIMIT 8
    """, (now,)).fetchall():
        delivered = False
        if row["status"] == "submitted":
            oid = row["id"]
            delivered = await best_effort(context.bot, shop["admin"],
                f"{order_text(row)}\nمشتری: {row['customer']}\nشماره پیگیری: {row['reference']}",
                reply_markup=keyboard([[button("✅ تأیید و ساخت", f"approve:{oid}"),
                                        button("❌ رد پرداخت", f"reject:{oid}")]]))
        elif row["status"] == "review":
            delivered = await best_effort(context.bot, shop["admin"],
                f"{order_text(row)}\nشناسهٔ سرویس: {row['remote_id'] or 'نامشخص'}\nابتدا وضعیت خرید را در ارائه‌دهنده بررسی کن.")
            if delivered:
                await best_effort(context.bot, row["customer"], f"سفارش #{row['id']} برای بررسی به مدیر ارجاع شد.")
        else:
            try:
                await login_message(context.bot, row, cipher)
                delivered = True
            except TelegramError:
                log.warning("CloudDock credentials delivery failed for order %s", row["id"])
        with db:
            db.execute("UPDATE orders SET notified=?, next_at=? WHERE id=? AND status=?",
                       (int(delivered), now + 60, row["id"], row["status"]))

            if delivered and row["status"] == "ready":
                hours = json.loads(row["offer"]).get("hours")
                if hours:
                    db.execute("INSERT OR IGNORE INTO hourly_terms(order_id, expires_at) VALUES (?, ?)",
                               (row["id"], int(time.time()) + hours * 3600))
    for term in db.execute("""
        SELECT h.order_id, o.customer, o.server_id FROM hourly_terms h JOIN orders o ON o.id=h.order_id
        WHERE h.notified=0 AND h.expires_at<=? AND h.retry_at<=? ORDER BY h.expires_at LIMIT 8
    """, (now, now)).fetchall():
        sent = await best_effort(
            context.bot, shop["admin"],
            f"⏰ مدت سفارش ساعتی #{term['order_id']} تمام شد. مشتری: {term['customer']} · سرور: {term['server_id']}",
        )
        with db:
            db.execute("UPDATE hourly_terms SET notified=?, retry_at=? WHERE order_id=?",
                       (int(sent), now + 60, term["order_id"]))
        if sent:
            await best_effort(context.bot, term["customer"],
                              f"⏰ مدت سفارش #{term['order_id']} تمام شد. برای تمدید به پشتیبانی پیام بده.")


async def listing(message, db, view, page, customer):
    clauses = {"orders": "customer=?", "servers": "customer=? AND status='ready'",
               "queue": "status IN ('submitted','queued','creating','provisioning','review')"}
    args = () if view == "queue" else (customer,)
    rows = db.execute(
        f"SELECT * FROM orders WHERE {clauses[view]} ORDER BY id DESC LIMIT 9 OFFSET ?",
        (*args, page * 8),
    ).fetchall()
    buttons = [[button(f"#{row['id']} · {json.loads(row['offer'])['label']} · {STATUSES[row['status']]}",
                       f"{'inspect' if view == 'queue' else 'order'}:{row['id']}")] for row in rows[:8]]
    pages = []
    if page:
        pages.append(button("⬅️ قبلی", f"{view}:{page - 1}"))
    if len(rows) > 8:
        pages.append(button("بعدی ➡️", f"{view}:{page + 1}"))
    if pages:
        buttons.append(pages)
    await message.reply_text("انتخاب کن." if rows else "موردی پیدا نشد.", reply_markup=keyboard(buttons + [MENU]))


async def show_order(message, row, admin, payment):
    oid = row["id"]
    text = order_text(row)
    buttons = []
    if admin:
        text += f"\nآیدی مشتری: {row['customer']}\nشماره پیگیری: {row['reference'] or '—'}"
        if row["remote_id"]:
            text += f"\nشناسهٔ سرویس: {row['remote_id']}"
        if row["status"] == "submitted":
            buttons.append([button("✅ تأیید و ساخت", f"approve:{oid}"), button("❌ رد پرداخت", f"reject:{oid}")])
    elif row["status"] == "payment":
        if payment:
            text += f"\n\n{payment}\nبعد از پرداخت، شماره پیگیری تراکنش را ثبت کن."
            buttons.append([button("ثبت شماره پیگیری", f"receipt:{oid}")])
        buttons.append([button("پرداخت از کیف پول", f"walletpay:{oid}")])
    elif row["status"] == "ready":
        text += f"\nIP: {row['address']}"
        buttons.append([button("🔑 اطلاعات ورود", f"login:{oid}")])
        buttons.append([button(label, f"power:{oid}:{action}") for action, label in POWER.items()])
    await message.reply_text(text, reply_markup=keyboard(buttons + [MENU]))


def shop_plan_key(offer):
    image_keys = {"image", "os_id", "osId", "disk_src_0"}
    form = {key: value for key, value in offer["form"].items() if key not in image_keys}
    return json.dumps([offer["provider"], offer.get("region_id"), offer.get("project_id"), form], sort_keys=True)


def shop_price_sort_key(offer):
    return (offer.get("period", "monthly") == "hourly", offer["currency"], Decimal(offer["price"]))


def shop_plan_caption(name, offers):
    rates = []
    for period, suffix in (("hourly", "ساعت"), ("monthly", "ماه")):
        prices = {}
        for offer in offers:
            if offer.get("period", "monthly") == period:
                prices.setdefault(offer["currency"], set()).add(Decimal(offer["price"]))
        for currency, amounts in sorted(prices.items()):
            low, high = min(amounts), max(amounts)
            first = format(low.normalize(), "f")
            last = format(high.normalize(), "f")
            rate = first if low == high else f"{first}–{last}"
            rates.append(f"{rate} {currency}/{suffix}")
    price_text = " · ".join(rates)
    available = 64 - len(price_text) - 3
    if available < 5:
        return name[:64]
    if len(name) > available:
        name = name[:available - 1].rstrip() + "…"
    return f"{name} · {price_text}"


async def shop_picker(message, state, offers, step, page=0):
    if step == "plan":
        groups = {}
        for offer in offers:
            groups.setdefault(shop_plan_key(offer), []).append(offer)
        groups = sorted(
            groups.values(),
            key=lambda group: (min(map(shop_price_sort_key, group)), group[0]["label"].casefold()),
        )
        choices = [(group[0]["label"], group) for group in groups]
    else:
        groups = {}
        for offer in offers:
            groups.setdefault(offer[step], []).append(offer)
        choices = sorted(groups.items())
    nonce = secrets.token_hex(4)
    state.update(step=step, choices=choices, offers=offers, nonce=nonce)
    offset = page * 8
    rows = []
    price_overflow = []
    for idx, (label, group) in enumerate(choices[offset:offset+8], offset):
        if step == "plan":
            caption = shop_plan_caption(label, group)
            if caption == label[:64]:
                prices = " · ".join(sorted({money(offer) if offer.get("period") == "hourly"
                                            else f"{money(offer)}/ماه" for offer in group}))
                price_overflow.append(f"{label[:64]} · {prices}")
        else:
            caption = label
        rows.append([button(caption, f"pick:{nonce}:{idx}")])
    pages = []
    if page:
        pages.append(button("⬅️ قبلی", f"pickpage:{nonce}:{page - 1}"))
    if len(choices) > offset + 8:
        pages.append(button("بعدی ➡️", f"pickpage:{nonce}:{page + 1}"))
    if pages:
        rows.append(pages)
    prompt = {"city": "شهر را انتخاب کن.", "plan": "پلن را انتخاب کن.", "os": "سیستم‌عامل را انتخاب کن."}[step]
    if price_overflow:
        prompt += "\n\n" + "\n".join(price_overflow)[:3600]
    await message.reply_text(prompt, reply_markup=keyboard(rows + [MENU]))


def wallet_text(db, customer):
    balances = db.execute("""
        SELECT currency, SUM(amount) FROM wallet_entries
        WHERE customer=? GROUP BY currency ORDER BY currency
    """, (customer,)).fetchall()
    return "\n".join(f"{Decimal(total) / 100:,.2f} {currency}" for currency, total in balances) or "موجودی: صفر"


async def customer_menu(message, context, action, parts, user):
    shop = settings(context)
    db = shop["db"]
    if action == "wallet":
        context.user_data.pop("customer_input", None)
        await message.reply_text("💳 کیف پول\n" + wallet_text(db, user), reply_markup=keyboard([
            [button("درخواست شارژ از پشتیبانی", "support")], MENU,
        ]))
    elif action == "profile":
        row = db.execute("SELECT * FROM customers WHERE id=?", (user,)).fetchone()
        count = db.execute("SELECT COUNT(*) FROM orders WHERE customer=?", (user,)).fetchone()[0]
        await message.reply_text(
            f"👤 پروفایل\nنام: {row['name']}\nنام کاربری: {('@' + row['username']) if row['username'] else '—'}"
            f"\nآیدی عددی: {user}\nتعداد سفارش‌ها: {count}",
            reply_markup=keyboard([MENU]),
        )
    elif action == "support":
        context.user_data.clear()
        context.user_data["customer_input"] = ("support", None)
        await message.reply_text("پیام پشتیبانی یا درخواست شارژ را بفرست. رمز و اطلاعات کارت را وارد نکن.",
                                 reply_markup=keyboard([MENU]))
    elif action == "users":
        page = int(parts[0])
        rows = db.execute("SELECT * FROM customers ORDER BY seen_at DESC, id LIMIT 9 OFFSET ?", (page * 8,)).fetchall()
        buttons = [[button(f"{row['id']} · {row['name'] or 'کاربر'}", f"customer:{row['id']}")] for row in rows[:8]]
        change_page = []
        if page:
            change_page.append(button("⬅️ قبلی", f"users:{page - 1}"))
        if len(rows) > 8:
            change_page.append(button("بعدی ➡️", f"users:{page + 1}"))
        if change_page:
            buttons.append(change_page)
        await message.reply_text("👥 کاربران", reply_markup=keyboard(buttons + [
            [button("✉️ ارسال با آیدی عددی", "finduser")], [button("⬅️ مدیریت فروش", "admin")], MENU,
        ]))
    elif action == "finduser":
        context.user_data.clear()
        context.user_data["customer_input"] = ("finduser", None)
        await message.reply_text("آیدی عددی کاربر را بفرست.", reply_markup=keyboard([MENU]))
    elif action == "customer":
        await show_customer(message, db, int(parts[0]))
    elif action in {"messageuser", "credit", "debit"}:
        target = int(parts[0])
        if not db.execute("SELECT 1 FROM customers WHERE id=?", (target,)).fetchone():
            await message.reply_text("این کاربر در ربات ثبت نشده.")
            return
        context.user_data.clear()
        context.user_data["customer_input"] = (action, target)
        prompt = "متن پیام را بفرست." if action == "messageuser" else "ارز و مبلغ مثبت را بفرست. مثال USD 10.50"
        await message.reply_text(prompt, reply_markup=keyboard([MENU]))
    elif action == "customerconfirm":
        pending = context.user_data.get("customer_confirm")
        if not pending or pending[0] != parts[0]:
            return
        _, operation, target, payload = context.user_data.pop("customer_confirm")
        if operation == "messageuser":
            sent = await best_effort(context.bot, target, f"✉️ پیام پشتیبانی CloudDock\n\n{payload}")
            await message.reply_text("✅ پیام ارسال شد." if sent else "ارسال پیام ممکن نشد. ممکن است کاربر ربات را مسدود کرده باشد.")
        else:
            currency, amount = payload
            result = store.wallet_move(db, target, currency, amount, user)
            if result != "ok":
                await message.reply_text("موجودی کافی نیست یا مبلغ از سقف موجودی بیشتر است.")
                return
            await message.reply_text("✅ موجودی تغییر کرد.\n" + wallet_text(db, target))
            await best_effort(context.bot, target, f"موجودی کیف پول تغییر کرد.\n{wallet_text(db, target)}")


async def show_customer(message, db, target):
    row = db.execute("SELECT * FROM customers WHERE id=?", (target,)).fetchone()
    if not row:
        await message.reply_text("این آیدی در فهرست کاربران پیدا نشد.")
        return
    await message.reply_text(f"{row['name'] or 'کاربر'} · {target}\n{wallet_text(db, target)}",
                             reply_markup=keyboard([
        [button("✉️ ارسال پیام", f"messageuser:{target}")],
        [button("➕ افزایش موجودی", f"credit:{target}"), button("➖ کاهش موجودی", f"debit:{target}")],
        [button("⬅️ کاربران", "users:0")], MENU,
    ]))


async def customer_input(update, context, draft):
    shop = settings(context)
    message = update.message
    value = message.text.strip()
    action, target = draft
    if not value:
        return
    if action == "support":
        if len(value) > 2500:
            await message.reply_text("پیام پشتیبانی را در حداکثر ۲۵۰۰ کاراکتر بفرست.")
            return
        user = update.effective_user.id
        sent = await best_effort(context.bot, shop["admin"], f"💬 پشتیبانی · کاربر {user}\n\n{value}",
                                 reply_markup=keyboard([[button("✉️ پاسخ", f"messageuser:{user}")]]))
        if sent:
            context.user_data.pop("customer_input", None)
        await message.reply_text("✅ پیام به پشتیبانی رسید." if sent else "پیام ارسال نشد. دوباره تلاش کن.")
        return
    if not owner(update, context):
        return
    if action == "finduser":
        if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
            await message.reply_text("آیدی عددی معتبر بفرست.")
            return
        context.user_data.pop("customer_input", None)
        await show_customer(message, shop["db"], int(value))
        return
    if action == "messageuser":
        if len(value) > 2500:
            await message.reply_text("پیام را در حداکثر ۲۵۰۰ کاراکتر بفرست.")
            return
        payload = value
        preview = value
    else:
        match = re.fullmatch(r"([A-Z]{3})\s+([0-9]{1,10}(?:\.[0-9]{1,2})?)", value.upper())
        if not match or Decimal(match[2]) <= 0:
            await message.reply_text("ارز و مبلغ مثبت را مثل USD 10.50 بفرست.")
            return
        amount = int(Decimal(match[2]) * 100) * (-1 if action == "debit" else 1)
        payload = (match[1], amount)
        preview = f"{Decimal(amount) / 100:+,.2f} {match[1]}"
    nonce = secrets.token_hex(8)
    context.user_data.pop("customer_input", None)
    context.user_data["customer_confirm"] = (nonce, action, target, payload)
    await message.reply_text(f"کاربر {target}\n{preview}\nتأیید می‌کنی؟", reply_markup=keyboard([
        [button("✅ تأیید", f"customerconfirm:{nonce}"), button("انصراف", "users:0")],
    ]))


async def show_shop_quotes(message, state, page=0):
    nonce = state["nonce"] = secrets.token_hex(8)
    offers = state["quotes"]
    offset = page * 8
    rows = [[button(f"{'ساعتی' if offer.get('period') == 'hourly' else 'ماهانه'} · {money(offer)} · {offer['sku']}",
                    f"checkout:{nonce}:{idx}")]
            for idx, offer in enumerate(offers[offset:offset+8], offset)]
    pages = []
    if page:
        pages.append(button("⬅️ قبلی", f"quotepage:{nonce}:{page - 1}"))
    if offset + 8 < len(offers):
        pages.append(button("بعدی ➡️", f"quotepage:{nonce}:{page + 1}"))
    if pages:
        rows.append(pages)
    await message.reply_text("تعرفه را انتخاب و ثبت سفارش را تأیید کن.", reply_markup=keyboard(rows + [MENU]))


async def tariff_picker(message, state, step, choices, page=0):
    state.update(step=step, choices=choices, nonce=secrets.token_hex(8))
    nonce = state["nonce"]
    offset = page * 8
    rows = [[button(label, f"tf:{nonce}:pick:{index}")] for index, (_, label) in enumerate(choices[offset:offset+8], offset)]
    pages = []
    if page:
        pages.append(button("⬅️ قبلی", f"tf:{nonce}:page:{page - 1}"))
    if offset + 8 < len(choices):
        pages.append(button("بعدی ➡️", f"tf:{nonce}:page:{page + 1}"))
    if pages:
        rows.append(pages)
    if step == "plan" and choices:
        rows.insert(0, [button("📦 ثبت همهٔ پلن‌ها", f"tf:{nonce}:bulk:0")])
    prompt = {"provider": "دیتاسنتر را انتخاب کن.", "backend": "ارائه‌دهندهٔ NoctHost را انتخاب کن.",
              "city": "موقعیت را انتخاب کن.", "plan": "پلن را انتخاب کن.", "period": "تعرفهٔ ماهانه یا ساعتی را انتخاب کن.",
              "bulk_period": "بازهٔ تعرفه‌ها برای همهٔ پلن‌های این موقعیت را انتخاب کن."}[step]
    await message.reply_text(prompt if choices else "گزینهٔ قابل ثبت پیدا نشد.",
                             reply_markup=keyboard(rows + [[button("↩️ شروع دوباره", "newplan"), button("⬅️ تنظیمات", "setup")]]))


async def tariff_preview(message, state, base):
    offer = pricing.apply_markup(validate_offer({**state["offer"], "base_price": base}), base)
    nonce = secrets.token_hex(8)
    state.update(step="confirm", offer=offer, nonce=nonce)
    await message.reply_text(
        f"{providers.NAMES[offer['provider']]} · {offer['city']}\n{offer['label']}\nسیستم‌عامل را مشتری موقع خرید انتخاب می‌کند.\n"
        f"قیمت پایه: {offer['base_price']} {offer['currency']}\nقیمت فروش با ۲۰٪ افزایش: {money(offer)}",
        reply_markup=keyboard([[button("✅ ثبت و فعال‌سازی فروش", f"tf:{nonce}:save:0")],
                               [button("↩️ شروع دوباره", "newplan"), button("انصراف", "setup")]]),
    )


def tariff_offer(state, provider, plan, label, images, period):
    options = [{"os": str(name)[:64], "form": tariff_catalog.form_for(provider, state["region"], plan, image)}
               for image, name in images]
    default = options[0]
    form = {key: value for key, value in default["form"].items() if key not in {"image", "os_id", "osId"}}
    identity = hashlib.sha256(json.dumps([provider, period, form], sort_keys=True).encode()).hexdigest()[:14]
    return {"sku": f"{provider}-{identity}", "provider": provider, "city": state["city"][:64],
            "label": str(label)[:64], **default, "period": period, "images": options,
            "currency": pricing.LIVE_MONTHLY[provider]}


async def tariff_base(provider, token, state, plan, offer):
    period = offer["period"]
    if provider == "nocthost":
        return await pricing.monthly_cost(provider, offer["form"], token, period)
    return tariff_catalog.selected_monthly_cost(provider, plan, state["region"], period)


async def bulk_tariff_preview(message, state, provider, token, period):
    periods = ("monthly", "hourly") if period == "both" else (period,)
    semaphore = asyncio.Semaphore(5)

    async def price_plan(plan, label):
        async with semaphore:
            try:
                images = await tariff_catalog.images(provider, token, plan)
                if not images:
                    return []
            except (*providers.ERRORS, KeyError, TypeError, ValueError):
                return []
            priced = []
            for item in periods:
                try:
                    draft = tariff_offer(state, provider, plan, label, images, item)
                    base = await tariff_base(provider, token, state, plan, draft)
                    if base is not None:
                        priced.append(pricing.apply_markup(validate_offer({**draft, "base_price": base}), base))
                except (*providers.ERRORS, ArithmeticError, KeyError, TypeError, ValueError):
                    continue
            return priced

    state["nonce"] = None
    await message.reply_text("در حال دریافت قیمت‌ها و محاسبهٔ تعرفه‌ها…")
    results = await asyncio.gather(*(price_plan(plan, label) for plan, label in state["bulk_plans"]))
    offers = list({offer["sku"]: offer for group in results for offer in group}.values())
    if not offers:
        await message.reply_text("هیچ تعرفهٔ قابل‌قیمت‌گذاری برای این انتخاب پیدا نشد.",
                                 reply_markup=keyboard([[button("↩️ ثبت تعرفه", "newplan")]]))
        return
    skipped = sum(len(periods) - len(group) for group in results)
    nonce = secrets.token_hex(8)
    state.update(step="bulk_confirm", bulk_offers=offers, nonce=nonce)
    samples = "\n".join(f"{offer['label']} · {money(offer)}" for offer in offers[:4])
    await message.reply_text(
        f"{providers.NAMES[provider]} · {state['city']}\n{len(offers)} تعرفه با ۲۰٪ افزایش آمادهٔ ثبت است."
        f"\n{skipped} مورد بدون قیمت معتبر یا سیستم‌عامل سازگار رد شد.\n{samples}"
        "\nبا تأیید، تعرفه‌های منطبق قبلی به‌روزرسانی و فروش این دیتاسنتر فعال می‌شود.",
        reply_markup=keyboard([[button("✅ ثبت همه و فعال‌سازی فروش", f"tf:{nonce}:save:0")],
                               [button("انصراف", "setup")]]),
    )


async def tariff_button(update, context):
    query = update.callback_query
    await query.answer()
    if not owner(update, context):
        return
    message = query.message
    shop = settings(context)
    db = shop["db"]
    if query.data == "newplan":
        context.user_data.clear()
        state = context.user_data["tariff"] = {}
        await tariff_picker(message, state, "provider", [
            (key, providers.NAMES[key]) for key in pricing.LIVE_MONTHLY if store.credential(db, key)
        ])
        if not state["choices"]:
            await message.reply_text("اول کلید یکی از دیتاسنترهای پشتیبانی‌شده را در تنظیمات فروشگاه ثبت کن.")
        return
    _, nonce, action, raw = query.data.split(":")
    state = context.user_data.get("tariff", {})
    if nonce != state.get("nonce"):
        await message.reply_text("دکمه منقضی شده. ثبت تعرفه را دوباره باز کن.")
        return
    index = int(raw)
    step = state["step"]
    if action == "save":
        if step not in {"confirm", "bulk_confirm"}:
            return
        offers = state["bulk_offers"] if step == "bulk_confirm" else [state["offer"]]
        provider = offers[0]["provider"]
        if not store.credential(db, provider):
            await message.reply_text("اول اتصال دیتاسنتر را ثبت کن.")
            return
        context.user_data.pop("tariff")
        store.save_offers(db, offers, provider=provider)
        text = f"✅ {len(offers)} تعرفه ثبت شد." if step == "bulk_confirm" else price_confirmation(offers[0])
        await message.reply_text(text + "\nفروش این دیتاسنتر فعال شد.",
                                 reply_markup=keyboard([[button("ثبت تعرفهٔ دیگر", "newplan"), button("مدیریت فروش", "admin")]]))
        return
    if action == "bulk" and step == "plan":
        state["bulk_plans"] = state["choices"]
        await tariff_picker(message, state, "bulk_period", [
            ("both", "ماهانه و ساعتی"), ("monthly", "فقط ماهانه"), ("hourly", "فقط ساعتی"),
        ])
        return
    if step not in {"provider", "backend", "city", "plan", "period", "bulk_period"}:
        return
    choices = state["choices"]
    if action == "page":
        if index * 8 < len(choices):
            await tariff_picker(message, state, step, choices, index)
        return
    if index >= len(choices):
        return
    value, label = choices[index]
    try:
        provider = value if step == "provider" else state["provider"]
        token = provider_credential(shop, provider)
        if step == "provider":
            state["provider"] = provider
            if provider == "nocthost":
                rows = (await nocthost.request(token, "GET", "/pricing"))["offers"]
                state["noct_offers"] = [row for row in rows if not row["planId"].startswith("win-")]
                backends = sorted({row["providerId"] for row in state["noct_offers"]})
                await tariff_picker(message, state, "backend", [(key, key) for key in backends])
            else:
                await tariff_picker(message, state, "city", await tariff_catalog.regions(provider, token))
        elif step == "backend":
            state["noct_offers"] = [row for row in state["noct_offers"] if row["providerId"] == value]
            regions = sorted({row["regionId"] for row in state["noct_offers"]})
            await tariff_picker(message, state, "city", [(key, tariff_catalog.hetzner.location_label(key) if value == "hetzner" else key)
                                                               for key in regions])
        elif step == "city":
            state.update(region=value, city=label)
            if provider == "nocthost":
                plans = [
                    (row, f"{row['planId']} · {row.get('name') or row.get('kind') or ''}".rstrip(" ·"))
                    for row in state["noct_offers"] if row["regionId"] == value
                ]
            else:
                plans = await tariff_catalog.plans(provider, token, value)
            await tariff_picker(message, state, "plan", plans)
        elif step == "bulk_period":
            await bulk_tariff_preview(message, state, provider, token, value)
        elif step == "plan":
            state.update(plan=value, plan_label=label)
            state["images"] = await tariff_catalog.images(provider, token, value)
            if not state["images"]:
                await message.reply_text("سیستم‌عامل لینوکسی سازگار پیدا نشد.")
                return
            await tariff_picker(message, state, "period", [("monthly", "ماهانه"), ("hourly", "ساعتی")])
        else:
            state["offer"] = tariff_offer(state, provider, state["plan"], state["plan_label"], state["images"], value)
            try:
                base = await tariff_base(provider, token, state, state["plan"], state["offer"])
                if base is None:
                    raise ValueError("Price unavailable")
                await tariff_preview(message, state, base)
            except (*providers.ERRORS, ArithmeticError, ValueError, KeyError, TypeError):
                state.update(step="manual", nonce=None)
                await message.reply_text("قیمت پایه از API دریافت نشد. ارز و نرخ پایهٔ بازهٔ انتخابی را بفرست، مثلاً USD 0.025 برای نرخ ساعتی.",
                                         reply_markup=keyboard([[button("انصراف", "setup")]]))
    except (*providers.ERRORS, InvalidToken, KeyError, TypeError, ValueError):
        await message.reply_text("گزینه‌های دیتاسنتر دریافت نشد. اتصال API را بررسی کن و دوباره وارد شو.",
                                 reply_markup=keyboard([[button("↩️ ثبت تعرفه", "newplan")]]))


async def callbacks(update, context):
    query = update.callback_query
    await query.answer()
    if not private(update):
        return
    shop = settings(context)
    db, admin, user = shop["db"], shop["admin"], update.effective_user.id
    msg = query.message
    action, *parts = query.data.split(":")
    admin_actions = {"admin", "toggle", "queue", "inspect", "approve", "reject", "setup", "apikey", "paytext",
                     "newplan", "users", "finduser", "customer", "messageuser", "credit", "debit",
                     "customerconfirm", "updatebot"}
    if action in admin_actions and user != admin:
        return
    store.remember_customer(db, update.effective_user, int(time.time()))
    context.user_data.pop("tariff", None)
    if action != "walletpayok":
        context.user_data.pop("wallet_payment", None)
    if action != "customerconfirm":
        context.user_data.pop("customer_confirm", None)
    if action not in {"receipt", "apikey", "paytext", "newplan", "support", "finduser", "messageuser", "credit", "debit"}:
        for key in ("receipt", "setup_input", "customer_input"):
            context.user_data.pop(key, None)
    if action == "home":
        context.user_data.clear()
        await home(msg, user == admin)
    elif action == "buy":
        context.user_data.clear()
        await msg.reply_text("دیتاسنتر را انتخاب کن.", reply_markup=keyboard([
            *[[button(name, f"provider:{key}")] for key, name in providers.NAMES.items()], MENU,
        ]))
    elif action == "provider":
        provider = parts[0]
        offers = [offer for offer in store.offers(db) if offer["provider"] == provider]
        if not offers or not store.enabled(db, provider) or not store.credential(db, provider):
            reason = sale_setup_status(db, provider, len(offers))
            text = f"فروش هنوز آماده نیست. {reason}." if user == admin else "ظرفیت فعلاً تمام شده."
            rows = [[button("⬅️ دیتاسنترها", "buy")], MENU]
            if user == admin:
                rows.insert(0, [button("⚙️ مدیریت فروش", "admin"), button("💰 ثبت تعرفه", "newplan")])
            await msg.reply_text(text, reply_markup=keyboard(rows))
            return
        state = context.user_data["catalog"] = {}
        await shop_picker(msg, state, offers, "city")
    elif action in {"pick", "pickpage"}:
        state = context.user_data.get("catalog", {})
        nonce, raw = parts
        if nonce != state.get("nonce"):
            await msg.reply_text("انتخاب منقضی شده. دوباره از منوی خرید وارد شو.")
            return
        index = int(raw)
        step = state.get("step")
        if step not in {"city", "plan", "os"}:
            return
        if action == "pickpage":
            if index * 8 < len(state["choices"]):
                await shop_picker(msg, state, state["offers"], step, index)
            return
        if index >= len(state["choices"]):
            return
        _, offers = state["choices"][index]
        if step != "os":
            if step == "plan":
                offers = [{**offer, **image, "_source": offer}
                          for offer in offers for image in offer.get("images", [])] + [
                              offer for offer in offers if not offer.get("images")]
            await shop_picker(msg, state, offers, "plan" if step == "city" else "os")
            return
        state["quotes"] = sorted(offers, key=shop_price_sort_key)
        state.pop("step", None)
        await show_shop_quotes(msg, state)
    elif action == "quotepage":
        state = context.user_data.get("catalog", {})
        nonce, raw = parts
        page = int(raw)
        if nonce == state.get("nonce") and page * 8 < len(state.get("quotes", [])):
            await show_shop_quotes(msg, state, page)
    elif action in {"checkout", "buyhours"}:
        state = context.user_data.get("catalog", {})
        nonce, index = parts[0], int(parts[1])
        quotes = state.get("quotes", [])
        if nonce != state.get("nonce") or index >= len(quotes):
            await msg.reply_text("پیشنهاد منقضی شده. دوباره از منوی خرید وارد شو.")
            return
        selected = quotes[index]
        source = selected.get("_source", selected)
        provider = source["provider"]
        if (not store.enabled(db, provider) or not store.credential(db, provider) or source not in store.offers(db)):
            await msg.reply_text("ظرفیت یا تعرفه تغییر کرده. دوباره از منوی خرید وارد شو.")
            return
        offer = {key: value for key, value in selected.items() if key not in {"_source", "images"}}
        if action == "checkout" and offer.get("period") == "hourly":
            nonce = state["nonce"] = secrets.token_hex(8)
            state["hourly_index"] = index
            await msg.reply_text(
                f"نرخ: {money(offer)}\nمدت پیش‌پرداخت را انتخاب کن. تمدید یا جمع‌آوری سرویس با پشتیبانی انجام می‌شود.",
                reply_markup=keyboard([[button(f"{hours} ساعت · {money(pricing.order_price(offer, hours))}",
                                               f"buyhours:{nonce}:{index}:{hours}")]
                                       for hours in (6, 12, 24, 48, 72, 168)] + [MENU]),
            )
            return
        if action == "buyhours":
            if state.get("hourly_index") != index or offer.get("period") != "hourly":
                return
            offer = pricing.order_price(offer, int(parts[2]))
        state.pop("nonce")
        with db:
            cursor = db.execute("INSERT INTO orders(customer,offer) VALUES (?,?)",
                                (user, json.dumps(offer, ensure_ascii=False)))
        await show_order(msg, store.order(db, cursor.lastrowid, user), False, store.setting(db, "payment"))
    elif action in {"orders", "servers", "queue"}:
        await listing(msg, db, action, int(parts[0]), user)
    elif action == "setup":
        context.user_data.pop("setup_input", None)
        rows = [[button(f"{name} · {'ثبت‌شده' if store.credential(db, key) else 'ثبت کلید'}", f"apikey:{key}")]
                for key, name in providers.NAMES.items()]
        await msg.reply_text("تنظیمات فروشگاه", reply_markup=keyboard(rows + [
            [button("💳 متن پرداخت", "paytext"), button("💰 ثبت یا تغییر تعرفه", "newplan")],
            [button("⬅️ مدیریت فروش", "admin"), *MENU],
        ]))
    elif action in {"apikey", "paytext"}:
        context.user_data.clear()
        if action == "apikey":
            provider = parts[0]
            if provider not in providers.NAMES:
                return
            context.user_data["setup_input"] = ("key", provider)
            instructions = {
                "aws": "Access Key ID و Secret Access Key را در دو خط بفرست. Session Token موقت در خط سوم.",
                "kamatera": "Access Key و Secret Key را در دو خط بفرست.",
            }.get(provider, "کلید API را در یک خط بفرست.")
            text = f"{providers.NAMES[provider]} · {instructions} ربات بعد از دریافت، پیام کلید را حذف می‌کند."
        elif action == "paytext":
            context.user_data["setup_input"] = ("payment", None)
            text = "متن راهنمای پرداختی که مشتری می‌بیند را بفرست."
        await msg.reply_text(text, reply_markup=keyboard([[button("⬅️ تنظیمات فروشگاه", "setup")]]))
    elif action in {"wallet", "profile", "support", "users", "finduser", "customer", "messageuser", "credit", "debit", "customerconfirm"}:
        await customer_menu(msg, context, action, parts, user)
    elif action == "updatebot":
        await updater.update(msg, context, db)
    elif action in {"admin", "toggle"}:
        if action == "toggle" and parts[0] in providers.NAMES:
            with db:
                db.execute("""
                    INSERT INTO capacity VALUES (?,1)
                    ON CONFLICT(provider) DO UPDATE SET enabled=1-enabled
                """, (parts[0],))
        offers = store.offers(db)
        rows = [[button(f"{name} · {sale_setup_status(db, key, sum(offer['provider'] == key for offer in offers))}",
                        f"toggle:{key}")] for key, name in providers.NAMES.items()]
        await msg.reply_text("مدیریت ظرفیت دیتاسنترها\nتعرفه‌ها: /plans", reply_markup=keyboard(
            rows + [[button("⚙️ تنظیمات فروشگاه", "setup"), button("📋 سفارش‌های فعال", "queue:0")],
                    [button("👥 کاربران", "users:0"), button("🔄 آپدیت ربات", "updatebot")], MENU],
        ))
    else:
        await order_action(query, context, action, parts, user)


async def order_action(query, context, action, parts, user):
    shop = settings(context)
    db = shop["db"]
    admin_action = action in {"inspect", "approve", "reject"}
    oid = int(parts[0])
    row = store.order(db, oid, None if admin_action else user)
    msg = query.message
    if not row:
        await msg.reply_text("سفارش پیدا نشد.")
        return
    if action in {"order", "inspect"}:
        await show_order(msg, row, admin_action, store.setting(db, "payment"))
    elif action == "walletpay" and row["status"] == "payment":
        offer = json.loads(row["offer"])
        nonce = secrets.token_hex(8)
        context.user_data["wallet_payment"] = (oid, nonce)
        await msg.reply_text(f"مبلغ {money(offer)} از کیف پول برای سفارش #{oid} پرداخت شود؟",
                             reply_markup=keyboard([[button("✅ تأیید پرداخت", f"walletpayok:{oid}:{nonce}"),
                                                    button("انصراف", f"order:{oid}")]]))
    elif action == "walletpayok":
        if context.user_data.get("wallet_payment") != (oid, parts[1]):
            await msg.reply_text("درخواست پرداخت منقضی شده. دوباره سفارش را باز کن.")
            return
        context.user_data.pop("wallet_payment")
        offer = json.loads(row["offer"])
        result = store.wallet_move(db, user, offer["currency"], -int(Decimal(offer["price"]) * 100), user, oid)
        if result == "ok":
            await msg.reply_text(f"✅ سفارش #{oid} از کیف پول پرداخت شد و در صف ساخت قرار گرفت.")
            await best_effort(context.bot, shop["admin"], f"سفارش #{oid} از کیف پول پرداخت شد. مشتری {user}")
        else:
            await msg.reply_text("موجودی این ارز کافی نیست." if result == "balance" else "این سفارش قبلاً بررسی شده.")
    elif action == "receipt" and row["status"] == "payment" and store.setting(db, "payment"):
        context.user_data.clear()
        context.user_data["receipt"] = oid
        await msg.reply_text("شماره پیگیری تراکنش را بفرست. اطلاعات کارت یا رمز را وارد نکن.")
    elif action in {"approve", "reject"}:
        status = "queued" if action == "approve" else "rejected"
        with db:
            changed = db.execute("""
                UPDATE orders SET status=?, next_at=0 WHERE id=? AND status='submitted'
            """, (status, oid)).rowcount
        if changed:
            text = f"سفارش #{oid} · {STATUSES[status]}"
            await msg.reply_text(text)
            await best_effort(context.bot, row["customer"], text)
        else:
            await msg.reply_text("این سفارش قبلاً بررسی شده.")
    elif action == "login" and row["status"] == "ready":
        await login_message(context.bot, row, shop["cipher"])
    elif action in {"power", "runpower"} and row["status"] == "ready":
        operation = parts[1]
        offer = json.loads(row["offer"])
        if action == "power":
            nonce = secrets.token_hex(8)
            context.user_data["power"] = (oid, operation, nonce)
            await msg.reply_text(f"{POWER[operation]} سرور سفارش #{oid}؟", reply_markup=keyboard([[
                button("تأیید", f"runpower:{oid}:{operation}:{nonce}"), button("انصراف", f"order:{oid}"),
            ]]))
        elif context.user_data.pop("power", None) == (oid, operation, parts[2]):
            try:
                await providers.power(
                    offer["provider"], offer, row["server_id"], operation, secrets.token_hex(16),
                    provider_credential(shop, offer["provider"]),
                )
            except (*providers.ERRORS, InvalidToken, KeyError, ValueError):
                await msg.reply_text("اجرای عملیات تأیید نشد. وضعیت سرور را بررسی کن.")
            else:
                await msg.reply_text("درخواست عملیات به دیتاسنتر ارسال شد.")


async def setup_input(update, context, draft):
    shop = settings(context)
    db, cipher = shop["db"], shop["cipher"]
    message = update.message
    value = message.text.strip()
    kind, provider = draft
    if kind == "key":
        try:
            await message.delete()
        except TelegramError:
            pass
        try:
            credential = providers.parse_credential(provider, value)
        except ValueError:
            await message.reply_text("قالب کلید معتبر نیست. طبق راهنمای همان دیتاسنتر دوباره بفرست.")
            return
        try:
            await providers.check_credential(provider, credential)
        except (*providers.ERRORS, ValueError, TypeError):
            await message.reply_text("اتصال تأیید نشد. مقدار کلید و مجوز خواندن را بررسی کن.")
            return
        store.save_credential(db, cipher, provider, credential)
        text = f"✅ اتصال {providers.NAMES[provider]} تأیید و کلید رمزگذاری شد. برای فروش، تعرفه ثبت کن و ظرفیت را روشن کن."
    elif kind == "payment":
        if not 1 <= len(value) <= 1500:
            await message.reply_text("متن پرداخت باید ۱ تا ۱۵۰۰ کاراکتر باشد.")
            return
        store.set_setting(db, "payment", value)
        text = "✅ متن راهنمای پرداخت ذخیره شد."
    else:
        try:
            offer = await prepare_offer(shop, json.loads(value))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            await message.reply_text("تعرفه یا قیمت معتبر نیست. ارز، قیمت پایه و اتصال API را بررسی کن.")
            return
        store.save_offer(db, offer)
        text = price_confirmation(offer)
    context.user_data.pop("setup_input", None)
    await message.reply_text(text, reply_markup=keyboard([[button("⬅️ تنظیمات فروشگاه", "setup")]]))


async def receipt(update, context):
    tariff = context.user_data.get("tariff", {})
    if owner(update, context) and tariff.get("step") == "manual":
        match = re.fullmatch(r"([A-Z]{3})\s+([0-9]{1,12}(?:\.[0-9]{1,6})?)", update.message.text.strip().upper())
        if not match:
            await update.message.reply_text("ارز و قیمت پایه را مانند USD 10.00 بفرست.")
            return
        tariff["offer"]["currency"] = match[1]
        try:
            await tariff_preview(update.message, tariff, match[2])
        except (ValueError, KeyError, TypeError, ArithmeticError):
            await update.message.reply_text("قیمت معتبر نیست. مبلغ پایه را دوباره بفرست.")
        return
    if private(update) and (customer_draft := context.user_data.get("customer_input")):
        await customer_input(update, context, customer_draft)
        return
    draft = context.user_data.get("setup_input")
    if draft and owner(update, context):
        await setup_input(update, context, draft)
        return
    if not private(update) or not (oid := context.user_data.get("receipt")):
        return
    value = update.message.text.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{4,80}", value) or re.fullmatch(r"\d{16}", value):
        await update.message.reply_text("شماره پیگیری معتبر را با حروف انگلیسی یا عدد وارد کن. شماره کارت را نفرست.")
        return
    db = settings(context)["db"]
    try:
        with db:
            changed = db.execute("""
                UPDATE orders SET reference=?, status='submitted', notified=0, next_at=0
                WHERE id=? AND customer=? AND status='payment'
            """, (value, oid, update.effective_user.id)).rowcount
    except sqlite3.IntegrityError:
        await update.message.reply_text("شماره پیگیری قبلاً ثبت شده. شماره درست را بفرست.")
        return
    context.user_data.pop("receipt", None)
    await update.message.reply_text("درخواست برای بررسی پرداخت ثبت شد." if changed else "این سفارش قابل ثبت نیست.")


def owner(update, context):
    return private(update) and update.effective_user.id == settings(context)["admin"]


async def admin_text(update, context):
    if not owner(update, context):
        return
    db = settings(context)["db"]
    command, _, value = update.message.text.partition(" ")
    command = command.split("@", 1)[0].lower()
    if command == "/update":
        await updater.update(update.message, context, db)
        return
    if command == "/cost":
        parts = value.split()
        row = db.execute("SELECT data FROM offers WHERE sku=? AND enabled=1", (parts[0],)).fetchone() if len(parts) == 2 else None
        if not row:
            await update.message.reply_text("نمونه: /cost SKU 10.00 یا /cost SKU auto")
            return
        try:
            offer = await prepare_offer(settings(context), {**json.loads(row[0]), "base_price": parts[1]})
        except (ValueError, KeyError, TypeError, ArithmeticError):
            await update.message.reply_text("قیمت تأیید نشد. قیمت پایه را دستی بفرست یا ارز و اتصال API را بررسی کن.")
            return
        store.save_offer(db, offer)
        await update.message.reply_text(price_confirmation(offer))
        return
    if command == "/plans":
        rows = store.offers(db)
        lines = [f"{offer['sku']} · {providers.NAMES[offer['provider']]} · {money(offer)}" + (" · قیمت قدیمی، قابل اصلاح با /cost" if "base_price" not in offer else "") for offer in rows]
        for offset in range(0, len(lines) or 1, 25):
            await update.message.reply_text("\n".join(lines[offset:offset+25]) or "تعرفه‌ای ثبت نشده. نمونهٔ /plan در README است.")
        return
    if command == "/unplan":
        with db:
            changed = db.execute("UPDATE offers SET enabled=0 WHERE sku=?", (value.strip(),)).rowcount
        await update.message.reply_text("تعرفه غیرفعال شد." if changed else "تعرفه پیدا نشد.")
        return
    if command == "/attach":
        parts = value.split()
        if len(parts) != 2 or not parts[0].isdigit() or not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", parts[1]):
            await update.message.reply_text("نمونه: /attach 12 شناسه-سرویس")
            return
        with db:
            changed = db.execute("""
                UPDATE orders SET remote_id=?, status='provisioning', next_at=0, deadline=?
                WHERE id=? AND status='review' AND login IS NOT NULL
            """, (parts[1], int(time.time()) + 3600, int(parts[0]))).rowcount
        await update.message.reply_text("بررسی سرور موجود شروع شد." if changed else "سفارش قابل بازیابی نیست.")
        return
    try:
        offer = await prepare_offer(settings(context), json.loads(value))
    except (ValueError, KeyError, TypeError, ArithmeticError):
        await update.message.reply_text("قالب تعرفه معتبر نیست. نمونهٔ /plan و فیلدهای ارائه‌دهنده را در README بررسی کن.")
        return
    store.save_offer(db, offer)
    await update.message.reply_text(price_confirmation(offer))


def validate_offer(offer):
    fields = ("sku", "provider", "city", "label", "os", "currency")
    if any(not isinstance(offer[k], str) or not 1 <= len(offer[k]) <= 64 for k in fields):
        raise ValueError("Invalid text fields")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,25}", offer["sku"]) or not re.fullmatch(r"[A-Z]{3}", offer["currency"]):
        raise ValueError("Invalid SKU or currency")
    if offer.get("period", "monthly") not in {"monthly", "hourly"}:
        raise ValueError("Invalid billing period")
    if "base_price" not in offer:
        raise ValueError("Missing base price")
    provider = offer["provider"]
    required = {
        "aws": ("image", "type", "subnet", "group"), "kamatera": ("datacenter", "disk_src_0", "cpu", "ram", "disk_size_0"),
        "hetzner": ("location", "server_type", "image"), "linode": ("region", "type", "image"),
        "vultr": ("region", "plan", "os_id"), "cherry": ("region", "plan", "image", "cycle"),
        "doprax": ("plan", "location"), "nocthost": ("providerId", "regionId", "planId", "osId"),
    }[provider]
    allowed = {
        "kamatera": ("traffic",), "nocthost": ("publicIpv4",),
    }.get(provider, ())
    form = offer["form"]
    if not isinstance(form, dict) or not set(required) <= form.keys() or set(form) - set(required + allowed):
        raise ValueError("Invalid provider form")
    if any(type(value) not in (str, int, bool) or isinstance(value, str) and len(value) > 160 for value in form.values()):
        raise ValueError("Invalid provider form values")
    if "windows" in offer["os"].lower() or (provider == "nocthost" and str(form["osId"]) in {"2514", "501", "371"}):
        raise ValueError("Linux required")
    if provider == "aws" and not re.fullmatch(r"[a-z0-9-]{5,32}", offer["region_id"]):
        raise ValueError("Invalid AWS region")
    if provider == "cherry" and (type(offer["project_id"]) is not int or offer["project_id"] < 1):
        raise ValueError("Invalid Cherry project")
    if "user" in offer and not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", offer["user"]):
        raise ValueError("Invalid login name")
    return offer


def main():
    logging.basicConfig(level=logging.WARNING)
    os.umask(0o077)
    path = Path(os.getenv("CLOUDDOCK_DATA", "~/.local/share/clouddock")).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    app = Application.builder().token(os.environ["CLOUDDOCK_BOT_TOKEN"]).build()
    db = store.open_db(path / "orders.sqlite3")
    cipher = store.load_cipher(path, db, os.getenv("CLOUDDOCK_DATA_KEY"))
    tag = store.setting(db, "account_tag")
    if not tag:
        tag = os.getenv("CLOUDDOCK_ACCOUNT_TAG") or secrets.token_hex(5)
        if not re.fullmatch(r"[a-z0-9-]{3,18}", tag):
            raise ValueError("Invalid CLOUDDOCK_ACCOUNT_TAG")
        store.set_setting(db, "account_tag", tag)
    if os.getenv("CLOUDDOCK_PAYMENT") and not store.setting(db, "payment"):
        store.set_setting(db, "payment", os.environ["CLOUDDOCK_PAYMENT"])
    for provider in providers.NAMES:
        legacy = os.getenv("CLOUDDOCK_" + provider.upper())
        if legacy and not store.credential(db, provider):
            store.save_credential(db, cipher, provider, legacy)
    app.bot_data["shop"] = {
        "db": db, "cipher": cipher, "tag": tag, "admin": int(os.environ["CLOUDDOCK_ADMIN_ID"]),
    }
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler(("plan", "plans", "unplan", "cost", "attach", "update"), admin_text))
    app.add_handler(CallbackQueryHandler(tariff_button, pattern=r"^(?:newplan|tf:[a-f0-9]{16}:(?:pick|page|save|bulk):[0-9]{1,8})$"))
    app.add_handler(CallbackQueryHandler(callbacks, pattern=(
        r"^(?:home|buy|admin|setup|paytext|wallet|profile|support|finduser|updatebot|(?:provider|toggle|apikey):[a-z]+|(?:order|receipt|login|inspect|approve|reject|customer|messageuser|credit|debit|walletpay):[0-9]{1,18}"
        r"|buyhours:[a-f0-9]{16}:[0-9]{1,9}:(?:6|12|24|48|72|168)|walletpayok:[0-9]{1,18}:[a-f0-9]{16}|customerconfirm:[a-f0-9]{16}|(?:orders|servers|queue|users):[0-9]{1,9}|(?:pick|pickpage|checkout|quotepage):[a-f0-9]{8,16}:[0-9]{1,9}"
        r"|power:[0-9]{1,18}:(?:start|stop|reboot)|runpower:[0-9]{1,18}:(?:start|stop|reboot):[a-f0-9]{16})$"
    )))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receipt))
    app.job_queue.run_repeating(order_worker, interval=15, first=2, job_kwargs={"max_instances": 1})
    if db.execute("SELECT 1 FROM update_message WHERE id=1").fetchone():
        app.job_queue.run_repeating(updater.finish, interval=20, first=2)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
