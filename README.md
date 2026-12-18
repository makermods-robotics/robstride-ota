# Mac-compatible RobStride firmware flasher

`robstride-ota` updates one **RobStride RS10P** over wired USB-to-CAN. This experimental Python CLI uses a candleLight adapter, the [Maker Arm SDK](https://github.com/makermods-robotics/maker-arm-sdk) and RobStride’s private protocol on 1 Mbit/s classic CAN.

## Try it offline

With Python 3.10 or newer, simulate a transfer and a packet resend. The simulator verifies every byte without hardware or extra packages.

```sh
git clone https://github.com/makermods-robotics/robstride-ota.git
cd robstride-ota
python3 -m robstride_ota simulate
```

## Install on macOS

Tested on Apple silicon with Python 3.13. The hardware extra installs the SDK from GitHub.

```sh
brew install libusb
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[hardware]'
robstride-ota adapters
```

## Update one motor

> **Power down before rewiring.** Isolate one motor on CAN, support the mechanism and keep torque off. Use stable power and close other CAN software. The version query shares the STOP command. The CLI cannot switch a motor out of MIT mode.

Run `robstride-ota COMMAND --help` for arguments. Pass `--isolated` only after physically confirming that one motor is connected.

| Command | What to do |
| --- | --- |
| `verify` | Check the supplier’s `rs10_0.10.x.y.bin` against a trusted SHA-256 digest. Firmware is supplied separately. |
| `info` | Select the adapter serial and motor CAN ID. Save the returned motor UID. |
| `backup` | Save the version and eight settings to a new `.snapshot.json` file. This cannot restore firmware or calibration. |
| `flash` | Supply the snapshot, UID and digest. Confirm the target interactively. |
| `check` | After the prescribed restart, compare the running version and settings. Verify mechanical zero before enabling torque. |

**If interrupted**, keep torque off and follow the [RS10P recovery instructions](https://github.com/RobStride/Product_Information/blob/943682897b11f7b89f1886e9abf81b0587ec679d/Product%20Literature/CAN2.0/10P/RS10PUser%20Manual260907.pdf). Recovery after a partial transfer is untested.

A separate bench harness upgraded one RS10P from `0.10.0.4` to `0.10.0.7`. It repeated [START](https://github.com/RobStride/Product_Information/blob/943682897b11f7b89f1886e9abf81b0587ec679d/OTA/OTA.py) once. The CLI supports this with `flash --retry-start` and always stops on data timeouts.

[Apache License 2.0](LICENSE)
