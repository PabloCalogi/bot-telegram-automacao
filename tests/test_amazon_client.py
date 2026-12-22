import unittest
from unittest.mock import MagicMock, call, patch

from bs4 import BeautifulSoup
from curl_cffi import requests

from app.publisher import ExecutionSummary
from app.amazon.client import (
    AmazonAccessBlocked,
    AmazonClient,
    AmazonProductParseError,
    AmazonScrapingError,
    _get_image_url,
    close_amazon_session,
    fetch_product,
)


PRODUCT_HTML = """
<html>
  <span id="productTitle"> Produto de teste </span>
  <div id="corePriceDisplay_desktop_feature_div">
    <span class="priceToPay"><span class="a-offscreen">R$ 89,90</span></span>
    <span class="basisPrice"><span class="a-offscreen">R$ 119,90</span></span>
  </div>
  <span id="landingImage" src="/images/product.jpg">Imagem do produto</span>
</html>
"""


def make_response(status_code: int, html: str = "") -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.url = "https://www.amazon.com.br/dp/B000000001"
    response._text = html
    return response


def extract_image_url(html: str) -> str | None:
    return _get_image_url(
        BeautifulSoup(html, "html.parser"),
        "https://www.amazon.com.br/dp/B000000001",
        html,
    )


class AmazonClientTests(unittest.TestCase):
    def setUp(self):
        close_amazon_session()
        self.session_patcher = patch("app.amazon.client.requests.Session")
        self.session_class = self.session_patcher.start()
        self.session = self.session_class.return_value
        self.warmup_patcher = patch("app.amazon.client.AmazonClient._warmup_session")
        self.warmup_patcher.start()
        self.delay_patcher = patch(
            "app.amazon.client.REQUEST_DELAY_RANGE_SECONDS",
            (0, 0),
        )
        self.delay_patcher.start()
        self.addCleanup(self.session_patcher.stop)
        self.addCleanup(self.warmup_patcher.stop)
        self.addCleanup(self.delay_patcher.stop)
        self.addCleanup(close_amazon_session)

    def test_warms_up_once_per_session_before_product_requests(self):
        self.warmup_patcher.stop()
        self.session.get.side_effect = [
            make_response(200),
            make_response(200, PRODUCT_HTML),
            make_response(200, PRODUCT_HTML),
        ]
        client = AmazonClient()

        client.fetch_product("B000000001")
        client.fetch_product("B000000001")

        self.assertEqual(self.session.get.call_count, 3)
        warmup = self.session.get.call_args_list[0]
        self.assertEqual(warmup.args[0], "https://www.amazon.com.br/")
        self.assertEqual(warmup.kwargs["impersonate"], "chrome152")
        self.assertEqual(warmup.kwargs["timeout"], 5)
        self.assertTrue(warmup.kwargs["allow_redirects"])

    def test_warmup_network_failure_is_ignored_for_the_session(self):
        self.warmup_patcher.stop()
        self.session.get.side_effect = [
            requests.exceptions.RequestException("warmup network failure"),
            make_response(200, PRODUCT_HTML),
            make_response(200, PRODUCT_HTML),
        ]
        client = AmazonClient()

        with self.assertLogs("app.amazon.client", level="DEBUG"):
            client.fetch_product("B000000001")
            client.fetch_product("B000000001")

        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(
            self.session.get.call_args_list[0].args[0],
            "https://www.amazon.com.br/",
        )

    def test_recreates_session_and_jitters_after_503_and_captcha(self):
        self.warmup_patcher.stop()
        for blocked_response in (
            make_response(503),
            make_response(200, '<html>validateCaptcha</html>'),
        ):
            with self.subTest(status_code=blocked_response.status_code):
                close_amazon_session()
                first_session = MagicMock()
                second_session = MagicMock()
                self.session_class.side_effect = (first_session, second_session)
                first_session.get.side_effect = [
                    make_response(200),
                    blocked_response,
                ]
                second_session.get.side_effect = [
                    make_response(200),
                    make_response(200, PRODUCT_HTML),
                ]
                with (
                    patch(
                        "app.amazon.client.REQUEST_DELAY_RANGE_SECONDS",
                        (1.5, 3.5),
                    ),
                    patch("app.amazon.client.random.uniform", return_value=2.5) as jitter,
                    patch("app.amazon.client.time.sleep") as sleep,
                ):
                    product = AmazonClient().fetch_product("B000000001")

                self.assertEqual(product.title, "Produto de teste")
                first_session.close.assert_called_once()
                self.assertEqual(first_session.get.call_count, 2)
                self.assertEqual(second_session.get.call_count, 2)
                self.assertEqual(
                    second_session.get.call_args_list[0].kwargs["impersonate"],
                    "chrome151",
                )
                jitter.assert_called_once_with(1.5, 3.5)
                sleep.assert_called_once_with(2.5)
                self.session_class.side_effect = None

    def test_http_200_captcha_and_parse_errors_are_distinguished(self):
        summary = ExecutionSummary()

        self.session.get.return_value = make_response(
            200,
            '<html>api-services-support@amazon.com</html>',
        )
        with self.assertLogs("app.amazon.client", level="WARNING") as captcha_logs:
            with self.assertRaisesRegex(
                AmazonAccessBlocked,
                "HTTP 200 - CAPTCHA",
            ) as captcha_error:
                AmazonClient().fetch_product("B000000001")
        summary.record_error(captcha_error.exception)
        self.assertTrue(any("HTTP 200 - CAPTCHA" in line for line in captcha_logs.output))

        close_amazon_session()
        self.session.get.return_value = make_response(
            200,
            '<span id="productTitle">Produto sem preço</span>',
        )
        with self.assertLogs("app.amazon.client", level="ERROR") as parse_logs:
            with self.assertRaisesRegex(
                AmazonProductParseError,
                "HTTP 200 - Parse",
            ) as parse_error:
                AmazonClient().fetch_product("B000000001")
        summary.record_error(parse_error.exception)
        self.assertTrue(any("HTTP 200 - Parse" in line for line in parse_logs.output))
        self.assertEqual(
            summary.error_reasons,
            {"HTTP 200 - CAPTCHA": 1, "HTTP 200 - Parse": 1},
        )

    def test_fetch_product_extracts_fields_with_chrome_impersonation(self):
        self.session.get.return_value = make_response(200, PRODUCT_HTML)

        product = fetch_product("B000000001")

        self.assertEqual(product.asin, "B000000001")
        self.assertEqual(product.title, "Produto de teste")
        self.assertEqual(str(product.current_price), "89.90")
        self.assertEqual(str(product.original_price), "119.90")
        self.assertEqual(
            product.image_url,
            "https://www.amazon.com.br/images/product.jpg",
        )
        self.assertEqual(product.source_url, "https://www.amazon.com.br/dp/B000000001")
        self.session_class.assert_called_once_with(
            headers={
                "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"
            }
        )
        self.assertEqual(
            self.session.get.call_args.kwargs["impersonate"],
            "chrome152",
        )
        self.assertFalse(self.session.get.call_args.kwargs["allow_redirects"])

    def test_reuses_and_closes_session_with_configured_request_delay(self):
        self.session.get.side_effect = [
            make_response(200, PRODUCT_HTML),
            make_response(200, PRODUCT_HTML),
        ]
        with (
            patch(
                "app.amazon.client.REQUEST_DELAY_RANGE_SECONDS",
                (2.0, 2.0),
            ),
            patch(
                "app.amazon.client.time.monotonic",
                side_effect=(10.0, 11.0),
            ),
            patch("app.amazon.client.random.uniform", return_value=2.0),
            patch("app.amazon.client.time.sleep") as sleep,
        ):
            fetch_product("B000000001")
            fetch_product("B000000001")

        self.session_class.assert_called_once_with(
            headers={
                "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"
            }
        )
        self.assertEqual(self.session.get.call_count, 2)
        sleep.assert_called_once_with(1.0)

        close_amazon_session()

        self.session.close.assert_called_once()

    def test_extracts_asin_from_input_url_when_response_url_omits_it(self):
        response = make_response(200, PRODUCT_HTML)
        response.url = "https://www.amazon.com.br/"
        self.session.get.return_value = response

        product = fetch_product(
            "https://www.amazon.com.br/gp/product/B000000001"
        )

        self.assertEqual(product.asin, "B000000001")

    def test_fetch_product_stops_on_forbidden_or_unavailable(self):
        with (
            patch("app.amazon.client.time.sleep"),
            patch("app.amazon.client.random.uniform", return_value=2.5),
        ):
            for status_code in (403, 503):
                with self.subTest(status_code=status_code):
                    self.session.get.reset_mock()
                    self.session.get.side_effect = [
                        make_response(status_code)
                        for _ in range(3)
                    ]
                    with self.assertLogs("app.amazon.client", level="ERROR") as logs:
                        with self.assertRaises(AmazonAccessBlocked):
                            fetch_product("B000000001")
                    self.assertIn(f"HTTP {status_code}", logs.output[0])
                    self.assertEqual(self.session.get.call_count, 3)
                    self.assertEqual(
                        [
                            request.kwargs["impersonate"]
                            for request in self.session.get.call_args_list
                        ],
                        ["chrome152", "chrome151", "safari270"],
                    )

    def test_missing_current_price_raises_parse_error(self):
        self.session.get.return_value = make_response(
            200,
            '<span id="productTitle">Produto</span>',
        )

        with self.assertRaisesRegex(AmazonProductParseError, "preço atual"):
            fetch_product("https://www.amazon.com.br/dp/B000000001")

    def test_extracts_book_price_from_whole_and_fraction_when_offscreen_is_empty(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Livro</span>
            <div id="corePriceDisplay_desktop_feature_div">
              <span class="priceToPay">
                <span class="a-offscreen"></span>
                <span class="a-price">
                  <span class="a-price-whole">1.299,</span>
                  <span class="a-price-fraction">90</span>
                </span>
              </span>
            </div>
            """,
        )

        product = fetch_product("B000000001")

        self.assertEqual(str(product.current_price), "1299.90")

    def test_extracts_book_prices_from_legacy_and_format_selectors(self):
        for selector, markup in (
            ("price", '<span id="price">R$ 49,90</span>'),
            ("newBuyBoxPrice", '<span id="newBuyBoxPrice">R$ 59,90</span>'),
            (
                "tmm paperback",
                '<div id="tmm-grid-swatch-PAPERBACK" class="selected">'
                '<span class="slot-price">R$ 69,90</span></div>',
            ),
        ):
            with self.subTest(selector=selector):
                self.session.get.return_value = make_response(
                    200,
                    '<span id="productTitle">Mangá</span>'
                    + markup
                    + '<span id="listPrice">R$ 89,90</span>',
                )

                product = fetch_product("B000000001")

                expected_price = {
                    "price": "49.90",
                    "newBuyBoxPrice": "59.90",
                    "tmm paperback": "69.90",
                }[selector]
                self.assertEqual(str(product.current_price), expected_price)
                self.assertEqual(str(product.original_price), "89.90")

    def test_skips_empty_or_invalid_matching_price_elements(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Livro</span>
            <div id="corePriceDisplay_desktop_feature_div">
              <span class="priceToPay">
                <span class="a-offscreen"></span>
                <span class="a-offscreen">valor indisponível</span>
                <span class="a-offscreen">R$ 39,90</span>
              </span>
            </div>
            """,
        )

        product = fetch_product("B000000001")

        self.assertEqual(str(product.current_price), "39.90")

    def test_book_without_buy_box_is_returned_as_out_of_stock(self):
        unavailable_markup = (
            '<div id="unqualifiedBuyBox"></div>',
            '<div id="buybox-see-all-buying-choices"></div>',
            '<div id="buybox">Ver todas as opções de compra</div>',
        )
        for markup in unavailable_markup:
            with self.subTest(markup=markup):
                self.session.get.return_value = make_response(
                    200,
                    '<span id="productTitle">Livro sem oferta</span>' + markup,
                )

                product = fetch_product("B000000001")

                self.assertFalse(product.in_stock)
                self.assertIsNone(product.current_price)

    def test_valid_price_takes_precedence_over_secondary_unavailable_markers(self):
        unavailable_markup = (
            '<div id="outOfStock">Indisponível</div>',
            '<div id="unqualifiedBuyBox">Sem oferta</div>',
            '<div id="buybox-see-all-buying-choices">Ver opções</div>',
            '<div id="outOfStock" class="aok-hidden">Indisponível</div>',
            '<div id="unqualifiedBuyBox" style="display: none">Sem oferta</div>',
            (
                '<div id="buybox-see-all-buying-choices" class="a-hidden">'
                "Ver opções</div>"
            ),
            '<div id="buybox"><a>Ver todas as opções de compra</a></div>',
        )
        for marker in unavailable_markup:
            with self.subTest(marker=marker):
                self.session.get.return_value = make_response(
                    200,
                    '<span id="productTitle">Produto disponível</span>'
                    '<div id="availability">Em estoque</div>'
                    '<span id="priceblock_ourprice">R$ 49,90</span>'
                    + marker,
                )

                product = fetch_product("B000000001")

                self.assertTrue(product.in_stock)
                self.assertEqual(str(product.current_price), "49.90")

    def test_ignores_auxiliary_unavailable_text_outside_main_availability(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Produto disponível</span>
            <div id="availability">Em estoque</div>
            <div id="availability_feature_div">
              Entrega indisponível para este endereço.
            </div>
            <span id="priceblock_ourprice">R$ 49,90</span>
            """,
        )

        product = fetch_product("B000000001")

        self.assertTrue(product.in_stock)
        self.assertEqual(str(product.current_price), "49.90")

    def test_main_availability_reports_out_of_stock_even_with_a_price(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Produto indisponível</span>
            <div id="availability">Não disponível.</div>
            <span id="priceblock_ourprice">R$ 49,90</span>
            """,
        )

        product = fetch_product("B000000001")

        self.assertFalse(product.in_stock)
        self.assertEqual(str(product.current_price), "49.90")

    def test_hidden_absence_blocks_do_not_replace_missing_price_error(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Livro</span>
            <div id="unqualifiedBuyBox" class="aok-hidden"></div>
            <div id="buybox-see-all-buying-choices" style="display: none"></div>
            <div id="desktop_buybox" class="a-hidden">
              No featured offers available
            </div>
            """,
        )

        with self.assertRaisesRegex(AmazonProductParseError, "preço atual"):
            fetch_product("B000000001")

    def test_retries_temporary_curl_ssl_error(self):
        self.session.get.side_effect = [
            requests.exceptions.SSLError("temporary TLS failure"),
            make_response(200, PRODUCT_HTML),
        ]

        with patch("app.amazon.client.time.sleep") as sleep:
            product = fetch_product("B000000001")

        self.assertEqual(product.asin, "B000000001")
        self.assertEqual(self.session.get.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_wraps_request_exception_after_two_retries(self):
        self.session.get.side_effect = requests.exceptions.RequestException(
            "connection failed"
        )

        with (
            patch("app.amazon.client.time.sleep") as sleep,
            self.assertRaisesRegex(AmazonScrapingError, "RequestException"),
        ):
            fetch_product("B000000001")

        self.assertEqual(self.session.get.call_count, 3)
        sleep.assert_has_calls([call(2), call(2)])

    def test_parses_out_of_stock_product_without_a_current_price(self):
        self.session.get.return_value = make_response(
            200,
            """
            <span id="productTitle">Produto sem estoque</span>
            <div id="availability">
              <span>Não sabemos quando este produto estará disponível.</span>
            </div>
            """,
        )

        product = fetch_product("B000000001")

        self.assertFalse(product.in_stock)
        self.assertIsNone(product.current_price)

    def test_retries_captcha_and_missing_title_with_rotating_profiles(self):
        incomplete_pages = (
            '<html><title>validateCaptcha</title></html>',
            '<html><title>Robot Check</title></html>',
            '<html><body>Digite os caracteres que você vê abaixo</body></html>',
            '<html><body>api-services-support@amazon.com</body></html>',
            "<html><body>Resposta sem título de produto</body></html>",
        )
        for incomplete_page in incomplete_pages:
            with self.subTest(incomplete_page=incomplete_page):
                close_amazon_session()
                self.session.get.reset_mock()
                self.session.get.side_effect = [
                    make_response(200, incomplete_page),
                    make_response(200, PRODUCT_HTML),
                ]
                is_title_missing = "Resposta sem título" in incomplete_page
                expected_delay_range = (
                    (2, 5) if is_title_missing else (1.5, 3.5)
                )
                with (
                    patch("app.amazon.client.time.sleep") as sleep,
                    patch(
                        "app.amazon.client.random.uniform",
                        return_value=2.5,
                    ) as jitter,
                    patch(
                        "app.amazon.client.REQUEST_DELAY_RANGE_SECONDS",
                        (0, 0) if is_title_missing else (1.5, 3.5),
                    ),
                ):
                    product = fetch_product("B000000001")

                self.assertEqual(product.title, "Produto de teste")
                self.assertEqual(self.session.get.call_count, 2)
                self.assertEqual(
                    [
                        request.kwargs["impersonate"]
                        for request in self.session.get.call_args_list
                    ],
                    ["chrome152", "chrome151"],
                )
                expected_calls = [call(*expected_delay_range)]
                jitter.assert_has_calls(expected_calls)
                sleep.assert_called_once_with(2.5)

    def test_prefers_profile_that_succeeded_for_the_next_product(self):
        client = AmazonClient()
        self.session.get.side_effect = [
            make_response(200, "<html><body>Resposta sem título</body></html>"),
            make_response(200, "<html><body>Resposta sem título</body></html>"),
            make_response(200, PRODUCT_HTML),
            make_response(200, PRODUCT_HTML),
        ]

        with (
            patch("app.amazon.client.time.sleep"),
            patch("app.amazon.client.random.uniform", return_value=2.5),
            self.assertLogs("app.amazon.client", level="INFO") as logs,
        ):
            client.fetch_product("B000000001")
            client.fetch_product("B000000002")

        self.assertEqual(
            [
                request.kwargs["impersonate"]
                for request in self.session.get.call_args_list
            ],
            ["chrome152", "chrome151", "safari270", "safari270"],
        )
        self.assertTrue(any("perfil chrome152" in message for message in logs.output))
        self.assertTrue(any("perfil chrome151" in message for message in logs.output))
        self.assertTrue(any("perfil safari270" in message for message in logs.output))

    def test_stops_after_two_captcha_retries(self):
        self.session.get.side_effect = [
            make_response(200, '<html><title>captcha challenge</title></html>')
            for _ in range(3)
        ]
        with (
            patch("app.amazon.client.time.sleep") as sleep,
            patch("app.amazon.client.random.uniform", return_value=3),
            self.assertLogs("app.amazon.client", level="WARNING") as logs,
        ):
            with self.assertRaisesRegex(AmazonAccessBlocked, "CAPTCHA"):
                fetch_product("B000000001")

        self.assertIn("HTTP 200 - CAPTCHA", logs.output[0])
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_missing_original_price_and_image_are_reported_as_optional(self):
        html = """
        <span id="productTitle">Produto sem desconto</span>
        <span id="priceblock_ourprice">R$ 49,90</span>
        """
        self.session.get.return_value = make_response(200, html)

        product = fetch_product("B000000001")

        self.assertIsNone(product.original_price)
        self.assertIsNone(product.image_url)

    def test_prefers_landing_image_hires_then_first_dynamic_then_src(self):
        html = """
        <img id="landingImage"
             data-old-hires="https://images.example.test/high.jpg"
             data-a-dynamic-image='{"https://images.example.test/small.jpg":[200,200],
                                   "https://images.example.test/large.jpg":[1200,1200]}'
             src="https://images.example.test/thumbnail.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/high.jpg",
        )

        html = """
        <img id="landingImage"
             data-a-dynamic-image='{"https://images.example.test/small.jpg":[200,200],
                                   "https://images.example.test/large.jpg":[1200,1200]}'
             src="https://images.example.test/thumbnail.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/small.jpg",
        )

    def test_falls_back_to_book_image_dynamic_url_and_ignores_placeholders(self):
        html = """
        <img id="landingImage"
             src="https://images.example.test/transparent-pixel.gif">
        <img id="imgBlkFront"
             data-a-dynamic-image='{"https://images.example.test/book-first.jpg":[200,200],
                                   "https://images.example.test/book-larger.jpg":[1200,1200]}'>
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/book-first.jpg",
        )

    def test_falls_back_to_ebook_image(self):
        html = """
        <img id="ebooksImgBlkFront"
             src="https://images.example.test/ebook.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/ebook.jpg",
        )

    def test_falls_back_to_alternate_main_image_selector(self):
        html = """
        <img id="main-image"
             src="https://images.example.test/alternate.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/alternate.jpg",
        )

    def test_falls_back_to_open_graph_image(self):
        html = """
        <meta property="og:image" content="/images/open-graph.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://www.amazon.com.br/images/open-graph.jpg",
        )

    def test_falls_back_to_hires_or_large_image_data_in_html(self):
        for key in ("hiRes", "large"):
            with self.subTest(key=key):
                html = (
                    f'<script>var image = {{"{key}":'
                    '"https://images.example.test/from-json.jpg"};</script>'
                )
                self.assertEqual(
                    extract_image_url(html),
                    "https://images.example.test/from-json.jpg",
                )

    def test_rejects_non_http_and_transparent_pixel_images(self):
        html = """
        <img id="landingImage"
             data-a-dynamic-image='{"data:image/gif;base64,R0lGODlhAQABAAD/":[1,1]}'
             src="data:image/gif;base64,R0lGODlhAQABAAD/">
        """
        self.assertIsNone(extract_image_url(html))

    def test_ignores_base64_image_and_uses_valid_src(self):
        html = """
        <img id="landingImage"
             data-old-hires="data:image/gif;base64,R0lGODlhAQABAAD/"
             src="https://images.example.test/product.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/product.jpg",
        )

    def test_invalid_dynamic_image_json_falls_back_to_src(self):
        html = """
        <img id="landingImage"
             data-a-dynamic-image="{invalid json"
             src="https://images.example.test/product.jpg">
        """
        self.assertEqual(
            extract_image_url(html),
            "https://images.example.test/product.jpg",
        )

    def test_rejects_urls_outside_amazon_brazil_before_request(self):
        with self.assertRaises(AmazonScrapingError):
            fetch_product("https://amazon.com/dp/B000000001")
        self.session_class.assert_not_called()


if __name__ == "__main__":
    unittest.main()
