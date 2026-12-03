import unittest
from unittest.mock import call, patch

from bs4 import BeautifulSoup
from curl_cffi import requests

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
        self.delay_patcher = patch(
            "app.amazon.client.REQUEST_DELAY_RANGE_SECONDS",
            (0, 0),
        )
        self.delay_patcher.start()
        self.addCleanup(self.session_patcher.stop)
        self.addCleanup(self.delay_patcher.stop)
        self.addCleanup(close_amazon_session)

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
            '<html><body>Digite os caracteres</body></html>',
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
                with (
                    patch("app.amazon.client.time.sleep") as sleep,
                    patch(
                        "app.amazon.client.random.uniform",
                        return_value=2.5,
                    ) as jitter,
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
                jitter.assert_called_once_with(2, 5)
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

        self.assertIn("Bloqueio de CAPTCHA/Robot Check detectado", logs.output[0])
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
