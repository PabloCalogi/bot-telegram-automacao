import json
import logging
import random
import re
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlparse

from curl_cffi import CurlError, requests
from bs4 import BeautifulSoup, Tag

from app.amazon.models import Product


logger = logging.getLogger(__name__)


REQUEST_TIMEOUT_SECONDS = 15
WARMUP_TIMEOUT_SECONDS = 5
REQUEST_RETRIES = 2
REQUEST_RETRY_DELAY_SECONDS = 2
BLOCK_PAGE_RETRIES = 2
BLOCK_PAGE_RETRY_PROFILES = ("chrome152", "chrome151", "safari270")
REQUEST_DELAY_RANGE_SECONDS = (1.5, 3.5)
DEFAULT_HEADERS = {
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}
MAX_REDIRECTS = 3
ASIN_PATTERN = re.compile(r"^[A-Z0-9]{10}$", re.IGNORECASE)
ASIN_URL_PATTERN = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)", re.IGNORECASE)
PRICE_PATTERN = re.compile(r"(?:R\$?\s*)?([\d.]+,\d{2})")   
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}

CURRENT_PRICE_SELECTORS = (
    "#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen",
    "#corePrice_feature_div .priceToPay .a-offscreen",
    "#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen",
    "#apex_desktop .priceToPay .a-offscreen",
    "#apex_offerDisplay_desktop .priceToPay .a-offscreen",
    ".apexPriceToPay .a-offscreen",
    "#tmm-grid-swatch-PAPERBACK.selected .slot-price",
    "#tmm-grid-swatch-HARDCOVER.selected .slot-price",
    '[id^="tmm-grid-swatch-"].selected .slot-price',
    "#tmmSwatches .swatchElement.selected .slot-price",
    "#tmmSwatches .swatchElement.selected .a-color-price",
    "#price",
    "#newBuyBoxPrice",
    "#buyNewSection .offer-price",
    "#priceblock_dealprice",
    "#priceblock_ourprice",
    "#price_inside_buybox",
    "#tmmSwatches .slot-price",
    "#tmmSwatches .a-color-price",
    ".a-price:not(.a-text-price) .a-offscreen",
)
ORIGINAL_PRICE_SELECTORS = (
    "#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen",
    "#corePriceDisplay_desktop_feature_div .a-text-price .a-offscreen",
    "#corePrice_feature_div .basisPrice .a-offscreen",
    "#corePrice_feature_div .a-text-price .a-offscreen",
    "#listPrice",
    "#priceblock_listprice",
    "#tmmSwatches .swatchElement.selected .a-text-strike",
    '[id^="tmm-grid-swatch-"].selected .a-text-strike',
)
IMAGE_SELECTORS = (
    "#landingImage",
    "#imgBlkFront",
    "#ebooksImgBlkFront",
    "#main-image",
    "#main-image-container img",
)
IMAGE_DATA_PATTERN = re.compile(
    r'"(?:hiRes|large)"\s*:\s*"(https://[^"]+)"',
    re.IGNORECASE,
)
PLACEHOLDER_IMAGE_MARKERS = (
    "transparent",
    "pixel",
    "placeholder",
    "spacer.gif",
    "blank.gif",
)


_amazon_session: requests.Session | None = None
_amazon_session_warmed_up = False
_last_request_started_at: float | None = None
_session_lock = threading.RLock()


class AmazonScrapingError(Exception):
    """Raised when an Amazon product page cannot be retrieved or parsed."""


class AmazonAccessBlocked(AmazonScrapingError):
    """Raised when Amazon refuses or temporarily blocks the request."""


class AmazonProductParseError(AmazonScrapingError):
    """Raised when required product data is missing or invalid."""


class _AmazonProductTitleMissing(AmazonProductParseError):
    """Raised when the product title is missing and a retry may be useful."""


def _is_amazon_block_page(page_html: str) -> bool:
    lowered_html = page_html.casefold()
    return any(
        marker in lowered_html
        for marker in (
            "validatecaptcha",
            "robot check",
            "digite os caracteres que você vê abaixo",
            "digite os caracteres",
            "api-services-support@amazon.com",
            "captcha",
        )
    )


def _validate_amazon_url(url: str) -> str:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not hostname
        or not (hostname == "amazon.com.br" or hostname.endswith(".amazon.com.br"))
    ):
        raise AmazonScrapingError("A URL deve pertencer ao domínio amazon.com.br.")
    return url


def _normalize_identifier(identifier: str) -> str:
    value = identifier.strip()
    if ASIN_PATTERN.fullmatch(value):
        return f"https://www.amazon.com.br/dp/{value.upper()}"
    return _validate_amazon_url(value)


def _extract_asin(url: str) -> str | None:
    match = ASIN_URL_PATTERN.search(urlparse(url).path)
    return match.group(1).upper() if match else None


def _get_session() -> requests.Session:
    global _amazon_session
    with _session_lock:
        if _amazon_session is None:
            _amazon_session = requests.Session(headers=DEFAULT_HEADERS)
        return _amazon_session


def _reset_amazon_session() -> None:
    global _amazon_session, _amazon_session_warmed_up, _last_request_started_at
    with _session_lock:
        session = _amazon_session
        _amazon_session = None
        _amazon_session_warmed_up = False
        _last_request_started_at = None
        if session is not None:
            session.close()


def _session_get(
    url: str,
    *,
    impersonate: str,
    timeout: int,
    allow_redirects: bool,
) -> requests.Response:
    global _last_request_started_at
    with _session_lock:
        started_at = time.monotonic()
        if _last_request_started_at is not None:
            minimum_delay, maximum_delay = REQUEST_DELAY_RANGE_SECONDS
            delay = (
                random.uniform(minimum_delay, maximum_delay)
                if maximum_delay > 0
                else 0
            )
            remaining = delay - (started_at - _last_request_started_at)
            if remaining > 0:
                time.sleep(remaining)
                started_at += remaining
        _last_request_started_at = started_at
        return _get_session().get(
            url,
            impersonate=impersonate,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )


def _get_response(
    url: str,
    *,
    impersonate: str = "chrome120",
) -> requests.Response:
    current_url = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        for attempt in range(REQUEST_RETRIES + 1):
            try:
                response = _session_get(
                    current_url,
                    impersonate=impersonate,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
                break
            except (requests.exceptions.RequestException, CurlError) as exc:
                if attempt == REQUEST_RETRIES:
                    raise
                logger.warning(
                    "Falha temporária na conexão com a Amazon (%s); "
                    "perfil %s, nova tentativa %s/%s em %s segundos.",
                    type(exc).__name__,
                    impersonate,
                    attempt + 1,
                    REQUEST_RETRIES,
                    REQUEST_RETRY_DELAY_SECONDS,
                )
                time.sleep(REQUEST_RETRY_DELAY_SECONDS)

        if response.status_code in (403, 503):
            logger.error(
                "A Amazon recusou ou temporariamente bloqueou a consulta "
                "(HTTP %s, perfil %s): %s",
                response.status_code,
                impersonate,
                current_url,
            )
            response.close()
            if response.status_code == 503:
                _reset_amazon_session()
            raise AmazonAccessBlocked(
                f"A Amazon respondeu HTTP {response.status_code}; consulta interrompida."
            )

        if response.status_code == 200 and _is_amazon_block_page(response.text):
            logger.warning(
                "HTTP 200 - CAPTCHA detectado (perfil %s).",
                impersonate,
            )
            response.close()
            _reset_amazon_session()
            raise AmazonAccessBlocked(
                "HTTP 200 - CAPTCHA: bloqueio de CAPTCHA detectado."
            )

        if response.status_code not in REDIRECT_STATUS_CODES:
            return response

        location = response.headers.get("Location")
        response.close()
        if not location:
            raise AmazonScrapingError("Redirecionamento sem cabeçalho Location.")
        if redirect_count == MAX_REDIRECTS:
            raise AmazonScrapingError("Limite de redirecionamentos da Amazon excedido.")
        current_url = _validate_amazon_url(urljoin(current_url, location))

    raise AmazonScrapingError("Não foi possível concluir a consulta à Amazon.")


def _first_element(soup: BeautifulSoup, selectors: tuple[str, ...]):
    for selector in selectors:
        element = soup.select_one(selector)
        if element is not None and element.get_text(strip=True):
            return element
    return None


def _parse_brl_price(text: str) -> Decimal:
    logger.debug("Texto bruto do preço capturado: %r", text)
    match = PRICE_PATTERN.search(" ".join(text.split()))
    
    if match is None:
        raise AmazonProductParseError("O preço encontrado não está em formato BRL reconhecido.")

    value = match.group(1).replace(".", "").replace(",", ".")
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise AmazonProductParseError("O preço encontrado é inválido.") from exc


def _extract_price(
    soup: BeautifulSoup,
    selectors: tuple[str, ...],
    *,
    allow_component_fallback: bool = False,
) -> Decimal | None:
    for selector in selectors:
        for element in soup.select(selector):
            text = element.get_text(" ", strip=True)
            if not text:
                continue
            try:
                return _parse_brl_price(text)
            except AmazonProductParseError:
                continue

    if not allow_component_fallback:
        return None

    component_containers = (
        "#corePriceDisplay_desktop_feature_div .priceToPay",
        "#corePrice_feature_div .a-price:not(.a-text-price)",
        "#apex_desktop .priceToPay",
        "#buybox .a-price:not(.a-text-price)",
        ".a-price:not(.a-text-price)",
    )
    whole_pattern = re.compile(r"(?:\d{1,3}(?:\.\d{3})+|\d+)")
    for selector in component_containers:
        for container in soup.select(selector):
            for whole in container.select(".a-price-whole"):
                price_container = whole.find_parent(class_="a-price") or container
                fraction = price_container.select_one(".a-price-fraction")
                if fraction is None:
                    continue
                whole_text = whole.get_text("", strip=True).rstrip(",.")
                fraction_text = fraction.get_text(strip=True)
                if (
                    whole_pattern.fullmatch(whole_text) is None
                    or re.fullmatch(r"\d{2}", fraction_text) is None
                ):
                    continue
                try:
                    return _parse_brl_price(f"{whole_text},{fraction_text}")
                except AmazonProductParseError:
                    continue

    return None


def _validated_image_url(image_url: str | None, page_url: str) -> str | None:
    if not image_url:
        return None

    resolved_url = urljoin(page_url, image_url.strip())
    parsed_url = urlparse(resolved_url)
    if (
        parsed_url.scheme.lower() not in ("http", "https")
        or not parsed_url.netloc
        or any(
            marker in parsed_url.path.casefold()
            for marker in PLACEHOLDER_IMAGE_MARKERS
        )
    ):
        return None
    return resolved_url


def _dynamic_image_urls(image: Tag) -> list[str]:
    dynamic_images = image.get("data-a-dynamic-image")
    if not dynamic_images:
        return []

    try:
        image_data = json.loads(dynamic_images)
    except json.JSONDecodeError:
        logger.warning("Atributo de imagens dinâmicas não pôde ser interpretado.")
        return []

    if not isinstance(image_data, dict):
        return []

    return [image_url for image_url in image_data if isinstance(image_url, str)]


def _image_element_candidates(image: Tag) -> list[str | None]:
    return [
        image.get("data-old-hires"),
        *_dynamic_image_urls(image),
        image.get("src"),
    ]


def _first_valid_image_url(
    candidates: list[str | None],
    page_url: str,
) -> str | None:
    for candidate in candidates:
        image_url = _validated_image_url(candidate, page_url)
        if image_url is not None:
            return image_url
    return None


def _get_image_url(
    soup: BeautifulSoup,
    page_url: str,
    page_html: str,
) -> str | None:
    for selector in IMAGE_SELECTORS:
        for element in soup.select(selector):
            images = (
                [element]
                if element.name == "img"
                else element.select("img") or [element]
            )
            for image in images:
                image_url = _first_valid_image_url(
                    _image_element_candidates(image),
                    page_url,
                )
                if image_url is not None:
                    return image_url

    for match in IMAGE_DATA_PATTERN.finditer(page_html):
        image_url = _validated_image_url(match.group(1), page_url)
        if image_url is not None:
            return image_url

    og_image = soup.select_one('meta[property="og:image"]')
    if og_image is not None:
        image_url = _validated_image_url(og_image.get("content"), page_url)
        if image_url is not None:
            return image_url

    logger.warning("Imagem do produto não encontrada ou inválida.")
    return None


def _is_visible(element: Tag) -> bool:
    current: Tag | None = element
    while current is not None:
        classes = current.get("class", []) or []
        if any(class_name in {"aok-hidden", "a-hidden"} for class_name in classes):
            return False
        style = current.get("style", "") or ""
        if re.search(r"(?:^|;)\s*display\s*:\s*none\b", style, re.IGNORECASE):
            return False
        parent = current.parent
        current = parent if isinstance(parent, Tag) else None
    return True


def _visible_text(element: Tag) -> str:
    if not _is_visible(element):
        return ""
    text_parts = []
    for child in element.children:
        if isinstance(child, Tag):
            child_text = _visible_text(child)
            if child_text:
                text_parts.append(child_text)
        else:
            child_text = str(child).strip()
            if child_text:
                text_parts.append(child_text)
    return " ".join(text_parts)


def _parse_product(html: str, page_url: str, asin: str) -> Product:
    if _is_amazon_block_page(html):
        logger.warning("Bloqueio de CAPTCHA/Robot Check detectado.")
        raise AmazonAccessBlocked("Bloqueio de CAPTCHA detectado.")

    soup = BeautifulSoup(html, "html.parser")
    current_price = _extract_price(
        soup,
        CURRENT_PRICE_SELECTORS,
        allow_component_fallback=True,
    )

    title_element = soup.select_one("#productTitle")
    if title_element is None or not title_element.get_text(strip=True):
        raise _AmazonProductTitleMissing("Tag de título do produto não encontrada.")
    title = " ".join(title_element.stripped_strings)

    availability = " ".join(
        _visible_text(element)
        for element in soup.select(
            "#availability, #availabilityInsideBuyBox_feature_div"
        )
    ).casefold()
    out_of_stock = any(
        phrase in availability
        for phrase in (
            "atualmente indisponível",
            "não disponível",
            "indisponível no momento",
            "sem estoque",
            "fora de estoque",
            "não sabemos quando",
            "não temos previsão",
            "currently unavailable",
            "out of stock",
        )
    )

    if not out_of_stock and current_price is None:
        absence_selectors = (
            "#outOfStock",
            "#outOfStockBuyBox_feature_div",
            "#unqualifiedBuyBox",
            "#buybox-see-all-buying-choices",
        )
        has_visible_absence_block = any(
            _is_visible(element)
            for selector in absence_selectors
            for element in soup.select(selector)
        )
        buying_choice_phrases = (
            "ver todas as opções de compra",
            "não há ofertas em destaque disponíveis",
            "no featured offers available",
            "see all buying options",
        )
        buying_box_text = " ".join(
            _visible_text(element)
            for element in soup.select("#buybox, #desktop_buybox")
        ).casefold()
        has_visible_buying_choice_text = any(
            phrase in buying_box_text for phrase in buying_choice_phrases
        )
        out_of_stock = (
            has_visible_absence_block or has_visible_buying_choice_text
        )

    if current_price is None and not out_of_stock:
        diagnostic_ids = (
            "tmmSwatches",
            "corePrice_feature_div",
            "corePriceDisplay_desktop_feature_div",
            "availability",
            "availabilityInsideBuyBox_feature_div",
            "outOfStock",
            "unqualifiedBuyBox",
            "buybox-see-all-buying-choices",
        )
        diagnostics = {
            element_id: " ".join(element.stripped_strings)[:160]
            for element_id in diagnostic_ids
            if (element := soup.find(id=element_id)) is not None
        }
        logger.debug("Nenhum preço atual válido encontrado; elementos relevantes: %s", diagnostics)
        raise AmazonProductParseError("Tag do preço atual não encontrada.")

    original_price = _extract_price(
        soup,
        ORIGINAL_PRICE_SELECTORS,
        allow_component_fallback=False,
    )
    if original_price is None:
        logger.debug("Tag do preço original não encontrada.")

    return Product(
        asin=asin,
        title=title,
        original_price=original_price,
        current_price=current_price,
        image_url=_get_image_url(soup, page_url, html),
        source_url=page_url,
        in_stock=not out_of_stock,
    )


class AmazonClient:
    def __init__(self) -> None:
        self._preferred_profile: str | None = None

    def _warmup_session(self, profile: str | None = None) -> None:
        global _amazon_session_warmed_up
        active_profile = profile or self._preferred_profile or BLOCK_PAGE_RETRY_PROFILES[0]
        with _session_lock:
            if _amazon_session_warmed_up:
                return

            session = _get_session()
            _amazon_session_warmed_up = True
            response = None
            try:
                response = session.get(
                    "https://www.amazon.com.br/",
                    impersonate=active_profile,
                    timeout=WARMUP_TIMEOUT_SECONDS,
                    allow_redirects=True,
                )
                if response.status_code >= 400:
                    logger.debug(
                        "Warm-up da sessão Amazon recebeu HTTP %s (perfil %s).",
                        response.status_code,
                        active_profile,
                    )
            except (requests.exceptions.RequestException, CurlError) as exc:
                logger.debug(
                    "Warm-up da sessão Amazon falhou (%s); seguindo com a consulta.",
                    type(exc).__name__,
                )
            finally:
                if response is not None:
                    response.close()

    def fetch_product(self, identifier: str) -> Product:
        """Fetch a product, preferring the last profile that returned valid data."""
        url = _normalize_identifier(identifier)
        profiles = BLOCK_PAGE_RETRY_PROFILES
        if self._preferred_profile in profiles:
            profiles = (
                self._preferred_profile,
                *(profile for profile in profiles if profile != self._preferred_profile),
            )

        for attempt in range(BLOCK_PAGE_RETRIES + 1):
            profile = profiles[attempt % len(profiles)]
            response = None
            retry_reason = ""
            reset_session = False
            try:
                self._warmup_session(profile)
                response = _get_response(url, impersonate=profile)
                if _is_amazon_block_page(response.text):
                    logger.warning(
                        "Bloqueio de CAPTCHA/Robot Check detectado em HTTP %s "
                        "(perfil %s).",
                        response.status_code,
                        profile,
                    )
                    _reset_amazon_session()
                    raise AmazonAccessBlocked(
                        f"HTTP {response.status_code} - CAPTCHA: "
                        "bloqueio de CAPTCHA detectado."
                    )
                response.raise_for_status()
                asin = _extract_asin(response.url) or _extract_asin(url)
                if asin is None:
                    raise AmazonProductParseError(
                        "ASIN não encontrado na URL do produto."
                    )
                product = _parse_product(response.text, response.url, asin)
                self._preferred_profile = profile
                logger.info(
                    "Produto %s consultado com sucesso usando o perfil %s.",
                    asin,
                    profile,
                )
                return product
            except (AmazonAccessBlocked, _AmazonProductTitleMissing) as exc:
                reset_session = isinstance(exc, AmazonAccessBlocked) and (
                    "HTTP 503" in str(exc) or "HTTP 200 - CAPTCHA" in str(exc)
                )
                if attempt == BLOCK_PAGE_RETRIES:
                    if isinstance(exc, _AmazonProductTitleMissing):
                        parse_error = AmazonProductParseError(
                            f"HTTP 200 - Parse: {exc}"
                        )
                        logger.error(
                            "Não foi possível interpretar o produto em %s "
                            "(perfil %s): %s",
                            url,
                            profile,
                            parse_error,
                        )
                        raise parse_error from exc
                    logger.error(
                        "Bloqueio ou título ausente persistiu após %s tentativas "
                        "(%s, perfil %s).",
                        attempt + 1,
                        type(exc).__name__,
                        profile,
                    )
                    raise
                retry_reason = str(exc)
                logger.warning(
                    "Resposta bloqueada/incompleta da Amazon; perfil %s falhou "
                    "na tentativa %s/%s e será tentado outro perfil.",
                    profile,
                    attempt + 1,
                    BLOCK_PAGE_RETRIES,
                )
            except AmazonProductParseError as exc:
                parse_error = AmazonProductParseError(
                    f"HTTP {response.status_code if response is not None else 200} "
                    f"- Parse: {exc}"
                )
                logger.error(
                    "Não foi possível interpretar o produto em %s (perfil %s): %s",
                    url,
                    profile,
                    parse_error,
                )
                raise parse_error from exc
            except AmazonScrapingError:
                raise
            except (requests.exceptions.RequestException, CurlError) as exc:
                logger.error(
                    "Falha na requisição à Amazon (%s, perfil %s): %s",
                    type(exc).__name__,
                    profile,
                    url,
                )
                raise AmazonScrapingError(
                    f"Falha na requisição à Amazon ({type(exc).__name__})."
                ) from exc
            finally:
                if response is not None:
                    response.close()

            if retry_reason:
                delay = (
                    random.uniform(*REQUEST_DELAY_RANGE_SECONDS)
                    if reset_session
                    else random.uniform(2, 5)
                )
                logger.info(
                    "Nova tentativa após resposta incompleta (%s), aguardando %.2f "
                    "segundos.",
                    retry_reason,
                    delay,
                )
                time.sleep(delay)

        raise AmazonScrapingError("Não foi possível concluir a consulta à Amazon.")


_default_client = AmazonClient()


def fetch_product(identifier: str) -> Product:
    return _default_client.fetch_product(identifier)


def close_amazon_session() -> None:
    with _session_lock:
        _reset_amazon_session()
        _default_client._preferred_profile = None
