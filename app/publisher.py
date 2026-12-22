import asyncio
import html
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from urllib.parse import urlencode

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import BadRequest, RetryAfter, TelegramError

from app.amazon.client import (
    AmazonAccessBlocked,
    AmazonScrapingError,
    fetch_product,
)
from app.amazon.models import Product
from app.config import Settings
from app.deals import DiscountAnalysis, analyze_discount
from app.storage import SQLiteOfferStore, StoredOffer


# Opt in to PTB's timedelta-based RetryAfter API.
os.environ.setdefault("PTB_TIMEDELTA", "true")

logger = logging.getLogger(__name__)
REQUEST_DELAY_SECONDS = 1
PUBLISH_DELAY_SECONDS = 3.0
MAX_CONSECUTIVE_AMAZON_BLOCKS = 3
TELEGRAM_CAPTION_LIMIT = 1024
MAX_OFFER_TITLE_LENGTH = 120
ASIN_PATTERN = re.compile(r"^[A-Z0-9]{10}$", re.IGNORECASE)


def _retry_after_seconds(exc: RetryAfter) -> float:
    retry_after = exc.retry_after
    if isinstance(retry_after, timedelta):
        return retry_after.total_seconds()
    return float(retry_after)


@dataclass
class ExecutionSummary:
    analyzed: int = 0
    with_image: int = 0
    published: int = 0
    updated: int = 0
    deleted: int = 0
    ignored: int = 0
    errors: int = 0
    error_reasons: dict[str, int] = field(default_factory=dict)

    def record_error(self, error: Exception) -> None:
        message = " ".join(str(error).split())
        normalized_message = message.casefold()
        if re.search(r"\bHTTP\s+200\s*-\s*CAPTCHA\b", message, re.IGNORECASE):
            reason = "HTTP 200 - CAPTCHA"
        elif re.search(r"\bHTTP\s+200\s*-\s*PARSE\b", message, re.IGNORECASE):
            reason = "HTTP 200 - Parse"
        elif status_match := re.search(
            r"\bHTTP\s+(\d{3})\b",
            message,
            re.IGNORECASE,
        ):
            reason = f"HTTP {status_match.group(1)}"
        elif any(
            marker in message.casefold()
            for marker in ("captcha", "bloqueio", "bloqueada", "bloqueado")
        ):
            reason = "Captcha/Bloqueio"
        elif "timeout" in normalized_message or "timed out" in normalized_message:
            reason = "Timeout"
        else:
            reason = type(error).__name__
            if message:
                reason = f"{reason}: {message[:80]}"
        self.error_reasons[reason] = self.error_reasons.get(reason, 0) + 1


class ProcessResult(Enum):
    PUBLISHED = "published"
    UPDATED = "updated"
    DELETED = "deleted"
    IGNORED = "ignored"


class _OfferEditResult(Enum):
    EDITED = "edited"
    UNCHANGED = "unchanged"
    MESSAGE_MISSING = "message_missing"


def build_affiliate_url(asin: str, associate_tag: str) -> str:
    if not ASIN_PATTERN.fullmatch(asin):
        raise ValueError("ASIN inválido para gerar link de afiliado.")
    if not associate_tag.strip():
        raise ValueError("Configure AMAZON_ASSOCIATE_TAG para publicar ofertas.")
    return (
        f"https://www.amazon.com.br/dp/{asin.upper()}?"
        f"{urlencode({'tag': associate_tag.strip()})}"
    )


def _format_brl(value: Decimal) -> str:
    formatted = format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ",.2f")
    return formatted.replace(",", "_").replace(".", ",").replace("_", ".")


def _truncate_title(title: str, max_length: int) -> str:
    if len(title) <= max_length:
        return title
    if max_length <= 3:
        return "." * max_length
    return title[: max_length - 3] + "..."


def _plain_text_from_html(message: str) -> str:
    return html.unescape(re.sub(r"<[^>]*>", "", message))


def _telegram_text_length(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def format_offer_message(
    product: Product,
    analysis: DiscountAnalysis,
    is_lowest_price: bool = False,
) -> str:
    if (
        not analysis.approved
        or analysis.discount_percent is None
        or product.original_price is None
        or product.current_price is None
    ):
        raise ValueError("Não é possível formatar um produto não aprovado como oferta.")

    title = " ".join(product.title.split())
    discount = analysis.discount_percent.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    saved_amount = product.original_price - product.current_price

    def build_message(escaped_title: str) -> str:
        lines = [
            "🔥 <b>OFERTA NO CLUBE DO MAGO</b>",
            "",
            f"📦 <b>{escaped_title}</b>",
            "",
            f"❌ De: <s>R$ {_format_brl(product.original_price)}</s>",
            f"✅ <b>Por: R$ {_format_brl(product.current_price)}</b>",
            f"📉 <b>{discount}% OFF</b> "
            f"(Economize R$ {_format_brl(saved_amount)})",
            "",
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
        ]
        if is_lowest_price:
            lines[0:0] = ["🚨 <b>MENOR PREÇO REGISTRADO</b>", ""]
        return "\n".join(lines)

    fixed_length = _telegram_text_length(build_message(""))
    if fixed_length > TELEGRAM_CAPTION_LIMIT:
        raise ValueError("O conteúdo da oferta excede o limite de legenda do Telegram.")
    available_title_length = min(
        MAX_OFFER_TITLE_LENGTH,
        (TELEGRAM_CAPTION_LIMIT - fixed_length) // 5,
    )
    title = _truncate_title(title, available_title_length)
    message = build_message(html.escape(title, quote=False))
    if _telegram_text_length(message) > TELEGRAM_CAPTION_LIMIT:
        raise ValueError("A legenda da oferta excede o limite do Telegram.")
    return message


def format_vip_alert_message(
    product: Product,
    analysis: DiscountAnalysis,
    affiliate_url: str,
) -> str:
    if (
        not analysis.approved
        or analysis.discount_percent is None
        or product.original_price is None
        or product.current_price is None
    ):
        raise ValueError("Não é possível formatar um produto não aprovado como oferta.")

    title = " ".join(product.title.split())
    if len(title) > 120:
        title = title[:117] + "..."
    discount = analysis.discount_percent.quantize(
        Decimal("1"),
        rounding=ROUND_HALF_UP,
    )
    return "\n".join(
        [
            "🚨🔥 *ALERTA VIP - CLUBE DO MAGO* 🔥🚨",
            "",
            f"📦 *{title}*",
            "",
            f"💸 De: ~R$ {_format_brl(product.original_price)}~",
            f"✅ *Por: R$ {_format_brl(product.current_price)}*",
            f"📉 *{discount}% OFF*",
            "",
            f"🔗 *Link de afiliado:* {affiliate_url}",
        ]
    )


def _build_reply_markup(product: Product, settings: Settings) -> InlineKeyboardMarkup:
    affiliate_url = build_affiliate_url(product.asin, settings.amazon_associate_tag)
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛒 Ver oferta na Amazon", url=affiliate_url)]]
    )


async def send_vip_alert_if_needed(
    product: Product,
    analysis: DiscountAnalysis,
    bot: Bot,
    settings: Settings,
    is_lowest_price: bool,
) -> None:
    if not settings.enable_vip_alerts:
        return
    if not settings.telegram_admin_chat_id or not (
        is_lowest_price
        or (
            analysis.discount_percent is not None
            and analysis.discount_percent >= settings.vip_min_discount_percent
        )
    ):
        return

    message = format_vip_alert_message(
        product,
        analysis,
        build_affiliate_url(product.asin, settings.amazon_associate_tag),
    )
    while True:
        try:
            await bot.send_message(
                chat_id=settings.telegram_admin_chat_id,
                text=message,
            )
            return
        except RetryAfter as exc:
            await asyncio.sleep(_retry_after_seconds(exc) + 1)
        except TelegramError as exc:
            logger.warning(
                "Não foi possível enviar o alerta VIP privado do ASIN %s (%s).",
                product.asin,
                type(exc).__name__,
            )
            return


async def publish_offer(
    product: Product,
    analysis: DiscountAnalysis,
    bot: Bot,
    settings: Settings,
    is_lowest_price: bool = False,
) -> tuple[int, bool]:
    message = format_offer_message(product, analysis, is_lowest_price)
    reply_markup = _build_reply_markup(product, settings)
    is_photo = bool(product.image_url)
    published_message: Message | None = None

    if is_photo:
        for attempt in range(2):
            try:
                published_message = await bot.send_photo(
                    chat_id=settings.telegram_channel_id,
                    photo=product.image_url,
                    caption=message,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                break
            except RetryAfter as exc:
                if attempt == 1:
                    logger.warning(
                        "Falha ao enviar foto da oferta de ASIN %s usando URL %s "
                        "(%s: %s); usando texto.",
                        product.asin,
                        product.image_url,
                        type(exc).__name__,
                        exc,
                    )
                    is_photo = False
                    break
                await asyncio.sleep(_retry_after_seconds(exc) + 1)
            except TelegramError as exc:
                logger.warning(
                    "Falha ao enviar foto da oferta de ASIN %s usando URL %s "
                    "(%s: %s); usando texto.",
                    product.asin,
                    product.image_url,
                    type(exc).__name__,
                    exc,
                )
                is_photo = False
                break

    if not is_photo:
        async def send_formatted_message() -> Message:
            return await bot.send_message(
                chat_id=settings.telegram_channel_id,
                text=message,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )

        async def send_plain_message() -> Message:
            return await bot.send_message(
                chat_id=settings.telegram_channel_id,
                text=_plain_text_from_html(message),
                parse_mode=None,
                reply_markup=reply_markup,
            )

        try:
            published_message = await send_formatted_message()
        except RetryAfter as exc:
            await asyncio.sleep(_retry_after_seconds(exc) + 1)
            try:
                published_message = await send_formatted_message()
            except BadRequest as exc:
                logger.warning(
                    "Mensagem formatada do ASIN %s foi rejeitada (%s: %s); "
                    "tentando texto puro.",
                    product.asin,
                    type(exc).__name__,
                    exc,
                )
                published_message = await send_plain_message()
        except BadRequest as exc:
            logger.warning(
                "Mensagem formatada do ASIN %s foi rejeitada (%s: %s); "
                "tentando texto puro.",
                product.asin,
                type(exc).__name__,
                exc,
            )
            published_message = await send_plain_message()

    if published_message is None or published_message.message_id is None:
        raise RuntimeError(
            f"O Telegram não retornou o ID da mensagem do ASIN {product.asin}."
        )
    return published_message.message_id, is_photo


async def update_offer_message(
    product: Product,
    analysis: DiscountAnalysis,
    message_id: int,
    is_photo: bool,
    bot: Bot,
    settings: Settings,
    is_lowest_price: bool = False,
) -> _OfferEditResult:
    message = format_offer_message(product, analysis, is_lowest_price)
    reply_markup = _build_reply_markup(product, settings)
    while True:
        try:
            if is_photo:
                await bot.edit_message_caption(
                    chat_id=settings.telegram_channel_id,
                    message_id=message_id,
                    caption=message,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            else:
                await bot.edit_message_text(
                    chat_id=settings.telegram_channel_id,
                    message_id=message_id,
                    text=message,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            return _OfferEditResult.EDITED
        except RetryAfter as exc:
            await asyncio.sleep(_retry_after_seconds(exc) + 1)
        except BadRequest as exc:
            error_message = str(exc).casefold()
            if "message is not modified" in error_message:
                logger.info(
                    "Mensagem original do ASIN %s (%s) já contém os dados atuais.",
                    product.asin,
                    message_id,
                )
                return _OfferEditResult.UNCHANGED
            if (
                "message to edit not found" in error_message
                or "message_id_invalid" in error_message
            ):
                logger.warning(
                    "Mensagem original do ASIN %s (%s) não foi encontrada; "
                    "a oferta será republicada como nova mensagem.",
                    product.asin,
                    message_id,
                )
                return _OfferEditResult.MESSAGE_MISSING
            raise


async def delete_offer_message(
    message_id: int,
    bot: Bot,
    settings: Settings,
) -> None:
    while True:
        try:
            await bot.delete_message(
                chat_id=settings.telegram_channel_id,
                message_id=message_id,
            )
            return
        except RetryAfter as exc:
            await asyncio.sleep(_retry_after_seconds(exc) + 1)
        except BadRequest as exc:
            error_message = str(exc).casefold()
            if any(
                marker in error_message
                for marker in (
                    "message to delete not found",
                    "message_id_invalid",
                    "message can't be deleted",
                )
            ):
                logger.info(
                    "Mensagem %s já havia sido removida manualmente ou expirou "
                    "no Telegram; removendo o registro local da oferta.",
                    message_id,
                )
            else:
                logger.info(
                    "Mensagem %s não pôde ser excluída (%s); removendo o "
                    "registro local.",
                    message_id,
                    exc,
                )
            return


async def send_health_alert_if_needed(
    summary: ExecutionSummary,
    telegram_bot_token: str,
    admin_chat_id: str,
    *,
    fatal: bool = False,
) -> None:
    error_rate = summary.errors / summary.analyzed if summary.analyzed else 0
    if not admin_chat_id or not (
        fatal
        or summary.errors >= 3
        or (summary.analyzed >= 5 and error_rate >= 0.30)
    ):
        return

    top_errors = sorted(
        summary.error_reasons.items(),
        key=lambda item: (-item[1], item[0]),
    )[:3]
    error_details = ", ".join(
        f"{html.escape(reason)} ({count})" for reason, count in top_errors
    ) or "Nenhum motivo registrado"
    message = (
        "⚠️ <b>ALERTA DE SAÚDE DO CLUBE DO MAGO</b>\n"
        "Possível bloqueio da Amazon ou falha no bot.\n\n"
        f"Analisados: {summary.analyzed} | "
        f"Com imagem: {summary.with_image} | "
        f"Publicados: {summary.published} | "
        f"Atualizados: {summary.updated} | "
        f"Excluídos: {summary.deleted} | "
        f"Ignorados: {summary.ignored} | "
        f"Erros: {summary.errors}\n"
        f"Principais erros: {error_details}"
    )
    try:
        async with Bot(token=telegram_bot_token) as bot:
            await bot.send_message(
                chat_id=admin_chat_id,
                text=message,
                parse_mode="HTML",
            )
    except Exception as exc:
        logger.warning(
            "Não foi possível enviar o alerta privado de saúde (%s).",
            type(exc).__name__,
        )


async def _notify_ended_offer(
    product: Product,
    stored_offer: StoredOffer,
    reason: str,
    bot: Bot,
    settings: Settings,
) -> None:
    if not settings.telegram_admin_chat_id:
        logger.debug(
            "Notificação de oferta encerrada não enviada para o ASIN %s: "
            "TELEGRAM_ADMIN_CHAT_ID não configurado.",
            product.asin,
        )
        return

    title = html.escape(" ".join(product.title.split()), quote=False)
    asin = html.escape(product.asin, quote=False)
    escaped_reason = html.escape(reason, quote=False)
    last_price = (
        "Indisponível"
        if stored_offer.price is None
        else f"R$ {_format_brl(Decimal(str(stored_offer.price)))}"
    )
    current_price = (
        "Indisponível"
        if not product.in_stock or product.current_price is None
        else f"R$ {_format_brl(product.current_price)}"
    )
    message = (
        "🔴 <b>OFERTA ENCERRADA — CLUBE DO MAGO</b>\n\n"
        f"📦 <b>{title}</b>\n"
        f"ASIN: <code>{asin}</code>\n\n"
        f"Motivo: {escaped_reason}\n"
        f"Último preço publicado: {last_price}\n"
        f"Preço atual consultado: {current_price}\n\n"
        f"🔗 https://www.amazon.com.br/dp/{asin}"
    )
    try:
        await bot.send_message(
            chat_id=settings.telegram_admin_chat_id,
            text=message,
            parse_mode="HTML",
        )
    except BadRequest as exc:
        logger.warning(
            "Mensagem HTML de oferta encerrada para o ASIN %s foi rejeitada "
            "(%s: %s); tentando texto puro.",
            product.asin,
            type(exc).__name__,
            exc,
        )
        try:
            await bot.send_message(
                chat_id=settings.telegram_admin_chat_id,
                text=_plain_text_from_html(message),
                parse_mode=None,
            )
        except Exception as fallback_exc:
            logger.warning(
                "Não foi possível notificar o encerramento da oferta do ASIN %s "
                "(%s: %s).",
                product.asin,
                type(fallback_exc).__name__,
                fallback_exc,
            )
    except Exception as exc:
        logger.warning(
            "Não foi possível notificar o encerramento da oferta do ASIN %s "
            "(%s: %s).",
            product.asin,
            type(exc).__name__,
            exc,
        )


async def _delete_ended_offer(
    product: Product,
    stored_offer: StoredOffer | None,
    reason: str,
    bot: Bot,
    store: SQLiteOfferStore,
    settings: Settings,
) -> bool:
    if stored_offer is None:
        return False
    if stored_offer.message_id is None:
        store.remove_offer(product.asin)
        return False

    await delete_offer_message(stored_offer.message_id, bot, settings)
    await _notify_ended_offer(product, stored_offer, reason, bot, settings)
    store.remove_offer(product.asin)
    return True


async def process_product(
    identifier: str,
    bot: Bot,
    store: SQLiteOfferStore,
    settings: Settings,
    *,
    summary: ExecutionSummary | None = None,
) -> ProcessResult:
    product = await asyncio.to_thread(fetch_product, identifier)
    if summary is not None and product.image_url:
        summary.with_image += 1
    stored_offer = store.get_offer(product.asin)
    if not product.in_stock:
        logger.info("Produto sem estoque: ASIN %s.", product.asin)
        deleted = await _delete_ended_offer(
            product,
            stored_offer,
            "Produto sem estoque",
            bot,
            store,
            settings,
        )
        return ProcessResult.DELETED if deleted else ProcessResult.IGNORED

    analysis = analyze_discount(product, settings.min_discount_percent)
    if not analysis.approved:
        logger.info("Oferta descartada para ASIN %s: %s", product.asin, analysis.reason)
        if product.original_price is None:
            reason = "Preço original indisponível"
        elif analysis.reason == "O desconto não supera o mínimo configurado.":
            reason = "Desconto abaixo do mínimo"
        elif analysis.reason == "O preço atual não é menor que o preço original.":
            reason = "Preço atual não é menor que o original"
        else:
            reason = analysis.reason or "Oferta deixou de atender às regras"
        deleted = await _delete_ended_offer(
            product,
            stored_offer,
            reason,
            bot,
            store,
            settings,
        )
        return ProcessResult.DELETED if deleted else ProcessResult.IGNORED
    if product.current_price is None:
        raise RuntimeError(
            f"Oferta aprovada sem preço atual para o ASIN {product.asin}."
        )
    is_lowest_price = store.record_price(
        product.asin,
        float(product.current_price),
    )
    if stored_offer is not None and stored_offer.message_id is not None:
        if stored_offer.price is None:
            logger.warning(
                "Oferta do ASIN %s não possui preço armazenado; mantendo mensagem.",
                product.asin,
            )
            return ProcessResult.IGNORED
        if Decimal(str(stored_offer.price)) == product.current_price:
            logger.info("Oferta já enviada; preço inalterado para ASIN %s.", product.asin)
            return ProcessResult.IGNORED
        if stored_offer.is_photo is None:
            raise RuntimeError(
                f"Oferta do ASIN {product.asin} não possui tipo de mensagem armazenado."
            )
        edit_result = await update_offer_message(
            product,
            analysis,
            stored_offer.message_id,
            stored_offer.is_photo,
            bot,
            settings,
            is_lowest_price=is_lowest_price,
        )
        if edit_result is _OfferEditResult.UNCHANGED:
            return ProcessResult.IGNORED

        message_id = stored_offer.message_id
        is_photo = stored_offer.is_photo
        if edit_result is _OfferEditResult.MESSAGE_MISSING:
            message_id, is_photo = await publish_offer(
                product,
                analysis,
                bot,
                settings,
                is_lowest_price=is_lowest_price,
            )

        if not store.update_sent_offer(
            product.asin,
            message_id=message_id,
            price=product.current_price,
            is_photo=is_photo,
        ):
            raise RuntimeError(
                f"Não foi possível atualizar o registro da oferta do ASIN "
                f"{product.asin}."
            )
        await send_vip_alert_if_needed(
            product,
            analysis,
            bot,
            settings,
            is_lowest_price,
        )
        if edit_result is _OfferEditResult.MESSAGE_MISSING:
            await asyncio.sleep(PUBLISH_DELAY_SECONDS)
        logger.info("Oferta atualizada: ASIN %s.", product.asin)
        return ProcessResult.UPDATED
    if stored_offer is not None:
        logger.info("Oferta já enviada; ignorando ASIN %s.", product.asin)
        return ProcessResult.IGNORED

    message_id, is_photo = await publish_offer(
        product,
        analysis,
        bot,
        settings,
        is_lowest_price=is_lowest_price,
    )
    await send_vip_alert_if_needed(
        product,
        analysis,
        bot,
        settings,
        is_lowest_price,
    )
    await asyncio.sleep(PUBLISH_DELAY_SECONDS)
    if not store.record_sent(
        product.asin,
        message_id=message_id,
        price=product.current_price,
        is_photo=is_photo,
    ):
        raise RuntimeError(
            f"ASIN {product.asin} já estava registrado após uma publicação no Telegram."
        )
    logger.info("Oferta publicada e registrada: ASIN %s.", product.asin)
    return ProcessResult.PUBLISHED


async def monitor_offers(
    settings: Settings,
    *,
    run_once: bool = False,
    summary: ExecutionSummary | None = None,
    after_fixed_products: Callable[[], tuple[str, ...]] | None = None,
) -> ExecutionSummary:
    if not settings.product_identifiers and after_fixed_products is None:
        raise ValueError("Configure PRODUCT_IDENTIFIERS no arquivo .env.")
    if not settings.amazon_associate_tag:
        raise ValueError("Configure AMAZON_ASSOCIATE_TAG no arquivo .env.")

    if summary is None:
        summary = ExecutionSummary()

    store = SQLiteOfferStore()
    store.initialize()

    consecutive_amazon_blocks = 0
    identifiers = list(settings.product_identifiers)
    processed_identifiers = set(identifiers)

    async def process_identifier(identifier: str, bot: Bot) -> None:
        nonlocal consecutive_amazon_blocks
        summary.analyzed += 1
        try:
            result = await process_product(
                identifier,
                bot,
                store,
                settings,
                summary=summary,
            )
            consecutive_amazon_blocks = 0
            if result is ProcessResult.PUBLISHED:
                summary.published += 1
            elif result is ProcessResult.UPDATED:
                summary.updated += 1
            elif result is ProcessResult.DELETED:
                summary.deleted += 1
            else:
                summary.ignored += 1
        except AmazonAccessBlocked as exc:
            summary.errors += 1
            summary.record_error(exc)
            consecutive_amazon_blocks += 1
            if consecutive_amazon_blocks >= MAX_CONSECUTIVE_AMAZON_BLOCKS:
                logger.error(
                    "Monitoramento encerrado após %s bloqueios consecutivos "
                    "da Amazon.",
                    consecutive_amazon_blocks,
                )
                raise
            logger.warning(
                "ASIN %s ignorado após bloqueio da Amazon (%s/%s "
                "bloqueios consecutivos).",
                identifier,
                consecutive_amazon_blocks,
                MAX_CONSECUTIVE_AMAZON_BLOCKS,
            )
        except AmazonScrapingError as exc:
            summary.errors += 1
            summary.record_error(exc)
            logger.warning("Consulta ignorada para %s: %s", identifier, exc)
        except TelegramError as exc:
            consecutive_amazon_blocks = 0
            summary.errors += 1
            summary.record_error(exc)
            logger.error(
                "Erro do Telegram ao processar %s (%s: %s)",
                identifier,
                exc.__class__.__name__,
                exc,
            )
        await asyncio.sleep(REQUEST_DELAY_SECONDS)

    async with Bot(token=settings.telegram_bot_token) as bot:
        while True:
            for identifier in identifiers:
                await process_identifier(identifier, bot)

            if after_fixed_products is not None:
                discovered_identifiers = after_fixed_products()
                after_fixed_products = None
                for identifier in discovered_identifiers:
                    if identifier in processed_identifiers:
                        continue
                    processed_identifiers.add(identifier)
                    identifiers.append(identifier)
                    await process_identifier(identifier, bot)

            if run_once:
                return summary
            await asyncio.sleep(settings.poll_interval_seconds)
