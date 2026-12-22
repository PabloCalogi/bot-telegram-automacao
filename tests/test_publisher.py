import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch

from telegram.error import BadRequest, RetryAfter, TelegramError

from app.amazon.client import AmazonAccessBlocked, AmazonScrapingError
from app.amazon.models import Product
from app.config import Settings
from app.deals import analyze_discount
from app.main import main, send_test_message
from app.publisher import (
    ExecutionSummary,
    ProcessResult,
    PUBLISH_DELAY_SECONDS,
    build_affiliate_url,
    format_offer_message,
    monitor_offers,
    process_product,
    send_health_alert_if_needed,
    send_vip_alert_if_needed,
)
from app.storage import SQLiteOfferStore


def make_product(
    image_url: str | None = None,
    current_price: Decimal | None = Decimal("80"),
    in_stock: bool = True,
    original_price: Decimal | None = Decimal("100"),
    title: str = "Produto de teste",
) -> Product:
    return Product(
        asin="B000000001",
        title=title,
        original_price=original_price,
        current_price=current_price,
        image_url=image_url,
        source_url="https://www.amazon.com.br/dp/B000000001",
        in_stock=in_stock,
    )


class PublisherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sleep_patcher = patch(
            "app.publisher.asyncio.sleep",
            new_callable=AsyncMock,
        )
        self.sleep_mock = self.sleep_patcher.start()
        self.addCleanup(self.sleep_patcher.stop)

    @staticmethod
    def make_bot():
        bot = AsyncMock()
        bot.send_message.return_value = SimpleNamespace(message_id=101)
        bot.send_photo.return_value = SimpleNamespace(message_id=102)
        return bot

    async def test_test_message_sends_to_numeric_telegram_chat_id(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="-1001234567890",
        )

        with patch("app.main.Bot") as bot_class:
            bot = bot_class.return_value
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=False)
            bot.send_message = AsyncMock()

            await send_test_message(settings)

        bot.send_message.assert_awaited_once()
        self.assertEqual(
            bot.send_message.await_args.kwargs["chat_id"],
            "-1001234567890",
        )

    async def test_publishes_approved_offer_once_and_records_asin(self):
        product = make_product()
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                first_result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )
                duplicate_result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )
            offer = store.get_offer("B000000001")

        self.assertIs(first_result, ProcessResult.PUBLISHED)
        self.assertIs(duplicate_result, ProcessResult.IGNORED)
        bot.send_message.assert_awaited_once()
        send_args = bot.send_message.await_args.kwargs
        self.assertEqual(send_args["chat_id"], "@canal")
        message = send_args["text"]
        self.assertEqual(
            message,
            "🔥 <b>OFERTA NO CLUBE DO MAGO</b>\n\n"
            "📦 <b>Produto de teste</b>\n\n"
            "❌ De: <s>R$ 100,00</s>\n"
            "✅ <b>Por: R$ 80,00</b>\n"
            "📉 <b>20% OFF</b> (Economize R$ 20,00)\n\n"
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
        )
        self.assertNotIn("https://", message)
        self.assertEqual(send_args["parse_mode"], "HTML")
        self.assertEqual(offer.message_id, 101)
        self.assertEqual(offer.price, 80.0)
        self.assertFalse(offer.is_photo)
        button = send_args["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.text, "🛒 Ver oferta na Amazon")
        self.assertEqual(
            button.url,
            "https://www.amazon.com.br/dp/B000000001?tag=exemplo-20",
        )

    async def test_vip_discount_sends_whatsapp_formatted_alert_to_admin(self):
        product = make_product(current_price=Decimal("70"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            telegram_admin_chat_id="123456",
            enable_vip_alerts=True,
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        self.assertEqual(bot.send_message.await_count, 2)
        channel_message, admin_alert = [
            await_args.kwargs for await_args in bot.send_message.await_args_list
        ]
        self.assertEqual(channel_message["chat_id"], "@canal")
        self.assertEqual(admin_alert["chat_id"], "123456")
        self.assertNotIn("parse_mode", admin_alert)
        self.assertIn("*ALERTA VIP", admin_alert["text"])
        self.assertIn("*Produto de teste*", admin_alert["text"])
        self.assertIn("~R$ 100,00~", admin_alert["text"])
        self.assertIn("*Por: R$ 70,00*", admin_alert["text"])
        self.assertIn("*30% OFF*", admin_alert["text"])
        self.assertIn(
            "https://www.amazon.com.br/dp/B000000001?tag=exemplo-20",
            admin_alert["text"],
        )
        self.assertNotIn("<a ", admin_alert["text"])

    async def test_new_lowest_price_sends_vip_alert_at_regular_discount(self):
        product = make_product(current_price=Decimal("80"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            telegram_admin_chat_id="123456",
            enable_vip_alerts=True,
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_price(product.asin, 90.0)
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(
            bot.send_message.await_args_list[1].kwargs["chat_id"],
            "123456",
        )

    async def test_vip_alerts_are_disabled_by_default_even_for_lowest_or_high_discount(
        self,
    ):
        product = make_product(current_price=Decimal("70"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()
        analysis = analyze_discount(product, settings.min_discount_percent)

        await send_vip_alert_if_needed(
            product,
            analysis,
            bot,
            settings,
            is_lowest_price=True,
        )

        bot.send_message.assert_not_awaited()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_price(product.asin, 90.0)
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        bot.send_message.assert_awaited_once()
        self.assertEqual(
            bot.send_message.await_args.kwargs["chat_id"],
            "@canal",
        )

    async def test_new_publication_marks_price_below_existing_history(self):
        product = make_product(current_price=Decimal("75"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_price(product.asin, 80.0)
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        self.assertIn(
            "🚨 <b>MENOR PREÇO REGISTRADO</b>",
            bot.send_message.await_args.kwargs["text"],
        )

    async def test_uses_photo_when_product_image_is_available(self):
        product = make_product("https://images.example.test/product.jpg")
        summary = ExecutionSummary()
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                    summary=summary,
                )

        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        self.assertEqual(summary.with_image, 1)
        send_args = bot.send_photo.await_args.kwargs
        self.assertEqual(send_args["parse_mode"], "HTML")
        self.assertNotIn("<a href=", send_args["caption"])
        self.assertIn("📦 <b>Produto de teste</b>", send_args["caption"])
        self.assertIn("(Economize R$ 20,00)", send_args["caption"])
        self.assertIn(
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
            send_args["caption"],
        )
        self.assertEqual(
            send_args["reply_markup"].inline_keyboard[0][0].url,
            "https://www.amazon.com.br/dp/B000000001?tag=exemplo-20",
        )

    async def test_photo_caption_truncates_long_title_within_telegram_limit(self):
        product = Product(
            asin="B086CB6BXW",
            title="Oferta & <especial> " * 500,
            original_price=Decimal("100"),
            current_price=Decimal("80"),
            image_url="https://images.example.test/product.jpg",
            source_url="https://www.amazon.com.br/dp/B086CB6BXW",
        )
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        caption = bot.send_photo.await_args.kwargs["caption"]
        self.assertLessEqual(len(caption), 1024)
        self.assertLessEqual(len(caption.encode("utf-16-le")) // 2, 1024)
        self.assertRegex(caption, r"📦 <b>.*\.\.\.</b>")
        self.assertIn("&amp;", caption)
        self.assertIn("&lt;especial&gt;", caption)
        self.assertIn(
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
            caption,
        )

    async def test_falls_back_to_plain_text_when_formatted_message_is_rejected(self):
        product = Product(
            asin="B086CB6BXW",
            title="Produto & <especial>",
            original_price=Decimal("100"),
            current_price=Decimal("80"),
            image_url="https://images.example.test/rejected.jpg",
            source_url="https://www.amazon.com.br/dp/B086CB6BXW",
        )
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()
        bot.send_photo.side_effect = BadRequest("URL da foto inválida")
        bot.send_message.side_effect = [
            BadRequest("can't parse entities"),
            SimpleNamespace(message_id=101),
        ]

        with (
            TemporaryDirectory() as directory,
            self.assertLogs("app.publisher", level="WARNING") as logs,
        ):
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        self.assertEqual(bot.send_message.await_count, 2)
        formatted_args, plain_args = [
            await_args.kwargs for await_args in bot.send_message.await_args_list
        ]
        self.assertEqual(formatted_args["parse_mode"], "HTML")
        self.assertIsNone(plain_args["parse_mode"])
        self.assertIn("Produto & <especial>", plain_args["text"])
        self.assertIn(
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
            plain_args["text"],
        )
        self.assertNotIn("<b>", plain_args["text"])
        self.assertNotIn("</b>", plain_args["text"])
        self.assertIn("can't parse entities", logs.output[-1])

    async def test_retries_photo_after_retry_after(self):
        product = make_product("https://images.example.test/product.jpg")
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()
        bot.send_photo.side_effect = [
            RetryAfter(2),
            SimpleNamespace(message_id=102),
        ]

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        self.assertEqual(bot.send_photo.await_count, 2)
        bot.send_message.assert_not_awaited()
        self.assertEqual(
            self.sleep_mock.await_args_list,
            [call(3), call(PUBLISH_DELAY_SECONDS)],
        )

    async def test_retries_fallback_message_after_retry_after(self):
        product = make_product("https://images.example.test/rejected.jpg")
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()
        bot.send_photo.side_effect = TelegramError("foto rejeitada")
        bot.send_message.side_effect = [
            RetryAfter(4),
            SimpleNamespace(message_id=101),
        ]

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        bot.send_photo.assert_awaited_once()
        self.assertEqual(bot.send_message.await_count, 2)
        self.assertEqual(
            self.sleep_mock.await_args_list,
            [call(5), call(PUBLISH_DELAY_SECONDS)],
        )

    async def test_waits_after_each_successful_publication(self):
        products = (
            make_product(),
            Product(
                asin="B000000002",
                title="Segundo produto",
                original_price=Decimal("100"),
                current_price=Decimal("80"),
                image_url=None,
                source_url="https://www.amazon.com.br/dp/B000000002",
            ),
        )
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", side_effect=products):
                first_result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )
                second_result = await process_product(
                    "B000000002",
                    bot,
                    store,
                    settings,
                )

        self.assertIs(first_result, ProcessResult.PUBLISHED)
        self.assertIs(second_result, ProcessResult.PUBLISHED)
        self.assertEqual(
            self.sleep_mock.await_args_list,
            [
                call(PUBLISH_DELAY_SECONDS),
                call(PUBLISH_DELAY_SECONDS),
            ],
        )
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_falls_back_to_formatted_text_when_photo_send_fails(self):
        product = make_product("https://images.example.test/rejected.jpg")
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()
        bot.send_photo.side_effect = BadRequest("URL da foto inválida")

        with (
            TemporaryDirectory() as directory,
            self.assertLogs("app.publisher", level="WARNING") as logs,
        ):
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    "B000000001",
                    bot,
                    store,
                    settings,
                )

        self.assertIs(result, ProcessResult.PUBLISHED)
        bot.send_photo.assert_awaited_once()
        bot.send_message.assert_awaited_once()
        self.assertIn("B000000001", logs.output[0])
        self.assertIn(product.image_url, logs.output[0])
        self.assertIn("URL da foto inválida", logs.output[0])
        photo_args = bot.send_photo.await_args.kwargs
        message_args = bot.send_message.await_args.kwargs
        self.assertEqual(photo_args["parse_mode"], "HTML")
        self.assertEqual(message_args["parse_mode"], "HTML")
        self.assertEqual(photo_args["caption"], message_args["text"])
        self.assertIn(
            "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon.",
            message_args["text"],
        )
        self.assertEqual(
            photo_args["reply_markup"].inline_keyboard[0][0].text,
            "🛒 Ver oferta na Amazon",
        )
        self.assertEqual(
            message_args["reply_markup"].inline_keyboard[0][0].text,
            "🛒 Ver oferta na Amazon",
        )
        self.assertEqual(
            photo_args["reply_markup"].inline_keyboard[0][0].url,
            "https://www.amazon.com.br/dp/B000000001?tag=exemplo-20",
        )
        self.assertEqual(
            message_args["reply_markup"].inline_keyboard[0][0].url,
            "https://www.amazon.com.br/dp/B000000001?tag=exemplo-20",
        )

    async def test_monitor_returns_execution_counters(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=("one", "two", "three", "four", "five"),
        )
        summary = ExecutionSummary()
        with (
            patch("app.publisher.Bot") as bot_class,
            patch("app.publisher.SQLiteOfferStore") as store_class,
            patch(
                "app.publisher.process_product",
                new_callable=AsyncMock,
                side_effect=[
                    ProcessResult.PUBLISHED,
                    ProcessResult.UPDATED,
                    ProcessResult.DELETED,
                    ProcessResult.IGNORED,
                    AmazonScrapingError("consulta falhou"),
                ],
            ) as process_mock,
        ):
            bot_context = bot_class.return_value
            bot_context.__aenter__ = AsyncMock(return_value=AsyncMock())
            bot_context.__aexit__ = AsyncMock(return_value=False)

            result = await monitor_offers(settings, run_once=True, summary=summary)

        self.assertIs(result, summary)
        self.assertEqual(summary.analyzed, 5)
        self.assertEqual(summary.published, 1)
        self.assertEqual(summary.updated, 1)
        self.assertEqual(summary.deleted, 1)
        self.assertEqual(summary.ignored, 1)
        self.assertEqual(summary.errors, 1)
        self.assertEqual(
            summary.error_reasons,
            {"AmazonScrapingError: consulta falhou": 1},
        )
        self.assertEqual(process_mock.await_count, 5)
        store_class.return_value.initialize.assert_called_once()

    async def test_monitor_logs_full_telegram_error_details(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=("B086CB6BXW",),
        )
        with (
            patch("app.publisher.Bot") as bot_class,
            patch("app.publisher.SQLiteOfferStore") as store_class,
            patch(
                "app.publisher.process_product",
                new_callable=AsyncMock,
                side_effect=TelegramError("parse entities failed"),
            ),
            self.assertLogs("app.publisher", level="ERROR") as logs,
        ):
            bot = bot_class.return_value
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=False)
            await monitor_offers(settings, run_once=True)

        self.assertIn(
            "Erro do Telegram ao processar B086CB6BXW "
            "(TelegramError: parse entities failed)",
            logs.output[0],
        )
        store_class.return_value.initialize.assert_called_once()

    async def test_monitor_processes_discovered_ids_after_fixed_and_deduplicates(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=("B000000001",),
        )
        order = []

        async def process_identifier(identifier, *args, **kwargs):
            order.append(identifier)
            return ProcessResult.IGNORED

        def discover_after_fixed():
            order.append("discovery")
            return ("B000000001", "B000000002", "B000000002")

        summary = ExecutionSummary()
        with (
            patch("app.publisher.Bot") as bot_class,
            patch("app.publisher.SQLiteOfferStore") as store_class,
            patch(
                "app.publisher.process_product",
                new_callable=AsyncMock,
                side_effect=process_identifier,
            ) as process_mock,
        ):
            bot_context = bot_class.return_value
            bot_context.__aenter__ = AsyncMock(return_value=AsyncMock())
            bot_context.__aexit__ = AsyncMock(return_value=False)

            await monitor_offers(
                settings,
                run_once=True,
                summary=summary,
                after_fixed_products=discover_after_fixed,
            )

        self.assertEqual(order, ["B000000001", "discovery", "B000000002"])
        self.assertEqual(process_mock.await_count, 2)
        self.assertEqual(summary.analyzed, 2)
        self.assertEqual(summary.ignored, 2)
        store_class.return_value.initialize.assert_called_once()

    async def test_main_logs_summary_when_once_finishes(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
        )
        summary = ExecutionSummary(
            analyzed=3,
            with_image=1,
            published=1,
            updated=1,
            deleted=1,
            ignored=1,
            errors=1,
        )

        with (
            patch("sys.argv", ["app.main", "--once"]),
            patch("app.main.Settings.from_env", return_value=settings),
            patch("app.main.ExecutionSummary", return_value=summary),
            patch(
                "app.main.monitor_offers",
                new_callable=AsyncMock,
            ) as monitor_offers_mock,
            patch(
                "app.main.asyncio.run",
                side_effect=lambda coroutine: coroutine.close(),
            ),
            patch("app.main.close_amazon_session") as close_session_mock,
            self.assertLogs("app.main", level="INFO") as logs,
        ):
            main()

        monitor_offers_mock.assert_called_once_with(
            settings,
            run_once=True,
            summary=summary,
        )
        close_session_mock.assert_called_once()
        self.assertIn(
            "Resumo da execução | Analisados: 3 | Com imagem: 1 | Publicados: 1 | "
            "Atualizados: 1 | Excluídos: 1 | Ignorados/Já enviados: 1 | Erros: 1",
            logs.output[-1],
        )

    async def test_main_exits_successfully_after_amazon_circuit_breaker(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            telegram_admin_chat_id="12345",
        )
        summary = ExecutionSummary()
        run_count = 0

        def run_and_raise_for_monitor(coroutine):
            nonlocal run_count
            run_count += 1
            coroutine.close()
            if run_count == 1:
                summary.analyzed = 3
                summary.errors = 3
                raise AmazonAccessBlocked("3 bloqueios consecutivos")

        with (
            patch("sys.argv", ["app.main", "--once"]),
            patch("app.main.Settings.from_env", return_value=settings),
            patch("app.main.ExecutionSummary", return_value=summary),
            patch("app.main.monitor_offers", new_callable=AsyncMock),
            patch(
                "app.main.asyncio.run",
                side_effect=run_and_raise_for_monitor,
            ),
            patch(
                "app.main.send_health_alert_if_needed",
                new_callable=AsyncMock,
            ) as health_alert_mock,
            patch("app.main.close_amazon_session"),
            self.assertLogs("app.main", level="INFO") as logs,
        ):
            self.assertIsNone(main())

        self.assertTrue(
            any("bloqueio temporário de IP" in line for line in logs.output)
        )
        self.assertTrue(
            any("Resumo da execução | Analisados: 3" in line for line in logs.output)
        )
        health_alert_mock.assert_called_once_with(
            summary,
            "token",
            "12345",
            fatal=False,
        )

    async def test_main_exits_with_error_for_unexpected_monitor_exception(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
        )

        def run_and_raise(coroutine):
            coroutine.close()
            raise RuntimeError("falha inesperada")

        with (
            patch("sys.argv", ["app.main", "--once"]),
            patch("app.main.Settings.from_env", return_value=settings),
            patch("app.main.monitor_offers", new_callable=AsyncMock),
            patch("app.main.asyncio.run", side_effect=run_and_raise),
            patch("app.main.close_amazon_session"),
            self.assertLogs("app.main", level="INFO"),
        ):
            with self.assertRaises(SystemExit) as exit_error:
                main()

        self.assertEqual(exit_error.exception.code, 1)

    async def test_main_includes_discovered_products_when_enabled(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            product_identifiers=("B000000001",),
            enable_auto_discovery=True,
        )

        with (
            patch("sys.argv", ["app.main", "--once"]),
            patch("app.main.Settings.from_env", return_value=settings),
            patch("app.main.ExecutionSummary", return_value=ExecutionSummary()),
            patch(
                "app.main.discover_products",
                return_value=(
                    "B000000001",
                    "B000000002",
                    "B000000002",
                ),
            ) as discover_mock,
            patch("app.main.monitor_offers", new_callable=AsyncMock) as monitor_mock,
            patch(
                "app.main.asyncio.run",
                side_effect=lambda coroutine: coroutine.close(),
            ),
        ):
            main()
            discover_mock.assert_not_called()
            after_fixed_products = monitor_mock.call_args.kwargs[
                "after_fixed_products"
            ]
            discovered = after_fixed_products()

        monitor_mock.assert_called_once_with(
            settings,
            run_once=True,
            summary=ANY,
            after_fixed_products=ANY,
        )
        self.assertEqual(discovered, ("B000000002",))
        discover_mock.assert_called_once_with(
            ("B000000001",),
            max_items=18,
            max_items_per_category=3,
            min_price=Decimal("30.0"),
            max_price=Decimal("200.0"),
            min_rating=Decimal("4.3"),
            min_reviews=50,
        )

    async def test_main_continues_with_fixed_products_when_discovery_fails(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            product_identifiers=("B000000001",),
            enable_auto_discovery=True,
        )

        with (
            patch("sys.argv", ["app.main", "--once"]),
            patch("app.main.Settings.from_env", return_value=settings),
            patch("app.main.ExecutionSummary", return_value=ExecutionSummary()),
            patch(
                "app.main.discover_products",
                side_effect=AmazonScrapingError("blocked"),
            ) as discover_mock,
            patch("app.main.monitor_offers", new_callable=AsyncMock) as monitor_mock,
            patch(
                "app.main.asyncio.run",
                side_effect=lambda coroutine: coroutine.close(),
            ),
            self.assertLogs("app.main", level="WARNING") as logs,
        ):
            main()
            after_fixed_products = monitor_mock.call_args.kwargs[
                "after_fixed_products"
            ]
            self.assertEqual(after_fixed_products(), ())

        self.assertTrue(any("mantendo os resultados" in line for line in logs.output))
        discover_mock.assert_called_once_with(
            ("B000000001",),
            max_items=18,
            max_items_per_category=3,
            min_price=Decimal("30.0"),
            max_price=Decimal("200.0"),
            min_rating=Decimal("4.3"),
            min_reviews=50,
        )
        self.assertEqual(monitor_mock.call_args.args[0], settings)

    async def test_health_alert_is_sent_when_error_threshold_is_reached(self):
        summary = ExecutionSummary(
            analyzed=2,
            with_image=4,
            published=2,
            updated=1,
            deleted=1,
            ignored=3,
            errors=3,
            error_reasons={"HTTP 503": 2, "Timeout": 1},
        )
        with patch("app.publisher.Bot") as bot_class:
            bot = bot_class.return_value
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=False)
            bot.send_message = AsyncMock()

            await send_health_alert_if_needed(summary, "token", "123456")

        bot.send_message.assert_awaited_once()
        args = bot.send_message.await_args.kwargs
        self.assertEqual(args["chat_id"], "123456")
        self.assertEqual(args["parse_mode"], "HTML")
        for expected in (
            "Analisados: 2",
            "Com imagem: 4",
            "Publicados: 2",
            "Atualizados: 1",
            "Excluídos: 1",
            "Ignorados: 3",
            "Erros: 3",
            "Principais erros: HTTP 503 (2), Timeout (1)",
        ):
            self.assertIn(expected, args["text"])

    async def test_health_alert_ignores_single_error_in_small_sample(self):
        summary = ExecutionSummary(analyzed=1, errors=1)

        with patch("app.publisher.Bot") as bot_class:
            await send_health_alert_if_needed(summary, "token", "123456")

        bot_class.assert_not_called()

    async def test_health_alert_uses_error_rate_for_sufficient_sample(self):
        summary = ExecutionSummary(analyzed=5, errors=2)

        with patch("app.publisher.Bot") as bot_class:
            bot = bot_class.return_value
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=False)
            bot.send_message = AsyncMock()

            await send_health_alert_if_needed(summary, "token", "123456")

        bot.send_message.assert_awaited_once()

    async def test_health_alert_is_not_sent_when_execution_is_healthy(self):
        summary = ExecutionSummary(analyzed=10, errors=1)

        with patch("app.publisher.Bot") as bot_class:
            await send_health_alert_if_needed(summary, "token", "123456")

        bot_class.assert_not_called()

    async def test_health_alert_delivery_failure_does_not_propagate(self):
        summary = ExecutionSummary(analyzed=3, errors=3)
        with (
            patch("app.publisher.Bot") as bot_class,
            self.assertLogs("app.publisher", level="WARNING"),
        ):
            bot = bot_class.return_value
            bot.__aenter__ = AsyncMock(return_value=bot)
            bot.__aexit__ = AsyncMock(return_value=False)
            bot.send_message = AsyncMock(side_effect=RuntimeError("delivery failed"))

            await send_health_alert_if_needed(summary, "token", "123456")

    async def test_does_not_publish_discount_at_threshold(self):
        product = make_product(current_price=Decimal("85"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product("B000000001", bot, store, settings)

            self.assertFalse(store.has_been_sent(product.asin))

        self.assertIs(result, ProcessResult.IGNORED)
        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()

    async def test_updates_existing_offer_when_price_changes(self):
        product = make_product(current_price=Decimal("75"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            store.record_price(product.asin, 80.0)
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertEqual(store.get_offer(product.asin).price, 75.0)

        self.assertIs(result, ProcessResult.UPDATED)
        bot.edit_message_text.assert_awaited_once()
        edit_args = bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit_args["message_id"], 42)
        self.assertIn("Por: R$ 75,00", edit_args["text"])
        self.assertIn("🚨 <b>MENOR PREÇO REGISTRADO</b>", edit_args["text"])
        self.assertEqual(edit_args["parse_mode"], "HTML")
        self.assertIsNotNone(edit_args["reply_markup"])
        bot.send_message.assert_not_awaited()

    async def test_republishes_offer_when_original_message_is_missing(self):
        product = make_product(
            image_url="https://images.example.test/product.jpg",
            current_price=Decimal("75"),
        )
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()
        bot.edit_message_caption.side_effect = BadRequest(
            "Message to edit not found"
        )
        bot.send_photo.return_value = SimpleNamespace(message_id=204)

        with (
            TemporaryDirectory() as directory,
            self.assertLogs("app.publisher", level="WARNING") as logs,
        ):
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=True,
            )
            store.record_price(product.asin, 80.0)
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            saved_offer = store.get_offer(product.asin)

        self.assertIs(result, ProcessResult.UPDATED)
        bot.edit_message_caption.assert_awaited_once()
        bot.send_photo.assert_awaited_once()
        self.assertEqual(bot.send_photo.await_args.kwargs["parse_mode"], "HTML")
        self.assertEqual(saved_offer.message_id, 204)
        self.assertEqual(saved_offer.price, 75.0)
        self.assertTrue(saved_offer.is_photo)
        self.assertIn(product.asin, logs.output[0])
        self.assertIn("republicada como nova mensagem", logs.output[0])

    async def test_updates_photo_caption_and_ignores_unchanged_message_error(self):
        product = make_product(
            image_url="https://images.example.test/product.jpg",
            current_price=Decimal("75"),
        )
        bot = self.make_bot()
        bot.edit_message_caption.side_effect = [
            RetryAfter(1),
            BadRequest("Message is not modified"),
        ]
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=(product.asin,),
        )
        summary = ExecutionSummary()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=True,
            )
            with (
                patch("app.publisher.Bot") as bot_class,
                patch("app.publisher.SQLiteOfferStore", return_value=store),
                patch("app.publisher.fetch_product", return_value=product),
                self.assertLogs("app.publisher", level="INFO") as logs,
            ):
                bot_context = bot_class.return_value
                bot_context.__aenter__ = AsyncMock(return_value=bot)
                bot_context.__aexit__ = AsyncMock(return_value=False)
                await monitor_offers(
                    settings,
                    run_once=True,
                    summary=summary,
                )
            saved_price = store.get_offer(product.asin).price

        self.assertEqual(bot.edit_message_caption.await_count, 2)
        edit_args = bot.edit_message_caption.await_args.kwargs
        self.assertEqual(edit_args["message_id"], 42)
        self.assertIn("Por: R$ 75,00", edit_args["caption"])
        self.assertEqual(edit_args["parse_mode"], "HTML")
        self.assertIsNotNone(edit_args["reply_markup"])
        self.assertEqual(summary.errors, 0)
        self.assertEqual(summary.ignored, 1)
        self.assertEqual(saved_price, 80.0)
        self.assertTrue(any("já contém os dados atuais" in line for line in logs.output))
        self.assertEqual(
            self.sleep_mock.await_args_list,
            [call(2), call(1)],
        )

    async def test_deletes_existing_offer_when_product_is_out_of_stock(self):
        product = make_product(current_price=None, in_stock=False)
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=True,
            )
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(result, ProcessResult.DELETED)
        bot.delete_message.assert_awaited_once_with(
            chat_id="@canal",
            message_id=42,
        )

    async def test_notifies_admin_when_published_offer_goes_out_of_stock(self):
        product = make_product(
            current_price=None,
            in_stock=False,
            title="Livro <Guia & truques>",
        )
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=True,
            )
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(result, ProcessResult.DELETED)
        bot.delete_message.assert_awaited_once_with(
            chat_id="@canal",
            message_id=42,
        )
        bot.send_message.assert_awaited_once()
        notification = bot.send_message.await_args.kwargs
        self.assertEqual(notification["chat_id"], "123456")
        self.assertEqual(notification["parse_mode"], "HTML")
        self.assertIn("🔴 <b>OFERTA ENCERRADA — CLUBE DO MAGO</b>", notification["text"])
        self.assertIn("<b>Livro &lt;Guia &amp; truques&gt;</b>", notification["text"])
        self.assertIn("ASIN: <code>B000000001</code>", notification["text"])
        self.assertIn("Motivo: Produto sem estoque", notification["text"])
        self.assertIn("Último preço publicado: R$ 80,00", notification["text"])
        self.assertIn("Preço atual consultado: Indisponível", notification["text"])
        self.assertIn(
            "https://www.amazon.com.br/dp/B000000001",
            notification["text"],
        )

    async def test_deletes_existing_offer_when_discount_falls_below_minimum(self):
        product = make_product(current_price=Decimal("85"))
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with patch("app.publisher.fetch_product", return_value=product):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(result, ProcessResult.DELETED)
        bot.delete_message.assert_awaited_once()

    async def test_notifies_admin_with_price_comparison_when_offer_stops_qualifying(self):
        cases = (
            (Decimal("85"), Decimal("100"), "Desconto abaixo do mínimo"),
            (
                Decimal("110"),
                Decimal("100"),
                "Preço atual não é menor que o original",
            ),
            (Decimal("80"), None, "Preço original indisponível"),
        )
        for current_price, original_price, reason in cases:
            with self.subTest(reason=reason):
                product = make_product(
                    current_price=current_price,
                    original_price=original_price,
                )
                settings = Settings(
                    telegram_bot_token="token",
                    telegram_channel_id="@canal",
                    telegram_admin_chat_id="123456",
                )
                bot = self.make_bot()

                with TemporaryDirectory() as directory:
                    store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
                    store.initialize()
                    store.record_sent(
                        product.asin,
                        message_id=42,
                        price=Decimal("80"),
                        is_photo=False,
                    )
                    with patch("app.publisher.fetch_product", return_value=product):
                        result = await process_product(
                            product.asin,
                            bot,
                            store,
                            settings,
                        )

                    self.assertIsNone(store.get_offer(product.asin))

                self.assertIs(result, ProcessResult.DELETED)
                bot.delete_message.assert_awaited_once_with(
                    chat_id="@canal",
                    message_id=42,
                )
                bot.send_message.assert_awaited_once()
                notification = bot.send_message.await_args.kwargs
                self.assertEqual(notification["chat_id"], "123456")
                self.assertIn(f"Motivo: {reason}", notification["text"])
                self.assertIn("Último preço publicado: R$ 80,00", notification["text"])
                expected_current_price = (
                    "Indisponível"
                    if current_price is None
                    else f"R$ {current_price:.2f}".replace(".", ",")
                )
                self.assertIn(
                    f"Preço atual consultado: {expected_current_price}",
                    notification["text"],
                )

    async def test_does_not_notify_admin_for_unpublished_or_unfetched_products(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()
        product = make_product(current_price=None, in_stock=False)
        discarded_product = make_product(current_price=Decimal("85"))

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            with patch(
                "app.publisher.fetch_product",
                side_effect=(product, discarded_product),
            ):
                stock_result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )
                discarded_result = await process_product(
                    discarded_product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(stock_result, ProcessResult.IGNORED)
        self.assertIs(discarded_result, ProcessResult.IGNORED)
        bot.delete_message.assert_not_awaited()
        bot.send_message.assert_not_awaited()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with patch(
                "app.publisher.fetch_product",
                side_effect=AmazonScrapingError("HTTP 503 - indisponível"),
            ):
                with self.assertRaises(AmazonScrapingError):
                    await process_product(
                        product.asin,
                        bot,
                        store,
                        settings,
                    )

            self.assertIsNotNone(store.get_offer(product.asin))

        bot.delete_message.assert_not_awaited()
        bot.send_message.assert_not_awaited()

    async def test_missing_admin_chat_still_deletes_and_cleans_up_offer(self):
        product = make_product(current_price=None, in_stock=False)
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
        )
        bot = self.make_bot()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with (
                patch("app.publisher.fetch_product", return_value=product),
                self.assertLogs("app.publisher", level="DEBUG") as logs,
            ):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(result, ProcessResult.DELETED)
        bot.delete_message.assert_awaited_once()
        bot.send_message.assert_not_awaited()
        self.assertTrue(
            any("TELEGRAM_ADMIN_CHAT_ID não configurado" in line for line in logs.output)
        )

    async def test_admin_notification_failure_does_not_keep_offer_or_count_error(self):
        product = make_product(current_price=None, in_stock=False)
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()
        bot.send_message.side_effect = TelegramError("private delivery failed")
        summary = ExecutionSummary()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with (
                patch("app.publisher.fetch_product", return_value=product),
                self.assertLogs("app.publisher", level="WARNING") as logs,
            ):
                result = await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                    summary=summary,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertIs(result, ProcessResult.DELETED)
        self.assertEqual(summary.errors, 0)
        self.assertTrue(
            any(
                "TelegramError: private delivery failed" in line
                for line in logs.output
            )
        )

    async def test_ended_offer_notification_falls_back_to_plain_text_on_bad_request(self):
        product = make_product(current_price=None, in_stock=False)
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            telegram_admin_chat_id="123456",
        )
        bot = self.make_bot()
        bot.send_message.side_effect = [BadRequest("Can't parse entities"), None]

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with (
                patch("app.publisher.fetch_product", return_value=product),
                self.assertLogs("app.publisher", level="WARNING") as logs,
            ):
                await process_product(
                    product.asin,
                    bot,
                    store,
                    settings,
                )

            self.assertIsNone(store.get_offer(product.asin))

        self.assertEqual(bot.send_message.await_count, 2)
        html_notification, plain_notification = [
            call.kwargs for call in bot.send_message.await_args_list
        ]
        self.assertEqual(html_notification["parse_mode"], "HTML")
        self.assertIsNone(plain_notification["parse_mode"])
        self.assertNotIn("<b>", plain_notification["text"])
        self.assertTrue(any("tentando texto puro" in line for line in logs.output))

    async def test_ignores_bad_request_when_deleting_missing_message(self):
        product = make_product(in_stock=False, current_price=None)
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=(product.asin,),
        )
        bot = self.make_bot()
        bot.delete_message.side_effect = BadRequest("Message to delete not found")
        summary = ExecutionSummary()

        with TemporaryDirectory() as directory:
            store = SQLiteOfferStore(Path(directory) / "offers.sqlite3")
            store.initialize()
            store.record_sent(
                product.asin,
                message_id=42,
                price=Decimal("80"),
                is_photo=False,
            )
            with (
                patch("app.publisher.Bot") as bot_class,
                patch("app.publisher.SQLiteOfferStore", return_value=store),
                patch("app.publisher.fetch_product", return_value=product),
                self.assertLogs("app.publisher", level="INFO") as logs,
            ):
                bot_context = bot_class.return_value
                bot_context.__aenter__ = AsyncMock(return_value=bot)
                bot_context.__aexit__ = AsyncMock(return_value=False)
                await monitor_offers(settings, run_once=True, summary=summary)

            self.assertIsNone(store.get_offer(product.asin))

        self.assertEqual(summary.errors, 0)
        self.assertEqual(summary.deleted, 1)
        self.assertTrue(
            any("removida manualmente ou expirou" in line for line in logs.output)
        )

    async def test_monitor_continues_after_one_or_two_blocks_then_success(self):
        for block_count in (1, 2):
            with self.subTest(block_count=block_count):
                settings = Settings(
                    telegram_bot_token="token",
                    telegram_channel_id="@canal",
                    amazon_associate_tag="exemplo-20",
                    product_identifiers=tuple(
                        f"asin-{index}" for index in range(block_count + 1)
                    ),
                )
                summary = ExecutionSummary()
                side_effects = [
                    AmazonAccessBlocked("HTTP 403")
                    for _ in range(block_count)
                ]
                side_effects.append(ProcessResult.IGNORED)
                with (
                    patch("app.publisher.Bot") as bot_class,
                    patch("app.publisher.SQLiteOfferStore") as store_class,
                    patch(
                        "app.publisher.process_product",
                        new_callable=AsyncMock,
                        side_effect=side_effects,
                    ) as process_mock,
                ):
                    bot_context = bot_class.return_value
                    bot_context.__aenter__ = AsyncMock(return_value=AsyncMock())
                    bot_context.__aexit__ = AsyncMock(return_value=False)

                    await monitor_offers(settings, run_once=True, summary=summary)

                self.assertEqual(process_mock.await_count, block_count + 1)
                self.assertEqual(summary.errors, block_count)
                self.assertEqual(summary.ignored, 1)
                store_class.return_value.initialize.assert_called_once()

    async def test_successful_product_resets_consecutive_block_count(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=tuple(f"asin-{index}" for index in range(6)),
        )
        summary = ExecutionSummary()
        with (
            patch("app.publisher.Bot") as bot_class,
            patch("app.publisher.SQLiteOfferStore") as store_class,
            patch(
                "app.publisher.process_product",
                new_callable=AsyncMock,
                side_effect=[
                    AmazonAccessBlocked("HTTP 403"),
                    AmazonAccessBlocked("HTTP 403"),
                    ProcessResult.IGNORED,
                    AmazonAccessBlocked("HTTP 403"),
                    AmazonAccessBlocked("HTTP 403"),
                    ProcessResult.IGNORED,
                ],
            ) as process_mock,
        ):
            bot_context = bot_class.return_value
            bot_context.__aenter__ = AsyncMock(return_value=AsyncMock())
            bot_context.__aexit__ = AsyncMock(return_value=False)

            await monitor_offers(settings, run_once=True, summary=summary)

        self.assertEqual(process_mock.await_count, 6)
        self.assertEqual(summary.errors, 4)
        self.assertEqual(summary.ignored, 2)
        store_class.return_value.initialize.assert_called_once()

    async def test_monitor_stops_after_three_consecutive_amazon_blocks(self):
        settings = Settings(
            telegram_bot_token="token",
            telegram_channel_id="@canal",
            amazon_associate_tag="exemplo-20",
            product_identifiers=tuple(f"asin-{index}" for index in range(3)),
        )
        summary = ExecutionSummary()
        discover_after_fixed = Mock(return_value=("B000000004",))
        with (
            patch("app.publisher.Bot") as bot_class,
            patch("app.publisher.SQLiteOfferStore") as store_class,
            patch(
                "app.publisher.process_product",
                new_callable=AsyncMock,
                side_effect=[
                    AmazonAccessBlocked("HTTP 403")
                    for _ in range(3)
                ],
            ) as process_mock,
        ):
            bot_context = bot_class.return_value
            bot_context.__aenter__ = AsyncMock(return_value=AsyncMock())
            bot_context.__aexit__ = AsyncMock(return_value=False)

            with self.assertRaises(AmazonAccessBlocked):
                await monitor_offers(
                    settings,
                    run_once=True,
                    summary=summary,
                    after_fixed_products=discover_after_fixed,
                )

        self.assertEqual(process_mock.await_count, 3)
        self.assertEqual(summary.analyzed, 3)
        self.assertEqual(summary.errors, 3)
        discover_after_fixed.assert_not_called()
        store_class.return_value.initialize.assert_called_once()


class PublisherFormattingTests(unittest.TestCase):
    def test_builds_tagged_amazon_brazil_link(self):
        self.assertEqual(
            build_affiliate_url("b000000001", "afiliado-20"),
            "https://www.amazon.com.br/dp/B000000001?tag=afiliado-20",
        )

    def test_formats_approved_offer(self):
        product = make_product()
        analysis = analyze_discount(product, Decimal("15"))

        message = format_offer_message(product, analysis)

        self.assertIn(
            "🔥 <b>OFERTA NO CLUBE DO MAGO</b>\n\n"
            "📦 <b>Produto de teste</b>",
            message,
        )
        self.assertIn("❌ De: <s>R$ 100,00</s>", message)
        self.assertIn("✅ <b>Por: R$ 80,00</b>", message)
        self.assertIn("📉 <b>20% OFF</b> (Economize R$ 20,00)", message)
        self.assertTrue(
            message.endswith(
                "⚠️ Preço e estoque sujeitos a alteração a qualquer momento pela Amazon."
            )
        )

    def test_lowest_price_badge_is_optional(self):
        product = make_product()
        analysis = analyze_discount(product, Decimal("15"))

        message_without_badge = format_offer_message(product, analysis)
        message_with_badge = format_offer_message(
            product,
            analysis,
            is_lowest_price=True,
        )

        self.assertNotIn("🚨 <b>MENOR PREÇO REGISTRADO</b>", message_without_badge)
        self.assertTrue(
            message_with_badge.startswith(
                "🚨 <b>MENOR PREÇO REGISTRADO</b>\n\n"
                "🔥 <b>OFERTA NO CLUBE DO MAGO</b>"
            )
        )

    def test_rounds_discount_to_an_integer_and_keeps_brazilian_prices(self):
        product = make_product(current_price=Decimal("74.50"))
        analysis = analyze_discount(product, Decimal("15"))

        message = format_offer_message(product, analysis)

        self.assertIn("<b>26% OFF</b>", message)
        self.assertIn("<s>R$ 100,00</s>", message)
        self.assertIn("<b>Por: R$ 74,50</b>", message)

    def test_escapes_dynamic_fields_for_html_parse_mode(self):
        product = Product(
            asin="B000000001",
            title="Produto <especial> & único",
            original_price=Decimal("100"),
            current_price=Decimal("80"),
            image_url=None,
            source_url="https://www.amazon.com.br/dp/B000000001",
        )
        analysis = analyze_discount(product, Decimal("15"))

        message = format_offer_message(product, analysis)

        self.assertIn(
            "📦 <b>Produto &lt;especial&gt; &amp; único</b>",
            message,
        )
        self.assertNotIn("https://", message)

    def test_truncates_long_titles_and_formats_large_savings_in_brl(self):
        product = Product(
            asin="B000000001",
            title="Produto" * 20,
            original_price=Decimal("2000"),
            current_price=Decimal("765.50"),
            image_url=None,
            source_url="https://www.amazon.com.br/dp/B000000001",
        )
        analysis = analyze_discount(product, Decimal("15"))

        message = format_offer_message(product, analysis)

        self.assertIn(f"📦 <b>{'Produto' * 16}Produ...</b>", message)
        self.assertIn("❌ De: <s>R$ 2.000,00</s>", message)
        self.assertIn("✅ <b>Por: R$ 765,50</b>", message)
        self.assertIn("(Economize R$ 1.234,50)", message)


if __name__ == "__main__":
    unittest.main()
