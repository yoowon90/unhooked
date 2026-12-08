import asyncio
import copy
import inspect
import json
import logging
import re
import unicodedata
from contextvars import ContextVar
from time import monotonic
from urllib.parse import quote_plus, urlparse, urlunparse
from uuid import uuid4

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)
_scrape_context = ContextVar('scrape_context', default=(None, None, None))
_PRODUCT_FIELDS = ('name', 'price', 'description', 'currency', 'category', 'brand', 'image_url')


def _hostname(url):
    try:
        return urlparse(url).hostname if isinstance(url, str) else None
    except ValueError:
        return None


def _log_scrape(stage, outcome, started=None, *, level=logging.INFO, **details):
    if not logger.isEnabledFor(level):
        return
    scrape_id, host, scrape_started = _scrape_context.get()
    now = monotonic()
    elapsed_ms = (now - (started or scrape_started or now)) * 1000
    fields = ' '.join(f'{key}={value!r}' for key, value in details.items())
    logger.log(level, 'scrape id=%s host=%r stage=%s outcome=%s elapsed_ms=%d %s',
               scrape_id, host, stage, outcome, elapsed_ms, fields)


def _response_details(status, headers, url):
    return {
        'status': status,
        'content_type': headers.get('content-type', '').split(';', 1)[0].strip().lower()[:100],
        'final_host': _hostname(url),
    }

# Ordered keyword → dropdown-value map for category normalization.
# Order matters: more specific entries (Leggings, Dress) before broader ones (Top, Workout Gear).
_CATEGORY_KEYWORDS = [
    ('Dress',             ['dress', 'gown', 'romper', 'jumpsuit']),
    ('Skirt',             ['skirt']),
    ('Leggings',          ['legging']),
    ('Pants',             ['pant', 'trouser', 'jean', 'denim', 'shorts', 'culotte', 'chino', 'cargo']),
    ('Jacket',            ['jacket', 'coat', 'blazer', 'cardigan', 'outerwear', 'trench', 'parka', 'anorak']),
    ('Top',               ['top', 'blouse', 'shirt', 'tee', 't-shirt', 'tshirt', 'tank', 'camisole', 'cami',
                           'crop', 'tunic', 'sweater', 'sweatshirt', 'hoodie', 'pullover', 'knit']),
    ('Underwear',         ['underwear', 'lingerie', 'bra', 'bralette', 'panty', 'panties', 'thong']),
    ('Pajamas',           ['pajama', 'pyjama', 'nightwear', 'nightgown', 'sleepwear', 'loungewear']),
    ('Workout Gear',      ['workout', 'activewear', 'athletic', 'yoga', 'running', 'gym wear', 'sports bra']),
    ('Scarf',             ['scarf', 'bandana']),
    ('Bag',               ['bag', 'tote', 'handbag', 'purse', 'clutch', 'backpack', 'satchel', 'pouch', 'crossbody']),
    ('Shoes',             ['shoe', 'boot', 'sneaker', 'heel', 'sandal', 'loafer', 'mule', 'pump',
                           'stiletto', 'wedge', 'clog', 'slipper', 'espadrille', 'flat', 'footwear']),
    ('Earrings',          ['earring']),
    ('Ring',              ['ring']),
    ('Wallet',            ['wallet', 'cardholder', 'card holder', 'coin purse']),
    ('Beauty',            ['beauty', 'makeup', 'skincare', 'cosmetic', 'perfume', 'fragrance',
                           'serum', 'moisturizer', 'lipstick', 'foundation']),
    ('Living',            ['home decor', 'candle', 'bedding', 'pillow', 'throw', 'tableware']),
    ('Other accessories', ['necklace', 'bracelet', 'hat', 'belt', 'sunglasses', 'glove',
                           'headband', 'watch', 'jewelry', 'jewellery']),
]


def _normalize_category(raw: str | None, fallback_text: str | None = None) -> str | None:
    """Map a raw scraped category (or item name/description) to a fixed dropdown value.

    Checks `raw` first, then `fallback_text`, so e.g. a name like "Floral Midi Dress"
    can produce "Dress" even when the scraped category field is missing.
    """
    for text in filter(None, [raw, fallback_text]):
        lower = text.lower()
        for category, keywords in _CATEGORY_KEYWORDS:
            if any(kw in lower for kw in keywords):
                return category
    return None


# Shared headers for lightweight requests.get() fetches
_FETCH_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_14_6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/99.0.4844.84 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.8',
    'Connection': 'keep-alive',
}


def _is_blocked(html: str, status_code: int) -> bool:
    """Return True if the response looks like a CAPTCHA or bot-block page."""
    if status_code in (403, 429):
        return True
    lower = html.lower()
    if any(marker in lower for marker in [
        'captcha', 'cf-challenge', 'just a moment',
        'checking your browser', 'access denied', 'automated request',
    ]):
        return True
    # Catch silent bot-wall pages: tiny response with no meaningful title
    # (e.g. Zara/Akamai returns 200 with a 2KB shell and title='\xa0')
    if len(html) < 5000:
        from bs4 import BeautifulSoup as _BS
        soup = _BS(html, 'html.parser')
        title = (soup.title.string or '').strip() if soup.title else ''
        if not title or title in ('\xa0', '&nbsp;'):
            return True
    return False


def _try_shopify_json(url: str):
    """If the URL is a Shopify /products/ page, fetch the undocumented .json endpoint.

    Returns a standard item dict on success, or None if not applicable/failed.
    No JS rendering needed — Shopify serves full product data as plain JSON.
    """
    started = monotonic()
    parsed = urlparse(url)
    if '/products/' not in parsed.path:
        _log_scrape('shopify', 'skipped', started, reason='not_a_product_path')
        return None
    path = parsed.path.rstrip('/')
    if not path.endswith('.json'):
        path = path + '.json'
    json_url = urlunparse((parsed.scheme, parsed.netloc, path, '', '', ''))
    details = {}
    try:
        resp = requests.get(json_url, headers=_FETCH_HEADERS, timeout=8)
        details = _response_details(resp.status_code, resp.headers, resp.url)
        if resp.status_code != 200:
            _log_scrape('shopify', 'http_error', started, level=logging.WARNING, **details)
            return None
        try:
            data = resp.json()
        except ValueError:
            _log_scrape('shopify', 'invalid_json', started, level=logging.WARNING, **details)
            return None
        product = data.get('product') if isinstance(data, dict) else None
        if not product:
            _log_scrape('shopify', 'no_product', started, **details)
            return None
        result = _extract_from_shopify_json(product)
        _log_scrape('shopify', 'ok', started, **details)
        return result
    except Exception as e:
        outcome = 'timeout' if isinstance(e, requests.Timeout) else 'error'
        _log_scrape('shopify', outcome, started, level=logging.WARNING,
                    error_type=type(e).__name__, **details)
        return None


def _extract_from_shopify_json(product: dict) -> dict:
    """Map a Shopify product JSON object to our standard item dict."""
    body_html = product.get('body_html') or ''
    description = BeautifulSoup(body_html, 'html.parser').get_text(separator=' ').strip() if body_html else None
    variants = product.get('variants') or []
    images = product.get('images') or []
    return {
        'name': product.get('title'),
        'brand': product.get('vendor'),
        'price': variants[0].get('price') if variants else None,
        'currency': 'USD',
        'description': description or None,
        'category': product.get('product_type') or None,
        'image_url': images[0].get('src') if images else None,
    }


async def _playwright_fetch(url: str, *, reason: str) -> str:
    """Fetch page via Playwright with stealth patches and network interception.

    Priority order:
    1. __NEXT_DATA__ (Next.js sites embed full page data here after JS runs)
    2. Intercepted JSON API responses matching product-like URL patterns
    3. Full rendered page source as fallback

    Returns either rendered HTML or a pseudo-HTML fragment wrapping the
    most useful JSON payload (parsed downstream by extract_generic).
    """
    started = monotonic()
    launched = False
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=['--no-sandbox', '--disable-blink-features=AutomationControlled'],
            )
            launched = True
            _log_scrape('chromium_launch', 'ok', started, reason=reason)
            try:
                return await _render_product_page(browser, url)
            finally:
                await browser.close()
    except Exception as e:
        stage = 'chromium' if launched else 'chromium_launch'
        _log_scrape(stage, 'error', started, level=logging.WARNING, reason=reason,
                    error_type=type(e).__name__)
        raise


async def _render_product_page(browser, url: str) -> str:
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    started = monotonic()
    captured = {}
    context = await browser.new_context(
        user_agent=(
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/123.0.0.0 Safari/537.36'
        ),
        locale='en-US',
        viewport={'width': 1280, 'height': 800},
    )
    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
    )
    page = await context.new_page()
    product_kw = ('product', 'detail', 'pdp', 'catalog', 'item')

    async def on_response(response):
        try:
            if 'json' not in response.headers.get('content-type', ''):
                return
            resp_url = response.url
            if not any(kw in resp_url.lower() for kw in product_kw):
                return
            body = await response.text()
            if body and len(body) > 200 and ItemDetails._find_product_in_json(json.loads(body)):
                captured[resp_url] = (body, _response_details(response.status, response.headers, resp_url))
        except Exception as e:
            _log_scrape('chromium_payload', 'response_read_error', started,
                        level=logging.DEBUG, error_type=type(e).__name__)

    page.on('response', on_response)

    navigation_started = monotonic()
    try:
        # The load event can complete even when ongoing analytics requests keep the network busy.
        response = await page.goto(url, wait_until='load', timeout=15000)
    except Exception as e:
        outcome = 'timeout' if isinstance(e, PlaywrightTimeoutError) else 'error'
        _log_scrape('chromium_navigation', outcome, navigation_started, level=logging.WARNING,
                    error_type=type(e).__name__, final_host=_hostname(page.url))
    else:
        if response is None:
            _log_scrape('chromium_navigation', 'no_response', navigation_started,
                        final_host=_hostname(page.url))
        else:
            outcome = 'http_error' if response.status >= 400 else 'ok'
            _log_scrape('chromium_navigation', outcome, navigation_started,
                        level=logging.WARNING if outcome == 'http_error' else logging.INFO,
                        **_response_details(response.status, response.headers, response.url))

    try:
        raw = await page.evaluate("document.getElementById('__NEXT_DATA__')?.textContent || ''")
    except Exception as e:
        _log_scrape('chromium_payload', 'embedded_json_read_error', started,
                    level=logging.WARNING, error_type=type(e).__name__)
    else:
        if raw and len(raw) > 100:
            _log_scrape('chromium_payload', 'ok', started, source='embedded_json', size_chars=len(raw))
            return f'<script id="__NEXT_DATA__" type="application/json">{raw}</script>'

    for body, details in list(captured.values()):
        _log_scrape('chromium_payload', 'ok', started, source='product_api',
                    size_chars=len(body), **details)
        return f'<script type="application/json" data-intercepted="true">{body}</script>'

    content = await page.content()
    _log_scrape('chromium_payload', 'ok', started, source='rendered_html', size_chars=len(content))
    return content


def fetch_page_html(url: str) -> str:
    """
    Fetch product page HTML. Tries requests.get() first (fast); falls back to
    Playwright (real Chrome) if the response looks like a CAPTCHA or block page.
    """
    started = monotonic()
    try:
        response = requests.get(url, headers=_FETCH_HEADERS, timeout=5)
        html = response.text
        blocked = _is_blocked(html, response.status_code)
    except Exception as e:
        reason = 'timeout' if isinstance(e, requests.Timeout) else 'fetch_error'
        _log_scrape('http', reason, started, level=logging.WARNING, error_type=type(e).__name__,
                    next_step='chromium')
    else:
        details = _response_details(response.status_code, response.headers, response.url)
        if not blocked:
            outcome = 'http_error' if response.status_code >= 400 else 'ok'
            _log_scrape('http', outcome, started, size_chars=len(html), next_step='parse',
                        level=logging.WARNING if outcome == 'http_error' else logging.INFO, **details)
            return html
        reason = 'suspected_block'
        _log_scrape('http', reason, started, level=logging.WARNING, size_chars=len(html),
                    next_step='chromium', **details)

    return asyncio.run(_playwright_fetch(url, reason=reason))


def scrape_item(url: str) -> dict:
    """
    Full pipeline: fetch URL and extract item data.

    Order:
    1. Shopify .json fast path (no JS needed, bypasses Cloudflare)
    2. requests.get() + brand/generic extractor
    3. Playwright (real Chrome) if step 2 returns all-None fields
    """
    started = monotonic()
    token = _scrape_context.set((uuid4().hex[:12], _hostname(url), started))
    result = {}
    parser = None
    error_type = None
    try:
        shopify = _try_shopify_json(url)
        if shopify and any(value is not None for value in shopify.values()):
            result, parser = shopify, 'shopify'
        else:
            result, parser = _parse_item_html(fetch_page_html(url))

            # Preserve the retry threshold for pages that may need JavaScript.
            if all(value is None for key, value in result.items() if key != 'image_url'):
                retry_started = monotonic()
                try:
                    html = asyncio.run(_playwright_fetch(url, reason='empty_extraction'))
                    result, parser = _parse_item_html(html)
                except Exception as e:
                    _log_scrape('chromium_retry', 'error', retry_started, level=logging.WARNING,
                                error_type=type(e).__name__)

        result['category'] = _normalize_category(
            result.get('category'),
            fallback_text=f"{result.get('name', '')} {result.get('description', '')}",
        )
        return result
    except Exception as e:
        error_type = type(e).__name__
        raise
    finally:
        found = [field for field in _PRODUCT_FIELDS if result.get(field) not in (None, '')]
        missing = [field for field in _PRODUCT_FIELDS if field not in found]
        if error_type:
            outcome = 'error'
        elif not found:
            outcome = 'empty'
        else:
            outcome = 'partial' if missing else 'ok'
        _log_scrape('summary', outcome, started, level=logging.WARNING if error_type else logging.INFO,
                    parser=parser, found=found, missing=missing, error_type=error_type)
        _scrape_context.reset(token)


def _parse_item_html(html):
    started = monotonic()
    item = ItemDetails(BeautifulSoup(html, 'html.parser'))
    result = item.get_item_data()
    _log_scrape('parse', 'ok' if item.parser else 'no_product', started, parser=item.parser)
    return result, item.parser

BRANDS = ['Reformation',
          'Rouje',
          'Zara',
          'American Vintage',
          'Aritzia',
          'A.P.C',
          'Bloomingdales',
          'DÔEN',
          'MANGO',
        ]

# Reformation method worked with Vuori & ssense


# TODO: Tiffany & Co. For Love and Lemons.
# TODO: Denied: Free People, Massimo Dutti, Ralph Lauren, Aritzia, Sezane,  & Other Stories


class ItemDetails:
    def __init__(self, soup):
        # initialize default data with all Nones
        self.__default_data = dict.fromkeys(_PRODUCT_FIELDS)
        self.parser = None
        self.soup = soup  # BeautifulSoup(response.text, 'html.parser')
        self.brands = BRANDS

    def get_extract_methods(self):
        """Get all methods that start with 'extract_'."""
        methods = inspect.getmembers(self, predicate=inspect.ismethod)
        extract_methods = {name: method for name, method in methods if name.startswith('extract_')}
        return extract_methods

    def extract_reformation(self):
        data_copy = copy.deepcopy(self.__default_data)
        try:
            script_tag = self.soup.find('script', {'type': 'application/ld+json'})
            json_data = json.loads(script_tag.string)
            if isinstance(json_data, list):
                json_data = next((d for d in json_data if d.get('@type') == 'Product'), json_data[0])
            self._fill_from_product_dict(data_copy, json_data)
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_reformation', error_type=type(e).__name__)
        return data_copy

    def extract_aritzia(self):
        # TODO: Aritzia has blocked scraping. Pydoll fallback may help.
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup
            data_copy['name'] = soup.find('meta', {'property': 'og:title'}).get('content')
            data_copy['price'] = soup.find('meta', {'property': 'og:price:amount'}).get('content')
            data_copy['currency'] = soup.find('meta', {'property': 'og:price:currency'}).get('content')
            data_copy['description'] = (f"{soup.find('meta', {'property': 'og:description'}).get('content')}."
                                        f" {soup.find('meta', {'property': 'product:color'}).get('content')}"
                                        f" ({soup.find('meta', {'property': 'product:color:map'}).get('content')})")
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_aritzia', error_type=type(e).__name__)
        return data_copy

    def extract_rouje(self):
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup
            script_tag = soup.find('script', {'type': 'application/json', 'data-layer-product-details': True})
            json_data = json.loads(script_tag.string)
            data_copy['name'] = json_data.get("item_name")
            data_copy['price'] = json_data.get("price")
            data_copy['currency'] = json_data.get("currency")
            data_copy['brand'] = json_data.get("item_brand")
            data_copy['category'] = json_data.get("item_category")
            data_copy['description'] = soup.find('meta', {'property': 'og:description'}).get('content')
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_rouje', error_type=type(e).__name__)
        return data_copy

    def extract_zara(self):
        # Zara is a JS SPA — this works after Playwright renders the page.
        data_copy = copy.deepcopy(self.__default_data)
        try:
            script_tag = self.soup.find('script', {'type': 'application/ld+json'})
            json_data = json.loads(script_tag.string)
            if isinstance(json_data, list):
                json_data = next((d for d in json_data if d.get('@type') == 'Product'), json_data[0])
            self._fill_from_product_dict(data_copy, json_data)
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_zara', error_type=type(e).__name__)
        return data_copy

    def extract_apc(self):
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup
            data_copy['name'] = soup.find('meta', {'property': 'og:title'}).get('content')
            data_copy['brand'] = soup.find('meta', {'property': 'og:site_name'}).get('content')
            data_copy['price'] = soup.find('meta', {'property': 'product:price:amount'}).get('content')
            data_copy['currency'] = soup.find('meta', {'property': 'product:price:currency'}).get('content')
            data_copy['description'] = soup.find('meta', {'property': 'og:description'}).get('content')
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_apc', error_type=type(e).__name__)
        return data_copy

    def extract_bloomingdales(self):
        data_copy = copy.deepcopy(self.__default_data)
        soup = self.soup

        # 1. productMktData script (schema.org JSON embedded by Bloomingdales)
        try:
            script_tag = soup.find('script', {'id': 'productMktData'})
            if script_tag and script_tag.string:
                json_data = json.loads(script_tag.string)
                self._fill_from_product_dict(data_copy, json_data)
                data_copy['description'] = (soup.find('meta', {'property': 'og:description'}) or {}).get('content')
                if any(v is not None for v in data_copy.values()):
                    return data_copy
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_bloomingdales productMktData', error_type=type(e).__name__)

        # 2. JSON-LD Product schema
        try:
            for script in soup.find_all('script', {'type': 'application/ld+json'}):
                if not script.string:
                    continue
                json_data = json.loads(script.string)
                if isinstance(json_data, list):
                    json_data = next((d for d in json_data if d.get('@type') == 'Product'), None)
                if json_data and json_data.get('@type') == 'Product':
                    self._fill_from_product_dict(data_copy, json_data)
                    if any(v is not None for v in data_copy.values()):
                        return data_copy
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_bloomingdales ld+json', error_type=type(e).__name__)

        # 3. OpenGraph / itemprop meta tags
        try:
            def og(prop):
                tag = soup.find('meta', {'property': prop}) or soup.find('meta', {'name': prop})
                return tag.get('content') if tag else None
            def itemprop(prop):
                tag = soup.find('meta', {'itemprop': prop})
                return tag.get('content') if tag else None

            data_copy['name'] = og('og:title')
            data_copy['brand'] = og('og:site_name')
            data_copy['price'] = og('og:price:amount') or og('product:price:amount') or itemprop('price')
            data_copy['currency'] = og('og:price:currency') or og('product:price:currency') or itemprop('priceCurrency')
            data_copy['description'] = og('og:description')
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_bloomingdales og', error_type=type(e).__name__)

        return data_copy

    def extract_doen(self):
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup
            data_copy['brand'] = soup.find('meta', {'property': 'og:site_name'}).get('content')
            data_copy['name'] = soup.find('meta', {'property': 'og:title'}).get('content')
            data_copy['price'] = soup.find('meta', {'property': 'og:price:amount'}).get('content')
            data_copy['currency'] = soup.find('meta', {'property': 'og:price:currency'}).get('content')
            data_copy['description'] = soup.find('meta', {'property': 'og:description'}).get('content')
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_doen', error_type=type(e).__name__)
        return data_copy

    def extract_mango(self):
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup
            data_copy['brand'] = soup.find('meta', {'property': 'og:site_name'}).get('content')
            data_copy['name'] = soup.find('meta', {'property': 'og:title'}).get('content')
            data_copy['price'] = soup.find('meta', {'itemprop': 'price'}).get('content')
            data_copy['currency'] = soup.find('meta', {'itemprop': 'priceCurrency'}).get('content')
            data_copy['description'] = soup.find('meta', {'property': 'og:description'}).get('content')
        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_mango', error_type=type(e).__name__)
        return data_copy

    def extract_image_url(self):
        """Extract the main product image URL from the page"""
        try:
            soup = self.soup

            # Try multiple common image selectors
            image_selectors = [
                'meta[property="og:image"]',
                'meta[name="twitter:image"]',
                'meta[property="product:image"]',
                'meta[itemprop="image"]',
                'link[rel="image_src"]'
            ]

            for selector in image_selectors:
                img_meta = soup.select_one(selector)
                if img_meta:
                    image_url = img_meta.get('content') or img_meta.get('href')
                    if image_url:
                        return image_url

            # Fallback: look for the first large image in the page
            images = soup.find_all('img')
            for img in images:
                src = img.get('src')
                if src and any(keyword in src.lower() for keyword in ['product', 'main', 'hero', 'featured']):
                    return src

            return None

        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='Error extracting image', error_type=type(e).__name__)
            return None

    @staticmethod
    def google_search_image_fallback(brand, name, description, price):
        """Fallback method to search Google for product images when direct extraction fails"""
        try:
            # Construct search query from brand, name, and description
            search_terms = []
            if brand:
                search_terms.append(brand)
            if name:
                search_terms.append(name)
            if description:
                # Clean description to get key terms
                desc_clean = re.sub(r'[^\w\s]', '', description)
                search_terms.append(desc_clean)
            if price:
                search_terms.append(price)
            if not search_terms:
                return None

            # Create search query - add "product" to make it more specific
            search_query = ' '.join(search_terms)

            # Try multiple search strategies
            search_strategies = [
                # f"https://www.google.com/search?q={quote_plus(search_query)}",
                # f"https://www.google.com/search?q={quote_plus(search_query)}&tbm=shop",  # Shopping tab
                f"https://www.google.com/search?q={quote_plus(search_query)}&tbm=isch"   # Image search
            ]

            # Headers to mimic a real browser
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.5',
                'Accept-Encoding': 'gzip, deflate',
                'DNT': '1',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
            }

            for search_url in search_strategies:
                try:
                    response = requests.get(search_url, headers=headers, timeout=15)
                    response.raise_for_status()

                    # Parse the response to find image URLs
                    # Look for common image patterns in Google search results
                    image_patterns = [
                        r'https://[^"\s]+\.(?:jpg|jpeg|png|webp|gif)',
                        r'https://[^"\s]+/images/[^"\s]+',
                        r'https://[^"\s]+/products/[^"\s]+',
                        r'https://[^"\s]+/assets/[^"\s]+',
                        r'https://[^"\s]+/media/[^"\s]+',
                    ]

                    for pattern in image_patterns:
                        matches = re.findall(pattern, response.text)
                        if matches:
                            # Filter out common non-product images and prioritize product images
                            filtered_matches = []
                            for url in matches:
                                url_lower = url.lower()
                                # Skip Google's own images
                                if any(exclude in url_lower for exclude in [
                                    'google.com', 'gstatic.com', 'googleusercontent.com',
                                    'logo', 'icon', 'avatar', 'banner', 'advertisement'
                                ]):
                                    continue

                                # Prioritize images that look like product images
                                if any(priority in url_lower for priority in [
                                    'product', 'item', 'goods', 'merchandise'
                                ]):
                                    filtered_matches.insert(0, url)  # Add to front
                                else:
                                    filtered_matches.append(url)

                            if filtered_matches:
                                return filtered_matches[0]

                    # Add delay between requests to be respectful
                    # import time
                    # time.sleep(1)

                except Exception as e:
                    logger.debug('Error with search strategy: %s', type(e).__name__)
                    continue

            return None

        except Exception as e:
            logger.debug('Error in Google search fallback: %s', type(e).__name__)
            return None

    @staticmethod
    def _method_name(brand: str) -> str:
        """Normalize brand name to extract_<suffix> method name.
        Strips accents, dots, and lowercases so e.g. 'A.P.C' → 'extract_apc', 'DÔEN' → 'extract_doen'."""
        normalized = unicodedata.normalize('NFKD', brand).encode('ascii', 'ignore').decode('ascii')
        suffix = normalized.lower().replace(' ', '_').replace('.', '').replace('-', '_')
        return f'extract_{suffix}'

    @staticmethod
    def _find_product_in_json(obj, depth=0):
        """Walk an arbitrary JSON structure and return the first dict that looks like a product."""
        if depth > 6:
            return None
        if isinstance(obj, dict):
            # A product-like dict has at least a name and a price
            if obj.get('name') and ('price' in obj or 'offers' in obj):
                return obj
            for v in obj.values():
                found = ItemDetails._find_product_in_json(v, depth + 1)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj[:5]:
                found = ItemDetails._find_product_in_json(item, depth + 1)
                if found:
                    return found
        return None

    @staticmethod
    def _fill_from_product_dict(data_copy, product):
        """Populate data_copy from a schema.org-ish product dict."""
        data_copy['name'] = product.get('name')
        data_copy['description'] = product.get('description')
        brand = product.get('brand')
        data_copy['brand'] = brand.get('name') if isinstance(brand, dict) else brand
        offers = product.get('offers') or {}
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        price_val = product.get('price') or offers.get('price') or offers.get('value') or offers.get('amount')
        data_copy['price'] = str(price_val) if price_val is not None else None
        data_copy['currency'] = (offers.get('priceCurrency') or offers.get('currency')
                                 or product.get('priceCurrency') or product.get('currency'))

    def extract_generic(self):
        """
        Last-resort extractor for any site. Tries (in order):
        1. __NEXT_DATA__ embedded JSON (Next.js SSR sites)
        2. CDP-intercepted API JSON (data-intercepted script tag from _pydoll_fetch)
        3. schema.org Product JSON-LD blocks
        4. OpenGraph / itemprop meta tags
        """
        data_copy = copy.deepcopy(self.__default_data)
        try:
            soup = self.soup

            # 1. __NEXT_DATA__ (Next.js sites — pydoll pseudo-HTML or real page)
            next_script = soup.find('script', {'id': '__NEXT_DATA__'})
            if next_script and next_script.string:
                try:
                    next_data = json.loads(next_script.string)
                    page_props = next_data.get('props', {}).get('pageProps', {})
                    product = self._find_product_in_json(page_props)
                    if product:
                        self._fill_from_product_dict(data_copy, product)
                        if any(v is not None for v in data_copy.values()):
                            self.parser = 'embedded_json'
                            return data_copy
                except Exception as e:
                    _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                                parser='extract_generic __NEXT_DATA__ parse', error_type=type(e).__name__)

            # 2. CDP-intercepted API JSON
            api_script = soup.find('script', {'data-intercepted': 'true'})
            if api_script and api_script.string:
                try:
                    api_data = json.loads(api_script.string)
                    product = self._find_product_in_json(api_data)
                    if product:
                        self._fill_from_product_dict(data_copy, product)
                        if any(v is not None for v in data_copy.values()):
                            self.parser = 'product_api'
                            return data_copy
                except Exception as e:
                    _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                                parser='extract_generic intercepted API parse', error_type=type(e).__name__)

            # 3. JSON-LD Product schema
            for script in soup.find_all('script', {'type': 'application/ld+json'}):
                try:
                    json_data = json.loads(script.string)
                    if isinstance(json_data, list):
                        json_data = next((d for d in json_data if d.get('@type') == 'Product'), json_data[0])
                    if json_data.get('@type') == 'Product':
                        self._fill_from_product_dict(data_copy, json_data)
                        if any(v is not None for v in data_copy.values()):
                            self.parser = 'product_json_ld'
                            return data_copy
                except Exception:
                    continue

            # 4. OpenGraph / itemprop meta tags
            def og(prop):
                tag = soup.find('meta', {'property': prop}) or soup.find('meta', {'name': prop})
                return tag.get('content') if tag else None

            def itemprop(prop):
                tag = soup.find('meta', {'itemprop': prop})
                return tag.get('content') if tag else None

            data_copy['name'] = og('og:title')
            data_copy['brand'] = og('og:site_name')
            data_copy['price'] = (og('og:price:amount') or og('product:price:amount') or itemprop('price'))
            data_copy['currency'] = (og('og:price:currency') or og('product:price:currency') or itemprop('priceCurrency'))
            data_copy['description'] = og('og:description')

            if any(v is not None for v in data_copy.values()):
                self.parser = 'open_graph'

        except Exception as e:
            _log_scrape('parse', 'candidate_error', level=logging.DEBUG,
                        parser='extract_generic', error_type=type(e).__name__)
        return data_copy

    def get_item_data(self):
        extract_methods = self.get_extract_methods()
        matches = {brand: dict() for brand in self.brands}

        for brand in self.brands:
            method_name = self._method_name(brand)
            if method_name in extract_methods:
                result = extract_methods[method_name]()
                matches[brand] = dict(
                    name=result['name'],
                    price=result['price'],
                    description=result['description'],
                    currency=result['currency'],
                    brand=result['brand'],
                    category=result['category'],
                )

        match_counts = {brand: sum(1 for v in d.values() if v is not None) for brand, d in matches.items()}
        max_matches = max(match_counts.values())
        if max_matches == 0:
            result = self.extract_generic()
        else:
            brand_detections = [b for b, count in match_counts.items() if count == max_matches and b is not None]
            if brand_detections:
                self.parser = self._method_name(brand_detections[0])
                result = matches[brand_detections[0]]
            else:
                best_brand = [b for b, count in match_counts.items() if count == max_matches][0]
                self.parser = self._method_name(best_brand)
                result = matches[best_brand]

        # Add image URL to the result
        result['image_url'] = self.extract_image_url()
        return result
