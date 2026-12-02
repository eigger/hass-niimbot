"""The LLM API (Assist / MCP Server tools) through a real Home Assistant."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

# Older Home Assistant releases import the conversation integration (and so need
# hassil) for the llm helper; without it the integration skips its LLM API.
pytest.importorskip("homeassistant.helpers.llm")

from homeassistant.core import Context, HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import area_registry as ar, device_registry as dr, llm  # noqa: E402
from PIL import Image  # noqa: E402

from custom_components.niimbot import llm_api  # noqa: E402
from custom_components.niimbot.config_flow import OptionsFlowHandler  # noqa: E402
from custom_components.niimbot.const import CONF_ALLOW_AI_PRINTING, DOMAIN  # noqa: E402
from custom_components.niimbot.llm_api import _GUIDE_ELEMENTS, _PRINTS  # noqa: E402
from custom_components.niimbot.niimprint.parser import NiimbotDevice  # noqa: E402
from custom_components.niimbot.services import send_print  # noqa: E402
from custom_components.niimbot.untrusted_render import POLICY  # noqa: E402
from tests.components.niimbot.conftest import (  # noqa: E402
    ADDRESS,
    ADDRESS_2,
    device_of,
    make_ble_device,
    setup_entry,
)

PAYLOAD = [{"type": "text", "value": "hi", "x": 0, "y": 0, "size": 20}]
META = {"printheadPixels": 384, "dpi": 203, "model": "B21"}


@pytest.fixture(autouse=True)
def sockets(socket_enabled):
    """The sandbox's child process uses socket pairs."""


@pytest.fixture(autouse=True)
def no_preview_wait(monkeypatch):
    """Most tests run several previews in a row."""
    monkeypatch.setattr(llm_api, "MIN_PREVIEW_INTERVAL_S", 0.0)


@pytest.fixture(autouse=True)
def bluetooth(enable_bluetooth):
    """The printer is in range for every print (setup still sees no advertisement)."""
    with (
        patch.object(
            llm_api,
            "require_ble_device",
            lambda hass, address: make_ble_device(address),
        ),
        patch(
            "custom_components.niimbot.services.require_ble_device",
            lambda hass, address: make_ble_device(address),
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def model_meta():
    with patch.object(NiimbotDevice, "get_model_meta", lambda self: META):
        yield


@pytest.fixture
def printed():
    """Replace the BLE transfer; each call is recorded."""
    calls: list[dict[str, Any]] = []

    async def fake_print(self, ble_device, image, **kwargs):
        calls.append({"size": image.size, **kwargs})
        return {"status": "ok", "duration": 1.5, "copies": kwargs["copies"]}

    with patch.object(NiimbotDevice, "print_image", fake_print):
        yield calls


async def allowed_entry(hass: HomeAssistant, **kwargs: Any):
    return await setup_entry(hass, options={CONF_ALLOW_AI_PRINTING: True}, **kwargs)


def ctx(user=None) -> llm.LLMContext:
    return llm.LLMContext(
        platform="test",
        context=Context(user_id=user.id) if user else Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def raw_call(hass, llm_context, tool: str, args: dict[str, Any]) -> Any:
    instance = await llm.async_get_api(hass, DOMAIN, llm_context)
    for candidate in instance.tools:
        if candidate.name == tool:
            return await candidate.async_call(
                hass, llm.ToolInput(tool_name=tool, tool_args=args), llm_context
            )
    raise AssertionError(tool)


async def call(hass: HomeAssistant, user, tool: str, **args: Any) -> dict[str, Any]:
    result = await raw_call(hass, ctx(user), tool, args)
    return result.data if hasattr(result, "data") else result


@dataclasses.dataclass
class FakeToolResult:
    data: dict[str, Any]
    error: bool = False


# ── registration, admin, feature detection ───────────────────────────────


async def test_api_is_registered_with_its_tools(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_entry(hass)
    apis = {api.id: api for api in llm.async_get_apis(hass)}
    assert apis[DOMAIN].name == "Niimbot"
    instance = await llm.async_get_api(hass, DOMAIN, ctx(hass_admin_user))
    tools = {tool.name: tool for tool in instance.tools}
    assert set(tools) == {"list_printers", "get_payload_guide", "print_label"}
    assert "list_printers" in instance.api_prompt
    assert all(tool.integration == DOMAIN for tool in tools.values())
    if hasattr(llm, "ToolAnnotations"):
        assert tools["list_printers"].annotations.read_only
        assert tools["get_payload_guide"].annotations.read_only
        assert tools["print_label"].annotations.destructive
        assert not tools["print_label"].annotations.read_only


@pytest.mark.parametrize("tool", ["list_printers", "get_payload_guide", "print_label"])
async def test_non_admins_are_refused(
    hass: HomeAssistant, hass_read_only_user, hass_admin_user, tool: str
) -> None:
    await setup_entry(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD} if tool == "print_label" else {}
    for user in (None, hass_read_only_user):
        with pytest.raises(HomeAssistantError, match="administrators only"):
            await call(hass, user, tool, **args)


async def test_printer_names_reach_the_description_of_admins_only(
    hass: HomeAssistant, hass_admin_user, hass_read_only_user
) -> None:
    await setup_entry(hass)

    async def description(user) -> str:
        instance = await llm.async_get_api(hass, DOMAIN, ctx(user))
        return next(t for t in instance.tools if t.name == "print_label").description

    assert ADDRESS in await description(hass_admin_user)
    assert "preview only" in await description(hass_admin_user)
    assert ADDRESS not in await description(hass_read_only_user)


async def test_tools_return_tool_result_when_home_assistant_has_it(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_entry(hass)
    monkeypatch.setattr(llm_api, "_ToolResult", FakeToolResult)
    context = ctx(hass_admin_user)
    for tool, args in (
        ("list_printers", {}),
        ("get_payload_guide", {}),
        (
            "print_label",
            {"printer": ADDRESS, "payload": PAYLOAD, "width": 100, "height": 50},
        ),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, FakeToolResult)
        assert isinstance(result.data, dict)


async def test_older_home_assistant_without_tool_result_or_annotations(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_entry(hass)
    monkeypatch.setattr(llm_api, "_ToolResult", None)
    result = await raw_call(hass, ctx(hass_admin_user), "list_printers", {})
    assert isinstance(result, dict)
    assert len(result["printers"]) == 1
    # No ToolAnnotations: the module attributes are None and the tools declare none.
    monkeypatch.delattr(llm, "ToolAnnotations", raising=False)
    monkeypatch.delattr(llm, "selector_serializer", raising=False)
    import importlib

    module = importlib.reload(llm_api)
    try:
        assert module._READ_ONLY_ANNOTATIONS is None
        assert module._DESTRUCTIVE_ANNOTATIONS is None
        instance = await module.NiimbotLLMAPI(
            hass=hass, id="x", name="x"
        ).async_get_api_instance(ctx(hass_admin_user))
        assert instance.custom_serializer is None or not hasattr(
            llm, "selector_serializer"
        )
        assert {tool.name for tool in instance.tools} == {
            "list_printers",
            "get_payload_guide",
            "print_label",
        }
    finally:
        monkeypatch.undo()
        importlib.reload(llm_api)


# ── list_printers ────────────────────────────────────────────────────────


async def test_list_printers_content(hass: HomeAssistant, hass_admin_user) -> None:
    entry = await allowed_entry(hass)
    other = await setup_entry(hass, address=ADDRESS_2)
    device = device_of(hass, ADDRESS, entry_id=entry.entry_id)
    area = ar.async_get(hass).async_create("Pantry")
    dr.async_get(hass).async_update_device(
        device.id, area_id=area.id, name_by_user="Pantry B21"
    )
    data = entry.runtime_data
    data.device._cloud_label_attrs = {
        "label_name": "Spice jar",
        "label_width_mm": 40.0,
        "label_height_mm": 30.0,
        "print_width_px": 320,
        "print_height_px": 240,
        "paper_type": 1,
    }
    sensors = data.device.ble_data.sensors
    sensors.update(
        battery=3,
        labels_remaining=80,
        labels_used=20,
        labels_total=100,
        ribbon_remaining=500,
        last_error="COVER_OPEN",
    )
    data.device.ble_data.model = "B21"

    result = await call(hass, hass_admin_user, "list_printers")
    by_address = {p["address"]: p for p in result["printers"]}
    assert set(by_address) == {ADDRESS, ADDRESS_2}
    printer = by_address[ADDRESS]
    assert printer["name"] == "Pantry B21"
    assert printer["device_id"] == device.id
    assert printer["area"] == "Pantry"
    assert printer["model"] == "B21"
    assert printer["dpi"] == 203
    assert printer["px_per_mm"] == 8.0
    assert printer["max_print_width_px"] == 384
    assert printer["ai_printing_allowed"] is True
    assert printer["battery"] == 3
    assert printer["last_error"] == "COVER_OPEN"
    assert printer["labels"] == {"remaining": 80, "used": 20, "total": 100}
    assert printer["ribbon"] == {"remaining": 500}
    assert printer["label"]["name"] == "Spice jar"
    assert printer["label"]["width_mm"] == 40.0
    assert printer["label"]["default_canvas_width_px"] == 320
    assert printer["label"]["paper_type"] == 1
    assert "available" in printer and "printing" in printer
    # The second printer: no label known, AI printing off.
    second = by_address[ADDRESS_2]
    assert second["ai_printing_allowed"] is False
    assert second["label"] is None and "label_note" in second
    assert other.entry_id != entry.entry_id

    filtered = await call(hass, hass_admin_user, "list_printers", query="pantry")
    assert [p["address"] for p in filtered["printers"]] == [ADDRESS]


# ── get_payload_guide ────────────────────────────────────────────────────


async def test_payload_guide(hass: HomeAssistant, hass_admin_user) -> None:
    await setup_entry(hass)
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    assert guide["colors"] == ["black", "white"]
    assert guide["default_font"] == "ppb.ttf"
    assert {"ppb.ttf", "rbm.ttf"} <= set(guide["fonts"])
    assert "203 dpi" in guide["units"]
    assert "plot" not in guide["all_types"]
    assert {"text", "qrcode", "barcode", "datamatrix", "dlimg"} <= set(
        guide["all_types"]
    )
    lines = {line.split(":")[0] for line in guide["elements"]}
    assert lines == set(_GUIDE_ELEMENTS)  # every guided key exists in imagespec's specs
    assert any("preview" in rule for rule in guide["rules"])
    # The guide's example is a valid payload.
    assert guide["example"]

    text = await call(hass, hass_admin_user, "get_payload_guide", element="text")
    assert text["type"] == "text"
    assert any(
        field["name"] == "value" and field.get("required") for field in text["fields"]
    )
    with pytest.raises(HomeAssistantError, match="disallowed"):
        await call(hass, hass_admin_user, "get_payload_guide", element="plot")


async def test_guide_keys_are_real_fields() -> None:
    from imagespec.registry import get_spec

    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        assert spec is not None, name
        for key in keys:
            assert spec.field(key) is not None, (name, key)


def test_policy_drops_only_plot() -> None:
    from imagespec.untrusted import ALLOWED_TYPES

    assert POLICY.user_agent == "HomeAssistant-niimbot"
    assert ALLOWED_TYPES - POLICY.allowed_types == {"plot"}


# ── print_label: preview ─────────────────────────────────────────────────


def decode(data_url: str) -> Image.Image:
    assert data_url.startswith("data:image/png;base64,")
    return Image.open(BytesIO(base64.b64decode(data_url.split(",", 1)[1])))


async def test_preview_renders_and_does_not_print(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await setup_entry(hass)  # AI printing off: preview still works
    result = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        width=200,
        height=80,
    )
    assert result["status"] == "preview"
    assert result["printer"] == ADDRESS
    assert result["canvas"] == {"width": 200, "height": 80}
    assert result["output"] == {"width": 200, "height": 80}
    image = decode(result["image"])
    assert image.size == (200, 80)
    # 1-bit: only black and white pixels.
    assert {color for _, color in image.convert("RGB").getcolors()} <= {
        (0, 0, 0),
        (255, 255, 255),
    }
    assert printed == []
    # The preview is on the printer's image entity too.
    image_data, _ = entry.runtime_data.image_coordinator.data
    assert image_data.content[:4] == b"\x89PNG"


async def test_preview_returned_to_the_agent_is_small(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_entry(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD, "width": 200, "height": 80}
    result = await call(hass, hass_admin_user, "print_label", **args)
    assert decode(result["image"]).mode == "1"  # 1-bit PNG, not RGB
    # A preview too large for the model's context is left out (the entity has it).
    monkeypatch.setattr(llm_api, "MAX_PREVIEW_DATA_URL", 10)
    result = await call(hass, hass_admin_user, "print_label", **args)
    assert result["status"] == "preview"
    assert "image" not in result
    assert any("too large" in w for w in result["warnings"])


async def test_preview_uses_the_cloud_label_size_and_rotates_the_whole_drawing(
    hass: HomeAssistant, hass_admin_user
) -> None:
    entry = await setup_entry(hass)
    entry.runtime_data.device._cloud_label_attrs = {
        "print_width_px": 300,
        "print_height_px": 100,
    }
    result = await call(
        hass, hass_admin_user, "print_label", printer=ADDRESS, payload=PAYLOAD
    )
    assert result["canvas"] == {"width": 300, "height": 100}
    rotated = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        rotate=90,
    )
    assert rotated["output"] == {"width": 100, "height": 300}
    assert decode(rotated["image"]).size == (100, 300)


async def test_preview_warns_when_the_label_size_is_unknown(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_entry(hass)
    result = await call(
        hass, hass_admin_user, "print_label", printer=ADDRESS, payload=PAYLOAD
    )
    assert result["canvas"] == {"width": 384, "height": 240}  # clamped to the printhead
    assert any("No label size" in w for w in result["warnings"])


async def test_image_input_becomes_one_dlimg(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_entry(hass)
    buffer = BytesIO()
    Image.new("RGB", (20, 10), "black").save(buffer, "PNG")
    url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    with patch.object(
        llm_api,
        "render_untrusted",
        AsyncMock(return_value=Image.new("RGB", (100, 50), "white")),
    ) as render:
        result = await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image=url,
            width=100,
            height=50,
        )
    assert result["status"] == "preview"
    payload = render.call_args.args[1]
    assert payload == [
        {
            "type": "dlimg",
            "x": 0,
            "y": 0,
            "xsize": 100,
            "ysize": 50,
            "url": url,
            "mode": "fit",
        }
    ]
    assert any("black and white" in w for w in result["warnings"])
    # Not an image.
    with pytest.raises(HomeAssistantError, match="must be an image"):
        await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image="data:text/plain;base64,aGk=",
        )
    with pytest.raises(HomeAssistantError, match="image"):
        await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image="http://x/a.png",
        )


async def test_payload_xor_image(hass: HomeAssistant, hass_admin_user) -> None:
    await setup_entry(hass)
    for args in ({}, {"payload": PAYLOAD, "image": "https://example.com/a.png"}):
        with pytest.raises(HomeAssistantError, match="exactly one"):
            await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **args)
    with pytest.raises(HomeAssistantError, match="empty"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, payload=[])


async def test_invalid_payloads_are_refused_before_any_render_or_ble(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    with patch.object(llm_api, "render_untrusted", AsyncMock()) as render:
        for payload, match in (
            ([{"type": "plot", "data": [{"entity": "sensor.x"}]}], "not allowed"),
            ([{"type": "shell"}], "not allowed"),
            ([{"type": "text", "x": 0}], "Invalid payload"),  # missing value
            (
                [
                    {
                        "type": "dlimg",
                        "x": 0,
                        "y": 0,
                        "xsize": 8,
                        "ysize": 8,
                        "url": "file:///etc/passwd",
                    }
                ],
                None,
            ),
        ):
            with pytest.raises(HomeAssistantError, match=match):
                await call(
                    hass,
                    hass_admin_user,
                    "print_label",
                    printer=ADDRESS,
                    payload=payload,
                    preview=False,
                )
    render.assert_not_called()
    assert printed == []
    assert _PRINTS not in hass.data or not hass.data[_PRINTS]


async def test_width_over_the_printhead_is_refused_before_connecting(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    with patch.object(llm_api, "render_untrusted", AsyncMock()) as render:
        for args in (
            {"width": 400, "height": 20},
            {
                "width": 20,
                "height": 400,
                "rotate": 90,
            },  # rotated: the printed width is 400
        ):
            with pytest.raises(HomeAssistantError, match="384px printhead"):
                await call(
                    hass,
                    hass_admin_user,
                    "print_label",
                    printer=ADDRESS,
                    payload=PAYLOAD,
                    preview=False,
                    **args,
                )
    render.assert_not_called()
    assert printed == []
    # A canvas the printhead can take is fine when rotated.
    ok = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        width=20,
        height=380,
        rotate=90,
    )
    assert ok["output"] == {"width": 380, "height": 20}


async def test_previews_are_rate_limited(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MIN_PREVIEW_INTERVAL_S", 5.0)
    await setup_entry(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD, "width": 50, "height": 30}
    await call(hass, hass_admin_user, "print_label", **args)
    with pytest.raises(HomeAssistantError, match="moments ago"):
        await call(hass, hass_admin_user, "print_label", **args)


async def test_unknown_printer_lists_the_candidates(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_entry(hass)
    with pytest.raises(HomeAssistantError, match="Available printers.*" + ADDRESS):
        await call(
            hass, hass_admin_user, "print_label", printer="nope", payload=PAYLOAD
        )


async def test_printer_resolves_by_device_id_and_name(
    hass: HomeAssistant, hass_admin_user
) -> None:
    entry = await setup_entry(hass)
    device = device_of(hass, ADDRESS, entry_id=entry.entry_id)
    for ref in (device.id, device.name, ADDRESS.replace(":", "").lower()):
        result = await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ref,
            payload=PAYLOAD,
            width=50,
            height=30,
        )
        assert result["printer"] == ADDRESS


# ── print_label: real printing ───────────────────────────────────────────


REAL = {"payload": PAYLOAD, "width": 200, "height": 80, "preview": False}


async def test_real_print_needs_the_opt_in(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await setup_entry(hass)
    with pytest.raises(HomeAssistantError, match="Allow AI printing"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_the_opt_in_is_read_from_the_options_only(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await setup_entry(hass, data={CONF_ALLOW_AI_PRINTING: True})
    assert llm_api.ai_printing_allowed(entry) is False
    with pytest.raises(HomeAssistantError, match="Allow AI printing"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []


async def test_the_opt_in_is_checked_again_at_print_time(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """Turned off while the label rendered: nothing is printed and the limit is refunded."""
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_revoke(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALLOW_AI_PRINTING: False}
        )
        return image

    with patch.object(llm_api, "render_untrusted", render_then_revoke):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "Allow AI printing" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]
    await hass.async_block_till_done()


async def test_an_unloaded_printer_is_not_printed_on(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_unload(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        await hass.config_entries.async_unload(entry.entry_id)
        return image

    with patch.object(llm_api, "render_untrusted", render_then_unload):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "not loaded" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]


async def _queued_print(hass, user, lock: asyncio.Lock) -> asyncio.Task:
    """Start a real print and return once it waits for `lock` (held by the test)."""
    task = asyncio.ensure_future(
        call(hass, user, "print_label", printer=ADDRESS, **REAL)
    )
    for _ in range(500):
        await asyncio.sleep(0.01)
        if lock._waiters:  # rendered, rate limit taken, now queued
            break
    assert lock._waiters, "the print never queued for the lock"
    assert not task.done()
    return task


@pytest.fixture
def connections():
    """The real print_image runs; any attempt to open a BLE connection is recorded."""
    attempts: list[str] = []

    def no_connect(self, ble_device, what, *args, **kwargs):
        attempts.append(what)
        raise ConnectionError("the printer must not be contacted")

    with patch.object(NiimbotDevice, "_operation", no_connect):
        yield attempts


async def test_the_opt_in_is_checked_again_under_the_printers_own_lock(
    hass: HomeAssistant, hass_admin_user, connections
) -> None:
    """Revoked while the job waited for the printer's lock (a status poll holds it):
    nothing is sent, the limit is refunded and the device is not left printing."""
    entry = await allowed_entry(hass)
    device = entry.runtime_data.device
    await device.lock.acquire()  # a poll of this printer is running
    try:
        task = await _queued_print(hass, hass_admin_user, device.lock)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALLOW_AI_PRINTING: False}
        )
    finally:
        device.lock.release()
    result = await task
    assert result["status"] == "failed"
    assert "Allow AI printing" in result["error"]
    assert connections == []  # never connected
    assert not hass.data[_PRINTS]  # refunded
    assert device.is_printing is False
    assert device.print_progress == 0.0
    assert device._print_start_time is None
    await hass.async_block_till_done()


async def test_a_printer_reloaded_while_queued_is_not_printed_on(
    hass: HomeAssistant, hass_admin_user, connections
) -> None:
    """Saving the options reloads the printer: a job queued on the old device must
    not print through it."""
    entry = await allowed_entry(hass)
    device = entry.runtime_data.device
    await device.lock.acquire()
    try:
        task = await _queued_print(hass, hass_admin_user, device.lock)
        await hass.config_entries.async_reload(entry.entry_id)
    finally:
        device.lock.release()
    result = await task
    assert result["status"] == "failed"
    assert result["error"]
    assert connections == []
    assert not hass.data[_PRINTS]
    assert device.is_printing is False
    await hass.async_block_till_done()


async def test_a_printer_replaced_while_queued_says_it_was_reloaded(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """Still loaded and still opted in, but on a new runtime: the old job is refused."""
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_swap(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        entry.runtime_data = dataclasses.replace(entry.runtime_data)
        return image

    with patch.object(llm_api, "render_untrusted", render_then_swap):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "reloaded" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]


async def test_print_image_runs_the_hook_under_the_lock_before_any_state_change(
    hass: HomeAssistant,
) -> None:
    entry = await allowed_entry(hass)
    device = entry.runtime_data.device
    seen: dict[str, Any] = {}

    def hook() -> None:
        seen["locked"] = device.lock.locked()
        seen["printing"] = device.is_printing
        raise HomeAssistantError("refused")

    with pytest.raises(HomeAssistantError, match="refused"):
        await device.print_image(
            make_ble_device(), Image.new("1", (8, 8)), 3, before_connect=hook
        )
    assert seen == {"locked": True, "printing": False}
    assert device.is_printing is False
    assert device._print_start_time is None
    assert not device.lock.locked()


async def test_the_print_action_passes_no_hook(hass: HomeAssistant) -> None:
    """niimbot.print behaves as before: no before_connect, progress reset first."""
    entry = await setup_entry(hass)
    seen: list[dict[str, Any]] = []

    async def fake_print(self, ble_device, image, **kwargs):
        seen.append(kwargs)
        return {"status": "ok", "duration": 1, "copies": kwargs["copies"]}

    with (
        patch.object(NiimbotDevice, "print_image", fake_print),
        patch.object(NiimbotDevice, "begin_print_progress") as begin,
    ):
        await send_print(
            hass, entry, Image.new("1", (8, 8)), density=3, label_type=None, copies=1
        )
    assert seen == [{"density": 3, "label_type": None, "copies": 1}]
    begin.assert_called_once()


async def test_real_print_with_the_opt_in(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    result = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        density=4,
        copies=2,
        **REAL,
    )
    assert result["status"] == "printed"
    assert result["copies"] == 2
    assert result["canvas"] == {"width": 200, "height": 80}
    assert result["duration_s"] == 1.5
    assert "image" not in result
    assert len(printed) == 1
    hook = printed[0].pop("before_connect")  # the re-check under the printer's lock
    assert callable(hook)
    assert printed == [
        {"size": (200, 80), "density": 4, "label_type": None, "copies": 2}
    ]


async def test_copies_are_capped(hass: HomeAssistant, hass_admin_user, printed) -> None:
    await allowed_entry(hass)
    with pytest.raises(HomeAssistantError, match="copies"):
        await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, copies=4, **REAL
        )
    assert printed == []


async def test_density_is_validated_before_connecting(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    with pytest.raises(HomeAssistantError):
        await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, density=19, **REAL
        )
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_real_prints_are_rate_limited_per_printer(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    await allowed_entry(hass, address=ADDRESS_2)
    await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    with pytest.raises(HomeAssistantError, match="moments ago"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    # A preview is not a print, and another printer has its own limit.
    await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        **{**REAL, "preview": True},
    )
    await call(hass, hass_admin_user, "print_label", printer=ADDRESS_2, **REAL)
    assert len(printed) == 2


async def test_failures_before_the_printer_started_refund_the_rate_limit(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await allowed_entry(hass)

    async def fail(self, ble_device, image, **kwargs):
        raise ConnectionError("no route")

    with patch.object(NiimbotDevice, "print_image", fail):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "no route" in result["error"]
    assert not hass.data[_PRINTS]  # refunded: nothing was printed

    ok_calls = []

    async def ok(self, ble_device, image, **kwargs):
        ok_calls.append(1)
        return {"status": "ok", "duration": 1, "copies": 1}

    with patch.object(NiimbotDevice, "print_image", ok):
        again = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert again["status"] == "printed"


async def test_failures_after_the_job_started_keep_the_rate_limit(
    hass: HomeAssistant, hass_admin_user
) -> None:
    entry = await allowed_entry(hass)

    async def fail_midway(self, ble_device, image, **kwargs):
        self.print_progress = 40.0  # labels may have come out
        raise ConnectionError("lost")

    with patch.object(NiimbotDevice, "print_image", fail_midway):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert entry.entry_id in hass.data[_PRINTS]
    with pytest.raises(HomeAssistantError, match="moments ago"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)


async def test_a_failed_render_refunds_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    with (
        patch.object(
            llm_api,
            "render_untrusted",
            AsyncMock(side_effect=HomeAssistantError("boom")),
        ),
        pytest.raises(HomeAssistantError, match="boom"),
    ):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert not hass.data[_PRINTS]
    result = await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert result["status"] == "printed"


async def test_printer_out_of_range_is_refused_without_using_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)

    def out_of_range(hass, address):
        raise HomeAssistantError("not in range")

    with (
        patch.object(llm_api, "require_ble_device", out_of_range),
        pytest.raises(HomeAssistantError, match="not in range"),
    ):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_wait_false_and_slow_prints_answer_in_progress(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await allowed_entry(hass)
    release = asyncio.Event()
    finished = []

    async def slow(self, ble_device, image, **kwargs):
        await release.wait()
        finished.append(1)
        return {"status": "ok", "duration": 1, "copies": 1}

    with patch.object(NiimbotDevice, "print_image", slow):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, wait=False, **REAL
        )
        assert result["status"] == "in_progress"
        release.set()
        for _ in range(100):
            await hass.async_block_till_done()
            if finished:
                break
            await asyncio.sleep(0.02)
    assert finished

    # With wait, a transfer that outlasts the timeout is still answered.
    monkeypatch.setattr(llm_api, "WAIT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(llm_api, "MIN_PRINT_INTERVAL_S", 0.0)
    hass.data[_PRINTS].clear()
    release.clear()
    with patch.object(NiimbotDevice, "print_image", slow):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
        assert result["status"] == "in_progress"
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)


# ── options flow ─────────────────────────────────────────────────────────


async def test_options_flow_has_the_ai_printing_option_off_by_default(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass)
    assert llm_api.ai_printing_allowed(entry) is False

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] == "form"
    schema = flow["data_schema"].schema
    key = next(k for k in schema if k == CONF_ALLOW_AI_PRINTING)
    assert key.default() is False

    done = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "scan_interval": 600,
            "keep_connection": False,
            "use_cloud_label_info": False,
            CONF_ALLOW_AI_PRINTING: True,
        },
    )
    assert done["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options[CONF_ALLOW_AI_PRINTING] is True
    assert llm_api.ai_printing_allowed(entry) is True


async def test_the_option_is_not_part_of_the_setup_flow() -> None:
    from custom_components.niimbot.config_flow import OPTIONS_SCHEMA

    assert CONF_ALLOW_AI_PRINTING not in {str(k) for k in OPTIONS_SCHEMA}
    assert OptionsFlowHandler is not None


async def test_the_options_form_does_not_pre_tick_the_opt_in_from_entry_data(
    hass: HomeAssistant,
) -> None:
    entry = await setup_entry(hass, data={CONF_ALLOW_AI_PRINTING: True})
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    key = next(k for k in flow["data_schema"].schema if k == CONF_ALLOW_AI_PRINTING)
    assert (key.description or {}).get("suggested_value") is not True
    assert key.default() is False
    assert llm_api.ai_printing_allowed(entry) is False
