from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import monotonic
from typing import Any

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    CopyTextButton,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    Update,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from crypto_verifier import (
    fetch_btc_usdt_rate,
    normalize_tx_hash,
    usdt_minor_to_btc_amount,
    validate_tx_hash_format,
    verify_blockchain_transaction,
)

LOGGER = logging.getLogger("vouchers_x.aiogram")
PAGE_SIZE = 5
CUSTOM_EMOJI_ID_RE = re.compile(r"^\d{10,25}$")


class QuantityInput(StatesGroup):
    awaiting_amount = State()


class CryptoTxInput(StatesGroup):
    awaiting_hash = State()


def escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def format_custom_emoji(
    custom_emoji_id: str | None, fallback_emoji: str = ""
) -> str:
    fallback = fallback_emoji.strip()
    if custom_emoji_id and CUSTOM_EMOJI_ID_RE.fullmatch(custom_emoji_id.strip()):
        placeholder = escape(fallback or "✨")
        return f'<tg-emoji emoji-id="{custom_emoji_id.strip()}">{placeholder}</tg-emoji>'
    return escape(fallback)


def is_channel_member_status(status: str, is_member: bool | None = None) -> bool:
    if status in {"member", "administrator", "creator"}:
        return True
    if status == "restricted":
        return bool(is_member)
    return False


def normalize_code(value: str) -> str:
    return re.sub(r"\s+", "", value.strip()).upper()


def calculate_discount(subtotal_minor: int, discount_type: str, value: int) -> int:
    if subtotal_minor <= 0 or value <= 0:
        return 0
    if discount_type == "percent":
        return min(subtotal_minor, subtotal_minor * value // 100)
    return min(subtotal_minor, value)


def format_price(minor: int, currency: str) -> str:
    amount = Decimal(minor) / Decimal(100)
    if currency == "INR":
        return f"₹{amount:,.2f}"
    return f"{amount:,.2f} USDT"


def decode_page_query(encoded: str | None) -> str:
    if not encoded:
        return ""
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        return base64.urlsafe_b64decode(padded).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""


def register_handlers(
    dispatcher: Dispatcher,
    bot: Any,
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    service = MarketplaceBot(bot, sessions)
    dispatcher.message.register(service.start, CommandStart())
    dispatcher.message.register(service.shop, Command("shop"))
    dispatcher.message.register(service.search, Command("search"))
    dispatcher.message.register(service.orders, Command("orders"))
    dispatcher.message.register(service.coupon, Command("coupon"))
    dispatcher.message.register(service.redeem, Command("redeem"))
    dispatcher.message.register(service.rewards, Command("rewards", "referrals"))
    dispatcher.message.register(service.support, Command("support"))
    dispatcher.message.register(service.warranty, Command("warranty"))
    dispatcher.message.register(service.emoji_inspector, Command("emoji"))
    dispatcher.message.register(
        service.handle_quantity_input,
        StateFilter(QuantityInput.awaiting_amount),
    )
    dispatcher.message.register(
        service.handle_crypto_tx_input,
        StateFilter(CryptoTxInput.awaiting_hash),
    )
    dispatcher.message.register(service.text_search, F.text)
    dispatcher.callback_query.register(service.handle_callback)

    @dispatcher.errors()
    async def on_error(event: Any) -> bool:
        LOGGER.exception("Telegram update failed", exc_info=event.exception)
        return True

    return service


class MarketplaceBot:
    def __init__(
        self,
        bot: Any,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self.bot = bot
        self.sessions = sessions
        self._menu_cache_lock = asyncio.Lock()
        self._menu_rows_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._settings_cache: tuple[float, dict[str, Any]] | None = None
        self._bot_username: str | None = None
        self._member_ok: dict[int, float] = {}
        self._categories_cache: tuple[float, list[str]] = (0.0, [])
        self._seen_users: dict[str, str | None] = {}

    async def get_bot_settings(self) -> dict[str, Any]:
        if self._settings_cache and monotonic() - self._settings_cache[0] < 2:
            return self._settings_cache[1]
        async with self.sessions() as session:
            row = (
                await session.execute(
                    text("SELECT * FROM marketplace_bot_settings WHERE id = 1")
                )
            ).mappings().first()
        settings = dict(row) if row else {
            "force_join_enabled": False,
            "force_join_channel_id": None,
            "force_join_invite_url": None,
            "welcome_fallback_emoji": "✨",
            "welcome_custom_emoji_id": None,
            "payment_fallback_emoji": "💳",
            "payment_custom_emoji_id": None,
            "category_emojis": {},
        }
        self._settings_cache = (monotonic(), settings)
        return settings

    async def check_force_join_membership(self, user_id: int) -> tuple[bool, dict[str, Any]]:
        settings = await self.get_bot_settings()
        if not settings.get("force_join_enabled"):
            return True, settings
        channel_id = (settings.get("force_join_channel_id") or "").strip()
        if not channel_id:
            return True, settings
        if self._member_ok.get(user_id, 0.0) > monotonic():
            return True, settings
        try:
            member = await self.bot.get_chat_member(channel_id, user_id)
            allowed = is_channel_member_status(
                str(getattr(member, "status", "")),
                getattr(member, "is_member", None),
            )
            if allowed:
                if len(self._member_ok) > 50000:
                    self._member_ok.clear()
                self._member_ok[user_id] = monotonic() + 300
            return allowed, settings
        except Exception as exc:
            LOGGER.warning(
                "Force-Join getChatMember check failed for channel %s: %s",
                channel_id,
                exc,
            )
            return False, settings

    @staticmethod
    def force_join_keyboard(invite_url: str | None) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        if invite_url:
            rows.append([InlineKeyboardButton(text="📢 JOIN CHANNEL", url=invite_url)])
        rows.append(
            [
                MarketplaceBot.make_inline_button(
                    "VERIFY JOIN",
                    "forcejoin:verify",
                    "✅",
                    style="success",
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def enforce_force_join(self, user_id: int, target: Any, edit: bool = False) -> bool:
        allowed, settings = await self.check_force_join_membership(user_id)
        if allowed:
            return True
        text_msg = (
            "<b>Channel Membership Required</b>\n"
            "Please join our official Telegram channel first, then tap <b>VERIFY JOIN</b> to unlock the bot."
        )
        kb = self.force_join_keyboard(settings.get("force_join_invite_url"))
        if edit and hasattr(target, "edit_text"):
            try:
                await target.edit_text(text_msg, reply_markup=kb)
            except TelegramBadRequest:
                await target.answer(text_msg, reply_markup=kb)
        else:
            await target.answer(text_msg, reply_markup=kb)
        return False

    async def welcome_message_text(self) -> str:
        settings = await self.get_bot_settings()
        icon = format_custom_emoji(
            settings.get("welcome_custom_emoji_id"),
            settings.get("welcome_fallback_emoji") or "✨",
        )
        prefix = f"{icon} " if icon else ""
        return os.environ.get(
            "BOT_WELCOME_MESSAGE",
            f"{prefix}<b>Welcome to Vouchers X</b>\nInstant digital vouchers, rewards, and order tracking.",
        )

    async def start(self, message: Message, command: CommandObject) -> None:
        user = message.from_user
        if not user:
            return
        user_id = str(user.id)
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_account(session, user_id, user.username)
                await self.ensure_profile(session, user_id)
                referrer_id = self.parse_referrer(command.args)
                if referrer_id:
                    result = await self.record_referral(session, referrer_id, user_id)
                    if result == "recorded":
                        await message.answer(
                            "Referral link applied. Your referrer earns points after "
                            "you complete a qualifying paid order."
                        )
                    elif result == "self_referral":
                        await message.answer(
                            "Self-referrals are not eligible for rewards."
                        )
        if not await self.enforce_force_join(user.id, message):
            return
        args = (command.args or "").strip()
        if args.startswith("product_") and args[8:].isdigit():
            view = await self.product_detail_view(int(args[8:]), 1)
            if view:
                await message.answer(view[0], reply_markup=view[1])
                return
        await message.answer(
            await self.welcome_message_text(),
            reply_markup=await self.build_menu_keyboard("main"),
        )

    async def shop(self, message: Message) -> None:
        if message.from_user and not await self.enforce_force_join(
            message.from_user.id, message
        ):
            return
        await self.ensure_message_account(message)
        await self.show_product_list(message, 1, "")

    async def search(self, message: Message, command: CommandObject) -> None:
        if message.from_user and not await self.enforce_force_join(
            message.from_user.id, message
        ):
            return
        await self.ensure_message_account(message)
        await self.show_product_list(message, 1, (command.args or "").strip())

    async def text_search(self, message: Message) -> None:
        if not message.text or message.text.startswith("/"):
            return
        if message.from_user and not await self.enforce_force_join(
            message.from_user.id, message
        ):
            return
        if await self.handle_menu_action(message, message.text.strip()):
            return
        await self.ensure_message_account(message)
        await self.show_product_list(message, 1, message.text.strip())

    async def handle_menu_action(self, message: Message, label: str) -> bool:
        actions = {
            "🛍️ Shop": "shop",
            "📊 Stats": "stats",
            "🧳 My Orders": "orders",
            "🌐 Language": "language",
            "🔔 Notifications": "notifications",
            "💳 My Deposits": "deposits",
            "🌍 Set Region": "region",
            "🎁 Gift Code": "gift",
            "📘 Bot Tutorial": "tutorial",
            "📃 Send Price List": "price_list",
            "💱 Currency": "currency",
            "🔐 API Key": "api_key",
            "🛍️ Shop Grouping": "grouping",
            "⬅️ Back": "home",
            "💰 Top-up Wallet": "topup",
            "⚙️ Settings": "settings",
            "🆘 Support": "support",
            "🛒 Pre-Order": "preorder",
            "🛟 Warranty Claim": "warranty",
            "⭐ Refer": "refer",
            "🎉 Freebies": "freebies",
        }
        action = actions.get(label)
        if not action:
            return False
        if action == "shop":
            await self.show_product_list(message, 1, "")
        elif action == "stats":
            await self.show_stats(message)
        elif action == "orders":
            await self.orders(message)
        elif action == "language":
            await message.answer(
                "Choose your preferred language. English remains the fallback "
                "for messages that do not yet have a translation.",
                reply_markup=self.language_keyboard(),
            )
        elif action == "notifications":
            await self.toggle_notifications(message)
        elif action == "deposits":
            await message.answer(
                "Deposit history is not available in this bot yet. "
                "Your existing order and payment status is available under My Orders."
            )
        elif action == "region":
            await message.answer(
                "Choose your region.",
                reply_markup=self.region_keyboard(),
            )
        elif action == "gift":
            await message.answer(
                "To apply a gift card, send /redeem CODE. "
                "Use /redeem clear to detach it."
            )
        elif action == "tutorial":
            await message.answer(
                "<b>Bot tutorial</b>\n"
                "• Tap Shop to browse products and categories.\n"
                "• Use /search followed by a product name to search.\n"
                "• Tap Buy to create an order request.\n"
                "• Use /orders to check payment and delivery status.\n"
                "• Use /coupon CODE and /redeem CODE for checkout discounts.\n"
                "• Use /rewards to view loyalty points and referral status."
            )
        elif action == "price_list":
            await self.send_price_list(message)
        elif action == "currency":
            await message.answer(
                "Choose a display preference. Product prices remain in their "
                "listed currency; no exchange-rate conversion is configured.",
                reply_markup=self.currency_keyboard(),
            )
        elif action == "api_key":
            await message.answer(
                "Customer API keys are not issued in Telegram. Never send passwords, "
                "payment secrets, or API tokens to the bot."
            )
        elif action == "grouping":
            await self.show_categories(message)
        elif action == "home":
            await message.answer(
                "<b>Welcome to Vouchers X</b>\nChoose an option below.",
                reply_markup=await self.build_menu_keyboard("main"),
            )
        elif action == "topup":
            await message.answer(
                "Wallet top-ups are not enabled yet. Contact support for payment help."
            )
        elif action == "settings":
            await message.answer(
                "<b>Settings</b>\nChoose language, notifications, region, or currency.",
                reply_markup=await self.build_menu_keyboard("settings"),
            )
        elif action == "support":
            await self.support(message)
        elif action == "preorder":
            await message.answer(
                "Choose an out-of-stock product and tap Pre-order to request one. "
                "You will receive a confirmation when your request is saved."
            )
            await self.show_product_list(message, 1, "")
        elif action == "warranty":
            await message.answer(
                "Submit a warranty claim with /warranty ORDER_ID and a short reason.\n"
                "Example: /warranty 123 Voucher code was already used."
            )
        elif action == "refer":
            await self.rewards(message)
        elif action == "freebies":
            await self.show_freebies(message)
        return True

    async def orders(self, message: Message) -> None:
        if not message.from_user:
            return
        if not await self.enforce_force_join(message.from_user.id, message):
            return
        async with self.sessions() as session:
            rows = await self.fetch_orders(session, str(message.from_user.id))
        await message.answer(
            self.orders_text(rows),
            reply_markup=self.orders_keyboard(rows),
        )

    async def coupon(self, message: Message, command: CommandObject) -> None:
        user = message.from_user
        if not user:
            return
        if not await self.enforce_force_join(user.id, message):
            return
        user_id = str(user.id)
        code = normalize_code(command.args or "")
        async with self.sessions() as session:
            async with session.begin():
                account = await self.ensure_account(session, user_id, user.username)
                if not code:
                    await message.answer(
                        "Use /coupon CODE to attach a coupon, or "
                        "/coupon clear to remove it."
                    )
                    return
                if code == "CLEAR":
                    await session.execute(
                        text(
                            "UPDATE marketplace_loyalty_accounts "
                            "SET active_coupon_code = NULL "
                            "WHERE telegram_user_id = :user_id"
                        ),
                        {"user_id": user_id},
                    )
                    await message.answer("Attached coupon removed.")
                    return

                coupon = await self.fetch_coupon(session, code)
                valid, reason = await self.validate_coupon(
                    session, coupon, user_id, None, 0, check_minimum=False
                )
                if not valid:
                    await message.answer(
                        f"Coupon <b>{escape(code)}</b> cannot be used: "
                        f"{escape(reason)}"
                    )
                    return
                await session.execute(
                    text(
                        "UPDATE marketplace_loyalty_accounts "
                        "SET active_coupon_code = :code "
                        "WHERE telegram_user_id = :user_id"
                    ),
                    {"code": code, "user_id": user_id},
                )
        description = (
            f"{coupon['discount_value']}% off"
            if coupon["discount_type"] == "percent"
            else (
                f"{format_price(coupon['discount_value'], coupon['currency'] or 'INR')} "
                "off"
            )
        )
        await message.answer(
            f"Coupon <b>{escape(code)}</b> ({description}) attached. "
            "It will be checked again at checkout."
        )

    async def redeem(self, message: Message, command: CommandObject) -> None:
        user = message.from_user
        if not user:
            return
        if not await self.enforce_force_join(user.id, message):
            return
        user_id = str(user.id)
        code = normalize_code(command.args or "")
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_account(session, user_id, user.username)
                if not code:
                    await message.answer(
                        "Use /redeem CODE to attach a gift card, or "
                        "/redeem clear to remove it."
                    )
                    return
                if code == "CLEAR":
                    await session.execute(
                        text(
                            "UPDATE marketplace_loyalty_accounts "
                            "SET active_gift_card_code = NULL "
                            "WHERE telegram_user_id = :user_id"
                        ),
                        {"user_id": user_id},
                    )
                    await message.answer("Attached gift card removed.")
                    return
                card = await self.fetch_gift_card(session, code)
                reason = self.gift_card_error(card, None)
                if reason:
                    await message.answer(
                        f"Gift card <b>{escape(code)}</b> cannot be used: "
                        f"{escape(reason)}"
                    )
                    return
                await session.execute(
                    text(
                        "UPDATE marketplace_loyalty_accounts "
                        "SET active_gift_card_code = :code "
                        "WHERE telegram_user_id = :user_id"
                    ),
                    {"code": code, "user_id": user_id},
                )
        await message.answer(
            f"Gift card <b>{escape(code)}</b> attached with "
            f"{format_price(card['remaining_minor'], card['currency'])} remaining. "
            f"It applies to {card['currency']} orders."
        )

    async def rewards(self, message: Message) -> None:
        user = message.from_user
        if not user:
            return
        if not await self.enforce_force_join(user.id, message):
            return
        await message.answer(
            await self.rewards_text(str(user.id), user.username),
            reply_markup=self.back_to_shop_keyboard(),
        )

    async def support(self, message: Message) -> None:
        if message.from_user and not await self.enforce_force_join(
            message.from_user.id, message
        ):
            return
        contact = os.environ.get("SUPPORT_CONTACT", "").strip()
        message_text = (
            f"<b>Support</b>\n{escape(contact)}"
            if contact
            else "<b>Support</b>\nThe store has not configured a support contact yet."
        )
        await message.answer(
            message_text, reply_markup=self.back_to_shop_keyboard()
        )

    async def warranty(self, message: Message, command: CommandObject) -> None:
        user = message.from_user
        if user and not await self.enforce_force_join(user.id, message):
            return
        args = (command.args or "").strip()
        match = re.match(r"^(\d+)\s+(.+)$", args, re.DOTALL)
        if not user or not match:
            await message.answer(
                "Use /warranty ORDER_ID followed by a short reason.\n"
                "Example: /warranty 123 Voucher code was already used."
            )
            return
        order_id = int(match.group(1))
        description = match.group(2).strip()[:2000]
        async with self.sessions() as session:
            async with session.begin():
                order = (
                    await session.execute(
                        text(
                            """
                            SELECT id, payment_status, delivery_status
                            FROM marketplace_orders
                            WHERE id = :order_id AND telegram_user_id = :user_id
                            FOR UPDATE
                            """
                        ),
                        {"order_id": order_id, "user_id": str(user.id)},
                    )
                ).mappings().first()
                if not order or order["payment_status"] != "paid":
                    await message.answer(
                        "I could not find a paid order with that ID on your account."
                    )
                    return
                existing = await session.scalar(
                    text(
                        "SELECT id FROM marketplace_warranty_claims "
                        "WHERE order_id = :order_id"
                    ),
                    {"order_id": order_id},
                )
                if existing:
                    await message.answer(
                        f"A warranty claim for order #{order_id} is already recorded."
                    )
                    return
                await session.execute(
                    text(
                        """
                        INSERT INTO marketplace_warranty_claims (
                          telegram_user_id, order_id, description, status
                        )
                        VALUES (:user_id, :order_id, :description, 'open')
                        """
                    ),
                    {
                        "user_id": str(user.id),
                        "order_id": order_id,
                        "description": description,
                    },
                )
        await message.answer(
            f"Warranty claim for order #{order_id} was submitted. "
            "The store team will review it."
        )

    async def show_stats(self, message: Message) -> None:
        user = message.from_user
        if not user:
            return
        async with self.sessions() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT
                          COUNT(*)::int AS total_orders,
                          COUNT(*) FILTER (WHERE payment_status = 'paid')::int AS paid_orders,
                          COUNT(*) FILTER (WHERE payment_status = 'pending_payment')::int AS pending_orders,
                          COALESCE(SUM(total_minor) FILTER (WHERE payment_status = 'paid' AND currency = 'INR'), 0)::bigint AS paid_inr_minor,
                          COALESCE(SUM(total_minor) FILTER (WHERE payment_status = 'paid' AND currency = 'USDT'), 0)::bigint AS paid_usdt_minor
                        FROM marketplace_orders
                        WHERE telegram_user_id = :user_id
                        """
                    ),
                    {"user_id": str(user.id)},
                )
            ).mappings().one()
        await message.answer(
            "<b>Your account stats</b>\n"
            f"Orders: {row['total_orders']}\n"
            f"Paid orders: {row['paid_orders']}\n"
            f"Awaiting payment: {row['pending_orders']}\n"
            f"Paid total: {format_price(row['paid_inr_minor'], 'INR')} · "
            f"{format_price(row['paid_usdt_minor'], 'USDT')}"
        )

    async def toggle_notifications(self, message: Message) -> None:
        user = message.from_user
        if not user:
            return
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_profile(session, str(user.id))
                result = await session.execute(
                    text(
                        """
                        UPDATE marketplace_bot_profiles
                        SET notifications_enabled = NOT notifications_enabled
                        WHERE telegram_user_id = :user_id
                        RETURNING notifications_enabled
                        """
                    ),
                    {"user_id": str(user.id)},
                )
                enabled = bool(result.scalar_one())
        await message.answer(
            f"Notifications are now {'on' if enabled else 'off'}. "
            "You can change this again from the menu."
        )

    async def send_price_list(self, message: Message) -> None:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT name, category, currency, price_minor, stock_count
                        FROM marketplace_products
                        WHERE active = TRUE
                        ORDER BY category, name
                        LIMIT 30
                        """
                    )
                )
            ).mappings().all()
        if not rows:
            await message.answer("There are no active products in the catalogue yet.")
            return
        lines = ["<b>Current price list</b>"]
        for row in rows:
            stock = "In stock" if row["stock_count"] > 0 else "Out of stock"
            lines.append(
                f"• {escape(row['name'])} — "
                f"{format_price(row['price_minor'], row['currency'])} "
                f"({escape(row['category'])}, {stock})"
            )
        await message.answer("\n".join(lines))

    async def show_freebies(self, message: Message) -> None:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, name, category, description, currency,
                               price_minor, stock_count, fallback_emoji, custom_emoji_id
                        FROM marketplace_products
                        WHERE active = TRUE AND price_minor = 0
                        ORDER BY updated_at DESC, id DESC
                        LIMIT :limit
                        """
                    ),
                    {"limit": PAGE_SIZE},
                )
            ).mappings().all()
        items = [dict(row) for row in rows]
        if not items:
            await message.answer("There are no free products available right now.")
            return
        await message.answer(
            self.product_list_text(items, 1, len(items), "Freebies"),
            reply_markup=await self.product_keyboard(1, "Freebies", len(items), items),
        )

    async def show_categories(self, message: Message) -> None:
        categories = await self.get_categories()
        if not categories:
            await message.answer("There are no product categories yet.")
            return
        rows = [
            [
                InlineKeyboardButton(
                    text=category[:30],
                    callback_data=f"category:{self.encode_callback(category)}",
                )
            ]
            for category in categories
        ]
        await message.answer(
            "<b>Browse by category</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def ensure_profile(
        self, session: AsyncSession, user_id: str
    ) -> dict[str, Any]:
        result = await session.execute(
            text(
                """
                INSERT INTO marketplace_bot_profiles (telegram_user_id)
                VALUES (:user_id)
                ON CONFLICT (telegram_user_id) DO UPDATE
                  SET telegram_user_id = EXCLUDED.telegram_user_id
                RETURNING *
                """
            ),
            {"user_id": user_id},
        )
        return dict(result.mappings().one())

    async def save_profile_value(
        self, user_id: str, column: str, value: str
    ) -> None:
        allowed_columns = {"language_code", "display_currency", "region"}
        if column not in allowed_columns:
            raise ValueError("Unsupported profile preference")
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_profile(session, user_id)
                await session.execute(
                    text(
                        f"UPDATE marketplace_bot_profiles "
                        f"SET {column} = :value WHERE telegram_user_id = :user_id"
                    ),
                    {"value": value, "user_id": user_id},
                )

    async def update_notification_preference(
        self, user_id: str, message: Any
    ) -> None:
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_profile(session, user_id)
                result = await session.execute(
                    text(
                        """
                        UPDATE marketplace_bot_profiles
                        SET notifications_enabled = NOT notifications_enabled
                        WHERE telegram_user_id = :user_id
                        RETURNING notifications_enabled
                        """
                    ),
                    {"user_id": user_id},
                )
                enabled = bool(result.scalar_one())
        await message.edit_text(
            f"Notifications are now {'on' if enabled else 'off'}.",
            reply_markup=await self.build_menu_keyboard("settings"),
        )

    async def create_preorder_request(
        self, user_id: str, product_id: int, message: Any
    ) -> None:
        async with self.sessions() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        """
                        SELECT id, name, stock_count, active
                        FROM marketplace_products
                        WHERE id = :product_id
                        FOR UPDATE
                        """
                    ),
                    {"product_id": product_id},
                )
                product = result.mappings().first()
                if not product or not product["active"]:
                    await message.edit_text(
                        "This product is no longer available.",
                        reply_markup=self.back_to_shop_keyboard(),
                    )
                    return
                if product["stock_count"] > 0:
                    await message.edit_text(
                        "This product is in stock now. Open it again to place an order.",
                        reply_markup=self.back_to_shop_keyboard(),
                    )
                    return
                inserted = await session.execute(
                    text(
                        """
                        INSERT INTO marketplace_preorder_requests (
                          telegram_user_id, product_id, status
                        )
                        VALUES (:user_id, :product_id, 'pending')
                        ON CONFLICT (telegram_user_id, product_id) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {"user_id": user_id, "product_id": product_id},
                )
                is_new = inserted.scalar_one_or_none() is not None
        await message.edit_text(
            (
                f"Pre-order request saved for <b>{escape(product['name'])}</b>. "
                "The store can contact you when it is available."
                if is_new
                else f"You already have a pending request for <b>{escape(product['name'])}</b>."
            ),
            reply_markup=self.back_to_shop_keyboard(),
        )

    async def show_order_details(
        self, message: Any, user_id: str, order_id: int
    ) -> None:
        async with self.sessions() as session:
            result = await session.execute(
                text(
                    """
                    SELECT id, product_name_snapshot, quantity, currency,
                           subtotal_minor, discount_minor, vip_discount_minor,
                           coupon_code, gift_card_code, gift_card_applied_minor,
                            total_minor, payment_status, delivery_status, created_at,
                            delivered_voucher_code
                    FROM marketplace_orders
                    WHERE id = :order_id AND telegram_user_id = :user_id
                    """
                ),
                {"order_id": order_id, "user_id": user_id},
            )
            order = result.mappings().first()
        if not order:
            await message.edit_text(
                "That order was not found on your account.",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return
        created_at = order["created_at"]
        timestamp = (
            created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if created_at
            else "Unknown"
        )
        lines = [
            f"<b>Order #{order['id']}</b>",
            escape(order["product_name_snapshot"]),
            f"Quantity: {order['quantity']}",
            f"Subtotal: {format_price(order['subtotal_minor'] or order['total_minor'], order['currency'])}",
        ]
        discount_total = int(order["discount_minor"] or 0) + int(
            order["gift_card_applied_minor"] or 0
        )
        if discount_total:
            lines.append(f"Discounts: -{format_price(discount_total, order['currency'])}")
        lines.extend(
            [
                f"Total: {format_price(order['total_minor'], order['currency'])}",
                f"Payment: {escape(str(order['payment_status']).replace('_', ' '))}",
                f"Delivery: {escape(str(order['delivery_status']).replace('_', ' '))}",
                f"Placed: {escape(timestamp)}",
            ]
        )
        if order["delivery_status"] == "delivered":
            if order["delivered_voucher_code"]:
                lines.append(
                    "Delivered code: "
                    f"<code>{escape(order['delivered_voucher_code'])}</code>"
                )
            else:
                lines.append(
                    "Your delivery was sent in Telegram. Contact support if you need it resent."
                )
        await message.edit_text(
            "\n".join(lines),
            reply_markup=self.orders_keyboard([dict(order)]),
        )

    async def handle_callback(
        self, callback: CallbackQuery, event_update: Update, state: FSMContext
    ) -> None:
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        message = callback.message
        if not message or not hasattr(message, "edit_text"):
            return
        data = callback.data or ""
        user_id = str(callback.from_user.id)
        username = callback.from_user.username

        if data == "forcejoin:verify":
            allowed, settings = await self.check_force_join_membership(
                callback.from_user.id
            )
            if allowed:
                await message.edit_text(
                    await self.welcome_message_text(),
                    reply_markup=await self.build_menu_keyboard("main"),
                )
            else:
                await message.edit_text(
                    "<b>Membership Not Verified Yet</b>\n"
                    "Please join the channel using <b>JOIN CHANNEL</b> first, then tap <b>VERIFY JOIN</b> again.",
                    reply_markup=self.force_join_keyboard(
                        settings.get("force_join_invite_url")
                    ),
                )
            return

        if not await self.enforce_force_join(
            callback.from_user.id, message, edit=True
        ):
            return

        if data == "nav:home":
            await message.edit_text(
                await self.welcome_message_text(),
                reply_markup=await self.build_menu_keyboard("main"),
            )
        elif data == "nav:shop":
            await self.edit_product_list(message, 1, "")
        elif data == "nav:orders":
            async with self.sessions() as session:
                rows = await self.fetch_orders(session, user_id)
            await message.edit_text(
                self.orders_text(rows), reply_markup=self.orders_keyboard(rows)
            )
        elif data == "nav:rewards":
            await message.edit_text(
                await self.rewards_text(user_id, username),
                reply_markup=self.back_to_home_keyboard(),
            )
        elif data == "nav:support":
            contact = os.environ.get("SUPPORT_CONTACT", "").strip()
            await message.edit_text(
                f"<b>Support</b>\n{escape(contact)}"
                if contact
                else "<b>Support</b>\nThe store has not configured a support contact yet.",
                reply_markup=self.back_to_home_keyboard(),
            )
        elif data == "nav:topup":
            await message.edit_text(
                "<b>Top-up Wallet</b>\nWallet top-ups are not enabled yet. Contact support for payment help.",
                reply_markup=self.back_to_home_keyboard(),
            )
        elif data == "nav:preorder":
            await message.edit_text(
                "<b>Pre-Order</b>\nOpen an out-of-stock voucher in the Shop and tap <b>Pre-order / notify me</b> to reserve a request.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🛍️ Open Shop", callback_data="nav:shop")],
                        [InlineKeyboardButton(text="◀️ Back", callback_data="nav:home")],
                    ]
                ),
            )
        elif data == "nav:freebies":
            await self.edit_freebies(message)
        elif data == "settings:open":
            await message.edit_text(
                await self.settings_summary_text(user_id),
                reply_markup=await self.build_menu_keyboard("settings"),
            )
        elif data == "settings:stats":
            await message.edit_text(
                await self.stats_text(user_id),
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:deposits":
            await message.edit_text(
                "<b>My Deposits</b>\nDeposit history is not available yet. Track your order payments under <b>My Orders</b>.",
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:gift":
            await message.edit_text(
                "<b>Gift Code</b>\nSend <code>/redeem CODE</code> to attach a gift card, or <code>/coupon CODE</code> to apply a coupon.",
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:tutorial":
            await message.edit_text(
                "<b>Bot Tutorial</b>\n"
                "• Tap <b>Shop</b> to browse categories and vouchers.\n"
                "• Send any product name or <code>/search keyword</code> to search.\n"
                "• Tap <b>Buy</b> to create an order request.\n"
                "• Use <code>/coupon CODE</code> or <code>/redeem CODE</code> for discounts.\n"
                "• Track orders and codes under <b>My Orders</b>.",
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:price_list":
            await message.edit_text(
                await self.price_list_text(),
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:api_key":
            await message.edit_text(
                "<b>API Key</b>\nCustomer API keys are not issued in Telegram. Never share private tokens or passwords in chat.",
                reply_markup=self.back_to_settings_keyboard(),
            )
        elif data == "settings:grouping":
            await self.edit_categories(message)
        elif data == "settings:language":
            await message.edit_text(
                "Choose your preferred language. English remains the fallback for "
                "messages that do not yet have a translation.",
                reply_markup=self.language_keyboard(),
            )
        elif data == "settings:region":
            await message.edit_text(
                "Choose your region.", reply_markup=self.region_keyboard()
            )
        elif data == "settings:currency":
            await message.edit_text(
                "Choose a display preference. Prices remain in the product's listed "
                "currency until an exchange rate is configured.",
                reply_markup=self.currency_keyboard(),
            )
        elif data == "notifications:toggle":
            await self.update_notification_preference(user_id, message)
        elif match := re.fullmatch(r"language:([a-z_]{2,6})", data):
            await self.save_profile_value(
                user_id, "language_code", match.group(1)
            )
            await message.edit_text(
                f"Language preference saved: {escape(match.group(1))}. "
                "English remains the fallback where translations are not available.",
                reply_markup=await self.build_menu_keyboard("settings"),
            )
        elif match := re.fullmatch(r"currency:(INR|USDT)", data):
            await self.save_profile_value(
                user_id, "display_currency", match.group(1)
            )
            await message.edit_text(
                f"Display preference saved as {match.group(1)}. "
                "Products are still charged in their listed currency; no exchange-rate "
                "conversion is configured.",
                reply_markup=await self.build_menu_keyboard("settings"),
            )
        elif match := re.fullmatch(r"region:([a-z_]+)", data):
            await self.save_profile_value(user_id, "region", match.group(1))
            await message.edit_text(
                f"Region preference saved: {escape(match.group(1).replace('_', ' ').title())}.",
                reply_markup=await self.build_menu_keyboard("settings"),
            )
        elif match := re.fullmatch(r"preorder:(\d+)", data):
            await self.create_preorder_request(
                user_id, int(match.group(1)), message
            )
        elif match := re.fullmatch(
            r"quantity:(down|up|value):(\d+):(\d+)", data
        ):
            action, product_id, current = match.groups()
            if action == "value":
                return
            next_quantity = int(current) + (1 if action == "up" else -1)
            await self.show_product_details(
                message, int(product_id), max(1, next_quantity)
            )
        elif match := re.fullmatch(r"customqty:(\d+):(\d+)", data):
            product_id, current_quantity = map(int, match.groups())
            await state.set_state(QuantityInput.awaiting_amount)
            await state.update_data(
                product_id=product_id,
                current_quantity=current_quantity,
                chat_id=message.chat.id,
                message_id=message.message_id,
            )
            await message.answer(
                "Reply with the quantity you want. I will check it against current stock.",
                reply_markup=ForceReply(
                    selective=True,
                    input_field_placeholder="Enter a whole number",
                ),
            )
        elif match := re.fullmatch(r"note:(\d+)", data):
            async with self.sessions() as session:
                note = await session.scalar(
                    text(
                        "SELECT description FROM marketplace_products "
                        "WHERE id = :product_id AND active = TRUE"
                    ),
                    {"product_id": int(match.group(1))},
                )
            await message.edit_text(
                f"<b>Product note</b>\n{escape(note)}"
                if note
                else "<b>Product note</b>\nNo additional note is available.",
                reply_markup=self.back_to_shop_keyboard(),
            )
        elif data == "warranty:help":
            await message.edit_text(
                "Use /warranty ORDER_ID followed by a short reason.\n"
                "Example: /warranty 123 Voucher code was already used.",
                reply_markup=self.back_to_shop_keyboard(),
            )
        elif match := re.fullmatch(r"order:(\d+)", data):
            await self.show_order_details(message, user_id, int(match.group(1)))
        elif match := re.fullmatch(r"page:(\d+)(?::([A-Za-z0-9_-]+))?", data):
            await self.edit_product_list(
                message,
                max(1, int(match.group(1))),
                decode_page_query(match.group(2)),
            )
        elif match := re.fullmatch(r"category:([A-Za-z0-9_-]+)", data):
            category = decode_page_query(match.group(1))
            await self.edit_product_list(message, 1, f"category:{category}")
        elif match := re.fullmatch(r"cryptonetworks:(\d+)", data):
            await self.show_crypto_network_selector(
                message, user_id, int(match.group(1))
            )
        elif match := re.fullmatch(r"cryptopay:(\d+):(TRC20|BEP20|TON|SOLANA|BTC)", data):
            await self.start_crypto_payment(
                message, user_id, int(match.group(1)), match.group(2)
            )
        elif match := re.fullmatch(r"cryptotx:(\d+)", data):
            payment_id = int(match.group(1))
            await state.set_state(CryptoTxInput.awaiting_hash)
            await state.update_data(
                payment_id=payment_id,
                chat_id=message.chat.id,
                message_id=message.message_id,
            )
            await message.answer(
                "Paste and send your <b>Transaction Hash (TxID)</b>.\n"
                "I will verify it automatically on the blockchain. No screenshots needed.",
                reply_markup=ForceReply(
                    selective=True,
                    input_field_placeholder="Paste transaction hash here",
                ),
            )
        elif match := re.fullmatch(r"cryptocheck:(\d+)", data):
            await self.check_crypto_payment_status(
                message, user_id, int(match.group(1))
            )
        elif match := re.fullmatch(r"(product|buy):(\d+)(?::(\d+))?", data):
            product_id = int(match.group(2))
            quantity = int(match.group(3) or 1)
            if match.group(1) == "product":
                await self.show_product_details(message, product_id, quantity)
            else:
                await self.create_order(
                    callback, event_update.update_id, product_id, quantity
                )

    async def handle_quantity_input(
        self, message: Message, state: FSMContext
    ) -> None:
        if not message.text or not message.from_user:
            return
        try:
            quantity = int(message.text.strip())
        except ValueError:
            await message.answer("Enter a whole number for the quantity.")
            return
        if quantity < 1:
            await message.answer("Quantity must be at least 1.")
            return

        data = await state.get_data()
        product_id = int(data.get("product_id", 0))
        async with self.sessions() as session:
            product = (
                await session.execute(
                    text(
                        """
                        SELECT stock_count FROM marketplace_products
                        WHERE id = :product_id AND active = TRUE
                        """
                    ),
                    {"product_id": product_id},
                )
            ).mappings().first()
        if not product or product["stock_count"] < 1:
            await state.clear()
            await message.answer("This product is no longer in stock.")
            return
        if quantity > int(product["stock_count"]):
            await message.answer(
                f"Only {product['stock_count']} are currently in stock. Enter a smaller quantity."
            )
            return
        view = await self.product_detail_view(product_id, quantity)
        await state.clear()
        if not view:
            await message.answer("This product is no longer available.")
            return
        await self.bot.edit_message_text(
            chat_id=data["chat_id"],
            message_id=data["message_id"],
            text=view[0],
            reply_markup=view[1],
        )

    async def show_product_list(
        self, message: Message, page: int, query: str
    ) -> None:
        items, total = await self.get_product_page(page, query)
        await message.answer(
            self.product_list_text(items, page, total, query),
            reply_markup=await self.product_keyboard(page, query, total, items),
        )

    async def edit_product_list(self, message: Any, page: int, query: str) -> None:
        items, total = await self.get_product_page(page, query)
        await message.edit_text(
            self.product_list_text(items, page, total, query),
            reply_markup=await self.product_keyboard(page, query, total, items),
        )

    async def get_product_page(
        self, page: int, query: str
    ) -> tuple[list[dict[str, Any]], int]:
        category = None
        search = query
        if query.startswith("category:"):
            category = query.removeprefix("category:")
            search = ""
        conditions = ["active = TRUE"]
        params: dict[str, Any] = {
            "limit": PAGE_SIZE,
            "offset": (page - 1) * PAGE_SIZE,
        }
        if category:
            conditions.append("category = :category")
            params["category"] = category
        if search:
            conditions.append(
                "(name ILIKE :pattern OR category ILIKE :pattern "
                "OR description ILIKE :pattern)"
            )
            params["pattern"] = f"%{search[:36]}%"
        where = " AND ".join(conditions)
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        f"""
                        SELECT id, name, category, description, currency,
                               price_minor, stock_count, fallback_emoji, custom_emoji_id
                        FROM marketplace_products
                        WHERE {where}
                        ORDER BY updated_at DESC, id DESC
                        LIMIT :limit OFFSET :offset
                        """
                    ),
                    params,
                )
            ).mappings().all()
            total = await session.scalar(
                text(f"SELECT COUNT(*) FROM marketplace_products WHERE {where}"),
                params,
            )
        return [dict(row) for row in rows], int(total or 0)

    async def product_keyboard(
        self,
        page: int,
        query: str,
        total: int,
        items: list[dict[str, Any]],
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        categories = await self.get_categories()
        settings = await self.get_bot_settings()
        category_emojis = settings.get("category_emojis") or {}
        for index in range(0, len(categories), 2):
            cat_row: list[InlineKeyboardButton] = []
            for category in categories[index : index + 2]:
                cat_cfg = category_emojis.get(category) or {}
                cat_row.append(
                    self.make_inline_button(
                        label=category[:26],
                        callback_data=f"category:{self.encode_callback(category)}",
                        fallback_emoji=str(cat_cfg.get("fallbackEmoji") or ""),
                        custom_emoji_id=cat_cfg.get("customEmojiId"),
                    )
                )
            rows.append(cat_row)
        for item in items:
            label = (
                f"{item['name'][:30]} · {format_price(item['price_minor'], item['currency'])}"
                + (" · Sold out" if item["stock_count"] < 1 else "")
            )
            rows.append(
                [
                    self.make_inline_button(
                        label=label,
                        callback_data=f"product:{item['id']}",
                        fallback_emoji=str(item.get("fallback_emoji") or ""),
                        custom_emoji_id=item.get("custom_emoji_id"),
                    )
                ]
            )
        if page > 1 or page * PAGE_SIZE < total:
            pager: list[InlineKeyboardButton] = []
            if page > 1:
                pager.append(
                    InlineKeyboardButton(
                        text="Previous",
                        callback_data=self.page_callback(page - 1, query),
                    )
                )
            if page * PAGE_SIZE < total:
                pager.append(
                    InlineKeyboardButton(
                        text="Next",
                        callback_data=self.page_callback(page + 1, query),
                    )
                )
            rows.append(pager)
        rows.extend(
            [
                [
                    InlineKeyboardButton(text="🧳 My Orders", callback_data="nav:orders"),
                    InlineKeyboardButton(text="⭐ Refer", callback_data="nav:rewards"),
                ],
                [
                    InlineKeyboardButton(text="⚙️ Settings", callback_data="settings:open"),
                    InlineKeyboardButton(text="◀️ Main Menu", callback_data="nav:home"),
                ],
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def get_categories(self) -> list[str]:
        cached_at, cached = self._categories_cache
        if cached_at and monotonic() - cached_at < 30:
            return cached
        async with self.sessions() as session:
            result = await session.execute(
                text(
                    """
                    SELECT DISTINCT category FROM marketplace_products
                    WHERE active = TRUE ORDER BY category LIMIT 20
                    """
                )
            )
            categories = [str(row[0]) for row in result.all()]
        self._categories_cache = (monotonic(), categories)
        return categories

    async def product_detail_view(
        self, product_id: int, quantity: int
    ) -> tuple[str, InlineKeyboardMarkup] | None:
        async with self.sessions() as session:
            result = await session.execute(
                text(
                    """
                    SELECT id, name, category, description, currency, price_minor,
                           stock_count, fallback_emoji, custom_emoji_id
                    FROM marketplace_products
                    WHERE id = :product_id AND active = TRUE
                    """
                ),
                {"product_id": product_id},
            )
            product = result.mappings().first()
        if not product:
            return None
        stock = int(product["stock_count"])
        quantity = max(1, min(quantity, max(stock, 1)))
        settings = await self.get_bot_settings()
        cat_cfg = (settings.get("category_emojis") or {}).get(product["category"]) or {}
        prod_icon = format_custom_emoji(
            product.get("custom_emoji_id"), str(product.get("fallback_emoji") or "")
        )
        cat_icon = format_custom_emoji(
            cat_cfg.get("customEmojiId"), str(cat_cfg.get("fallbackEmoji") or "")
        )
        title_prefix = f"{prod_icon} " if prod_icon else ""
        cat_prefix = f"{cat_icon} " if cat_icon else ""
        parts = [
            f"{title_prefix}<b>{escape(product['name'])}</b>",
            f"{cat_prefix}{escape(product['category'])}",
            escape(product["description"]) if product["description"] else "",
            f"Price: {format_price(product['price_minor'], product['currency'])}",
            f"Quantity: {quantity}",
            f"Subtotal: {format_price(int(product['price_minor']) * quantity, product['currency'])}",
            "Availability: In stock"
            if stock > 0
            else "Availability: Out of stock",
            "",
            "Select Buy Now to create an order request. Payment is verified by the store."
            if stock > 0
            else "This voucher is currently out of stock.",
        ]
        return "\n".join(part for part in parts if part), await self.product_detail_keyboard(
            product_id, quantity, stock
        )

    async def show_product_details(
        self, message: Any, product_id: int, quantity: int = 1
    ) -> None:
        view = await self.product_detail_view(product_id, quantity)
        if not view:
            await message.edit_text(
                "This voucher is no longer available.",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return
        await message.edit_text(view[0], reply_markup=view[1])

    async def product_detail_keyboard(
        self, product_id: int, quantity: int, stock: int
    ) -> InlineKeyboardMarkup:
        config = await self.get_menu_rows("product")
        if not config:
            return self.product_menu_keyboard_fallback(product_id, quantity, stock)

        username = await self.get_bot_username()
        product_link = (
            f"https://t.me/{username}?start=product_{product_id}" if username else ""
        )
        callback_by_key = {
            "product.decrement": f"quantity:down:{product_id}:{quantity}",
            "product.quantity": f"quantity:value:{product_id}:{quantity}",
            "product.increment": f"quantity:up:{product_id}:{quantity}",
            "product.buy": (
                f"buy:{product_id}:{quantity}"
                if stock > 0
                else f"preorder:{product_id}"
            ),
            "product.refresh": f"product:{product_id}:{quantity}",
            "product.custom_quantity": f"customqty:{product_id}:{quantity}",
            "product.view_note": f"note:{product_id}",
            "product.back": "nav:shop",
        }
        grouped: dict[int, list[InlineKeyboardButton]] = {}
        for item in config:
            key = item["button_key"]
            label = str(item["label"]).replace("{quantity}", str(quantity))
            if key == "product.buy" and stock <= 0:
                label = "Pre-Order"
            copy_text = product_link if key == "product.copy_link" else None
            callback_data = callback_by_key.get(key)
            if key == "product.copy_link" and not copy_text:
                continue
            if key not in callback_by_key and key != "product.copy_link":
                continue
            button = self.make_inline_button(
                label=label,
                callback_data=callback_data,
                fallback_emoji=item.get("fallback_emoji") or "",
                custom_emoji_id=item.get("custom_emoji_id"),
                style=item.get("style"),
                copy_text=copy_text,
            )
            grouped.setdefault(int(item["row_index"]), []).append(button)
        return InlineKeyboardMarkup(
            inline_keyboard=[grouped[index] for index in sorted(grouped)]
        )

    @staticmethod
    def product_menu_keyboard_fallback(
        product_id: int, quantity: int, stock: int
    ) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    MarketplaceBot.make_inline_button(
                        "−", f"quantity:down:{product_id}:{quantity}", style="danger"
                    ),
                    MarketplaceBot.make_inline_button(
                        str(quantity), f"quantity:value:{product_id}:{quantity}"
                    ),
                    MarketplaceBot.make_inline_button(
                        "+", f"quantity:up:{product_id}:{quantity}", style="success"
                    ),
                ],
                [
                    MarketplaceBot.make_inline_button(
                        "Buy Now" if stock > 0 else "Pre-Order",
                        f"buy:{product_id}:{quantity}"
                        if stock > 0
                        else f"preorder:{product_id}",
                        "🛒",
                        style="success",
                    )
                ],
                [
                    MarketplaceBot.make_inline_button(
                        "Refresh", f"product:{product_id}:{quantity}", "🔄", style="danger"
                    ),
                    MarketplaceBot.make_inline_button(
                        "Custom Quantity",
                        f"customqty:{product_id}:{quantity}",
                        "🔢",
                        style="primary",
                    ),
                ],
                [
                    MarketplaceBot.make_inline_button(
                        "View Note", f"note:{product_id}", "📝", style="danger"
                    )
                ],
                [
                    MarketplaceBot.make_inline_button(
                        "Back", "nav:shop", "◀️", style="danger"
                    )
                ],
            ]
        )

    async def get_bot_username(self) -> str | None:
        if self._bot_username:
            return self._bot_username
        me = await self.bot.get_me()
        self._bot_username = me.username
        return self._bot_username

    async def create_order(
        self,
        callback: CallbackQuery,
        update_id: int,
        product_id: int,
        quantity: int = 1,
    ) -> None:
        user = callback.from_user
        message = callback.message
        if not message or not hasattr(message, "edit_text"):
            return
        async with self.sessions() as session:
            async with session.begin():
                product_result = await session.execute(
                    text(
                        """
                        SELECT id, name, currency, price_minor, stock_count
                        FROM marketplace_products
                        WHERE id = :product_id AND active = TRUE
                        FOR SHARE
                        """
                    ),
                    {"product_id": product_id},
                )
                product = product_result.mappings().first()
                if (
                    quantity < 1
                    or not product
                    or product["stock_count"] < quantity
                ):
                    await message.edit_text(
                        "The requested quantity is no longer available. No order was created.",
                        reply_markup=self.back_to_shop_keyboard(),
                    )
                    return
                account = await self.ensure_account(
                    session, str(user.id), user.username
                )
                pricing = await self.checkout_pricing(
                    session,
                    account,
                    str(user.id),
                    product["currency"],
                    int(product["price_minor"]) * quantity,
                )
                order_result = await session.execute(
                    text(
                        """
                        INSERT INTO marketplace_orders (
                          telegram_user_id, telegram_username, telegram_update_id,
                          product_id, product_name_snapshot, quantity, currency,
                          subtotal_minor, discount_minor, vip_discount_minor,
                          coupon_code, gift_card_code, gift_card_applied_minor,
                          total_minor, payment_status, delivery_status
                        )
                        VALUES (
                          :user_id, :username, :update_id, :product_id, :name, :quantity,
                          :currency, :subtotal, :discount, :vip_discount,
                          :coupon_code, :gift_card_code, :gift_card_applied,
                          :total, 'pending_payment', 'not_ready'
                        )
                        ON CONFLICT (telegram_update_id) DO NOTHING
                        RETURNING *
                        """
                    ),
                    {
                        "user_id": str(user.id),
                        "username": user.username,
                        "update_id": update_id,
                        "product_id": product["id"],
                        "name": product["name"],
                        "quantity": quantity,
                        "currency": product["currency"],
                        "subtotal": pricing["subtotal_minor"],
                        "discount": pricing["discount_minor"],
                        "vip_discount": pricing["vip_discount_minor"],
                        "coupon_code": pricing["coupon_code"],
                        "gift_card_code": pricing["gift_card_code"],
                        "gift_card_applied": pricing["gift_card_applied_minor"],
                        "total": pricing["total_minor"],
                    },
                )
                order = order_result.mappings().first()
                if not order:
                    duplicate = await session.execute(
                        text(
                            "SELECT * FROM marketplace_orders "
                            "WHERE telegram_update_id = :update_id"
                        ),
                        {"update_id": update_id},
                    )
                    order = duplicate.mappings().first()
                elif pricing["coupon_code"] or pricing["gift_card_code"]:
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_loyalty_accounts
                            SET active_coupon_code = CASE
                                  WHEN :coupon_code IS NOT NULL THEN NULL
                                  ELSE active_coupon_code
                                END,
                                active_gift_card_code = CASE
                                  WHEN :gift_card_code IS NOT NULL THEN NULL
                                  ELSE active_gift_card_code
                                END
                            WHERE telegram_user_id = :user_id
                            """
                        ),
                        {
                            "coupon_code": pricing["coupon_code"],
                            "gift_card_code": pricing["gift_card_code"],
                            "user_id": str(user.id),
                        },
                    )

        if not order:
            await message.edit_text(
                "The order request could not be saved. Please try again."
            )
            return
        lines = [
            f"<b>Order request #{order['id']} saved</b>",
            escape(product["name"]),
            f"Quantity: {order['quantity']}",
            f"Subtotal: {format_price(pricing['subtotal_minor'], product['currency'])}",
        ]
        if pricing["vip_discount_minor"]:
            lines.append(
                f"VIP discount ({escape(pricing['vip_tier'].upper())}): "
                f"-{format_price(pricing['vip_discount_minor'], product['currency'])}"
            )
        if pricing["coupon_code"] and pricing["coupon_discount_minor"]:
            lines.append(
                f"Coupon ({escape(pricing['coupon_code'])}): "
                f"-{format_price(pricing['coupon_discount_minor'], product['currency'])}"
            )
        if pricing["gift_card_code"] and pricing["gift_card_applied_minor"]:
            lines.append(
                f"Gift card ({escape(pricing['gift_card_code'])}): "
                f"-{format_price(pricing['gift_card_applied_minor'], product['currency'])}"
            )
        lines.append(
            f"<b>Total due: {format_price(order['total_minor'], product['currency'])}</b>"
        )
        enabled_networks = await self.get_enabled_crypto_networks()
        if enabled_networks:
            lines.extend(
                [
                    "",
                    "Select your preferred crypto payment network below for automatic blockchain verification.",
                ]
            )
            await message.edit_text(
                "\n".join(lines),
                reply_markup=self.crypto_networks_keyboard(
                    int(order["id"]), enabled_networks
                ),
            )
            return

        payment_instructions = os.environ.get("PAYMENT_INSTRUCTIONS", "").strip()
        if payment_instructions:
            lines.extend(
                ["", escape(payment_instructions), "Payment is verified manually by the store."]
            )
        else:
            lines.extend(
                [
                    "",
                    "No payment was collected. Payment instructions are not configured; do not send money.",
                ]
            )
        await message.edit_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="My orders", callback_data="nav:orders")],
                    [InlineKeyboardButton(text="Back to shop", callback_data="nav:shop")],
                ]
            ),
        )

    async def get_enabled_crypto_networks(self) -> list[dict[str, Any]]:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT network, display_name, asset_symbol, wallet_address,
                               token_contract, min_confirmations, expiry_minutes
                        FROM marketplace_crypto_networks
                        WHERE enabled = TRUE AND TRIM(wallet_address) <> ''
                        ORDER BY CASE network
                          WHEN 'TRC20' THEN 1
                          WHEN 'BEP20' THEN 2
                          WHEN 'TON' THEN 3
                          WHEN 'SOLANA' THEN 4
                          WHEN 'BTC' THEN 5
                          ELSE 9
                        END
                        """
                    )
                )
            ).mappings().all()
        return [dict(r) for r in rows]

    @staticmethod
    def crypto_networks_keyboard(
        order_id: int, networks: list[dict[str, Any]]
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for net in networks:
            rows.append(
                [
                    MarketplaceBot.make_inline_button(
                        label=net["display_name"],
                        callback_data=f"cryptopay:{order_id}:{net['network']}",
                        fallback_emoji="₿" if net["asset_symbol"] == "BTC" else "💎",
                        style="primary",
                    )
                ]
            )
        rows.append(
            [
                MarketplaceBot.make_inline_button(
                    "My Orders", "nav:orders", "🧳", style="default"
                ),
                MarketplaceBot.make_inline_button(
                    "Back to Shop", "nav:shop", "◀️", style="danger"
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def show_crypto_network_selector(
        self, message: Any, user_id: str, order_id: int
    ) -> None:
        async with self.sessions() as session:
            order = (
                await session.execute(
                    text(
                        """
                        SELECT id, product_name_snapshot, quantity, currency,
                               total_minor, payment_status
                        FROM marketplace_orders
                        WHERE id = :order_id AND telegram_user_id = :user_id
                        """
                    ),
                    {"order_id": order_id, "user_id": user_id},
                )
            ).mappings().first()
        if not order:
            await message.edit_text(
                "Order not found.", reply_markup=self.back_to_shop_keyboard()
            )
            return
        if order["payment_status"] == "paid":
            await message.edit_text(
                f"✅ <b>Order #{order['id']} is already paid.</b>",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return
        networks = await self.get_enabled_crypto_networks()
        if not networks:
            await message.edit_text(
                "No crypto payment networks are currently enabled.",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return
        await message.edit_text(
            f"<b>Order #{order['id']}</b>\n"
            f"{escape(order['product_name_snapshot'])} × {order['quantity']}\n"
            f"<b>Total due: {format_price(order['total_minor'], order['currency'])}</b>\n\n"
            "Choose your preferred crypto payment network:",
            reply_markup=self.crypto_networks_keyboard(order_id, networks),
        )

    async def start_crypto_payment(
        self, message: Any, user_id: str, order_id: int, network_code: str
    ) -> None:
        async with self.sessions() as session:
            order = (
                await session.execute(
                    text(
                        """
                        SELECT id, product_name_snapshot, quantity, currency,
                               total_minor, payment_status
                        FROM marketplace_orders
                        WHERE id = :order_id AND telegram_user_id = :user_id
                        """
                    ),
                    {"order_id": order_id, "user_id": user_id},
                )
            ).mappings().first()
            net = (
                await session.execute(
                    text(
                        """
                        SELECT network, display_name, asset_symbol, wallet_address,
                               token_contract, min_confirmations, expiry_minutes
                        FROM marketplace_crypto_networks
                        WHERE network = :network AND enabled = TRUE
                              AND TRIM(wallet_address) <> ''
                        """
                    ),
                    {"network": network_code},
                )
            ).mappings().first()

        if not order or order["payment_status"] != "pending_payment":
            await message.edit_text(
                "This order is no longer awaiting payment.",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return
        if not net:
            await message.edit_text(
                "This payment network is currently unavailable. Please choose another network.",
                reply_markup=self.back_to_shop_keyboard(),
            )
            return

        if net["asset_symbol"] == "BTC":
            try:
                btc_rate = await fetch_btc_usdt_rate()
                usdt_minor = int(order["total_minor"])
                if order["currency"] == "INR":
                    inr_per_usdt = Decimal(os.environ.get("INR_PER_USDT", "85"))
                    usdt_minor = int(Decimal(usdt_minor) / inr_per_usdt)
                expected_amount = usdt_minor_to_btc_amount(usdt_minor, btc_rate)
            except Exception as exc:
                await message.edit_text(
                    f"Could not calculate live BTC amount: {escape(str(exc))}",
                    reply_markup=self.back_to_shop_keyboard(),
                )
                return
        else:
            usdt_minor = int(order["total_minor"])
            if order["currency"] == "INR":
                inr_per_usdt = Decimal(os.environ.get("INR_PER_USDT", "85"))
                expected_amount = f"{(Decimal(usdt_minor) / Decimal(100) / inr_per_usdt):.2f}"
            else:
                expected_amount = f"{(Decimal(usdt_minor) / Decimal(100)):.2f}"

        expires_at = datetime.now(timezone.utc) + timedelta(
            minutes=int(net["expiry_minutes"])
        )
        async with self.sessions() as session:
            async with session.begin():
                payment = (
                    await session.execute(
                        text(
                            """
                            INSERT INTO marketplace_crypto_payments (
                              order_id, telegram_user_id, network, asset_symbol,
                              wallet_address, expected_amount, status,
                              confirmations, required_confirmations, expires_at
                            )
                            VALUES (
                              :order_id, :user_id, :network, :asset_symbol,
                              :wallet_address, :expected_amount, 'pending',
                              0, :required_confirmations, :expires_at
                            )
                            RETURNING *
                            """
                        ),
                        {
                            "order_id": order_id,
                            "user_id": user_id,
                            "network": net["network"],
                            "asset_symbol": net["asset_symbol"],
                            "wallet_address": net["wallet_address"].strip(),
                            "expected_amount": expected_amount,
                            "required_confirmations": int(net["min_confirmations"]),
                            "expires_at": expires_at,
                        },
                    )
                ).mappings().one()

        text_body, kb = await self.render_crypto_payment_screen(
            dict(payment), net["display_name"]
        )
        await message.edit_text(text_body, reply_markup=kb)

    async def render_crypto_payment_screen(
        self, payment: dict[str, Any], display_name: str | None = None
    ) -> tuple[str, InlineKeyboardMarkup]:
        settings = await self.get_bot_settings()
        pay_icon = format_custom_emoji(
            settings.get("payment_custom_emoji_id"),
            settings.get("payment_fallback_emoji") or "💳",
        )
        now = datetime.now(timezone.utc)
        expires_at = payment["expires_at"]
        remaining = max(0, int((expires_at - now).total_seconds()))
        mins, secs = divmod(remaining, 60)
        status_label = str(payment["status"]).capitalize()
        lines = [
            f"{pay_icon} <b>Payment Details</b>",
            "",
            f"Order: <b>#{payment['order_id']}</b>",
            f"Network: <b>{escape(display_name or payment['network'])}</b>",
            f"Amount: <b>{escape(payment['expected_amount'])} {escape(payment['asset_symbol'])}</b>",
            f"Status: <b>{escape(status_label)}</b>",
        ]
        if payment["status"] in {"pending", "verifying"}:
            lines.append(
                f"Expires in: <b>{mins}m {secs:02d}s</b>"
                if remaining > 0
                else "Expires in: <b>Expired</b>"
            )
        if payment.get("tx_hash"):
            lines.append(f"Tx Hash: <code>{escape(payment['tx_hash'])}</code>")
        if payment.get("confirmations") or payment["status"] == "verifying":
            lines.append(
                f"Confirmations: {payment['confirmations']}/{payment['required_confirmations']}"
            )
        if payment.get("failure_reason"):
            lines.append(f"Note: {escape(payment['failure_reason'])}")
        lines.extend(
            [
                "",
                "Wallet Address:",
                f"<code>{escape(payment['wallet_address'])}</code>",
            ]
        )

        rows: list[list[InlineKeyboardButton]] = [
            [
                self.make_inline_button(
                    label="COPY ADDRESS",
                    callback_data=None,
                    fallback_emoji="📋",
                    style="primary",
                    copy_text=payment["wallet_address"],
                )
            ]
        ]
        if payment["status"] in {"pending", "failed"} and remaining > 0:
            rows.append(
                [
                    self.make_inline_button(
                        label="SUBMIT TRANSACTION HASH",
                        callback_data=f"cryptotx:{payment['id']}",
                        fallback_emoji="✅",
                        style="success",
                    )
                ]
            )
        if payment["status"] in {"pending", "verifying"}:
            rows.append(
                [
                    self.make_inline_button(
                        label="Check Status",
                        callback_data=f"cryptocheck:{payment['id']}",
                        fallback_emoji="🔄",
                        style="default",
                    )
                ]
            )
        rows.append(
            [
                self.make_inline_button(
                    label="Back",
                    callback_data=f"cryptonetworks:{payment['order_id']}",
                    fallback_emoji="◀️",
                    style="danger",
                )
            ]
        )
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

    async def handle_crypto_tx_input(
        self, message: Message, state: FSMContext
    ) -> None:
        if not message.text or not message.from_user:
            return
        data = await state.get_data()
        payment_id = int(data.get("payment_id", 0))
        user_id = str(message.from_user.id)
        raw_hash = message.text.strip()

        async with self.sessions() as session:
            payment = (
                await session.execute(
                    text(
                        """
                        SELECT p.*, n.display_name, n.token_contract
                        FROM marketplace_crypto_payments p
                        LEFT JOIN marketplace_crypto_networks n ON n.network = p.network
                        WHERE p.id = :payment_id AND p.telegram_user_id = :user_id
                        """
                    ),
                    {"payment_id": payment_id, "user_id": user_id},
                )
            ).mappings().first()

        if not payment:
            await state.clear()
            await message.answer("Payment session not found.")
            return

        if payment["status"] == "confirmed":
            await state.clear()
            await message.answer(
                f"✅ Order #{payment['order_id']} is already confirmed and paid."
            )
            return

        now = datetime.now(timezone.utc)
        if payment["expires_at"] <= now:
            async with self.sessions() as session:
                async with session.begin():
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_crypto_payments
                            SET status = 'expired',
                                failure_reason = 'Payment window expired before transaction verification.'
                            WHERE id = :payment_id AND status IN ('pending', 'verifying')
                            """
                        ),
                        {"payment_id": payment_id},
                    )
            await state.clear()
            await message.answer(
                "⏰ This payment window has expired. Please start a new payment from your order."
            )
            return

        tx_hash = normalize_tx_hash(payment["network"], raw_hash)
        if not validate_tx_hash_format(payment["network"], tx_hash):
            await message.answer(
                f"That does not look like a valid <b>{escape(payment['network'])}</b> transaction hash. "
                "Please double-check the network and paste the exact TxID."
            )
            return

        await state.clear()
        await message.answer(
            f"🔍 Verifying <code>{escape(tx_hash)}</code> on <b>{escape(payment['network'])}</b>..."
        )
        updated, reply_text = await self.verify_and_finalize_crypto_payment(
            payment_id, tx_hash
        )
        if updated:
            text_body, kb = await self.render_crypto_payment_screen(
                updated, payment.get("display_name")
            )
            try:
                await self.bot.edit_message_text(
                    chat_id=data["chat_id"],
                    message_id=data["message_id"],
                    text=text_body,
                    reply_markup=kb,
                )
            except Exception:
                pass
        await message.answer(reply_text)

    async def check_crypto_payment_status(
        self, message: Any, user_id: str, payment_id: int
    ) -> None:
        async with self.sessions() as session:
            payment = (
                await session.execute(
                    text(
                        """
                        SELECT p.*, n.display_name
                        FROM marketplace_crypto_payments p
                        LEFT JOIN marketplace_crypto_networks n ON n.network = p.network
                        WHERE p.id = :payment_id AND p.telegram_user_id = :user_id
                        """
                    ),
                    {"payment_id": payment_id, "user_id": user_id},
                )
            ).mappings().first()
        if not payment:
            await message.edit_text(
                "Payment record not found.", reply_markup=self.back_to_shop_keyboard()
            )
            return
        if payment["tx_hash"] and payment["status"] in {"verifying", "pending"}:
            updated, _ = await self.verify_and_finalize_crypto_payment(
                payment_id, payment["tx_hash"]
            )
            if updated:
                text_body, kb = await self.render_crypto_payment_screen(
                    updated, payment.get("display_name")
                )
                await message.edit_text(text_body, reply_markup=kb)
                return
        text_body, kb = await self.render_crypto_payment_screen(
            dict(payment), payment.get("display_name")
        )
        try:
            await message.edit_text(text_body, reply_markup=kb)
        except TelegramBadRequest:
            pass

    async def verify_and_finalize_crypto_payment(
        self, payment_id: int, tx_hash: str
    ) -> tuple[dict[str, Any] | None, str]:
        async with self.sessions() as session:
            async with session.begin():
                payment = (
                    await session.execute(
                        text(
                            """
                            SELECT p.*, n.token_contract
                            FROM marketplace_crypto_payments p
                            LEFT JOIN marketplace_crypto_networks n ON n.network = p.network
                            WHERE p.id = :payment_id
                            FOR UPDATE OF p
                            """
                        ),
                        {"payment_id": payment_id},
                    )
                ).mappings().first()
                if not payment:
                    return None, "Payment record not found."
                if payment["status"] == "confirmed":
                    return dict(payment), f"✅ Order #{payment['order_id']} is already paid."

                dup = await session.scalar(
                    text(
                        """
                        SELECT id FROM marketplace_crypto_payments
                        WHERE tx_hash = :tx_hash AND id <> :payment_id
                              AND status IN ('verifying', 'confirmed')
                        LIMIT 1
                        """
                    ),
                    {"tx_hash": tx_hash, "payment_id": payment_id},
                )
                if dup:
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_crypto_payments
                            SET status = 'failed',
                                tx_hash = NULL,
                                failure_reason = 'Duplicate transaction hash already used on another order.'
                            WHERE id = :payment_id
                            """
                        ),
                        {"payment_id": payment_id},
                    )
                    return (
                        None,
                        "❌ This transaction hash has already been used for another order and cannot be reused.",
                    )

                order_status = await session.scalar(
                    text(
                        "SELECT payment_status FROM marketplace_orders WHERE id = :order_id"
                    ),
                    {"order_id": payment["order_id"]},
                )
                if order_status not in {"pending_payment", "paid"}:
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_crypto_payments
                            SET status = 'failed',
                                tx_hash = NULL,
                                failure_reason = 'Order was cancelled and cannot be confirmed.'
                            WHERE id = :payment_id
                            """
                        ),
                        {"payment_id": payment_id},
                    )
                    return (
                        None,
                        "❌ This order was cancelled and can no longer be confirmed. Contact support if you already sent funds.",
                    )

                await session.execute(
                    text(
                        """
                        UPDATE marketplace_crypto_payments
                        SET tx_hash = :tx_hash, status = 'verifying', failure_reason = NULL
                        WHERE id = :payment_id
                        """
                    ),
                    {"tx_hash": tx_hash, "payment_id": payment_id},
                )

        verification = await verify_blockchain_transaction(
            network=payment["network"],
            tx_hash=tx_hash,
            wallet_address=payment["wallet_address"],
            expected_amount_str=payment["expected_amount"],
            required_confirmations=int(payment["required_confirmations"]),
            token_contract=payment.get("token_contract"),
        )

        try:
            async with self.sessions() as session:
                async with session.begin():
                    if verification.status == "confirmed":
                        order = (
                            await session.execute(
                                text(
                                    """
                                    SELECT * FROM marketplace_orders
                                    WHERE id = :order_id FOR UPDATE
                                    """
                                ),
                                {"order_id": payment["order_id"]},
                            )
                        ).mappings().first()
                        if not order:
                            return None, "Order not found."
                        if order["payment_status"] not in {"pending_payment", "paid"}:
                            updated = (
                                await session.execute(
                                    text(
                                        """
                                        UPDATE marketplace_crypto_payments
                                        SET status = 'failed',
                                            tx_hash = NULL,
                                            received_amount = :received,
                                            confirmations = :confirmations,
                                            failure_reason = 'Order was cancelled before confirmation. Contact support.'
                                        WHERE id = :payment_id
                                        RETURNING *
                                        """
                                    ),
                                    {
                                        "received": verification.received_amount,
                                        "confirmations": verification.confirmations,
                                        "payment_id": payment_id,
                                    },
                                )
                            ).mappings().one()
                            return (
                                dict(updated),
                                "⚠️ This order was cancelled before payment confirmed. Please contact support with your Order ID.",
                            )
                        if order["payment_status"] == "pending_payment":
                            stock_ok = await session.scalar(
                                text(
                                    """
                                    UPDATE marketplace_products
                                    SET stock_count = stock_count - :qty
                                    WHERE id = :product_id AND stock_count >= :qty
                                    RETURNING id
                                    """
                                ),
                                {
                                    "qty": int(order["quantity"]),
                                    "product_id": order["product_id"],
                                },
                            )
                            if not stock_ok:
                                updated = (
                                    await session.execute(
                                        text(
                                            """
                                            UPDATE marketplace_crypto_payments
                                            SET status = 'failed',
                                                tx_hash = NULL,
                                                received_amount = :received,
                                                confirmations = :confirmations,
                                                failure_reason = 'Payment received on-chain but product ran out of stock. Contact support.'
                                            WHERE id = :payment_id
                                            RETURNING *
                                            """
                                        ),
                                        {
                                            "received": verification.received_amount,
                                            "confirmations": verification.confirmations,
                                            "payment_id": payment_id,
                                        },
                                    )
                                ).mappings().one()
                                return (
                                    dict(updated),
                                    "⚠️ Your payment was verified on-chain, but stock ran out. Please contact support with your Order ID.",
                                )

                            await session.execute(
                                text(
                                    """
                                    UPDATE marketplace_orders
                                    SET payment_status = 'paid', delivery_status = 'pending'
                                    WHERE id = :order_id
                                    """
                                ),
                                {"order_id": order["id"]},
                            )
                            promo_error = await self.apply_paid_order_rewards(
                                session, dict(order)
                            )
                            if promo_error:
                                raise ValueError(promo_error)

                        updated = (
                            await session.execute(
                                text(
                                    """
                                    UPDATE marketplace_crypto_payments
                                    SET status = 'confirmed',
                                        received_amount = :received,
                                        confirmations = :confirmations,
                                        failure_reason = NULL,
                                        verified_at = NOW()
                                    WHERE id = :payment_id
                                    RETURNING *
                                    """
                                ),
                                {
                                    "received": verification.received_amount,
                                    "confirmations": verification.confirmations,
                                    "payment_id": payment_id,
                                },
                            )
                        ).mappings().one()
                        return (
                            dict(updated),
                            f"✅ <b>Payment Confirmed!</b>\n"
                            f"Order <b>#{payment['order_id']}</b> is now marked <b>PAID</b> "
                            f"({verification.received_amount} {payment['asset_symbol']} on {payment['network']}). "
                            "Your voucher delivery has been triggered.",
                        )

                    updated = (
                        await session.execute(
                            text(
                                """
                                UPDATE marketplace_crypto_payments
                                SET status = :status,
                                    tx_hash = CASE WHEN :status = 'failed' THEN NULL ELSE tx_hash END,
                                    received_amount = COALESCE(:received, received_amount),
                                    confirmations = :confirmations,
                                    failure_reason = :reason
                                WHERE id = :payment_id
                                RETURNING *
                                """
                            ),
                            {
                                "status": verification.status,
                                "received": verification.received_amount,
                                "confirmations": verification.confirmations,
                                "reason": verification.reason,
                                "payment_id": payment_id,
                            },
                        )
                ).mappings().one()

        except ValueError as promo_exc:
            async with self.sessions() as session:
                async with session.begin():
                    updated = (
                        await session.execute(
                            text(
                                """
                                UPDATE marketplace_crypto_payments
                                SET status = 'failed',
                                    tx_hash = NULL,
                                    received_amount = :received,
                                    confirmations = :confirmations,
                                    failure_reason = :reason
                                WHERE id = :payment_id
                                RETURNING *
                                """
                            ),
                            {
                                "received": verification.received_amount,
                                "confirmations": verification.confirmations,
                                "reason": str(promo_exc),
                                "payment_id": payment_id,
                            },
                        )
                    ).mappings().one()
            return (
                dict(updated),
                f"⚠️ Payment verified on-chain, but order rewards/discounts could not be finalized: {escape(str(promo_exc))}. Please contact support.",
            )

        if verification.status == "verifying":
            return (
                dict(updated),
                f"⏳ <b>Verifying on {escape(payment['network'])}</b>\n"
                f"{escape(verification.reason or 'Waiting for confirmations.')}\n"
                "Tap <b>Check Status</b> in a moment or wait for automatic confirmation.",
            )
        return (
            dict(updated),
            f"❌ <b>Verification Failed</b>\n"
            f"{escape(verification.reason or 'Transaction could not be verified.')}",
        )

    async def apply_paid_order_rewards(
        self, session: AsyncSession, order: dict[str, Any]
    ) -> str | None:
        user_id = str(order["telegram_user_id"])
        username = order.get("telegram_username")
        await self.ensure_account(session, user_id, username)
        await session.execute(
            text(
                "INSERT INTO marketplace_loyalty_config (id) VALUES (1) "
                "ON CONFLICT (id) DO NOTHING"
            )
        )
        config = (
            await session.execute(
                text("SELECT * FROM marketplace_loyalty_config WHERE id = 1")
            )
        ).mappings().one()
        buyer = (
            await session.execute(
                text(
                    "SELECT * FROM marketplace_loyalty_accounts "
                    "WHERE telegram_user_id = :user_id FOR UPDATE"
                ),
                {"user_id": user_id},
            )
        ).mappings().one()

        now = datetime.now(timezone.utc)

        # 1. Re-validate and finalize coupon redemption
        coupon_code = order.get("coupon_code")
        if coupon_code:
            coupon = (
                await session.execute(
                    text(
                        "SELECT * FROM marketplace_coupons "
                        "WHERE code = :code FOR UPDATE"
                    ),
                    {"code": coupon_code},
                )
            ).mappings().first()
            if not coupon or not coupon["active"]:
                return f"Coupon {coupon_code} is no longer active."
            if coupon["expires_at"] and coupon["expires_at"] <= now:
                return f"Coupon {coupon_code} has expired."
            if (
                coupon["max_uses"] is not None
                and int(coupon["used_count"]) >= int(coupon["max_uses"])
            ):
                return f"Coupon {coupon_code} has reached its maximum usage limit."
            if coupon["single_use_per_customer"]:
                prior_use = await session.scalar(
                    text(
                        """
                        SELECT COUNT(*)::int FROM marketplace_coupon_redemptions
                        WHERE coupon_id = :coupon_id
                          AND telegram_user_id = :user_id
                          AND order_id <> :order_id
                        """
                    ),
                    {
                        "coupon_id": coupon["id"],
                        "user_id": user_id,
                        "order_id": order["id"],
                    },
                )
                if prior_use and prior_use > 0:
                    return f"Customer has already redeemed single-use coupon {coupon_code}."
            if coupon["first_purchase_only"]:
                other_paid = await session.scalar(
                    text(
                        """
                        SELECT COUNT(*)::int FROM marketplace_orders
                        WHERE telegram_user_id = :user_id
                          AND payment_status = 'paid'
                          AND id <> :order_id
                        """
                    ),
                    {"user_id": user_id, "order_id": order["id"]},
                )
                if other_paid and other_paid > 0:
                    return f"First-purchase coupon {coupon_code} is no longer eligible."

            coupon_discount = max(
                0,
                int(order.get("discount_minor") or 0)
                - int(order.get("vip_discount_minor") or 0),
            )
            redemption_id = await session.scalar(
                text(
                    """
                    INSERT INTO marketplace_coupon_redemptions (
                      coupon_id, order_id, telegram_user_id, discount_minor
                    )
                    VALUES (:coupon_id, :order_id, :user_id, :discount_minor)
                    ON CONFLICT (order_id) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "coupon_id": coupon["id"],
                    "order_id": order["id"],
                    "user_id": user_id,
                    "discount_minor": coupon_discount,
                },
            )
            if redemption_id:
                await session.execute(
                    text(
                        "UPDATE marketplace_coupons SET used_count = used_count + 1 "
                        "WHERE id = :coupon_id"
                    ),
                    {"coupon_id": coupon["id"]},
                )

        # 2. Re-validate and deduct applied gift card balance
        gift_card_code = order.get("gift_card_code")
        gift_card_applied = int(order.get("gift_card_applied_minor") or 0)
        if gift_card_code and gift_card_applied > 0:
            card = (
                await session.execute(
                    text(
                        "SELECT * FROM marketplace_gift_cards "
                        "WHERE code = :code FOR UPDATE"
                    ),
                    {"code": gift_card_code},
                )
            ).mappings().first()
            if (
                not card
                or card["status"] != "active"
                or card["currency"] != order["currency"]
                or (card["expires_at"] and card["expires_at"] <= now)
                or int(card["remaining_minor"]) < gift_card_applied
            ):
                return f"Gift card {gift_card_code} is inactive, expired, or has insufficient remaining balance."
            next_remaining = int(card["remaining_minor"]) - gift_card_applied
            await session.execute(
                text(
                    """
                    UPDATE marketplace_gift_cards
                    SET remaining_minor = :remaining,
                        status = :status,
                        redeemed_by_telegram_user_id = :user_id
                    WHERE id = :card_id
                    """
                ),
                {
                    "remaining": next_remaining,
                    "status": "redeemed" if next_remaining == 0 else "active",
                    "user_id": user_id,
                    "card_id": card["id"],
                },
            )

        # 3. Award buyer loyalty points & recalculate VIP tier
        total_minor = int(order["total_minor"])
        currency = str(order["currency"])
        earned_points = (
            (total_minor // 10000) * int(config["points_per_inr_unit"])
            if currency == "INR"
            else (total_minor // 100) * int(config["points_per_usdt_unit"])
        )
        next_spend_inr = int(buyer["lifetime_spend_inr_minor"]) + (
            total_minor if currency == "INR" else 0
        )
        next_spend_usdt = int(buyer["lifetime_spend_usdt_minor"]) + (
            total_minor if currency == "USDT" else 0
        )
        equiv_inr = next_spend_inr + next_spend_usdt * 85
        next_tier = "bronze"
        if (
            int(config["diamond_threshold_inr_minor"]) > 0
            and equiv_inr >= int(config["diamond_threshold_inr_minor"])
        ):
            next_tier = "diamond"
        elif (
            int(config["gold_threshold_inr_minor"]) > 0
            and equiv_inr >= int(config["gold_threshold_inr_minor"])
        ):
            next_tier = "gold"
        elif (
            int(config["silver_threshold_inr_minor"]) > 0
            and equiv_inr >= int(config["silver_threshold_inr_minor"])
        ):
            next_tier = "silver"

        await session.execute(
            text(
                """
                UPDATE marketplace_loyalty_accounts
                SET points_balance = points_balance + :earned,
                    lifetime_points_earned = lifetime_points_earned + :earned,
                    lifetime_spend_inr_minor = :spend_inr,
                    lifetime_spend_usdt_minor = :spend_usdt,
                    vip_tier = :vip_tier,
                    active_coupon_code = CASE
                      WHEN :coupon_code IS NOT NULL AND active_coupon_code = :coupon_code THEN NULL
                      ELSE active_coupon_code
                    END,
                    active_gift_card_code = CASE
                      WHEN :gift_card_code IS NOT NULL AND active_gift_card_code = :gift_card_code THEN NULL
                      ELSE active_gift_card_code
                    END
                WHERE telegram_user_id = :user_id
                """
            ),
            {
                "earned": earned_points,
                "spend_inr": next_spend_inr,
                "spend_usdt": next_spend_usdt,
                "vip_tier": next_tier,
                "coupon_code": coupon_code,
                "gift_card_code": gift_card_code,
                "user_id": user_id,
            },
        )
        if earned_points > 0:
            await session.execute(
                text(
                    """
                    INSERT INTO marketplace_loyalty_transactions (
                      telegram_user_id, points_delta, reason, order_id
                    )
                    VALUES (:user_id, :delta, 'order_earn', :order_id)
                    """
                ),
                {"user_id": user_id, "delta": earned_points, "order_id": order["id"]},
            )

        # 4. Credit pending referral reward on qualifying paid order
        meets_ref_min = (
            total_minor >= int(config["referral_min_order_inr_minor"])
            if currency == "INR"
            else total_minor >= int(config["referral_min_order_usdt_minor"])
        )
        ref_points = int(config["referral_reward_points"])
        if meets_ref_min and ref_points > 0:
            pending_ref = (
                await session.execute(
                    text(
                        """
                        SELECT * FROM marketplace_referrals
                        WHERE referred_telegram_user_id = :user_id
                          AND status = 'pending'
                        FOR UPDATE
                        LIMIT 1
                        """
                    ),
                    {"user_id": user_id},
                )
            ).mappings().first()
            if (
                pending_ref
                and str(pending_ref["referrer_telegram_user_id"]) != user_id
            ):
                rewarded_id = await session.scalar(
                    text(
                        """
                        UPDATE marketplace_referrals
                        SET status = 'rewarded',
                            qualifying_order_id = :order_id,
                            reward_points = :points,
                            rewarded_at = NOW()
                        WHERE id = :ref_id AND status = 'pending'
                        RETURNING id
                        """
                    ),
                    {
                        "order_id": order["id"],
                        "points": ref_points,
                        "ref_id": pending_ref["id"],
                    },
                )
                if rewarded_id:
                    referrer_id = str(pending_ref["referrer_telegram_user_id"])
                    await self.ensure_account(session, referrer_id, None)
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_loyalty_accounts
                            SET points_balance = points_balance + :points,
                                lifetime_points_earned = lifetime_points_earned + :points
                            WHERE telegram_user_id = :referrer_id
                            """
                        ),
                        {"points": ref_points, "referrer_id": referrer_id},
                    )
                    await session.execute(
                        text(
                            """
                            INSERT INTO marketplace_loyalty_transactions (
                              telegram_user_id, points_delta, reason, order_id
                            )
                            VALUES (:referrer_id, :points, 'referral_reward', :order_id)
                            """
                        ),
                        {
                            "referrer_id": referrer_id,
                            "points": ref_points,
                            "order_id": order["id"],
                        },
                    )
        return None

    async def ensure_sales_feed_column(self) -> None:
        """Add the sales-feed marker column once; mark existing paid orders as posted."""
        async with self.sessions() as session:
            async with session.begin():
                exists = await session.scalar(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = 'marketplace_orders' "
                        "AND column_name = 'sales_feed_posted_at'"
                    )
                )
                if not exists:
                    await session.execute(
                        text(
                            "ALTER TABLE marketplace_orders "
                            "ADD COLUMN sales_feed_posted_at TIMESTAMPTZ"
                        )
                    )
                    await session.execute(
                        text(
                            "UPDATE marketplace_orders SET sales_feed_posted_at = NOW() "
                            "WHERE payment_status = 'paid'"
                        )
                    )

    async def ensure_performance_indexes(self) -> None:
        statements = [
            "CREATE EXTENSION IF NOT EXISTS pg_trgm",
            "CREATE INDEX IF NOT EXISTS idx_products_active_updated "
            "ON marketplace_products (active, updated_at DESC, id DESC)",
            "CREATE INDEX IF NOT EXISTS idx_products_name_trgm "
            "ON marketplace_products USING gin (name gin_trgm_ops)",
            "CREATE INDEX IF NOT EXISTS idx_orders_user_created "
            "ON marketplace_orders (telegram_user_id, created_at DESC, id DESC)",
        ]
        for statement in statements:
            try:
                async with self.sessions() as session:
                    async with session.begin():
                        await session.execute(text(statement))
            except Exception as exc:
                LOGGER.warning("Index setup skipped (%s): %s", statement[:60], exc)

    async def post_sales_feed(self) -> None:
        settings = await self.get_bot_settings()
        channel = (
            os.environ.get("SALES_FEED_CHANNEL_ID", "").strip()
            or str(settings.get("force_join_channel_id") or "").strip()
        )
        if not channel:
            return
        async with self.sessions() as session:
            async with session.begin():
                rows = (
                    await session.execute(
                        text(
                            """
                            UPDATE marketplace_orders
                            SET sales_feed_posted_at = NOW()
                            WHERE id IN (
                              SELECT id FROM marketplace_orders
                              WHERE payment_status = 'paid'
                                AND sales_feed_posted_at IS NULL
                              ORDER BY id
                              LIMIT 10
                              FOR UPDATE SKIP LOCKED
                            )
                            RETURNING id, product_name_snapshot, quantity,
                                      telegram_user_id
                            """
                        )
                    )
                ).mappings().all()
        for row in rows:
            try:
                await self.bot.send_message(
                    channel,
                    "🛒 <b>New sale</b>\n"
                    f"{escape(row['product_name_snapshot'])} × {row['quantity']}\n"
                    f"Buyer: user ***{escape(str(row['telegram_user_id'])[-4:])}",
                )
            except Exception as exc:
                LOGGER.warning("Sales feed post failed for order #%s: %s", row["id"], exc)
                async with self.sessions() as session:
                    async with session.begin():
                        await session.execute(
                            text(
                                "UPDATE marketplace_orders "
                                "SET sales_feed_posted_at = NULL WHERE id = :id"
                            ),
                            {"id": row["id"]},
                        )

    async def monitor_pending_crypto_payments(self) -> None:
        async with self.sessions() as session:
            async with session.begin():
                await session.execute(
                    text(
                        """
                        UPDATE marketplace_crypto_payments
                        SET status = 'expired',
                            failure_reason = 'Payment window expired.'
                        WHERE status = 'pending' AND expires_at <= NOW()
                        """
                    )
                )
            verifying_rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, telegram_user_id, tx_hash, order_id
                        FROM marketplace_crypto_payments
                        WHERE status = 'verifying' AND tx_hash IS NOT NULL
                        ORDER BY updated_at ASC
                        LIMIT 15
                        """
                    )
                )
            ).mappings().all()

        for row in verifying_rows:
            updated, msg = await self.verify_and_finalize_crypto_payment(
                int(row["id"]), str(row["tx_hash"])
            )
            if updated and updated.get("status") == "confirmed":
                try:
                    await self.bot.send_message(int(row["telegram_user_id"]), msg)
                except Exception:
                    LOGGER.warning(
                        "Could not send crypto confirmation message for order #%s",
                        row["order_id"],
                    )

    async def checkout_pricing(
        self,
        session: AsyncSession,
        account: dict[str, Any],
        user_id: str,
        currency: str,
        subtotal_minor: int,
    ) -> dict[str, Any]:
        config = await self.get_config(session)
        vip_tier = account["vip_tier"]
        vip_percent = {
            "silver": config["silver_discount_percent"],
            "gold": config["gold_discount_percent"],
            "diamond": config["diamond_discount_percent"],
        }.get(vip_tier, 0)
        vip_discount = subtotal_minor * int(vip_percent) // 100
        remaining = max(0, subtotal_minor - vip_discount)
        coupon_code = None
        coupon_discount = 0
        if account["active_coupon_code"]:
            coupon = await self.fetch_coupon(session, account["active_coupon_code"])
            valid, _ = await self.validate_coupon(
                session, coupon, user_id, currency, remaining
            )
            if valid and coupon:
                coupon_code = coupon["code"]
                coupon_discount = calculate_discount(
                    remaining,
                    coupon["discount_type"],
                    int(coupon["discount_value"]),
                )
                remaining -= coupon_discount

        gift_card_code = None
        gift_card_applied = 0
        if account["active_gift_card_code"] and remaining > 0:
            card = await self.fetch_gift_card(
                session, account["active_gift_card_code"]
            )
            if not self.gift_card_error(card, currency) and card:
                gift_card_code = card["code"]
                gift_card_applied = min(
                    remaining, int(card["remaining_minor"])
                )
                remaining -= gift_card_applied
        return {
            "subtotal_minor": subtotal_minor,
            "vip_tier": vip_tier,
            "vip_discount_minor": vip_discount,
            "coupon_code": coupon_code,
            "coupon_discount_minor": coupon_discount,
            "discount_minor": vip_discount + coupon_discount,
            "gift_card_code": gift_card_code,
            "gift_card_applied_minor": gift_card_applied,
            "total_minor": max(0, remaining),
        }

    async def validate_coupon(
        self,
        session: AsyncSession,
        coupon: dict[str, Any] | None,
        user_id: str,
        currency: str | None,
        subtotal_minor: int,
        *,
        check_minimum: bool = True,
    ) -> tuple[bool, str]:
        if not coupon or not coupon["active"]:
            return False, "invalid or inactive"
        expires_at = coupon["expires_at"]
        if expires_at and expires_at <= datetime.now(timezone.utc):
            return False, "expired"
        if (
            coupon["max_uses"] is not None
            and coupon["used_count"] >= coupon["max_uses"]
        ):
            return False, "maximum uses reached"
        if (
            coupon["discount_type"] == "fixed_minor"
            and currency
            and coupon["currency"] != currency
        ):
            return False, f"only valid for {coupon['currency']} orders"
        if check_minimum and subtotal_minor < coupon["min_order_minor"]:
            return False, "minimum order amount not reached"
        if coupon["first_purchase_only"]:
            paid_count = await session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM marketplace_orders
                    WHERE telegram_user_id = :user_id
                      AND payment_status = 'paid'
                    """
                ),
                {"user_id": user_id},
            )
            if paid_count:
                return False, "first purchase only"
        if coupon["single_use_per_customer"]:
            redemption_count = await session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM marketplace_coupon_redemptions
                    WHERE coupon_id = :coupon_id
                      AND telegram_user_id = :user_id
                    """
                ),
                {"coupon_id": coupon["id"], "user_id": user_id},
            )
            if redemption_count:
                return False, "already used by this customer"
        return True, ""

    @staticmethod
    def gift_card_error(
        card: dict[str, Any] | None, currency: str | None
    ) -> str | None:
        if (
            not card
            or card["status"] != "active"
            or card["remaining_minor"] <= 0
        ):
            return "invalid or no balance"
        expires_at = card["expires_at"]
        if expires_at and expires_at <= datetime.now(timezone.utc):
            return "expired"
        if currency and card["currency"] != currency:
            return f"only valid for {card['currency']} orders"
        return None

    async def fetch_coupon(
        self, session: AsyncSession, code: str
    ) -> dict[str, Any] | None:
        result = await session.execute(
            text("SELECT * FROM marketplace_coupons WHERE code = :code"),
            {"code": code},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def fetch_gift_card(
        self, session: AsyncSession, code: str
    ) -> dict[str, Any] | None:
        result = await session.execute(
            text("SELECT * FROM marketplace_gift_cards WHERE code = :code"),
            {"code": code},
        )
        row = result.mappings().first()
        return dict(row) if row else None

    async def ensure_account(
        self, session: AsyncSession, user_id: str, username: str | None
    ) -> dict[str, Any]:
        result = await session.execute(
            text(
                """
                INSERT INTO marketplace_loyalty_accounts (
                  telegram_user_id, telegram_username
                )
                VALUES (:user_id, :username)
                ON CONFLICT (telegram_user_id) DO UPDATE
                  SET telegram_username = COALESCE(
                    EXCLUDED.telegram_username,
                    marketplace_loyalty_accounts.telegram_username
                  )
                RETURNING *
                """
            ),
            {"user_id": user_id, "username": username},
        )
        return dict(result.mappings().one())

    async def get_config(self, session: AsyncSession) -> dict[str, Any]:
        await session.execute(
            text(
                "INSERT INTO marketplace_loyalty_config (id) VALUES (1) "
                "ON CONFLICT (id) DO NOTHING"
            )
        )
        result = await session.execute(
            text("SELECT * FROM marketplace_loyalty_config WHERE id = 1")
        )
        row = result.mappings().first()
        if not row:
            raise RuntimeError("Marketplace loyalty settings could not be loaded")
        return dict(row)

    async def record_referral(
        self, session: AsyncSession, referrer_id: str, referred_id: str
    ) -> str:
        if not referrer_id or referrer_id == referred_id:
            return "self_referral"
        result = await session.execute(
            text(
                """
                INSERT INTO marketplace_referrals (
                  referrer_telegram_user_id, referred_telegram_user_id, status
                )
                VALUES (:referrer_id, :referred_id, 'pending')
                ON CONFLICT (referred_telegram_user_id) DO NOTHING
                RETURNING id
                """
            ),
            {"referrer_id": referrer_id, "referred_id": referred_id},
        )
        return "recorded" if result.scalar_one_or_none() else "already_attributed"

    async def rewards_text(self, user_id: str, username: str | None) -> str:
        async with self.sessions() as session:
            account = await self.ensure_account(session, user_id, username)
            config = await self.get_config(session)
            result = await session.execute(
                text(
                    """
                    SELECT status FROM marketplace_referrals
                    WHERE referrer_telegram_user_id = :user_id
                    """
                ),
                {"user_id": user_id},
            )
            refs = result.mappings().all()
        rewarded = sum(1 for row in refs if row["status"] == "rewarded")
        pending = sum(1 for row in refs if row["status"] == "pending")
        bot_user = await self.get_bot_username()
        ref_link = (
            f"https://t.me/{bot_user}?start=ref_{user_id}"
            if bot_user
            else f"ref_{user_id}"
        )
        vip_percent = {
            "silver": config["silver_discount_percent"],
            "gold": config["gold_discount_percent"],
            "diamond": config["diamond_discount_percent"],
        }.get(account["vip_tier"], 0)
        coupon = account["active_coupon_code"] or "None (use /coupon CODE)"
        gift_card = account["active_gift_card_code"] or "None (use /redeem CODE)"
        return (
            "<b>Rewards &amp; VIP Status</b>\n"
            f"VIP Tier: <b>{escape(account['vip_tier'].upper())}</b>"
            f"{f' ({vip_percent}% automatic discount)' if vip_percent else ''}\n"
            f"Loyalty Points: <b>{account['points_balance']:,}</b> pts\n"
            f"Active coupon: <b>{escape(coupon)}</b>\n"
            f"Active gift card: <b>{escape(gift_card)}</b>\n\n"
            "<b>Referrals</b>\n"
            f"Rewarded: {rewarded} · Pending: {pending} "
            f"(+{config['referral_reward_points']} pts per qualifying paid order)\n"
            f"Referral link: {escape(ref_link)}"
        )

    async def fetch_orders(
        self, session: AsyncSession, user_id: str
    ) -> list[dict[str, Any]]:
        result = await session.execute(
            text(
                """
                SELECT id, product_name_snapshot, quantity, total_minor, currency,
                       payment_status, delivery_status, created_at
                FROM marketplace_orders
                WHERE telegram_user_id = :user_id
                ORDER BY created_at DESC, id DESC
                LIMIT 10
                """
            ),
            {"user_id": user_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def ensure_message_account(self, message: Message) -> None:
        if not message.from_user:
            return
        seen_key = str(message.from_user.id)
        if self._seen_users.get(seen_key, "") == message.from_user.username:
            return
        if len(self._seen_users) > 50000:
            self._seen_users.clear()
        self._seen_users[seen_key] = message.from_user.username
        async with self.sessions() as session:
            async with session.begin():
                await self.ensure_account(
                    session,
                    str(message.from_user.id),
                    message.from_user.username,
                )

    @staticmethod
    def parse_referrer(args: str | None) -> str | None:
        match = re.fullmatch(r"ref_(\d+)", (args or "").strip())
        return match.group(1) if match else None

    @staticmethod
    def encode_callback(value: str) -> str:
        return base64.urlsafe_b64encode(value[:24].encode()).decode().rstrip("=")

    @staticmethod
    def page_callback(page: int, query: str) -> str:
        encoded = base64.urlsafe_b64encode(query[:36].encode()).decode().rstrip("=")
        return f"page:{page}:{encoded}" if encoded else f"page:{page}"

    @staticmethod
    def product_list_text(
        items: list[dict[str, Any]], page: int, total: int, query: str
    ) -> str:
        visible_query = query.removeprefix("category:")
        if not items:
            return (
                f"No vouchers matched “{escape(visible_query)}”. Try another search."
                if visible_query
                else "The store has no active products yet."
            )
        heading = (
            f"<b>Products in {escape(visible_query)}</b>"
            if query.startswith("category:")
            else (
                f"<b>Search results for “{escape(query)}”</b>"
                if query
                else "<b>Welcome to Vouchers X</b>\nBrowse vouchers and place an order request.\n\n<b>Available vouchers</b>"
            )
        )
        rows = [
            f"• <b>{escape(item['name'])}</b> — "
            f"{format_price(item['price_minor'], item['currency'])}\n"
            f"  {'In stock' if item['stock_count'] > 0 else 'Out of stock'} · "
            f"{escape(item['category'])}"
            for item in items
        ]
        return (
            f"{heading}\nPage {page} · {total} product"
            f"{'' if total == 1 else 's'}\n\n"
            + "\n\n".join(rows)
            + "\n\nSend a product name or use /search followed by keywords."
        )

    @staticmethod
    def orders_text(rows: list[dict[str, Any]]) -> str:
        if not rows:
            return "<b>My orders</b>\nYou have no orders yet."
        entries = [
            f"#{row['id']} · {escape(row['product_name_snapshot'])} · "
            f"{format_price(row['total_minor'], row['currency'])}\n"
            f"Quantity: {row['quantity']} · "
            f"Payment: {escape(str(row['payment_status']).replace('_', ' '))} · "
            f"Delivery: {escape(str(row['delivery_status']).replace('_', ' '))}"
            for row in rows
        ]
        return "<b>My orders</b>\n\n" + "\n\n".join(entries)

    @staticmethod
    def orders_keyboard(rows: list[dict[str, Any]] | None = None) -> InlineKeyboardMarkup:
        buttons: list[list[InlineKeyboardButton]] = []
        for row in rows or []:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"Order #{row['id']} details",
                        callback_data=f"order:{row['id']}",
                    )
                ]
            )
        buttons.append(
            [
                InlineKeyboardButton(text="🛍️ Shop", callback_data="nav:shop"),
                InlineKeyboardButton(text="◀️ Main Menu", callback_data="nav:home"),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    @staticmethod
    def back_to_shop_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🛍️ Back to Shop", callback_data="nav:shop")],
                [InlineKeyboardButton(text="◀️ Main Menu", callback_data="nav:home")],
            ]
        )

    @staticmethod
    def back_to_home_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Back", callback_data="nav:home")]
            ]
        )

    @staticmethod
    def back_to_settings_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Back", callback_data="settings:open")]
            ]
        )

    @staticmethod
    def make_inline_button(
        label: str,
        callback_data: str | None,
        fallback_emoji: str = "",
        custom_emoji_id: str | None = None,
        style: str | None = None,
        copy_text: str | None = None,
    ) -> InlineKeyboardButton:
        kwargs: dict[str, Any] = {}
        if callback_data:
            kwargs["callback_data"] = callback_data
        if copy_text:
            kwargs["copy_text"] = CopyTextButton(text=copy_text)
        clean_emoji_id = (custom_emoji_id or "").strip()
        if clean_emoji_id and re.fullmatch(r"\d{10,25}", clean_emoji_id):
            kwargs["text"] = label.strip()
            kwargs["icon_custom_emoji_id"] = clean_emoji_id
        else:
            prefix = (fallback_emoji or "").strip()
            kwargs["text"] = f"{prefix} {label.strip()}".strip() if prefix else label.strip()
        if style in {"primary", "success", "danger"}:
            kwargs["style"] = style
        return InlineKeyboardButton(**kwargs)

    async def emoji_inspector(self, message: Message) -> None:
        sources = [message]
        if message.reply_to_message:
            sources.append(message.reply_to_message)
        found: list[str] = []
        for src in sources:
            for entity in (src.entities or []) + (src.caption_entities or []):
                if entity.type == "custom_emoji" and entity.custom_emoji_id:
                    if entity.custom_emoji_id not in found:
                        found.append(entity.custom_emoji_id)
        if not found:
            await message.answer(
                "<b>Premium Emoji ID Finder</b>\n"
                "Send <code>/emoji</code> followed by any Telegram Premium emoji "
                "(or reply <code>/emoji</code> to a message with Premium emojis), "
                "and I will return its numeric ID to paste into your dashboard."
            )
            return
        lines = ["<b>Detected Premium Emoji IDs</b> (tap to copy):"]
        for emoji_id in found:
            lines.append(
                f'• <tg-emoji emoji-id="{emoji_id}">⭐</tg-emoji> → <code>{emoji_id}</code>'
            )
        await message.answer("\n".join(lines))

    async def get_menu_rows(self, menu: str) -> list[dict[str, Any]]:
        if menu not in {"main", "settings", "product"}:
            raise ValueError("Unknown bot menu")
        async with self._menu_cache_lock:
            cached = self._menu_rows_cache.get(menu)
            if cached and monotonic() - cached[0] < 2:
                return cached[1]
            async with self.sessions() as session:
                result = await session.execute(
                    text(
                        """
                        SELECT button_key, row_index, col_index, label,
                               fallback_emoji, custom_emoji_id, style, callback_data
                        FROM marketplace_bot_buttons
                        WHERE menu = :menu
                        ORDER BY row_index ASC, col_index ASC
                        """
                    ),
                    {"menu": menu},
                )
                rows = [dict(row) for row in result.mappings().all()]
            self._menu_rows_cache[menu] = (monotonic(), rows)
            return rows

    async def build_menu_keyboard(self, menu: str) -> InlineKeyboardMarkup:
        rows_from_db = await self.get_menu_rows(menu)
        if not rows_from_db:
            if menu == "main":
                return self.main_menu_keyboard()
            if menu == "settings":
                return self.settings_keyboard()
            return self.product_menu_keyboard_fallback(1, 1, 1)

        grouped: dict[int, list[InlineKeyboardButton]] = {}
        for item in rows_from_db:
            row_idx = int(item["row_index"])
            grouped.setdefault(row_idx, []).append(
                self.make_inline_button(
                    label=item["label"],
                    callback_data=item["callback_data"],
                    fallback_emoji=item.get("fallback_emoji") or "",
                    custom_emoji_id=item.get("custom_emoji_id"),
                    style=item.get("style"),
                )
            )
        return InlineKeyboardMarkup(
            inline_keyboard=[grouped[idx] for idx in sorted(grouped.keys())]
        )

    @staticmethod
    def main_menu_keyboard() -> InlineKeyboardMarkup:
        b = MarketplaceBot.make_inline_button
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [b("Shop", "nav:shop", "🛍️", style="success")],
                [
                    b("Top-up Wallet", "nav:topup", "💰", style="primary"),
                    b("Settings", "settings:open", "⚙️", style="primary"),
                ],
                [b("Support", "nav:support", "🆘", style="success")],
                [
                    b("Pre-Order", "nav:preorder", "🛒", style="primary"),
                    b("Warranty Claim", "warranty:help", "🛟", style="success"),
                ],
                [
                    b("Refer", "nav:rewards", "⭐", style="success"),
                    b("Freebies", "nav:freebies", "🎉", style="success"),
                ],
            ]
        )

    @staticmethod
    def settings_keyboard() -> InlineKeyboardMarkup:
        b = MarketplaceBot.make_inline_button
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    b("Stats", "settings:stats", "📊", style="success"),
                    b("My Orders", "nav:orders", "🧳", style="success"),
                ],
                [
                    b("Language", "settings:language", "🌐", style="success"),
                    b("Notifications", "notifications:toggle", "🔔", style="success"),
                ],
                [b("My Deposits", "settings:deposits", "💳", style="success")],
                [
                    b("Set Region", "settings:region", "🌍", style="success"),
                    b("Gift Code", "settings:gift", "🎁", style="success"),
                ],
                [
                    b("Bot Tutorial", "settings:tutorial", "📘", style="primary"),
                    b("Send Price List", "settings:price_list", "📃", style="primary"),
                ],
                [
                    b("Currency", "settings:currency", "💱", style="primary"),
                    b("API Key", "settings:api_key", "🔐", style="primary"),
                ],
                [b("Shop Grouping", "settings:grouping", "🎁", style="primary")],
                [b("Back", "nav:home", "◀️", style="danger")],
            ]
        )

    async def settings_summary_text(self, user_id: str) -> str:
        async with self.sessions() as session:
            async with session.begin():
                profile = await self.ensure_profile(session, user_id)
        joined = profile.get("created_at")
        joined_label = (
            joined.astimezone(timezone.utc).strftime("%d %b %Y")
            if joined
            else "Today"
        )
        notif = "On" if profile.get("notifications_enabled", True) else "Off"
        region = (profile.get("region") or "Not set").replace("_", " ").title()
        return (
            "<b>Account &amp; Settings</b>\n"
            f"📅 Joined: {escape(joined_label)}\n"
            f"🌐 Language: {escape(profile.get('language_code', 'en'))}\n"
            f"💱 Currency: {escape(profile.get('display_currency', 'INR'))}\n"
            f"🌍 Region: {escape(region)}\n"
            f"🔔 Notifications: {notif}"
        )

    async def stats_text(self, user_id: str) -> str:
        async with self.sessions() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT
                          COUNT(*)::int AS total_orders,
                          COUNT(*) FILTER (WHERE payment_status = 'paid')::int AS paid_orders,
                          COUNT(*) FILTER (WHERE payment_status = 'pending_payment')::int AS pending_orders,
                          COALESCE(SUM(total_minor) FILTER (WHERE payment_status = 'paid' AND currency = 'INR'), 0)::bigint AS paid_inr_minor,
                          COALESCE(SUM(total_minor) FILTER (WHERE payment_status = 'paid' AND currency = 'USDT'), 0)::bigint AS paid_usdt_minor
                        FROM marketplace_orders
                        WHERE telegram_user_id = :user_id
                        """
                    ),
                    {"user_id": user_id},
                )
            ).mappings().one()
        return (
            "<b>📊 Your Account Stats</b>\n"
            f"Orders: {row['total_orders']}\n"
            f"Paid orders: {row['paid_orders']}\n"
            f"Awaiting payment: {row['pending_orders']}\n"
            f"Paid total: {format_price(row['paid_inr_minor'], 'INR')} · "
            f"{format_price(row['paid_usdt_minor'], 'USDT')}"
        )

    async def price_list_text(self) -> str:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT name, category, currency, price_minor, stock_count
                        FROM marketplace_products
                        WHERE active = TRUE
                        ORDER BY category, name
                        LIMIT 30
                        """
                    )
                )
            ).mappings().all()
        if not rows:
            return "<b>Price List</b>\nThere are no active products in the catalogue yet."
        lines = ["<b>📃 Current Price List</b>"]
        for row in rows:
            stock = "In stock" if row["stock_count"] > 0 else "Out of stock"
            lines.append(
                f"• {escape(row['name'])} — "
                f"{format_price(row['price_minor'], row['currency'])} "
                f"({escape(row['category'])}, {stock})"
            )
        return "\n".join(lines)

    async def edit_freebies(self, message: Any) -> None:
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, name, category, description, currency,
                               price_minor, stock_count, fallback_emoji, custom_emoji_id
                        FROM marketplace_products
                        WHERE active = TRUE AND price_minor = 0
                        ORDER BY updated_at DESC, id DESC
                        LIMIT :limit
                        """
                    ),
                    {"limit": PAGE_SIZE},
                )
            ).mappings().all()
        items = [dict(row) for row in rows]
        if not items:
            await message.edit_text(
                "<b>🎉 Freebies</b>\nThere are no free vouchers available right now.",
                reply_markup=self.back_to_home_keyboard(),
            )
            return
        await message.edit_text(
            self.product_list_text(items, 1, len(items), "Freebies"),
            reply_markup=await self.product_keyboard(1, "Freebies", len(items), items),
        )

    async def edit_categories(self, message: Any) -> None:
        categories = await self.get_categories()
        if not categories:
            await message.edit_text(
                "<b>Shop Grouping</b>\nNo active categories yet.",
                reply_markup=self.back_to_settings_keyboard(),
            )
            return
        rows = [
            [
                InlineKeyboardButton(
                    text=category[:30],
                    callback_data=f"category:{self.encode_callback(category)}",
                )
            ]
            for category in categories
        ]
        rows.append([InlineKeyboardButton(text="◀️ Back", callback_data="settings:open")])
        await message.edit_text(
            "<b>🎁 Shop Grouping (Categories)</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @staticmethod
    def language_keyboard() -> InlineKeyboardMarkup:
        languages = [
            ("English", "en"),
            ("简体中文", "zh"),
            ("繁體中文", "zh_tw"),
            ("ไทย", "th"),
            ("Tiếng Việt", "vi"),
            ("Русский", "ru"),
            ("Bahasa Indonesia", "id"),
            ("Bahasa Melayu", "ms"),
            ("Filipino", "fil"),
            ("Español", "es"),
            ("Português", "pt"),
            ("Français", "fr"),
            ("Deutsch", "de"),
            ("日本語", "ja"),
            ("한국어", "ko"),
            ("Türkçe", "tr"),
            ("العربية", "ar"),
            ("Nederlands", "nl"),
            ("Italiano", "it"),
            ("Українська", "uk"),
        ]
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=label, callback_data=f"language:{code}"
                    )
                ]
                for label, code in languages
            ]
            + [[InlineKeyboardButton(text="Back", callback_data="settings:open")]]
        )

    @staticmethod
    def currency_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="INR", callback_data="currency:INR"),
                    InlineKeyboardButton(text="USDT", callback_data="currency:USDT"),
                ],
                [InlineKeyboardButton(text="Back", callback_data="settings:open")],
            ]
        )

    @staticmethod
    def region_keyboard() -> InlineKeyboardMarkup:
        regions = [
            ("India", "india"),
            ("Southeast Asia", "southeast_asia"),
            ("East Asia", "east_asia"),
            ("Europe", "europe"),
            ("Middle East & North Africa", "mena"),
            ("Other", "other"),
        ]
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=label, callback_data=f"region:{code}"
                    )
                ]
                for label, code in regions
            ]
            + [[InlineKeyboardButton(text="Back", callback_data="settings:open")]]
        )
