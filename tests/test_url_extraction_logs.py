import json
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from playwright import async_api

from website.url_extraction import scrape_item


URL = 'https://shop.example/item?token=private-query'
PRODUCT_URL = 'https://shop.example/products/item?token=private-query'
PRODUCT_HTML = (
    '<title>Shop</title><meta property="og:title" content="Private product name">'
    '<meta property="og:price:amount" content="42.00">'
)


def response(url, body, *, status=200, content_type='text/html'):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result.headers['Content-Type'] = content_type
    result._content = body.encode()
    return result


@pytest.fixture(autouse=True)
def capture_scrape_logs(caplog):
    caplog.set_level(logging.INFO, logger='website.url_extraction')


def scrape_messages(caplog):
    messages = [record.getMessage() for record in caplog.records
                if record.name == 'website.url_extraction']
    ids = {re.search(r'\bid=([0-9a-f]{12})\b', message).group(1) for message in messages}
    assert len(ids) == 1
    assert sum(' stage=summary ' in message for message in messages) == 1
    assert all('elapsed_ms=' in message for message in messages)
    joined = '\n'.join(messages)
    for private_value in ('private-query', 'Private product name', '<meta', 'https://'):
        assert private_value not in joined
    return joined


def mock_chromium(monkeypatch):
    navigation = SimpleNamespace(
        status=200, headers={'content-type': 'text/html; charset=utf-8'},
        url='https://www.shop.example/item?token=private-query',
    )
    page = SimpleNamespace(
        url=navigation.url,
        goto=AsyncMock(return_value=navigation),
        on=MagicMock(),
        evaluate=AsyncMock(return_value=''),
        content=AsyncMock(return_value=PRODUCT_HTML),
    )
    context = SimpleNamespace(add_init_script=AsyncMock(), new_page=AsyncMock(return_value=page))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
    launch = AsyncMock(return_value=browser)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
    manager = MagicMock()
    manager.__aenter__.return_value = playwright
    monkeypatch.setattr(async_api, 'async_playwright', lambda: manager)
    return page, browser, launch


def test_shopify_success_short_circuits(monkeypatch, caplog):
    payload = {'product': {'title': 'Private product name', 'variants': [{'price': '42.00'}]}}
    get = MagicMock(return_value=response(PRODUCT_URL, json.dumps(payload),
                                          content_type='application/json; charset=utf-8'))
    monkeypatch.setattr(requests, 'get', get)

    assert scrape_item(PRODUCT_URL)['price'] == '42.00'
    get.assert_called_once()
    messages = scrape_messages(caplog)
    assert "stage=shopify outcome=ok" in messages
    assert "content_type='application/json'" in messages
    assert "parser='shopify'" in messages
    assert 'stage=http ' not in messages


@pytest.mark.parametrize(('shopify_body', 'expected'), [
    ('not-json', 'invalid_json'),
    ('[]', 'no_product'),
])
def test_shopify_fallback_and_partial_http_result(monkeypatch, caplog, shopify_body, expected):
    html = '<title>Shop</title><meta property="og:title" content="Private product name">'
    get = MagicMock(side_effect=[
        response(PRODUCT_URL, shopify_body, content_type='application/json'),
        response(PRODUCT_URL, html),
    ])
    monkeypatch.setattr(requests, 'get', get)

    assert scrape_item(PRODUCT_URL)['price'] is None
    assert get.call_count == 2
    messages = scrape_messages(caplog)
    assert f'stage=shopify outcome={expected}' in messages
    assert "stage=http outcome=ok" in messages
    assert "stage=summary outcome=partial" in messages
    assert "parser='extract_aritzia'" in messages
    assert "missing=['price'" in messages
    assert 'stage=chromium_launch' not in messages


@pytest.mark.parametrize('navigation_timeout', [False, True])
def test_blocked_http_then_chromium(monkeypatch, caplog, navigation_timeout):
    monkeypatch.setattr(requests, 'get', lambda *args, **kwargs: response(URL, 'blocked', status=403))
    page, browser, launch = mock_chromium(monkeypatch)
    if navigation_timeout:
        page.goto.side_effect = async_api.TimeoutError(URL)

    assert scrape_item(URL)['price'] == '42.00'
    launch.assert_awaited_once()
    browser.close.assert_awaited_once()
    messages = scrape_messages(caplog)
    assert 'stage=http outcome=suspected_block' in messages
    assert 'status=403' in messages
    assert 'stage=chromium_launch outcome=ok' in messages
    assert "reason='suspected_block'" in messages
    if navigation_timeout:
        assert 'stage=chromium_navigation outcome=timeout' in messages
    else:
        assert 'stage=chromium_navigation outcome=ok' in messages
        assert 'status=200' in messages
    assert "final_host='www.shop.example'" in messages
    assert "source='rendered_html'" in messages


@pytest.mark.parametrize('source', ['embedded_json', 'product_api'])
def test_empty_html_retries_and_logs_browser_payload(monkeypatch, caplog, source):
    html = '<title>Shop</title>'
    monkeypatch.setattr(requests, 'get', lambda *args, **kwargs: response(URL, html))
    page, _, _ = mock_chromium(monkeypatch)
    product = {'name': 'Private product name', 'price': '42.00', 'description': 'x' * 200}
    if source == 'embedded_json':
        page.evaluate.return_value = json.dumps({'props': {'pageProps': {'product': product}}})
    else:
        api_response = SimpleNamespace(
            status=200, headers={'content-type': 'application/json'},
            url='https://api.shop.example/products/item?token=private-query',
            text=AsyncMock(return_value=json.dumps(product)),
        )
        navigation = page.goto.return_value

        async def navigate(*args, **kwargs):
            event, handler = page.on.call_args.args
            assert event == 'response'
            await handler(api_response)
            return navigation

        page.goto.side_effect = navigate

    assert scrape_item(URL)['price'] == '42.00'
    messages = scrape_messages(caplog)
    assert 'stage=parse outcome=no_product' in messages
    assert "reason='empty_extraction'" in messages
    assert f"source='{source}'" in messages
    assert f"parser='{source}'" in messages


def test_launch_failure_is_logged_after_http_timeout(monkeypatch, caplog):
    monkeypatch.setattr(requests, 'get', MagicMock(side_effect=requests.Timeout(URL)))
    _, _, launch = mock_chromium(monkeypatch)
    launch.side_effect = async_api.Error(f'Could not launch for {URL}')

    with pytest.raises(async_api.Error):
        scrape_item(URL)

    messages = scrape_messages(caplog)
    assert 'stage=http outcome=timeout' in messages
    assert 'stage=chromium_launch outcome=error' in messages
    assert 'stage=summary outcome=error' in messages
