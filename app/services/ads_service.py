import re
from calendar import monthrange
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Product
from app.services import shopee_client

CAMPAIGN_PAGE_SIZE = 20
CAMPAIGN_ID_LIMIT = 5000  # Shopee's campaign list request sample.
CAMPAIGN_SETTING_LIMIT = 100


class AdsReportUnavailable(Exception):
    """Shopee returned an API error or an unexpected report shape."""


def shift_months(day: date, months: int) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def _objects(value):
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise AdsReportUnavailable()
    return value


def _report_response(result):
    if not isinstance(result, dict) or result.get("error") not in (None, "", "-") or "response" not in result:
        raise AdsReportUnavailable()
    return result["response"], result.get("warning") not in (None, "", "-")


async def _read(endpoint, token, shop_id, params):
    result = await shopee_client.shop_request(f"/api/v2/ads/{endpoint}", token, shop_id, params=params)
    return _report_response(result)


async def _campaign_performance(token, shop_id, ids, dates):
    pending = set(ids)
    while pending:
        result = await shopee_client.shop_request("/api/v2/ads/get_product_campaign_daily_performance", token, shop_id, params={
            "campaign_id_list": ",".join(str(i) for i in ids if i in pending), **dates,
        })
        if not isinstance(result, dict) or result.get("error") != "error_param":
            data, warning = _report_response(result)
            return data, set(ids) - pending, warning
        message = result.get("message")
        match = re.fullmatch(
            r"Wrong parameters\. campaign_id_list: has invalid product ads campaign ids- "
            r"(\[[0-9]+(?:, *[0-9]+)*\]|[0-9]+(?:, *[0-9]+)*);\s*",
            message if isinstance(message, str) else "",
        )
        # Only narrow a batch when Shopee identifies IDs from this exact request.
        reported = set(re.findall(r"[0-9]+", match[1])) if match else set()
        rejected = {i for i in pending if str(i) in reported}
        if not rejected or len(reported) != len(rejected):
            raise AdsReportUnavailable()
        pending -= rejected
    return [], set(ids), True


async def _campaign_index(token: str, shop_id: int):
    ids = {}
    warning = False
    while True:
        page, page_warning = await _read("get_product_level_campaign_id_list", token, shop_id, {
            "ad_type": "all", "offset": len(ids), "limit": CAMPAIGN_ID_LIMIT,
        })
        if not isinstance(page, dict) or page.get("shop_id") != shop_id:
            raise AdsReportUnavailable()
        entries = _objects(page.get("campaign_list"))
        page_ids = {row.get("campaign_id"): None for row in entries
                    if type(row.get("campaign_id")) is int and row["campaign_id"] > 0}
        has_next = page.get("has_next_page", len(entries) == CAMPAIGN_ID_LIMIT)
        if (len(page_ids) != len(entries) or len(entries) > CAMPAIGN_ID_LIMIT
                or not isinstance(has_next, bool) or (has_next and not entries)
                or any(campaign_id in ids for campaign_id in page_ids)):
            raise AdsReportUnavailable()
        ids.update(page_ids)
        warning |= page_warning
        if not has_next:
            break

    common = {}
    ordered = list(ids)
    for start in range(0, len(ordered), CAMPAIGN_SETTING_LIMIT):
        batch = ordered[start:start + CAMPAIGN_SETTING_LIMIT]
        data, settings_warning = await _read("get_product_level_campaign_setting_info", token, shop_id, {
            "campaign_id_list": ",".join(map(str, batch)), "info_type_list": "1",
        })
        if not isinstance(data, dict) or data.get("shop_id") != shop_id:
            raise AdsReportUnavailable()
        common.update({row["campaign_id"]: row["common_info"] for row in _objects(data.get("campaign_list"))
                       if type(row.get("campaign_id")) is int and row["campaign_id"] in batch
                       and isinstance(row.get("common_info"), dict)})
        warning |= settings_warning

    def priority(campaign_id):
        status = common.get(campaign_id, {}).get("campaign_status")
        return 0 if status == "ongoing" else 1 if status == "paused" else 2

    warning |= any(not common.get(campaign_id, {}).get("campaign_status") for campaign_id in ordered)
    return sorted(ordered, key=priority), common, warning


async def _catalog_products(session: AsyncSession, shop_id: int, item_ids: set[int]):
    # Use the listing total; missing values stay unknown rather than summing variants.
    if not item_ids:
        return {}
    rows = await session.scalars(select(Product).where(Product.shop_id == shop_id, Product.item_id.in_(item_ids)))
    return {product.item_id: product for product in rows}


async def _gms_report(session: AsyncSession, token: str, shop_id: int, dates: dict[str, str], offset: int):
    result = await shopee_client.shop_request(
        "/api/v2/ads/get_gms_campaign_performance", token, shop_id, method="POST", json=dates,
    )
    if isinstance(result, dict) and result.get("error") == "ads_error_product_gms_campaign_not_found":
        return {"campaign_id": None}
    summary, warning = _report_response(result)
    if (not isinstance(summary, dict) or type(summary.get("campaign_id")) is not int
            or summary["campaign_id"] <= 0 or not isinstance(summary.get("report"), dict)):
        raise AdsReportUnavailable()
    campaign_id = summary["campaign_id"]
    size = CAMPAIGN_PAGE_SIZE
    result = await shopee_client.shop_request(
        "/api/v2/ads/get_gms_item_performance", token, shop_id, method="POST",
        json={**dates, "campaign_id": campaign_id, "offset": offset, "limit": size},
    )
    page, page_warning = _report_response(result)
    if not isinstance(page, dict) or page.get("campaign_id") != campaign_id:
        raise AdsReportUnavailable()
    items = _objects(page.get("result_list"))
    has_next = page.get("has_next_page")
    if (type(has_next) is not bool or len(items) > size or (has_next and not items)
            or any(type(row.get("item_id")) is not int or row["item_id"] <= 0
                   or not isinstance(row.get("report"), dict) for row in items)):
        raise AdsReportUnavailable()
    return {
        "campaign_id": campaign_id, "summary": summary["report"], "items": items,
        "products": await _catalog_products(session, shop_id, {row["item_id"] for row in items}),
        "next_offset": offset + size if has_next else None, "warning": warning or page_warning,
    }


async def load_report(session: AsyncSession, token: str, shop_id: int, start: date, end: date,
                      view: str, offset: int, *, include_closed: bool = False):
    dates = {"start_date": start.strftime("%d-%m-%Y"), "end_date": end.strftime("%d-%m-%Y")}
    if view == "shop":
        data, warning = await _read("get_all_cpc_ads_daily_performance", token, shop_id, dates)
        return {"metrics": _objects(data), "warning": warning}

    if view == "gms":
        return await _gms_report(session, token, shop_id, dates, offset)

    ordered, common, warning = await _campaign_index(token, shop_id)
    if not include_closed:
        ordered = [i for i in ordered if common.get(i, {}).get("campaign_status") != "closed"]
    ids = ordered[offset:offset + CAMPAIGN_PAGE_SIZE]
    if not ids:
        return {"campaigns": [], "warning": warning}

    performance_data, rejected, metrics_warning = await _campaign_performance(token, shop_id, ids, dates)
    # Production returns a single shop object; the docs also show a list of shops.
    if isinstance(performance_data, dict):
        performance_data = [performance_data]
    shops = [shop for shop in _objects(performance_data) if shop.get("shop_id") == shop_id]
    if performance_data and not shops:
        raise AdsReportUnavailable()
    performance = {
        row["campaign_id"]: row
        for shop in shops for row in _objects(shop.get("campaign_list"))
        if type(row.get("campaign_id")) is int and row["campaign_id"] in ids and row["campaign_id"] not in rejected
    }

    items_by_campaign = {}
    for campaign_id in ids:
        linked = common.get(campaign_id, {}).get("item_id_list")
        if isinstance(linked, list) and all(type(item) is int and item > 0 for item in linked):
            items_by_campaign[campaign_id] = list(dict.fromkeys(linked))
    item_ids = {item for items in items_by_campaign.values() for item in items}
    products = await _catalog_products(session, shop_id, item_ids)
    return {
        "campaigns": [{
            "id": campaign_id,
            "name": common.get(campaign_id, {}).get("ad_name") or performance.get(campaign_id, {}).get("ad_name"),
            "status": common.get(campaign_id, {}).get("campaign_status"),
            "linked_items": items_by_campaign.get(campaign_id),
            "performance_unavailable": campaign_id in rejected,
            "metrics": _objects(performance[campaign_id].get("metrics_list")) if campaign_id in performance else [],
        } for campaign_id in ids],
        "products": products,
        "next_offset": offset + CAMPAIGN_PAGE_SIZE if offset + CAMPAIGN_PAGE_SIZE < len(ordered) else None,
        "warning": warning or metrics_warning or bool(rejected),
    }
