# Printers of other brands

Some BLE label printers that are not Niimbot devices can print through the
same `niimbot.print` action. The payload, rendering, preview, image entity,
diagnostics (Last Error, Last Failure, Error Count) and the AI tools work the
same way; only the job sent to the printer differs.

A driver is chosen once, when the printer is added: the config entry stores it
as `printer_family`. Entries without that key are Niimbot printers, so
existing installations are unchanged.

What these printers do not have:

- no status poll: Home Assistant never connects except to print, so the
  printer can sleep and no proxy slot is held between jobs;
- no battery, density/speed/label-type report, auto-shutdown, connection
  sound, RFID, calibration, test page or printer reset entities;
- `keep_connection` and the cloud label lookup have no effect.

## ESC/POS: MPT-II

| Item           | Value                                                   |
| -------------- | ------------------------------------------------------- |
| Discovery      | advertised name `MPT-II*`                               |
| GATT           | service `18f0`, characteristic `2af1`, write with response |
| Printhead      | 384 px (48 mm, 203 dpi)                                 |
| Density        | 1 only (the printer has no density command)             |
| Label types    | 1 (gap), 3 (continuous)                                 |

The label goes as a raster image (`GS v 0`, strips of 64 rows); the printer's
text mode cannot print umlauts. With label type 1, `GS FF` after each copy
feeds to the top of the next label, and `ESC J` feeds the gap to the tear bar
at the end. Tested: MPT-II with 40 mm labels and a 2 mm gap, over the Home
Assistant adapter and an ESPHome Bluetooth proxy.

A 40 x 36 mm label with text:

```yaml
action: niimbot.print
target:
  device_id: <MPT-II device>
data:
  width: 360
  height: 288
  payload:
    - type: text
      value: "Kabel"
      x: 10
      y: 10
      size: 60
```

## GB01 family ("cat printer"): X6h

| Item           | Value                                                   |
| -------------- | ------------------------------------------------------- |
| Discovery      | advertised name `X6h*`, `GB01*`, `GB02*`, `GB03*`       |
| GATT           | service `ae30`: `ae01` write without response, `ae02` notify |
| Printhead      | 384 px (48 mm, 203 dpi), narrower images are centred    |
| Density        | 1-3 (heat energy 0x4000 / 0x8000 / 0xC000), default 2   |
| Label types    | 3 (continuous roll)                                     |

Before the job the driver asks for the status and sends nothing unless the
printer reports ready (paper, lid, temperature). The rows are packed into
MTU-sized writes without splitting a command; when the printer asks for a
pause (`AE 10`) the driver waits for `AE 00`. A second status request at the
end returns once the printer has worked off its buffer, so the action ends
when the label is out. Copies are separated by 3 mm of paper; the job ends
with a 12 mm feed to the tear bar.

Tested: X6h, firmware 3.0.49. On a BlueZ adapter the X6h (dual mode) may
need `bluetoothctl bearer <address> le` before an LE connection succeeds.

```yaml
action: niimbot.print
target:
  device_id: <X6h device>
data:
  width: 384
  height: 120
  density: 2
  payload:
    - type: text
      value: "Kabel"
      x: 10
      y: 10
      size: 60
```
