import asyncio
import logging
import time
import uuid

import httpx

logger = logging.getLogger(__name__)

_COOKIE_NAME = "_website_session_7"
_BASE_URL = "https://www.enjoei.com.br"
_PAGES_URL = "https://pages.enjoei.com.br"
_SEARCH_URL = "https://enjusearch.enjoei.com.br/graphql-search-x"
_SEARCH_QUERY_ID = "a626b8fc399a43f5eddf80b59a473795"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_GLOBAL_TIMEOUT = 1800
_PAGE_SIZE = 20
_MAX_PAGES = 20


def _tracking_id() -> str:
    return f"{uuid.uuid4()}-{int(time.time() * 1000)}"


async def _get_csrf_token(client: httpx.AsyncClient) -> str | None:
    resp = await client.get(f"{_BASE_URL}/api/session/csrf_meta.json", params={"version": "v1"})
    if resp.status_code != 200:
        return None
    data = resp.json()
    return data.get("token")


async def _resolve_seller_id(client: httpx.AsyncClient, store_url: str) -> int | None:
    handle = store_url.rstrip("/").rsplit("/", 1)[-1]
    resp = await client.get(f"{_PAGES_URL}/stores/{handle}/v2.json")
    if resp.status_code != 200:
        return None
    return resp.json().get("seller_id")


async def _get_product_ids(client: httpx.AsyncClient, seller_id: int) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    after: str | None = None

    for _ in range(_MAX_PAGES):
        params = {
            "browser_id": _tracking_id(),
            "search_id": _tracking_id(),
            "first": _PAGE_SIZE,
            "new_buyer": "false",
            "operation_name": "searchProductsForStore",
            "query_id": _SEARCH_QUERY_ID,
            "search_context": "products_search_store_page_default",
            "search_source": "head:opensearch|tail:algolia",
            "seller_id": seller_id,
            "term": "",
            "user_id": seller_id,
        }
        if after:
            params["after"] = after

        resp = await client.get(_SEARCH_URL, params=params)
        if resp.status_code != 200:
            logger.warning(f"Search API returned {resp.status_code}")
            break

        products = resp.json().get("data", {}).get("seller", {}).get("search", {}).get("products", {})
        edges = products.get("edges", [])
        if not edges:
            break

        for edge in edges:
            pid = int(edge["node"]["id"])
            if pid not in seen:
                seen.add(pid)
                ids.append(pid)

        total = products.get("total", 0)
        if len(ids) >= total:
            break

        after = edges[-1]["cursor"]

    return ids


async def _get_boostable_products(client: httpx.AsyncClient, product_ids: list[int]) -> list[dict]:
    if not product_ids:
        return []

    boostable: list[dict] = []
    batch_size = 20
    for i in range(0, len(product_ids), batch_size):
        batch = product_ids[i:i + batch_size]
        ids_str = ",".join(str(pid) for pid in batch)
        resp = await client.get(
            f"{_BASE_URL}/api/megaphones/v2",
            params={"product_ids": ids_str, "version": "v2"},
        )
        if resp.status_code != 200:
            logger.warning(f"Megaphones API returned {resp.status_code}")
            continue
        data = resp.json()
        for product in data.get("products", []):
            if product.get("delay", 1) == 0:
                boostable.append({
                    "product_id": product["product_id"],
                    "current_price": product.get("price"),
                    "discount_price": product.get("price_to_increase_exposure"),
                })

    return boostable


async def _boost_product(
    client: httpx.AsyncClient,
    product_id: int,
    csrf_token: str,
    new_price: int | None = None,
) -> bool:
    payload = {"version": "v2", "product_id": product_id}
    if new_price is not None:
        payload["new_price"] = new_price

    resp = await client.post(
        f"{_BASE_URL}/api/megaphones",
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": csrf_token,
        },
        json=payload,
    )
    if resp.status_code == 200:
        if new_price is not None:
            logger.info(f"Boosted product {product_id} (accepted discount, new price {new_price})")
        else:
            logger.info(f"Boosted product {product_id}")
        return True
    logger.warning(f"Failed to boost {product_id}: {resp.status_code}")
    return False


async def _run_megafonar(
    store_url: str,
    cookie_value: str,
    excluded_ids: frozenset[int] = frozenset(),
    accept_discounts: bool = True,
) -> int:
    async with httpx.AsyncClient(
        headers={"User-Agent": _USER_AGENT},
        cookies={_COOKIE_NAME: cookie_value},
        follow_redirects=True,
        timeout=30.0,
    ) as client:
        csrf_token = await _get_csrf_token(client)
        if not csrf_token:
            logger.warning("Failed to get CSRF token — cookie expired?")
            return -1

        seller_id = await _resolve_seller_id(client, store_url)
        if not seller_id:
            logger.warning(f"Failed to resolve seller_id for {store_url}")
            return 0

        product_ids = await _get_product_ids(client, seller_id)
        if not product_ids:
            logger.warning(f"No products found on {store_url}")
            return 0

        if excluded_ids:
            before = len(product_ids)
            product_ids = [pid for pid in product_ids if pid not in excluded_ids]
            skipped = before - len(product_ids)
            if skipped:
                logger.info(f"Skipping {skipped} excluded product(s)")

        if not product_ids:
            logger.info("All products excluded, nothing to boost")
            return 0

        logger.info(f"Found {len(product_ids)} products, checking boost eligibility...")

        boostable = await _get_boostable_products(client, product_ids)
        if not boostable:
            logger.info("No products ready to boost (all on cooldown)")
            return 0

        logger.info(f"{len(boostable)} products ready to boost")

        count = 0
        for item in boostable:
            new_price = item["discount_price"] if accept_discounts else None
            if await _boost_product(client, item["product_id"], csrf_token, new_price):
                count += 1
                await asyncio.sleep(1.5)

        return count


async def executar_megafonar(
    store_url: str,
    cookie_value: str,
    excluded_ids: frozenset[int] = frozenset(),
    accept_discounts: bool = True,
) -> int:
    return await asyncio.wait_for(
        _run_megafonar(store_url, cookie_value, excluded_ids, accept_discounts),
        timeout=_GLOBAL_TIMEOUT,
    )
