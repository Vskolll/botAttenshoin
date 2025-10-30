# bot.py
import os
import re
import secrets
import string
import logging
from dataclasses import dataclass
from typing import Optional, Dict
from datetime import datetime, timedelta, timezone

from aiohttp import ClientSession, ClientTimeout
from dotenv import load_dotenv
from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    Message,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

# === ЛОГИ ===
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("bot")

# === ЗАГРУЗКА .env ===
load_dotenv()

# === КОНСТАНТЫ ОПЛАТЫ ===
PAY_AMOUNT_RUB = 5000
PAY_CARD = "4323 3473 6843 0150"
ACCESS_WINDOW = timedelta(days=30)  # ровно 1 месяц ≈ 30 дней

# === КОНФИГ ===
@dataclass
class Config:
    token: str
    admin_secret: str
    api_base: str
    public_base: str
    admin_telegram_id: int


def get_config() -> Config:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    admin_secret = os.getenv("ADMIN_API_SECRET", "")
    api_base = (os.getenv("API_BASE", "https://geo-photo-report.onrender.com")).rstrip("/")
    public_base = (os.getenv("PUBLIC_BASE", "https://cick.one")).rstrip("/")
    admin_tid_str = os.getenv("ADMIN_TELEGRAM_ID", "")

    if not token:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN")
    if not admin_secret:
        raise RuntimeError("Missing ADMIN_API_SECRET")
    if not admin_tid_str or not admin_tid_str.isdigit():
        raise RuntimeError("Missing or invalid ADMIN_TELEGRAM_ID")

    return Config(
        token=token,
        admin_secret=admin_secret,
        api_base=api_base,
        public_base=public_base,
        admin_telegram_id=int(admin_tid_str),
    )


CFG = get_config()
TIMEOUT = ClientTimeout(total=20)

# === ПАМЯТЬ (in-memory; после рестарта очищается) ===
class AccessState:
    def __init__(self):
        # ключ: user_id -> dict с полями:
        #   status: "none" | "waiting_receipt" | "active"
        #   approved_at: datetime | None
        #   expires_at: datetime | None
        #   link_quota: int (0/1) — можно ли создать 1 ссылку
        #   last_receipt_msg_id: int | None
        self.users: Dict[int, dict] = {}

    def get(self, user_id: int) -> dict:
        st = self.users.get(user_id)
        if not st:
            st = {
                "status": "none",
                "approved_at": None,
                "expires_at": None,
                "link_quota": 0,
                "last_receipt_msg_id": None,
            }
            self.users[user_id] = st
        return st

    def set_waiting(self, user_id: int, msg_id: Optional[int] = None):
        st = self.get(user_id)
        st["status"] = "waiting_receipt"
        st["last_receipt_msg_id"] = msg_id

    def approve(self, user_id: int):
        st = self.get(user_id)
        now = datetime.now(timezone.utc)
        st["status"] = "active"
        st["approved_at"] = now
        st["expires_at"] = now + ACCESS_WINDOW
        st["link_quota"] = 1

    def reject(self, user_id: int):
        st = self.get(user_id)
        st["status"] = "none"
        st["approved_at"] = None
        st["expires_at"] = None
        st["link_quota"] = 0

    def consume_quota(self, user_id: int) -> bool:
        st = self.get(user_id)
        if st["link_quota"] > 0:
            st["link_quota"] -= 1
            return True
        return False

    def is_active(self, user_id: int) -> bool:
        st = self.get(user_id)
        if st["status"] != "active" or not st["expires_at"]:
            return False
        return datetime.now(timezone.utc) < st["expires_at"]

    def remaining(self, user_id: int) -> timedelta:
        st = self.get(user_id)
        if st["expires_at"]:
            delta = st["expires_at"] - datetime.now(timezone.utc)
            return max(delta, timedelta(0))
        return timedelta(0)


STATE = AccessState()

# === УТИЛИТЫ ===
def slugify(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9\-]+", "-", s).strip("-")
    return s[:40]


def gen_slug(base: Optional[str]) -> str:
    base = slugify(base or "") or "user"
    tail = "".join(secrets.choice(string.hexdigits.lower()) for _ in range(4))
    return f"{base}-{tail}"[:40]


def format_remaining(td: timedelta) -> str:
    total_seconds = int(td.total_seconds())
    days = total_seconds // 86400
    minutes = (total_seconds % 3600) // 60
    return f"{days} дн {minutes} мин"


def timer_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⏳ Остаток", callback_data="timer")]]
    )


# === API ===
async def api_register_link(session: ClientSession, slug: str, chat_id: int, owner_id: Optional[int]) -> dict:
    """
    Поддерживает 4 варианта «успеха»:
    1) JSON {ok:true, slug}
    2) JSON {slug}
    3) 200 с текстом/HTML, где встречается /r/<slug>
    4) 200/201/204 пустой — считаем успехом и возвращаем переданный slug
    Любая явная ошибка из JSON -> RuntimeError(error).
    """
    url = f"{CFG.api_base}/api/register-link"
    payload = {"slug": slug, "chatId": str(chat_id)}
    if owner_id:
        payload["ownerId"] = str(owner_id)

    headers = {
        "Authorization": f"Bearer {CFG.admin_secret}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
    }

    log.info("POST %s payload=%s", url, payload)
    async with session.post(url, json=payload, headers=headers, timeout=TIMEOUT) as resp:
        raw_text = await resp.text()
        data = None
        try:
            data = await resp.json(content_type=None)
        except Exception:
            pass

        # Успех: JSON с ok/slug
        if isinstance(data, dict) and data.get("slug") and (data.get("ok") in (True, None) or "ok" not in data):
            return {"ok": True, "slug": data["slug"]}

        # Успех: нашли /r/<slug> в тексте/HTML
        if resp.status == 200 and isinstance(raw_text, str) and raw_text.strip():
            m = re.search(r"/r/([a-z0-9\-]{3,40})", raw_text, flags=re.I)
            if m:
                return {"ok": True, "slug": m.group(1)}
            m2 = re.search(r"\b([a-z0-9][a-z0-9\-]{1,38}[a-z0-9])\b", raw_text, flags=re.I)
            if m2 and "-" in m2.group(1):
                return {"ok": True, "slug": m2.group(1)}

        # Успех: пустой ответ, но статус удачный — принимаем наш slug
        if resp.status in (200, 201, 204) and (not raw_text or not raw_text.strip()) and not isinstance(data, dict):
            return {"ok": True, "slug": slug}

        # Ошибки от сервера в JSON
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(data["error"])

        # Иные случаи — ошибка
        snippet = (raw_text or "").strip()
        if len(snippet) > 300:
            snippet = snippet[:300] + "…"
        raise RuntimeError(f"Bad response {resp.status}: {snippet or 'empty body'}")


# === ХЕНДЛЕРЫ ===
async def start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Привет! Я бот OneClick.\n\n"
        "Чтобы создать ссылку, сначала оплати доступ: /buy\n\n"
        "Команды:\n"
        "• /buy — реквизиты и загрузка чека (5 000 ₽)\n"
        "• /status — статус доступа и таймер\n"
        "• /create_site <slug> — создать ссылку (доступно после подтверждения оплаты, 1 раз)\n"
        "• /my_link — пример формата ссылки"
    )


async def buy(update: Update, _: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    STATE.set_waiting(user.id)
    await update.message.reply_text(
        f"💳 Оплата доступа — {PAY_AMOUNT_RUB} ₽\n"
        f"Реквизиты: {PAY_CARD}\n\n"
        "После оплаты пришли сюда чек (фото или документ). "
        "Админ проверит и включит доступ на 30 дней (1 кастомная ссылка)."
    )


async def handle_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    st = STATE.get(user.id)

    if st["status"] != "waiting_receipt":
        # Игнорируем любые медиа, если не ждем чек
        return

    msg: Message = update.message
    STATE.set_waiting(user.id, msg_id=msg.message_id)

    # Копируем чек админу
    try:
        caption = f"🧾 Чек от @{user.username or user.id} (user_id={user.id}). Проверить и подтвердить?"
        kb = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Подтвердить", callback_data=f"approve:{user.id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{user.id}"),
            ]]
        )
        if msg.photo:
            # берём максимальное по размеру фото
            file_id = msg.photo[-1].file_id
            await context.bot.send_photo(
                chat_id=CFG.admin_telegram_id,
                photo=file_id,
                caption=caption,
                reply_markup=kb,
            )
        elif msg.document:
            await context.bot.send_document(
                chat_id=CFG.admin_telegram_id,
                document=msg.document.file_id,
                caption=caption,
                reply_markup=kb,
            )
        else:
            # на всякий случай
            await context.bot.forward_message(
                chat_id=CFG.admin_telegram_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
            )
            await context.bot.send_message(
                chat_id=CFG.admin_telegram_id,
                text=caption,
                reply_markup=kb,
            )
        await msg.reply_text("🧾 Чек получен. Ждём подтверждения администратора.")
    except Exception as e:
        log.exception("forward receipt failed: %s", e)
        await msg.reply_text("⚠️ Не удалось переслать чек администратору. Попробуй ещё раз /buy")


async def admin_only(update: Update) -> bool:
    uid = update.effective_user.id if update.effective_user else 0
    return uid == CFG.admin_telegram_id


async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /approve <user_id>")
        return
    user_id = int(context.args[0])
    STATE.approve(user_id)
    await update.message.reply_text(f"✅ Пользователю {user_id} выдан доступ (30 дней, 1 ссылка).")

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text="✅ Оплата подтверждена! Доступ активен на 30 дней. "
                 "Теперь можно создать 1 кастомную ссылку: /create_site <slug>",
            reply_markup=timer_keyboard(),
        )
    except Exception as e:
        log.warning("notify user failed: %s", e)


async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /reject <user_id>")
        return
    user_id = int(context.args[0])
    STATE.reject(user_id)
    await update.message.reply_text(f"❌ Пользователю {user_id} отказано (сброшено).")

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text="❌ Чек отклонён администратором. Если это ошибка — свяжись с поддержкой и пришли корректный чек: /buy"
        )
    except Exception as e:
        log.warning("notify user failed: %s", e)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()  # мгновенный ответ, чтобы не крутилось
    data = q.data or ""

    # Кнопка таймера у пользователя
    if data == "timer":
        user_id = q.from_user.id
        st = STATE.get(user_id)
        if not STATE.is_active(user_id):
            await q.answer("⏳ Доступ не активен или истёк.", show_alert=True)
            return
        rem = STATE.remaining(user_id)
        await q.answer(f"Осталось: {format_remaining(rem)}", show_alert=False)
        return

    # Кнопки модерации у админа
    if data.startswith("approve:") or data.startswith("reject:"):
        if q.from_user.id != CFG.admin_telegram_id:
            await q.answer("Недостаточно прав.")
            return
        _, uid_str = data.split(":")
        if not uid_str.isdigit():
            await q.answer("Некорректный user_id")
            return
        user_id = int(uid_str)
        if data.startswith("approve:"):
            STATE.approve(user_id)
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n✅ Подтверждено.")
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text="✅ Оплата подтверждена! Доступ активен на 30 дней. "
                         "Теперь можно создать 1 кастомную ссылку: /create_site <slug>",
                    reply_markup=timer_keyboard(),
                )
            except Exception:
                pass
        else:
            STATE.reject(user_id)
            await q.edit_message_caption(caption=(q.message.caption or "") + "\n\n❌ Отклонено.")
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text="❌ Чек отклонён администратором. Можешь загрузить другой чек: /buy"
                )
            except Exception:
                pass
        return


async def create_site(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    st = STATE.get(user.id)

    # Проверка доступа
    if not STATE.is_active(user.id):
        if st["status"] == "waiting_receipt":
            await update.message.reply_text("⏳ Ждём подтверждения оплаты администратором.")
        else:
            await update.message.reply_text(
                "💰 Сначала оплати доступ (5 000 ₽) и дождись подтверждения: /buy"
            )
        return

    if st["link_quota"] <= 0:
        await update.message.reply_text("⚠️ Лимит на создание ссылки исчерпан. Доступ включает только 1 ссылку.")
        return

    user_arg = (context.args[0] if context.args else "").strip()
    slug = slugify(user_arg) if user_arg else gen_slug(user.username or f"user{user.id}")

    if not slug or len(slug) < 3:
        await update.message.reply_text("⚠️ Слаг слишком короткий. Пример: /create_site myshop")
        return

    await update.message.reply_text("⏳ Создаю ссылку…")
    last_err = None

    async with ClientSession(timeout=TIMEOUT) as session:
        for i in range(3):
            try:
                use_slug = slug if i == 0 else gen_slug(slug)
                reg = await api_register_link(session, use_slug, chat.id, user.id)
                url = f"{CFG.public_base}/r/{reg['slug']}"

                # Сжигаем квоту (1 раз)
                if not STATE.consume_quota(user.id):
                    await update.message.reply_text("⚠️ Квота уже израсходована.")
                    return

                rem = STATE.remaining(user.id)
                await update.message.reply_text(
                    f"✅ Готово!\n"
                    f"🔗 {url}\n\n"
                    f"Все отчёты по ней будут приходить в этот чат.\n"
                    f"⏳ Доступ активен ещё: {format_remaining(rem)}",
                    reply_markup=timer_keyboard(),
                )
                return
            except RuntimeError as e:
                last_err = str(e)
                # если занято — пробуем другой слаг
                if any(k in last_err.lower() for k in ("exist", "already", "занят")):
                    continue
                break
            except Exception as e:
                last_err = str(e)
                break

    if last_err and any(k in last_err.lower() for k in ("exist", "already", "занят")):
        await update.message.reply_text("❌ Такой слаг уже занят. Укажи другой: /create_site другой-слаг")
    else:
        await update.message.reply_text(f"❌ Не удалось создать ссылку. Ошибка: {last_err}")


async def my_link(update: Update, _: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    base = slugify(user.username or f"user{user.id}") or "user"
    await update.message.reply_text(
        "📎 Формат твоей ссылки:\n"
        f"{CFG.public_base}/r/<твой-слаг>\n\n"
        f"Подсказка: {base}-xxxx\n"
        f"Создать: /create_site <slug>"
    )


async def status_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    st = STATE.get(user.id)

    if STATE.is_active(user.id):
        rem = format_remaining(STATE.remaining(user.id))
        quota = st["link_quota"]
        await update.message.reply_text(
            f"✅ Доступ активен.\n"
            f"⏳ Осталось: {rem}\n"
            f"🎯 Квота на ссылки: {quota}/1",
            reply_markup=timer_keyboard(),
        )
        return

    if st["status"] == "waiting_receipt":
        await update.message.reply_text("⏳ Ждём подтверждения оплаты администратором.")
        return

    await update.message.reply_text("❌ Доступ не активен. Оплатить: /buy")


# === ЗАПУСК ===
def main():
    app = Application.builder().token(CFG.token).build()

    # команды пользователя
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("create_site", create_site))
    app.add_handler(CommandHandler("my_link", my_link))

    # команды админа
    app.add_handler(CommandHandler("approve", approve_cmd))
    app.add_handler(CommandHandler("reject", reject_cmd))

    # чек — фото или документ
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_receipt))

    # инлайн-кнопки
    app.add_handler(CallbackQueryHandler(callback_handler))

    print("✅ Бот запущен! Готов принимать команды.")
    app.run_polling(allowed_updates=None)


if __name__ == "__main__":
    main()
