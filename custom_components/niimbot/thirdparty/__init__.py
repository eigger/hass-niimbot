"""BLE label printers of other brands, printed through the Niimbot actions.

``family_from_advertisement`` decides from a discovery which driver a printer
gets; the family is stored in the config entry (``printer_family``) so it does
not depend on the name a printer happens to advertise later. Entries without
the key are Niimbot printers, which keeps every existing entry unchanged.
"""

from __future__ import annotations

from collections.abc import Iterable

from .base import ThirdPartyPrinterDevice
from .escpos import EscPosLabelPrinter
from .gb01 import Gb01Printer
from .marklife import MarklifeP15Printer

FAMILY_NIIMBOT = "niimbot"

DRIVERS: dict[str, type[ThirdPartyPrinterDevice]] = {
    EscPosLabelPrinter.FAMILY: EscPosLabelPrinter,
    Gb01Printer.FAMILY: Gb01Printer,
    MarklifeP15Printer.FAMILY: MarklifeP15Printer,
}

# (name prefix, family). Checked before the Niimbot rules: some printers of
# other brands advertise the Niimbot service UUID as well.
NAME_PREFIXES: tuple[tuple[str, str], ...] = (
    ("MPT-II", EscPosLabelPrinter.FAMILY),
    # GB01 family ("cat printers"); only the X6h has been printed on.
    ("X6h", Gb01Printer.FAMILY),
    ("GB01", Gb01Printer.FAMILY),
    ("GB02", Gb01Printer.FAMILY),
    ("GB03", Gb01Printer.FAMILY),
    # Marklife P15 advertises the Niimbot service UUID: the name decides.
    ("P15_", MarklifeP15Printer.FAMILY),
)


def family_from_advertisement(
    name: str | None, service_uuids: Iterable[str] = ()
) -> str | None:
    """The third-party family of an advertisement, or None (Niimbot or unknown)."""
    upper = (name or "").upper()
    for prefix, family in NAME_PREFIXES:
        if upper.startswith(prefix.upper()):
            return family
    return None


def driver_for(family: str | None) -> type[ThirdPartyPrinterDevice] | None:
    """The device class of a stored family; None for Niimbot."""
    if not family or family == FAMILY_NIIMBOT:
        return None
    return DRIVERS.get(family)


__all__ = [
    "DRIVERS",
    "FAMILY_NIIMBOT",
    "ThirdPartyPrinterDevice",
    "driver_for",
    "family_from_advertisement",
]
