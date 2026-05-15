import logging
import os
import re
import warnings
from typing import Optional

# PTB warns when CallbackQueryHandler is used as a ConversationHandler entry
# point with per_message=False. Our flow is correct (per-user tracking), so
# suppress the noise.
warnings.filterwarnings(
    "ignore",
    message=".*per_message=False.*CallbackQueryHandler.*",
    category=UserWarning,
)

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from database import Database
from scheduler import build_scheduler

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set — create .env with BOT_TOKEN=<token>")

# Proxy for Telegram Bot API only; Ozon is fetched directly (see parser.py)
TELEGRAM_PROXY: str | None = os.getenv("TELEGRAM_PROXY") or None

db = Database()

# ── Conversation states ──────────────────────────────────────────────────────
AWAIT_URL, AWAIT_TITLE, AWAIT_PRICE_ADD = 1, 2, 3   # /add
AWAIT_PRICE_SELECT, AWAIT_PRICE_VALUE   = 10, 11      # /price


# ── Helpers ──────────────────────────────────────────────────────────────────

def fmt_price(p: float) -> str:
    return f"{p:,.0f} ₽".replace(",", " ")  # thin space thousands sep


def parse_price_input(text: str) -> Optional[float]:
    """Accept '74389', '74 389', '74,389', '74.389' → float. Rejects negatives."""
    if text.strip().startswith("-"):
        return None
    s = re.sub(r"[^\d.,]", "", text.replace("\xa0", "").replace(" ", ""))
    for sep in (",", "."):
        count = s.count(sep)
        if count == 1:
            left, right = s.split(sep)
            if len(right) == 3:          # thousands sep: "74.389" → 74389
                s = s.replace(sep, "")
            else:                         # decimal point: "74.5" → 74.5
                s = s.replace(sep, ".")
            break
        elif count > 1:                  # "74,389,000" → 74389000
            s = s.replace(sep, "")
    try:
        val = float(s) if s else 0.0
        return val if val > 0 else None
    except ValueError:
        return None


def product_card(row, index: Optional[int] = None, show_link: bool = False) -> str:
    delta = row["cur_price"] - row["init_price"]
    arrow = "📉" if delta < 0 else ("📈" if delta > 0 else "➡️")
    pct   = abs(delta / row["init_price"] * 100) if row["init_price"] else 0
    prefix = f"{index}. " if index is not None else ""
    card = (
        f"{prefix}📦 *{row['title'][:55]}*\n"
        f"   💰 Сейчас: *{fmt_price(row['cur_price'])}*\n"
        f"   {arrow} от начала: {fmt_price(abs(delta))} ({pct:.1f}%)\n"
        f"   🆔 ID: `{row['id']}`"
    )
    if show_link:
        card += f"\n   🔗 [Ozon]({row['url']})"
    return card


def list_keyboard(products) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(f"💰 Цена #{r['id']}", callback_data=f"upd_{r['id']}"),
            InlineKeyboardButton("🗑",                  callback_data=f"del_{r['id']}"),
        ]
        for r in products
    ]
    return InlineKeyboardMarkup(rows)


async def _apply_price_update(
    send_fn, product_id: int, new_price: float
) -> None:
    """Update DB and send comparison result via send_fn(text)."""
    product  = db.get_product(product_id)
    old_price = product["cur_price"]
    db.update_price(product_id, new_price)

    title = product["title"][:60]
    url   = product["url"]

    if new_price < old_price:
        diff = old_price - new_price
        pct  = diff / old_price * 100
        text = (
            f"📉 *Цена снизилась!*\n\n"
            f"📦 *{title}*\n"
            f"💰 {fmt_price(old_price)} → *{fmt_price(new_price)}*\n"
            f"🎉 Дешевле на *{fmt_price(diff)}* ({pct:.1f}%)\n\n"
            f"🔗 [Открыть на Ozon]({url})"
        )
    elif new_price > old_price:
        diff = new_price - old_price
        pct  = diff / old_price * 100
        text = (
            f"📈 Цена выросла\n\n"
            f"📦 *{title}*\n"
            f"💰 {fmt_price(old_price)} → {fmt_price(new_price)}\n"
            f"↑ Дороже на {fmt_price(diff)} ({pct:.1f}%)"
        )
    else:
        text = (
            f"➡️ Цена не изменилась: *{fmt_price(new_price)}*\n"
            f"📦 {title}"
        )

    await send_fn(text)


# ── Basic commands ───────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.effective_user.first_name
    await update.message.reply_text(
        f"👋 Привет, *{name}*!\n\n"
        "🛒 *Ozon Price Tracker* — слежу за ценами и сообщаю о скидках.\n\n"
        "📋 *Команды:*\n"
        "• /add — добавить товар\n"
        "• /price — ввести новую цену\n"
        "• /list — мои товары\n"
        "• /check — запросить обновление цен\n"
        "• /delete — удалить товар\n"
        "• /help — справка\n\n"
        "⏰ Каждые *6 часов* буду напоминать обновить цены.",
        parse_mode="Markdown",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 *Как пользоваться:*\n\n"
        "1. /add — добавьте ссылку, название и начальную цену\n"
        "2. Когда цена изменится — нажмите /price и введите новую\n"
        "3. Бот сравнит с предыдущей и сообщит о снижении\n"
        "4. Каждые 6 часов бот пришлёт напоминание обновить цены\n\n"
        "💡 *Ссылки Ozon:*\n"
        "`https://www.ozon.ru/product/название-123456/`\n"
        "`https://ozon.ru/t/AbCdEfG` (короткая ссылка)",
        parse_mode="Markdown",
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("❌ Отменено.")
    return ConversationHandler.END


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    products = db.get_user_products(user_id)
    if not products:
        await update.message.reply_text("📭 Список пуст. Добавьте товар командой /add")
        return

    lines = [f"📋 *Ваши товары* ({len(products)} шт.):\n"]
    for i, row in enumerate(products, 1):
        lines.append(product_card(row, index=i, show_link=True))

    await update.message.reply_text(
        "\n\n".join(lines),
        parse_mode="Markdown",
        reply_markup=list_keyboard(products),
        disable_web_page_preview=True,
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_list(update, context)


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a manual price-update prompt to the user."""
    user_id  = update.effective_user.id
    products = db.get_user_products(user_id)
    if not products:
        await update.message.reply_text("📭 Список пуст. Добавьте товар командой /add")
        return
    await _send_price_update_prompt(context.bot, user_id, products)


# ── /add conversation  (URL → title → initial price) ────────────────────────

async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🔗 *Шаг 1/3* — Отправьте ссылку на товар Ozon.\n\n"
        "Варианты:\n"
        "• Ссылка: `https://ozon.ru/t/AbCdEfG`\n"
        "• Шеринг из приложения Ozon — нажмите *Поделиться* и перешлите сообщение сюда 👆\n\n"
        "/cancel для отмены",
        parse_mode="Markdown",
    )
    return AWAIT_URL


async def add_got_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from parser import share_parse_text, get_product_info, normalize_url
    import asyncio

    text = update.message.text.strip()

    # ── Fast path: detect Ozon share text (title + price + URL in one message) ──
    shared = share_parse_text(text)
    if shared:
        ozon_url, title, price = shared
        db.add_product(update.effective_user.id, ozon_url, title, price)
        await update.message.reply_text(
            f"✅ *Добавлено из поделиться!*\n\n"
            f"📦 *{title[:60]}*\n"
            f"💰 Цена: *{fmt_price(price)}*\n\n"
            f"🔔 Используйте /price чтобы обновить цену.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📋 Список товаров", callback_data="show_list"),
            ]]),
            disable_web_page_preview=True,
        )
        return ConversationHandler.END

    # ── Regular URL path ───────────────────────────────────────────────────────
    if "ozon.ru" not in text and "ozon.com" not in text:
        await update.message.reply_text(
            "❌ Не похоже на ссылку Ozon или шеринг из приложения.\n\n"
            "Попробуйте ещё раз или /cancel"
        )
        return AWAIT_URL

    context.user_data["add_url"] = normalize_url(text)

    # Try auto-parse price in background while asking for title
    msg = await update.message.reply_text("⏳ Пытаюсь получить данные с Ozon…")
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, get_product_info, context.user_data["add_url"])

    if result:
        auto_title, auto_price = result
        context.user_data["add_title"]       = auto_title
        context.user_data["add_price_auto"]  = auto_price
        await msg.edit_text(
            f"✅ Данные получены!\n\n"
            f"📦 *{auto_title[:60]}*\n"
            f"💰 Цена: *{fmt_price(auto_price)}*\n\n"
            f"Всё верно? Нажмите ✅ или введите своё название:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Сохранить", callback_data="add_confirm_auto"),
                InlineKeyboardButton("✏️ Изменить", callback_data="add_edit_manual"),
            ]]),
        )
        return AWAIT_TITLE  # reuse state — user can confirm or override
    else:
        await msg.edit_text(
            "⚠️ Не удалось получить данные автоматически.\n\n"
            "📝 *Шаг 2/3* — Введите название товара:\n"
            "Примеры: `MacBook Air M2`  `Велосипед MINAKO F11`",
            parse_mode="Markdown",
        )
        return AWAIT_TITLE


async def add_got_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Handle text input OR callback from auto-parse confirm buttons
    if update.callback_query:
        query = update.callback_query
        await query.answer()
        if query.data == "add_confirm_auto":
            # User confirmed auto-parsed data — save directly
            url   = context.user_data.pop("add_url",        "")
            title = context.user_data.pop("add_title",      "")
            price = context.user_data.pop("add_price_auto", 0.0)
            db.add_product(update.effective_user.id, url, title, price)
            await query.message.reply_text(
                f"✅ *Сохранено!*\n\n📦 *{title[:60]}*\n💰 {fmt_price(price)}",
                parse_mode="Markdown",
            )
            return ConversationHandler.END
        else:  # add_edit_manual
            await query.message.reply_text(
                "📝 Введите название товара:",
                parse_mode="Markdown",
            )
            return AWAIT_TITLE

    title = update.message.text.strip()
    if len(title) < 2:
        await update.message.reply_text("❌ Слишком короткое. Попробуйте ещё раз:")
        return AWAIT_TITLE
    context.user_data["add_title"] = title
    # If we already have auto-price, ask to confirm it
    auto_price = context.user_data.pop("add_price_auto", None)
    if auto_price:
        context.user_data["add_price_prefill"] = auto_price
        await update.message.reply_text(
            f"💰 *Шаг 3/3* — Цена с Ozon: *{fmt_price(auto_price)}*\n\n"
            f"Введите другую цену или отправьте `+` чтобы принять:",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            "💰 *Шаг 3/3* — Введите текущую цену товара:\n\n"
            "Форматы: `74389`  `74 389`  `74,389`",
            parse_mode="Markdown",
        )
    return AWAIT_PRICE_ADD


async def add_got_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    # "+" means accept the pre-filled auto price
    if text == "+" and context.user_data.get("add_price_prefill"):
        price = context.user_data.pop("add_price_prefill")
    else:
        context.user_data.pop("add_price_prefill", None)
        price = parse_price_input(text)

    if not price:
        await update.message.reply_text(
            "❌ Не понял цену. Введите число:\n`74389`  `74 389`  `74,389`\n\n/cancel",
            parse_mode="Markdown",
        )
        return AWAIT_PRICE_ADD

    url   = context.user_data.pop("add_url",   "")
    title = context.user_data.pop("add_title", "")
    db.add_product(update.effective_user.id, url, title, price)

    await update.message.reply_text(
        f"✅ *Товар добавлен!*\n\n"
        f"📦 *{title}*\n"
        f"💰 Начальная цена: *{fmt_price(price)}*\n\n"
        f"🔔 Используйте /price чтобы обновить цену.\n"
        f"🔗 [Открыть на Ozon]({url})",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📋 Список товаров", callback_data="show_list"),
            InlineKeyboardButton("➕ Ещё товар",      callback_data="add_more"),
        ]]),
        disable_web_page_preview=True,
    )
    return ConversationHandler.END


# ── /price conversation  (choose product → enter new price) ─────────────────

async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    products = db.get_user_products(user_id)
    if not products:
        await update.message.reply_text("📭 Нет товаров. Добавьте командой /add")
        return ConversationHandler.END

    buttons = [
        [InlineKeyboardButton(
            f"📦 {r['title'][:38]}  {fmt_price(r['cur_price'])}",
            callback_data=f"sel_{r['id']}",
        )]
        for r in products
    ]
    await update.message.reply_text(
        "💰 *Выберите товар для обновления цены:*",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    return AWAIT_PRICE_SELECT


async def price_product_selected(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """User tapped a product from /price list."""
    query = update.callback_query
    await query.answer()
    pid = int(query.data.split("_")[1])
    return await _prompt_new_price(query, context, pid)


async def upd_price_btn_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point via 'upd_{id}' button from /check or scheduler message."""
    query = update.callback_query
    await query.answer()
    pid = int(query.data.split("_")[1])
    return await _prompt_new_price(query, context, pid)


async def _prompt_new_price(query, context, product_id: int) -> int:
    product = db.get_product(product_id)
    if not product or product["user_id"] != query.from_user.id:
        await query.answer("❌ Товар не найден", show_alert=True)
        return ConversationHandler.END

    context.user_data["price_product_id"] = product_id
    await query.message.reply_text(
        f"📦 *{product['title'][:60]}*\n"
        f"💰 Последняя цена: *{fmt_price(product['cur_price'])}*\n\n"
        f"Введите *новую цену* (или /cancel):",
        parse_mode="Markdown",
    )
    return AWAIT_PRICE_VALUE


async def price_got_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    price = parse_price_input(update.message.text)
    if not price:
        await update.message.reply_text(
            "❌ Не понял цену. Введите число:\n`74389`  `74 389`\n\n/cancel",
            parse_mode="Markdown",
        )
        return AWAIT_PRICE_VALUE

    pid = context.user_data.pop("price_product_id", None)
    if not pid:
        await update.message.reply_text("❌ Потерян контекст. Начните заново с /price")
        return ConversationHandler.END

    if not db.get_product(pid):
        await update.message.reply_text("❌ Товар не найден.")
        return ConversationHandler.END

    async def _send(text: str):
        await update.message.reply_text(text, parse_mode="Markdown")

    await _apply_price_update(_send, pid, price)
    return ConversationHandler.END


# ── Scheduler ────────────────────────────────────────────────────────────────

async def _send_price_update_prompt(bot, user_id: int, products: list):
    buttons = [
        [InlineKeyboardButton(
            f"💰 {row['title'][:45]}",
            callback_data=f"upd_{row['id']}",
        )]
        for row in products
    ]
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"⏰ *Время проверить цены!*\n\n"
                f"Нажмите на товар и введите его актуальную цену.\n"
                f"Отслеживается товаров: *{len(products)}*"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except Exception as e:
        logger.error("Cannot notify user %s: %s", user_id, e)


async def scheduled_check_all(app: Application):
    """Called by APScheduler every 6 h — asks users to update prices."""
    users: dict[int, list] = {}
    for row in db.get_all_products():
        users.setdefault(row["user_id"], []).append(dict(row))

    for user_id, products in users.items():
        await _send_price_update_prompt(app.bot, user_id, products)


# ── Callback handlers (outside conversations) ────────────────────────────────

async def cb_show_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    products = db.get_user_products(query.from_user.id)
    if not products:
        await query.edit_message_text("📭 Список пуст.")
        return
    lines = [f"📋 *Ваши товары* ({len(products)} шт.):\n"]
    for i, row in enumerate(products, 1):
        lines.append(product_card(row, index=i, show_link=True))
    await query.edit_message_text(
        "\n\n".join(lines),
        parse_mode="Markdown",
        reply_markup=list_keyboard(products),
        disable_web_page_preview=True,
    )


async def cb_add_more(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(
        "🔗 *Шаг 1/3* — Отправьте ссылку на товар Ozon:\n\n/cancel для отмены",
        parse_mode="Markdown",
    )
    # We need to start the add conversation; simplest is to tell user to use /add
    await query.message.reply_text("Используйте команду /add")


async def cb_delete_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pid     = int(query.data.split("_")[1])
    product = db.get_product(pid)
    if not product or product["user_id"] != query.from_user.id:
        await query.edit_message_text("❌ Товар не найден.")
        return
    await query.edit_message_text(
        f"🗑 *Удалить товар?*\n\n"
        f"📦 {product['title'][:60]}\n"
        f"💰 {fmt_price(product['cur_price'])}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Удалить", callback_data=f"confirm_del_{pid}"),
            InlineKeyboardButton("❌ Отмена",  callback_data="cancel_del"),
        ]]),
    )


async def cb_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pid     = int(query.data.split("_")[2])
    deleted = db.delete_product(pid, query.from_user.id)
    await query.edit_message_text("✅ Товар удалён." if deleted else "❌ Не удалось удалить.")


async def cb_delete_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("❌ Удаление отменено.")


# ── Entry point ──────────────────────────────────────────────────────────────

def main():
    builder = Application.builder().token(BOT_TOKEN)

    if TELEGRAM_PROXY:
        builder = builder.proxy(TELEGRAM_PROXY)
        logger.info("Telegram → proxy %s", TELEGRAM_PROXY)
    else:
        logger.info("Telegram → direct (no proxy)")

    app = builder.build()

    # ── /add: URL/share → title → price ──────────────────────────────────
    add_conv = ConversationHandler(
        entry_points=[CommandHandler("add", cmd_add)],
        states={
            AWAIT_URL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_got_url),
            ],
            AWAIT_TITLE: [
                # Text input OR callback from "✅ Сохранить" / "✏️ Изменить"
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_got_title),
                CallbackQueryHandler(add_got_title, pattern=r"^add_(confirm_auto|edit_manual)$"),
            ],
            AWAIT_PRICE_ADD: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_got_price),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
    )

    # ── /price + scheduler buttons: select product → enter price ──────────
    price_conv = ConversationHandler(
        entry_points=[
            CommandHandler("price", cmd_price),
            CallbackQueryHandler(upd_price_btn_entry, pattern=r"^upd_\d+$"),
        ],
        states={
            AWAIT_PRICE_SELECT: [
                CallbackQueryHandler(price_product_selected, pattern=r"^sel_\d+$"),
            ],
            AWAIT_PRICE_VALUE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, price_got_value),
            ],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
    )

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("list",   cmd_list))
    app.add_handler(CommandHandler("check",  cmd_check))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(add_conv)
    app.add_handler(price_conv)

    app.add_handler(CallbackQueryHandler(cb_show_list,      pattern=r"^show_list$"))
    app.add_handler(CallbackQueryHandler(cb_add_more,       pattern=r"^add_more$"))
    app.add_handler(CallbackQueryHandler(cb_delete_ask,     pattern=r"^del_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_delete_confirm, pattern=r"^confirm_del_\d+$"))
    app.add_handler(CallbackQueryHandler(cb_delete_cancel,  pattern=r"^cancel_del$"))

    scheduler = build_scheduler(lambda: scheduled_check_all(app))

    async def post_init(_app: Application):
        scheduler.start()
        logger.info("Bot and scheduler are running")

    app.post_init = post_init
    logger.info("Starting bot…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
