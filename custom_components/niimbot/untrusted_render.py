"""Home Assistant glue for rendering a payload a language model wrote.

The safety layer (static limits, public-only image fetching, the resource-limited
child process) lives in `imagespec.untrusted`; this module only supplies the
integration's policy and fonts, and turns its errors into `HomeAssistantError`.
Renders are always 1-bit black/white, like the trusted print path.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey
from imagespec import RenderError
from imagespec.untrusted import (
    ALLOWED_TYPES,
    DEFAULT_POLICY,
    Sandbox,
    validate_untrusted_payload,
)
from PIL import Image

from .const import DOMAIN

POLICY = replace(
    DEFAULT_POLICY,
    user_agent="HomeAssistant-niimbot",
    # Everything imagespec reviewed for untrusted use makes sense on a 1-bit
    # label except `plot`: it reads recorder history of any entity the agent
    # names and would put that sensor data on paper (and in the agent's
    # context through the preview). Labels are static, so it is left out;
    # that also means no recorder history has to be prefetched for the worker.
    allowed_types=ALLOWED_TYPES - {"plot"},
)
"""The untrusted-payload limits: imagespec's defaults minus `plot`, and our user agent."""

PALETTE = ["black", "white"]
DEFAULT_FONT = "ppb.ttf"
BACKGROUNDS = ("white", "black")

_SANDBOX: HassKey[Sandbox] = HassKey(f"{DOMAIN}_untrusted_sandbox")


def font_dirs(hass: HomeAssistant) -> list[str]:
    """Where fonts are looked up by file name: the integration's, then /config/www/fonts."""
    return [str(Path(__file__).with_name("fonts")), hass.config.path("www/fonts")]


def get_sandbox(hass: HomeAssistant) -> Sandbox:
    """The one sandbox of this Home Assistant instance (created on first use)."""
    if (sandbox := hass.data.get(_SANDBOX)) is None:
        sandbox = hass.data[_SANDBOX] = Sandbox(
            policy=POLICY, font_dirs=font_dirs(hass), default_font=DEFAULT_FONT
        )
    return sandbox


def canvas_of(width: int, height: int, rotate: int) -> tuple[int, int]:
    """The canvas the sandbox validates against (width x height, swapped for 90/270)."""
    return (height, width) if int(rotate) % 180 else (width, height)


async def render_untrusted(
    hass: HomeAssistant,
    payload: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    rotate: int = 0,
    background: str = "white",
) -> Image.Image:
    """Render an LLM-written payload in the sandbox (black/white, no dithering).

    `width` x `height` is the canvas the payload is drawn on; with rotate 90/270
    the whole drawing is rotated afterwards (rotate_mode "image"), so the label
    comes out `height` x `width`, as with the niimbot.print action.
    """
    try:
        # The cheap static checks first, so a refused payload never starts a process.
        validate_untrusted_payload(
            payload, False, canvas_of(width, height, rotate), POLICY
        )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    try:
        return await get_sandbox(hass).render(
            payload,
            width,
            height,
            palette=PALETTE,
            rotate=int(rotate),
            rotate_mode="image",
            background=background,
            dither=False,
        )
    except RenderError as err:  # SandboxError included
        raise HomeAssistantError(str(err)) from err
