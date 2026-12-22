import unittest
from decimal import Decimal
from unittest.mock import call, patch

from curl_cffi import requests

from app.amazon.client import (
    AmazonAccessBlocked,
    AmazonScrapingError,
    close_amazon_session,
)
from app.amazon.discovery import (
    DISCOVERY_CATEGORY_URLS,
    DISCOVERY_MAX_ITEMS,
    DISCOVERY_MAX_ITEMS_PER_CATEGORY,
    discover_products,
    extract_discovered_asins,
)


def product_card(
    asin: str,
    price: str,
    title: str = "Produto universal",
    rating: str | None = "4,5",
    reviews: str | None = "100",
    price_markup: str | None = None,
) -> str:
    rating_html = (
        f'<span class="a-icon-alt">{rating} de 5 estrelas</span>'
        if rating is not None
        else ""
    )
    reviews_html = (
        f'<span class="a-size-small">{reviews}</span>'
        if reviews is not None
        else ""
    )
    price_html = (
        f'<span class="a-price"><span class="a-offscreen">R$ {price}</span></span>'
        if price_markup is None
        else price_markup
    )
    return (
        f'<div data-asin="{asin}">'
        f'<a href="/dp/{asin}"><span class="product-title">{title}</span></a>'
        f"{rating_html}{reviews_html}"
        f"{price_html}"
        "</div>"
    )


class AmazonDiscoveryTests(unittest.TestCase):
    def setUp(self):
        close_amazon_session()
        self.addCleanup(close_amazon_session)

    def test_extracts_unique_asins_and_filters_listing_price(self):
        page_html = (
            "<html><body>"
            + product_card("B000000001", "30,00")
            + product_card("B000000002", "200,00")
            + product_card("B000000003", "29,99")
            + product_card("B000000001", "50,00")
            + "</body></html>"
        )

        self.assertEqual(
            extract_discovered_asins(
                page_html,
                min_price=Decimal("30"),
                max_price=Decimal("200"),
            ),
            ["B000000001", "B000000002"],
        )

    def test_default_categories_include_manga_and_channel_niches(self):
        self.assertEqual(
            DISCOVERY_CATEGORY_URLS,
            (
                "https://www.amazon.com.br/gp/bestsellers/computers",
                "https://www.amazon.com.br/gp/bestsellers/books/7842714011",
                "https://www.amazon.com.br/gp/bestsellers/videogames",
                "https://www.amazon.com.br/gp/bestsellers/electronics",
                "https://www.amazon.com.br/gp/bestsellers/kitchen",
                "https://www.amazon.com.br/gp/bestsellers/automotive",
            ),
        )
        first_page = product_card("B000000030", "80,00")
        second_page = product_card("B000000036", "80,00")
        with patch(
            "app.amazon.discovery._fetch_page",
            side_effect=((first_page, 200), (second_page, 200)),
        ) as fetch_page:
            products = discover_products((), max_items=2)

        self.assertEqual(products, ("B000000030", "B000000036"))
        fetch_page.assert_has_calls(
            [
                call("https://www.amazon.com.br/gp/bestsellers/computers"),
                call("https://www.amazon.com.br/gp/bestsellers/books/7842714011"),
            ]
        )

    def test_caps_approved_asins_per_category_with_configurable_default(self):
        page = "".join(
            product_card(f"B0000000{index:02}", "80,00")
            for index in range(40, 50)
        )
        self.assertEqual(DISCOVERY_MAX_ITEMS_PER_CATEGORY, 3)

        with patch(
            "app.amazon.discovery._fetch_page",
            return_value=(page, 200),
        ):
            default_limited = discover_products(
                (),
                max_items=20,
                category_urls=("category-one",),
            )
        with patch(
            "app.amazon.discovery._fetch_page",
            return_value=(page, 200),
        ):
            custom_limited = discover_products(
                (),
                max_items=20,
                max_items_per_category=3,
                category_urls=("category-one",),
            )

        self.assertEqual(len(default_limited), 3)
        self.assertEqual(len(custom_limited), 3)

    def test_default_limits_allow_three_products_from_all_six_categories(self):
        pages = [
            "".join(
                product_card(
                    f"B{category_index:02d}{item_index:07d}",
                    "80,00",
                )
                for item_index in range(1, 4)
            )
            for category_index in range(len(DISCOVERY_CATEGORY_URLS))
        ]
        self.assertEqual(DISCOVERY_MAX_ITEMS, 18)

        with patch(
            "app.amazon.discovery._fetch_page",
            side_effect=((page, 200) for page in pages),
        ) as fetch_page:
            products = discover_products(())

        self.assertEqual(len(products), 18)
        self.assertEqual(fetch_page.call_count, 6)

    def test_rejects_prohibited_voltage_clothing_and_personal_care_keywords(self):
        page_html = (
            product_card("B000000051", "80,00", title="Carregador 110V")
            + product_card(
                "B000000052",
                "80,00",
                title="Camiseta tamanho M",
            )
            + product_card(
                "B000000053",
                "80,00",
                title="SHAMPOO hidratante",
            )
        )

        with self.assertLogs("app.amazon.discovery", level="INFO") as logs:
            products = extract_discovered_asins(page_html)

        self.assertEqual(products, [])
        self.assertTrue(
            all(
                "palavra-chave proibida" in message
                for message in logs.output
            )
        )
        self.assertTrue(any("110V" in message for message in logs.output))
        self.assertTrue(any("Camiseta" in message for message in logs.output))
        self.assertTrue(any("SHAMPOO" in message for message in logs.output))

    def test_extracts_prices_from_current_card_html_variations(self):
        page_html = (
            product_card(
                "B000000031",
                "",
                price_markup=(
                    '<span class="_cDEzb_p13n-sc-price_3mJ9Z">R$\xa039,90</span>'
                ),
            )
            + product_card(
                "B000000032",
                "",
                price_markup=(
                    '<span class="a-price"><span class="a-offscreen">'
                    "R$ 1.299,90</span></span>"
                ),
            )
            + product_card(
                "B000000033",
                "",
                price_markup=(
                    '<span class="a-price"><span class="a-price-whole">'
                    '79<span class="a-price-decimal">,</span></span>'
                    '<span class="a-price-fraction">90</span></span>'
                ),
            )
            + product_card(
                "B000000034",
                "",
                price_markup="<p>De R$ 79,90 por R$ 24,90</p>",
            )
            + product_card(
                "B000000035",
                "",
                price_markup="<p>R$ 39,90 - R$ 79,90</p>",
            )
        )

        with self.assertLogs("app.amazon.discovery", level="INFO") as logs:
            products = extract_discovered_asins(
                page_html,
                min_price=Decimal("30"),
                max_price=Decimal("200"),
            )

        self.assertEqual(
            products,
            ["B000000031", "B000000033", "B000000035"],
        )
        self.assertTrue(any("R$ 1.299,90" in message for message in logs.output))
        self.assertTrue(any("R$ 24,90" in message for message in logs.output))

    def test_rejects_voltage_titles_except_bivolt(self):
        page_html = (
            product_card("B000000007", "80,00", title="Aparelho 220V")
            + product_card(
                "B000000008",
                "80,00",
                title="Aparelho 127V/220V Bivolt",
            )
        )

        self.assertEqual(extract_discovered_asins(page_html), ["B000000008"])

    def test_rejects_all_configured_title_keywords_case_insensitively(self):
        forbidden_titles = (
            "110v",
            "127V",
            "220v",
            "camiseta",
            "CAMISA",
            "calça",
            "bermuda",
            "vestido",
            "tênis",
            "sapato",
            "chinelo",
            "meia",
            "cueca",
            "calcinha",
            "sutiã",
            "tamanho p",
            "tamanho m",
            "tamanho g",
            "tamanho gg",
            "shampoo",
            "condicionador",
            "hidratante",
            "perfume",
            "maquiagem",
            "sérum",
            "creme facial",
            "protetor solar",
            "desodorante",
        )
        page_html = "".join(
            product_card(
                f"B00000{index:04}",
                "80,00",
                title=f"Produto {title}",
            )
            for index, title in enumerate(forbidden_titles, start=60)
        )

        with self.assertLogs("app.amazon.discovery", level="INFO") as logs:
            products = extract_discovered_asins(page_html)

        self.assertEqual(products, [])
        self.assertEqual(len(logs.output), len(forbidden_titles))
        self.assertTrue(
            all(
                "palavra-chave proibida no título" in message
                for message in logs.output
            )
        )

    def test_rejects_clothing_and_shoe_titles(self):
        page_html = (
            product_card("B000000009", "80,00", title="Tênis esportivo")
            + product_card(
                "B000000010",
                "80,00",
                title="Camiseta Tamanho M",
            )
        )

        self.assertEqual(extract_discovered_asins(page_html), [])

    def test_rejects_low_rating_or_insufficient_reviews(self):
        page_html = (
            product_card("B000000011", "80,00", rating="4,2", reviews="100")
            + product_card("B000000012", "80,00", rating="4,5", reviews="49")
        )

        with self.assertLogs("app.amazon.discovery", level="INFO") as logs:
            products = extract_discovered_asins(page_html)

        self.assertEqual(products, [])
        self.assertIn("nota 4.2 abaixo de 4.3", logs.output[0])
        self.assertIn("49 avaliações; mínimo 50", logs.output[1])

    def test_accepts_universal_product_meeting_quality_and_price_limits(self):
        page_html = product_card(
            "B000000013",
            "80,00",
            title="Garrafa térmica universal",
            rating="4,3",
            reviews="50",
        )

        self.assertEqual(extract_discovered_asins(page_html), ["B000000013"])

    def test_logs_category_status_discard_reasons_and_approved_count(self):
        page_html = (
            product_card("B000000014", "80,00")
            + product_card("B000000015", "80,00", title="Aparelho 220V")
            + product_card("B000000016", "29,99")
            + product_card("B000000026", "", price_markup="")
            + product_card("B000000017", "80,00", rating=None)
            + product_card("B000000018", "80,00", reviews=None)
            + product_card("B000000019", "80,00", rating="4,2")
            + product_card("B000000020", "80,00", reviews="49")
        )

        with (
            patch(
                "app.amazon.discovery._fetch_page",
                return_value=(page_html, 200),
            ),
            self.assertLogs("app.amazon.discovery", level="INFO") as logs,
        ):
            products = discover_products(
                (),
                category_urls=("bestsellers-test",),
            )

        self.assertEqual(products, ("B000000014",))
        self.assertIn("status HTTP: pendente", logs.output[0])
        category_summary = logs.output[-1]
        self.assertIn("Fim categoria Mais Vendidos bestsellers-test", category_summary)
        self.assertIn("status HTTP: 200", category_summary)
        self.assertIn("CAPTCHA/bloqueio: não detetado", category_summary)
        self.assertIn("cards encontrados: 8", category_summary)
        self.assertIn("preço fora da faixa: 1", category_summary)
        self.assertIn("preço ausente: 1", category_summary)
        self.assertTrue(any("R$ 29,99" in message for message in logs.output))
        self.assertIn("voltagem: 1", category_summary)
        self.assertIn("nota ausente: 1", category_summary)
        self.assertIn("nota abaixo do mínimo: 1", category_summary)
        self.assertIn("avaliações ausentes: 1", category_summary)
        self.assertIn("avaliações abaixo do mínimo: 1", category_summary)
        self.assertIn("ASINs aprovados: 1", category_summary)

    def test_categories_reuse_the_client_session_and_close_it(self):
        first_page = product_card("B000000021", "80,00")
        second_page = product_card("B000000022", "80,00")
        first_response = requests.Response()
        first_response.status_code = 200
        first_response.url = "https://www.amazon.com.br/gp/bestsellers/one"
        first_response._text = first_page
        second_response = requests.Response()
        second_response.status_code = 200
        second_response.url = "https://www.amazon.com.br/gp/bestsellers/two"
        second_response._text = second_page

        with (
            patch("app.amazon.client.requests.Session") as session_class,
            patch("app.amazon.client.REQUEST_DELAY_RANGE_SECONDS", (0, 0)),
        ):
            session = session_class.return_value
            warmup_response = requests.Response()
            warmup_response.status_code = 200
            session.get.side_effect = [
                warmup_response,
                first_response,
                second_response,
            ]

            products = discover_products(
                (),
                category_urls=("category-one", "category-two"),
            )
            close_amazon_session()

        self.assertEqual(products, ("B000000021", "B000000022"))
        session_class.assert_called_once_with(
            headers={
                "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"
            }
        )
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(
            session.get.call_args_list[0].kwargs["impersonate"],
            "chrome152",
        )
        self.assertEqual(
            session.get.call_args_list[0].args[0],
            "https://www.amazon.com.br/",
        )
        session.close.assert_called_once()

    def test_continues_to_next_category_after_blocked_category(self):
        valid_page = product_card("B000000023", "80,00")
        with (
            patch(
                "app.amazon.discovery._fetch_page",
                side_effect=[
                    AmazonAccessBlocked("HTTP 503"),
                    (valid_page, 200),
                ],
            ) as fetch_page,
            self.assertLogs("app.amazon.discovery", level="WARNING") as logs,
        ):
            products = discover_products(
                (),
                category_urls=("blocked-category", "working-category"),
            )

        self.assertEqual(products, ("B000000023",))
        fetch_page.assert_has_calls(
            [call("blocked-category"), call("working-category")]
        )
        self.assertTrue(
            any("bloqueada" in message for message in logs.output)
        )

    def test_category_reuses_client_retry_for_transient_network_error(self):
        response = requests.Response()
        response.status_code = 200
        response.url = "https://www.amazon.com.br/gp/bestsellers/test"
        response._text = product_card("B000000025", "80,00")
        with (
            patch("app.amazon.client.requests.Session") as session_class,
            patch("app.amazon.client.REQUEST_DELAY_RANGE_SECONDS", (0, 0)),
            patch("app.amazon.client.time.sleep") as sleep,
        ):
            session = session_class.return_value
            warmup_response = requests.Response()
            warmup_response.status_code = 200
            session.get.side_effect = [
                warmup_response,
                requests.exceptions.RequestException("temporary network error"),
                response,
            ]

            products = discover_products(
                (),
                category_urls=("working-after-network-retry",),
            )
            close_amazon_session()

        self.assertEqual(products, ("B000000025",))
        self.assertEqual(session.get.call_count, 3)
        sleep.assert_called_once_with(2)
        session_class.assert_called_once()

    def test_persistent_category_failure_does_not_prevent_next_category(self):
        valid_page = product_card("B000000024", "80,00")
        with (
            patch(
                "app.amazon.discovery._fetch_page",
                side_effect=[
                    AmazonScrapingError("Falha de rede após retries"),
                    (valid_page, 200),
                ],
            ) as fetch_page,
            self.assertLogs("app.amazon.discovery", level="WARNING") as logs,
        ):
            products = discover_products(
                (),
                category_urls=("failed-category", "working-category"),
            )

        self.assertEqual(products, ("B000000024",))
        fetch_page.assert_has_calls(
            [call("failed-category"), call("working-category")]
        )
        self.assertTrue(
            any("tentando as próximas" in message for message in logs.output)
        )

    def test_reports_total_failure_only_when_no_category_returns_products(self):
        with (
            patch(
                "app.amazon.discovery._fetch_page",
                side_effect=AmazonScrapingError("Falha de rede após retries"),
            ),
            self.assertLogs("app.amazon.discovery", level="WARNING") as logs,
        ):
            with self.assertRaisesRegex(AmazonScrapingError, "Nenhuma categoria"):
                discover_products((), category_urls=("failed-category",))

        self.assertTrue(any("Falha total" in message for message in logs.output))

    def test_excludes_fixed_asins_deduplicates_and_obeys_max_items(self):
        first_page = (
            product_card("B000000001", "50,00")
            + product_card("B000000002", "29,99")
            + product_card("B000000003", "90,00")
            + product_card("B000000003", "90,00")
        )
        second_page = (
            product_card("B000000004", "201,00")
            + product_card("B000000005", "150,00")
            + product_card("B000000006", "40,00")
        )

        with patch(
            "app.amazon.discovery._fetch_page",
            side_effect=(first_page, second_page),
        ) as fetch_page:
            products = discover_products(
                ("https://www.amazon.com.br/dp/B000000001",),
                max_items=2,
                min_price=Decimal("30"),
                max_price=Decimal("200"),
                category_urls=("page-one", "page-two"),
            )

        self.assertEqual(products, ("B000000003", "B000000005"))
        fetch_page.assert_has_calls([call("page-one"), call("page-two")])


if __name__ == "__main__":
    unittest.main()
