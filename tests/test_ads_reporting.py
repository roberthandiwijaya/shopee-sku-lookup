from datetime import datetime
from unittest.mock import AsyncMock, call

import pytest
import httpx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import settings
from app.main import app
from app.models.product import DashboardUser, Product
from app.routers import dashboard
from app.services import shopee_client
from app.services.shopee_client import shop_request
from tests.conftest import TestSession


@pytest.fixture(autouse=True)
def ads_dependencies(monkeypatch):
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 9, 12, tzinfo=tz)

    monkeypatch.setattr(dashboard, "datetime", FixedTime)
    monkeypatch.setattr(settings, "shopee_shop_id", 1)
    token = AsyncMock(return_value="test-token")
    upstream = AsyncMock()
    monkeypatch.setattr(dashboard, "get_valid_token", token)
    monkeypatch.setattr(shopee_client, "shop_request", upstream)
    return token, upstream


async def test_ads_requires_existing_admin(logged_in_client, ads_dependencies, monkeypatch):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as guest:
        assert (await guest.get("/ads")).headers["location"] == "/login"
        assert 'href="/ads"' not in (await guest.get("/linked-products")).text
    monkeypatch.setattr(settings, "catalog_export_admin_usernames", ["someone-else"])
    for view in ("campaigns", "gms"):
        assert (await logged_in_client.get(f"/ads?view={view}")).status_code == 403
    assert 'href="/ads"' not in (await logged_in_client.get("/")).text
    monkeypatch.setattr(settings, "catalog_export_admin_usernames", ["admin"])
    async with TestSession() as session:
        user = await session.scalar(select(DashboardUser).where(DashboardUser.username == "admin"))
        user.must_change_password = True
        await session.commit()
    assert (await logged_in_client.get("/ads")).status_code == 403
    for mock in ads_dependencies:
        mock.assert_not_awaited()


async def test_shop_report_at_six_month_boundary(logged_in_client, ads_dependencies):
    token, upstream = ads_dependencies
    upstream.return_value = {"response": [{"date": "09-06-2026", "expense": 126.25, "broad_roas": 4.25}]}
    assert 'href="/ads"' in (await logged_in_client.get("/")).text
    response = await logged_in_client.get("/ads?start=2026-06-09&end=2026-07-09")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "09-06-2026" in response.text and "126.25" in response.text and "4.25" in response.text
    assert 'id="cpc-trend" hidden' in response.text and 'id="cpc-daily-table"' in response.text
    assert 'plotly.js-basic-dist-min@' in response.text
    assert 'ads-panel' not in response.text  # EasyList hides this class.
    token.assert_awaited_once_with(1)
    upstream.assert_awaited_once_with(
        "/api/v2/ads/get_all_cpc_ads_daily_performance", "test-token", 1,
        params={"start_date": "09-06-2026", "end_date": "09-07-2026"},
    )


@pytest.mark.parametrize("mode, status", [("ok", 200), ("not-found", 200), ("wrong-id", 502)])
async def test_gms_report_with_current_stock(logged_in_client, ads_dependencies, seed_products, mode, status):
    _, upstream = ads_dependencies
    async with TestSession() as session:
        products = (await session.scalars(select(Product).where(Product.item_id.in_([1001, 1002, 1003])))).all()
        for product in products:
            if product.item_id == 1001:
                product.stock = 0
            elif product.item_id == 1002:
                product.stock = None
            else:
                product.shop_id = 2
        await session.commit()
    upstream.side_effect = [
        {"error": "ads_error_product_gms_campaign_not_found"},
    ] if mode == "not-found" else [
        {"response": {"campaign_id": 123, "report": {"broad_order": 26, "broad_order_amount": 33}}},
        {"response": {"campaign_id": 456 if mode == "wrong-id" else 123, "result_list": [
            {"item_id": item_id, "report": {"expense": 52.25}} for item_id in (1001, 1002, 1003)
        ], "total": 45, "has_next_page": True}},
    ]
    response = await logged_in_client.get("/ads?view=gms&offset=20&start=2026-12-03&end=2026-12-09")
    assert response.status_code == status
    dates = {"start_date": "03-12-2026", "end_date": "09-12-2026"}
    assert upstream.await_args_list[0] == call(
        "/api/v2/ads/get_gms_campaign_performance", "test-token", 1, method="POST", json=dates,
    )
    if mode == "not-found":
        assert upstream.await_count == 1 and "Shopee tidak mengembalikan campaign GMS" in response.text
    else:
        assert upstream.await_args_list[1] == call(
            "/api/v2/ads/get_gms_item_performance", "test-token", 1, method="POST",
            json={**dates, "campaign_id": 123, "offset": 20, "limit": 20},
        )
    if mode == "ok":
        for value in ("GMS #123", "Konversi dari iklan", "Produk terjual", ">26<", ">33<", "52.25",
                      "SPREI Aurora", "0 pcs", "BEDCOVER Aurora", "Stok tidak tersedia", "Produk 1003",
                      "view=gms&amp;start=2026-12-03&amp;end=2026-12-09&amp;offset=40"):
            assert value in response.text
        assert "Solo Product ZZ-9001" not in response.text
        assert '<html lang="id">' in response.text
        assert 'aria-label="Performa per produk dan stok" aria-describedby="ads-table-help"' in response.text
        assert '<th scope="row" class="ads-product' in response.text
        assert 'rel="next"' in response.text
        assert response.text.count('plotly.js-basic-dist-min@') == 1
        assert 'id="gms-products" hidden' in response.text
        assert 'href="#gms-products-table"' in response.text
        assert 'data-item-id="1001"' in response.text
        assert 'value="broad_order_amount"' in response.text
        assert 'data-metric="broad_roi"' in response.text
    else:
        assert 'plotly.js-basic-dist-min@' not in response.text


@pytest.mark.parametrize("query", [
    "start=2026-06-08&end=2026-06-09",
    "start=2026-06-09&end=2026-07-10",
    "start=2026-12-09&end=2026-12-09",
    "start=2026-12-09&end=2026-12-10",
    "start=invalid",
    "view=invalid",
    "offset=-1",
])
async def test_invalid_filters_do_not_call_shopee(logged_in_client, ads_dependencies, query):
    response = await logged_in_client.get(f"/ads?{query}")
    assert response.status_code == 400
    for mock in ads_dependencies:
        mock.assert_not_awaited()


async def test_campaign_priority_applies_before_pagination(logged_in_client, ads_dependencies):
    _, upstream = ads_dependencies
    statuses = {n: "closed" for n in range(1, 104)}
    statuses.update({104: "paused", 105: "ongoing"})

    expected_ids = [105, 104]

    async def shopee_response(path, token, shop, *, params):
        if path.endswith("get_product_level_campaign_id_list"):
            # Shopee can return another page even when the first is shorter than requested.
            first = params["offset"] == 0
            assert params["offset"] in (0, 103)
            ids = range(1, 104) if first else (104, 105)
            return {"response": {"shop_id": shop, "has_next_page": first,
                                 "campaign_list": [{"campaign_id": n} for n in ids]}}
        ids = [int(n) for n in params["campaign_id_list"].split(",")]
        if path.endswith("get_product_level_campaign_setting_info"):
            assert len(ids) <= 100
            return {"response": {"shop_id": shop, "campaign_list": [
                {"campaign_id": n, "common_info": {"campaign_status": statuses[n], "ad_name": f"Campaign {n}"}}
                for n in reversed(ids)
            ]}}
        assert path.endswith("get_product_campaign_daily_performance")
        assert ids == expected_ids
        return {"response": []}

    upstream.side_effect = shopee_response
    response = await logged_in_client.get("/ads?view=campaigns")
    assert response.status_code == 200
    html = response.text
    assert html.index("Campaign 105 ·") < html.index("Campaign 104 ·")
    assert "Campaign 1 ·" not in html and "offset=20" not in html

    expected_ids = [105, 104, *range(1, 19)]
    all_campaigns = await logged_in_client.get("/ads?view=campaigns&include_closed=1")
    assert all_campaigns.status_code == 200
    html = all_campaigns.text
    assert html.index("Campaign 105 ·") < html.index("Campaign 104 ·") < html.index("Campaign 1 ·")
    assert "Campaign 19 ·" not in html and "offset=20" in html

    expected_ids = list(range(19, 39))
    assert "offset=20&amp;include_closed=1" in html
    second = await logged_in_client.get("/ads?view=campaigns&offset=20&include_closed=1")
    assert second.status_code == 200
    assert "Campaign 19 ·" in second.text and "Campaign 105 ·" not in second.text


@pytest.mark.parametrize("rejection, status", [("9", 200), ("[7, 9]", 200), ("999", 502), ("[7][9]", 502)])
async def test_campaign_report_recovers_from_rejected_performance_ids(
    logged_in_client, ads_dependencies, seed_products, rejection, status,
):
    _, upstream = ads_dependencies
    upstream.side_effect = [
        {"response": {"shop_id": 1, "campaign_list": [{"campaign_id": 7}, {"campaign_id": 9}]}},
        {"response": {"shop_id": 1, "campaign_list": [
            {"campaign_id": 7, "common_info": {"campaign_status": "ongoing", "item_id_list": []}},
            {"campaign_id": 9, "common_info": {"campaign_status": "paused", "item_id_list": [1001]}},
        ]}},
        {"error": "error_param", "message": f"Wrong parameters. campaign_id_list: has invalid product ads campaign ids- {rejection};"},
    ] + ([{"response": {"shop_id": 1, "campaign_list": [{"campaign_id": 7, "metrics_list": [
        {"date": "08-12-2026", "expense": 52.25},
    ]}]}}] if rejection == "9" else [])
    response = await logged_in_client.get("/ads?view=campaigns")
    assert response.status_code == status
    assert upstream.await_count == (4 if rejection == "9" else 3)
    if status == 200:
        assert "SPREI Aurora" in response.text and "12 pcs" in response.text
        assert "Performa harian tidak tersedia untuk campaign ini." in response.text
        assert "Sebagian data Shopee mungkin tidak lengkap." in response.text
    assert 'id="campaign-9"' not in response.text
    if rejection == "9":
        assert 'id="campaign-7" hidden' in response.text
        assert "52.25" in response.text
        assert upstream.await_args.kwargs["params"]["campaign_id_list"] == "7"


@pytest.mark.parametrize("single_shop_object", [False, True])
async def test_campaign_report_keeps_product_stock_and_metrics_separate(
    logged_in_client, ads_dependencies, seed_products, single_shop_object,
):
    _, upstream = ads_dependencies
    async with TestSession() as session:
        rows = (await session.scalars(select(Product).where(Product.item_id.in_([1001, 1002, 1003])))).all()
        by_id = {p.item_id: p for p in rows}
        by_id[1001].stock = 0
        by_id[1002].stock = None
        by_id[1003].shop_id = 2
        await session.commit()
    performance = {"shop_id": 1, "campaign_list": [{"campaign_id": 7, "metrics_list": [
        {"date": "08-12-2026", "expense": 52.25, "broad_roi": 2.75},
    ]}]}
    upstream.side_effect = [
        {"response": {"shop_id": 1, "has_next_page": False,
                      "campaign_list": [{"campaign_id": 7}, {"campaign_id": 9}]}},
        {"response": {"shop_id": 1, "campaign_list": [
            {"campaign_id": 9, "common_info": {"ad_name": "Kampanye Tanpa Produk", "item_id_list": []}},
            {"campaign_id": 7, "common_info": {"ad_name": "Aurora Campaign", "item_id_list": [1001, 1002, 1003]}},
        ]}},
        {"response": performance if single_shop_object else [
            performance,
            {"shop_id": 2, "campaign_list": [{"campaign_id": 7, "metrics_list": [{"expense": 99999}]}]},
        ]},
    ]
    response = await logged_in_client.get("/ads?view=campaigns&start=2026-12-03&end=2026-12-09")
    assert response.status_code == 200, response.text
    for text in ("Aurora Campaign", "52.25", "2.75", "SPREI Aurora", "0 pcs", "BEDCOVER Aurora",
                 "Stok tidak tersedia", "Produk 1003", "Kampanye Tanpa Produk"):
        assert text in response.text
    group = response.text.split('<details', 1)[1].split('</details>', 1)[0]
    assert "3 produk" in group and '" open>' in group
    assert 'id="campaign-7" hidden' in group and 'href="#campaign-7-table"' in group
    assert 'data-metric="broad_roi"' in group and 'value="broad_roi"' in group
    assert 'id="campaign-9"' not in response.text  # No daily metrics for this campaign.
    assert response.text.count('plotly.js-basic-dist-min@') == 1
    assert "SPREI Aurora" in group and "BEDCOVER Aurora" in group and "Produk 1003" in group
    assert "Solo Product ZZ-9001" not in response.text and "99999" not in response.text
    assert upstream.await_args_list == [
        call("/api/v2/ads/get_product_level_campaign_id_list", "test-token", 1,
             params={"ad_type": "all", "offset": 0, "limit": 5000}),
        call("/api/v2/ads/get_product_level_campaign_setting_info", "test-token", 1,
             params={"campaign_id_list": "7,9", "info_type_list": "1"}),
        call("/api/v2/ads/get_product_campaign_daily_performance", "test-token", 1,
             params={"campaign_id_list": "7,9", "start_date": "03-12-2026", "end_date": "09-12-2026"}),
    ]


@pytest.mark.parametrize(("performance", "status"), [([], 200), ([{"shop_id": 2, "campaign_list": []}], 502)])
async def test_campaign_page_with_missing_settings(logged_in_client, ads_dependencies, performance, status):
    _, upstream = ads_dependencies
    upstream.side_effect = [
        {"response": {"shop_id": 1, "campaign_list": [{"campaign_id": n} for n in range(1, 21)]}},
        {"response": {"shop_id": 1, "campaign_list": []}},
        {"response": performance},
    ]
    response = await logged_in_client.get("/ads?view=campaigns")
    assert response.status_code == status
    if status == 200:
        assert "offset=20" not in response.text and "Data tautan produk tidak tersedia" in response.text
        assert "Sebagian data Shopee mungkin tidak lengkap." in response.text
    else:
        assert "Laporan Shopee tidak tersedia" in response.text


@pytest.mark.parametrize(("payload", "status", "message"), [
    ({"response": []}, 200, "Tidak ada data performa"),
    ({"error": "error_permission", "message": "private upstream details"}, 502, "Laporan Shopee tidak tersedia"),
    ({"response": {"unexpected": True}}, 502, "Laporan Shopee tidak tersedia"),
])
async def test_shop_empty_and_api_errors_are_distinct(logged_in_client, ads_dependencies, payload, status, message):
    _, upstream = ads_dependencies
    upstream.return_value = payload
    response = await logged_in_client.get("/ads")
    assert response.status_code == status
    assert message in response.text and "private upstream details" not in response.text


async def test_missing_shopee_token_does_not_call_ads(logged_in_client, ads_dependencies):
    token, upstream = ads_dependencies
    token.return_value = None
    response = await logged_in_client.get("/ads")
    assert response.status_code == 503
    assert "otorisasi Shopee" in response.text
    upstream.assert_not_awaited()


async def test_signed_shopee_request_rejects_non_object_json_without_logging_token(monkeypatch, caplog):
    client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    monkeypatch.setattr(shopee_client.httpx, "AsyncClient", lambda **kw: client_cls(transport=transport, **kw))
    caplog.set_level("INFO")
    with pytest.raises(ValueError):
        await shop_request("/api/v2/ads/get_all_cpc_ads_daily_performance", "test-sensitive-token", 1)
    assert "test-sensitive-token" not in caplog.text
