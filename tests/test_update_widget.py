import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from oci_logan_mcp.cache import CacheManager
from oci_logan_mcp.client import OCILogAnalyticsClient
from oci_logan_mcp.read_only_guard import MUTATING_TOOLS
from oci_logan_mcp.saved_search import SavedSearchService
from oci_logan_mcp.saved_search_config import build_scope_filters, build_ui_config
from oci_logan_mcp.tools import get_tools
from tests.final_review_helpers import SEARCH, make_handlers, payload

WIDGET = "ocid1.managementsavedsearch.oc1..example"
ROOT = "ocid1.tenancy.oc1..example"
QUERY = "* | timestats span = 1hour count by Workload"


def widget_client(config):
    client = object.__new__(OCILogAnalyticsClient)
    client._service_lock = threading.RLock()
    client._rate_limiter = SimpleNamespace(acquire=AsyncMock(), reset=lambda: None)
    client._dashx_client = SimpleNamespace(
        get_management_saved_search=MagicMock(return_value=SimpleNamespace(
            headers={"etag": "widget-revision"},
            data=SimpleNamespace(id=WIDGET, display_name="Activity", provider_id="log-analytics",
                                 ui_config=config, data_config=[]),
        )),
        update_management_saved_search=MagicMock(return_value=SimpleNamespace(
            data=SimpleNamespace(id=WIDGET, display_name="Activity"),
        )),
    )
    return client


def test_mcp_schema_exposes_optional_widget_fields():
    schema = next(tool["inputSchema"] for tool in get_tools() if tool["name"] == "update_saved_search")
    assert schema["required"] == ["saved_search_id"]
    assert "table" in schema["properties"]["visualization_type"]["enum"]
    assert schema["properties"]["region"]["type"] == "string"


def test_update_saved_search_preserves_its_input_contract():
    tool = next(tool for tool in get_tools() if tool["name"] == "update_saved_search")
    schema = tool["inputSchema"]
    earlier_properties = {
        "saved_search_id",
        "display_name",
        "query",
        "description",
        "category",
        "confirmation_token",
        "confirmation_secret",
    }
    new_properties = {"visualization_type", "region"}

    assert earlier_properties | new_properties <= schema["properties"].keys()
    for name in earlier_properties:
        assert schema["properties"][name]["type"] == "string"
    assert schema["required"] == ["saved_search_id"]
    assert new_properties.isdisjoint(schema["required"])
    assert tool["name"] in MUTATING_TOOLS


@pytest.mark.asyncio
async def test_widget_update_requires_both_confirmation_factors(tmp_path):
    handlers = make_handlers(tmp_path)
    client = handlers.oci_client
    secret = "test-confirmation"
    handlers.secret_store.set_secret(secret)
    name = "update_saved_search"
    arguments = {"saved_search_id": SEARCH, "visualization_type": "line", "region": "us-phoenix-1"}

    preview = payload(await handlers.handle_tool_call(name, {
        **arguments, "confirmation_secret": secret,
    }))
    assert preview["status"] == "confirmation_required"
    assert "visualization_type: line" in preview["summary"]
    assert "region: us-phoenix-1" in preview["summary"]
    assert client.writes == []

    rejected = payload(await handlers.handle_tool_call(name, {
        **arguments, "confirmation_token": preview["confirmation_token"],
    }))
    assert rejected["status"] == "confirmation_failed"
    assert client.writes == []

    preview = payload(await handlers.handle_tool_call(name, arguments))
    confirmed = payload(await handlers.handle_tool_call(name, {
        **arguments,
        "confirmation_token": preview["confirmation_token"],
        "confirmation_secret": secret,
    }))
    assert confirmed["id"] == SEARCH
    assert client.writes == [("search", SEARCH)]
    saved = await client.get_saved_search(SEARCH)
    assert saved["ui_config"]["visualizationType"] == "line"
    assert saved["ui_config"]["scopeFilters"]["Region"]["values"][0]["value"] == "us-phoenix-1"


@pytest.mark.asyncio
async def test_widget_update_writes_same_id_and_preserves_query_and_compartment():
    scope = build_scope_filters("ocid1.compartment.oc1..example", ROOT)
    config = build_ui_config(QUERY, "area", scope)
    client = widget_client(config)
    result = await SavedSearchService(client, CacheManager()).update_search(
        WIDGET, visualization_type="table", region="us-phoenix-1",
    )
    call = client._dashx_client.update_management_saved_search
    call.assert_called_once()
    kwargs = call.call_args.kwargs
    assert kwargs["management_saved_search_id"] == WIDGET
    assert kwargs["if_match"] == "widget-revision"
    body = kwargs["update_management_saved_search_details"]
    assert body.data_config is None
    saved = body.ui_config
    assert saved["visualizationType"] == "summary_table"
    assert saved["queryString"] == QUERY
    assert saved["visualizationOptions"] == config["visualizationOptions"]
    assert saved["timeSelection"] == config["timeSelection"]
    for key in ("LogGroup", "ResourceCompartment"):
        assert saved["scopeFilters"][key] == scope[key]
        assert saved["scopeFilters"][key]["flags"]["IncludeSubCompartments"] is True
    assert saved["scopeFilters"]["Region"]["values"][0]["value"] == "us-phoenix-1"
    filters = saved["scopeFilters"]["filters"]
    assert [entry for entry in filters if entry["type"] == "Region"] == [saved["scopeFilters"]["Region"]]
    assert config["scopeFilters"]["Region"]["values"][0]["value"] == "us-ashburn-1"
    assert result["id"] == WIDGET


@pytest.mark.asyncio
async def test_widget_region_adds_scope_to_older_config():
    client = widget_client({"queryString": QUERY, "visualizationType": "line"})
    service = SavedSearchService(client, CacheManager())
    await service.update_search(WIDGET, region="us-phoenix-1")
    config = client._dashx_client.update_management_saved_search.call_args.kwargs[
        "update_management_saved_search_details"
    ].ui_config
    assert config["scopeFilters"]["Region"]["values"][0]["value"] == "us-phoenix-1"
    assert config["visualizationType"] == "line"


@pytest.mark.asyncio
@pytest.mark.parametrize("widget_id, options", [
    (WIDGET, {"visualization_type": "invalid-chart"}),
    (WIDGET, {"region": "phx"}),
    ("ocid1.loganalyticsscheduledtask.oc1..example", {"region": "us-phoenix-1"}),
])
async def test_invalid_widget_options_do_not_write(widget_id, options):
    client = widget_client({})
    with pytest.raises(ValueError):
        await SavedSearchService(client, CacheManager()).update_search(widget_id, **options)
    client._dashx_client.get_management_saved_search.assert_not_called()
    client._dashx_client.update_management_saved_search.assert_not_called()
