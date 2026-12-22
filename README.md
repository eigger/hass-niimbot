<!-- hass-standards:header:start -->
# Niimbot for Home Assistant

A Home Assistant custom integration that prints labels on Niimbot Bluetooth printers using imagespec layouts.

**English** | [한국어](README.ko.md)

<!-- hass-standards:badges:start -->
[![Release](https://img.shields.io/github/v/release/eigger/hass-niimbot?style=flat)](https://github.com/eigger/hass-niimbot/releases)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5?style=flat)](#installation)
[![Home Assistant minimum](https://img.shields.io/badge/HA-%E2%89%A5%202026.8.0-41BDF5?style=flat)](hacs.json)
[![Tests](https://img.shields.io/github/actions/workflow/status/eigger/hass-niimbot/tests.yml?branch=master&style=flat&label=Tests)](https://github.com/eigger/hass-niimbot/actions/workflows/tests.yml)
[![Validate](https://img.shields.io/github/actions/workflow/status/eigger/hass-niimbot/validate.yml?branch=master&style=flat&label=Validate)](https://github.com/eigger/hass-niimbot/actions/workflows/validate.yml)
[![License](https://img.shields.io/github/license/eigger/hass-niimbot?style=flat)](LICENSE)
[![Downloads](https://img.shields.io/github/downloads/eigger/hass-niimbot/latest/total?style=flat&color=41BDF5&label=Downloads)](https://github.com/eigger/hass-niimbot/releases)
<!-- hass-standards:badges:end -->
<!-- hass-standards:header:end -->

| B1 / B1 Pro | B21 Pro | D110 |
|---|---|---|
| <img src="docs/images/b1.jpg" width="280" alt="B1 / B1 Pro"> | <img src="docs/images/b21pro.jpg" width="280" alt="B21 Pro"> | <img src="docs/images/d110.jpg" width="280" alt="D110"> |

## Requirements

- **Home Assistant:** 2026.8.0 or later.
- **Python:** 3.14.2 or later (required by Home Assistant 2026.8).
- **Bluetooth:** A connectable Home Assistant Bluetooth adapter or an active ESPHome Bluetooth proxy.
- **Device:** A supported Niimbot BLE printer.

## Installation

<!-- hass-standards:installation:start -->
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=eigger&repository=hass-niimbot)
<!-- hass-standards:installation:end -->

1. Click the badge above to open the repository in Marketplace.
2. If you need to add it yourself, go to **Settings → Marketplace → Add from link** and enter <https://github.com/eigger/hass-niimbot>. Connect GitHub if prompted.
3. Select **Install**. Restart Home Assistant if prompted, then continue to [Configuration](#configuration).

## Configuration

Turn the printer on, wake it and disconnect the NIIMBOT phone app. Select **Settings → Devices & services → Add integration → Niimbot** and choose a discovered printer.

See [Bluetooth proxy setup](https://github.com/eigger/blesession/blob/main/docs/bluetooth.md), [Niimbot setup](docs/setup.md#bluetooth-connection) and [troubleshooting](docs/troubleshooting.md).

## Quick start

Enable **Fetch Label Info Online** in the integration options to automatically use the loaded label's size after a successful lookup. Run this from **Developer tools → Actions** and replace the target with your printer:

```yaml
action: niimbot.print
target:
  device_id: <your device>
data:
  payload:
    - type: text
      value: Hello World!
      x: 10
      y: 10
      size: 28
```

See [payload guide](docs/payload.md) and [examples](examples/README.md) for more print and automation recipes. See [Actions](docs/actions.md) for parameters and [imagespec's element reference](https://github.com/eigger/imagespec/blob/main/docs/elements.md) for payload syntax.

<a name="ai-agents-mcp"></a>

## AI agents / MCP

The integration registers a **Niimbot** LLM API, so an AI agent can see your label printers, design a label and preview it. Enable it in either place:

- **Assist:** Settings > Voice assistants > your assistant > *Control Home Assistant* > add **Niimbot**.
- **MCP Server:** add the [Model Context Protocol Server](https://www.home-assistant.io/integrations/mcp_server/) integration and select **Niimbot** as an exposed API (the API-specific endpoint is `/api/mcp/niimbot`).

Tools: `list_printers` (printers, label size, supplies, battery, last error), `get_payload_guide` (the element reference for 1-bit black and white labels) and `print_label`.

- **Administrators only.** Every tool checks that the caller is an active administrator.
- **Preview first.** `print_label` renders only and returns the picture by default (`preview=true`). Nothing is printed until the agent repeats the call with `preview=false`.
- **Printing is opt-in per printer.** Printing consumes labels and cannot be undone, so *Allow AI printing* (Settings > Devices & services > Niimbot > Configure) is **off** by default. While it is off an agent can still list printers and preview.
- **Limits.** At most 3 copies per call, one print per printer every 30 s (one preview every 5 s). A label wider than the printhead is refused before the printer is contacted.
- **Untrusted payloads.** What an agent writes is rendered in a resource-limited child process with a reduced element set (everything except `plot`), no local files and only public `https` images.

<a name="important-limits"></a>

## Important limitations

B1, B1 Pro, B2 Pro, B21 Pro, B21S, B21-C2B (model ID 771 only), D11, D101, D110 and D110_M have been reported working. Most reports cover specific firmware, so check [confirmed printers](docs/devices.md#confirmed-printers) for the versions and connection types; other models and firmware may behave differently. B21-C2B model ID 771 currently supports one copy per print job. See [model settings and label sizing](docs/label-sizing.md) and the [full device reference](docs/devices.md).

Online label lookup is optional and off by default. When enabled, only the label product barcode is sent to NIIMBOT's catalogue. If lookup fails, specify dimensions explicitly: the legacy `400×240` px fallback does not fit every roll. A reported BLE success does not verify physical print quality.

<a name="documentation-and-support"></a>

## Documentation

- [Documentation index](docs/README.md)
- [Setup and options](docs/setup.md)
- [Troubleshooting](docs/troubleshooting.md) ([한국어](docs/ko/troubleshooting.md))
- [Development and tests](CONTRIBUTING.md)

<!-- hass-standards:support:start -->
## Support

- [Issues](https://github.com/eigger/hass-niimbot/issues): Report bugs or request features.
- [Discussions](https://github.com/eigger/hass-niimbot/discussions): Ask questions and share your experience.
<!-- hass-standards:support:end -->

<!-- hass-standards:related-projects:start -->
## Related Projects

- [imagespec](https://github.com/eigger/imagespec): payload renderer and element reference
- [niimblue](https://github.com/MultiMote/niimblue): Niimbot protocol implementation
- [Stash](https://github.com/eigger/stash): inventory manager with Niimbot printing support
<!-- hass-standards:related-projects:end -->

<!-- hass-standards:license:start -->
## License

Released under the [MIT License](LICENSE).
<!-- hass-standards:license:end -->
