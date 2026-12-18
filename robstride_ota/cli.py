"""Operator interface. No hardware is opened by the offline commands."""

import argparse
import json
import re
import sys
from contextlib import suppress
from pathlib import Path

from . import transport
from .protocol import Image, Target, UpdateError
from .simulator import Receiver


def parser():
    p = argparse.ArgumentParser(
        prog="robstride-ota",
        description="Experimental firmware flasher for one isolated RobStride RS10P on classic CAN.",
        allow_abbrev=False,
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("adapters", help="List USB descriptors without opening CAN")
    for command, help_text in (
        ("verify", "Inspect file metadata and optional SHA-256 offline"),
        ("simulate", "Transfer a file or generated fixture to a virtual motor"),
        ("info", "Confirm the motor UID with two private-protocol queries"),
        ("backup", "Save the firmware version and eight settings to a new JSON file"),
        ("flash", "Transfer a pinned image after interactive checks"),
        ("check", "Compare running version and settings after a separate restart"),
    ):
        s = sub.add_parser(
            command, help=help_text, description=help_text, allow_abbrev=False
        )
        if command == "flash":
            s.add_argument(
                "--retry-start",
                action="store_true",
                help="Allow one repeat of START after a missing reply. Data timeouts still stop the transfer.",
            )
        if command in ("verify", "simulate", "flash", "check"):
            s.add_argument(
                "image", type=Path, **({"nargs": "?"} if command == "simulate" else {})
            )
            s.add_argument(
                "--sha256",
                required=command in ("flash", "check"),
                help="Expected full SHA-256 of supplier binary",
            )
        if command in ("info", "backup", "flash", "check"):
            s.add_argument(
                "--serial", required=True, help="Exact USB serial from adapters"
            )
            s.add_argument(
                "--motor", required=True, type=int, help="Single motor CAN ID, 1 to 127"
            )
        if command in ("backup", "flash", "check"):
            s.add_argument("--uid", required=True, help="16 hex digits from info")
            s.add_argument(
                "--snapshot",
                type=Path,
                required=True,
                help="Settings file, e.g. motor.snapshot.json",
            )
            s.add_argument(
                "--isolated",
                required=True,
                action="store_true",
                help="Confirm only this motor is connected, mechanically supported and torque off. Version request shares STOP opcode.",
            )
    return p


def progress(done, total):
    if done == total or done % 500 == 0:
        # Losing the progress stream must not interrupt a firmware transfer.
        with suppress(OSError, ValueError):
            print(
                f"Motor acknowledged {done}/{total} packets",
                file=sys.stderr,
                flush=True,
            )


def simulate(image):
    receiver = Receiver(reject_once=image.packets // 2)
    target = Target(receiver, 2)
    target.transfer(image, receiver.uid.hex(), lambda *_: None)
    if receiver.stage is not None or receiver.received[: len(image.data)] != image.data:
        raise UpdateError("Simulation did not reconstruct exact image")
    return {
        "simulation": "byte-for-byte match",
        "rejected_and_resent": 1,
        **image.describe(),
    }


def run(args):
    command = args.command
    if command == "adapters":
        return transport.adapters()
    if hasattr(args, "image"):
        image = (
            Image.load(args.image)
            if args.image
            else Image(bytes(range(256)) * 395 + b"fixture", "synthetic")
        )
        if args.sha256 is not None and args.sha256.lower() != image.sha256:
            raise UpdateError("SHA-256 mismatch")
        if command == "verify":
            return {
                **image.describe(),
                "matches_supplied_digest": True if args.sha256 else None,
                "signature_verified": False,
            }
        if command == "simulate":
            return simulate(image)
    if not 1 <= args.motor <= 127:
        raise UpdateError("Invalid motor ID")
    if command == "info":
        with transport.connect(args.serial) as link:
            target = Target(link, args.motor)
            uid = target.uid()
            if target.uid() != uid:
                raise UpdateError("Inconsistent MCU identities")
            return {"serial": args.serial, "motor": args.motor, "uid": uid}
    uid = args.uid.lower()
    if not re.fullmatch("[a-f0-9]{16}", uid) or uid in ("0" * 16, "f" * 16):
        raise UpdateError("Invalid UID")
    if command == "backup" and args.snapshot.exists():
        raise UpdateError("Snapshot already exists. Choose a new file.")
    if command in ("flash", "check"):
        saved = json.loads(args.snapshot.read_text())
        if not isinstance(saved, dict) or (
            saved.get("serial"),
            saved.get("motor"),
            saved.get("uid"),
        ) != (args.serial, args.motor, uid):
            raise UpdateError("Wrong snapshot for this adapter, motor or MCU")
    if command == "flash":
        if not sys.stdin.isatty():
            raise UpdateError("Flash requires an interactive terminal")
        phrase = f"FLASH RS10P {args.motor} {uid} {image.version}"
        print(
            f"Experimental firmware write. Adapter {args.serial}. SHA-256 {image.sha256}.",
            file=sys.stderr,
        )
        print(
            "Confirm RS10P label, vendor approval, isolated CAN, mechanical support, stable power and torque off. Interrupted writes may require vendor recovery.",
            file=sys.stderr,
        )
        print(f"Type {phrase} to proceed\n> ", file=sys.stderr, end="", flush=True)
        if input() != phrase:
            raise UpdateError("Cancelled before opening CAN")
    with transport.connect(
        args.serial, retry_start=command == "flash" and args.retry_start
    ) as link:
        target = Target(link, args.motor)
        current = {"serial": args.serial, **target.snapshot(uid)}
        if command == "backup":
            with args.snapshot.open("x") as f:
                json.dump(current, f, indent=2)
                f.write("\n")
            return current
        if command == "check":
            if current["version"] != image.version:
                raise UpdateError(
                    f"Expected {image.version}, read {current['version']}"
                )
            if current != dict(saved, version=image.version):
                raise UpdateError(
                    "Identity or settings differ. Save a fresh snapshot for comparison before enabling."
                )
            return {"version_and_selected_settings_match": True, **current}
        if saved != current:
            raise UpdateError("Device settings or version changed since backup")
        if tuple(map(int, image.version.split("."))) <= tuple(
            map(int, current["version"].split("."))
        ):
            raise UpdateError("Refusing same version or downgrade")
        target.transfer(image, uid, progress)
        return {
            "transfer": "END acknowledged",
            "running_firmware_verified": False,
            "next": "Keep supported and disabled. Follow vendor restart instructions, then run check.",
        }


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
    except (UpdateError, OSError, ValueError, EOFError, KeyboardInterrupt) as exc:
        print(f"Stopped: {exc or 'interrupted'}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0
