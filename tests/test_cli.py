import hashlib
import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from robstride_ota import cli
from robstride_ota.protocol import MAX_BYTES, Image, Target, UpdateError
from robstride_ota.simulator import Receiver


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "rs10_0.10.0.7.bin"
    data = bytearray(4097)
    data[0x800:0x808] = b"0.10.0.7"
    data[0x810:0x815] = bytes([86, 0, 10, 0, 7])
    data[0x840:0x84C] = b"Lingzu_motor"
    path.write_bytes(data)
    return path


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    blocked = Mock(side_effect=AssertionError("Unexpected CAN access"))
    monkeypatch.setattr(cli.transport, "connect", blocked)
    return blocked


def test_verify_and_simulate(binary, offline):
    assert cli.main(["verify", str(binary)]) == 0
    assert cli.main(["verify", str(binary), "--sha256", "0" * 64]) == 1
    assert cli.main(["simulate", str(binary)]) == 0
    assert cli.main(["simulate"]) == 0
    offline.assert_not_called()


@pytest.mark.parametrize(
    "error",
    ["other_model", "empty", "large", "truncated", "string", "version", "marker"],
)
def test_wrong_image(binary, error):
    if error == "other_model":
        binary = binary.rename(binary.with_name("rs00_0.10.0.7.bin"))
    else:
        data = bytearray(binary.read_bytes())
        if error == "empty":
            data.clear()
        elif error == "large":
            data = bytes(MAX_BYTES + 1)
        elif error == "truncated":
            data = data[:0x84F]
        else:
            data[{"string": 0x807, "version": 0x814, "marker": 0x840}[error]] ^= 1
        binary.write_bytes(data)
    with pytest.raises(UpdateError):
        Image.load(binary)


class Bench(Receiver):
    version = 6
    flags = 0
    register = 5

    def exchange(self, identifier, data):
        if identifier == 0x400FD02:
            assert data == b"\0\xc4" + bytes(6)
            return 0x20002FD | self.flags << 16, bytes(
                [0, 196, 86, 0, 10, 0, self.version, 0]
            )
        if identifier == 0x1100FD02:
            return 0x110002FD, data[:4] + bytes([self.register, 0, 0, 0])
        return super().exchange(identifier, data)


@pytest.fixture
def bench(monkeypatch, binary):
    device = Bench()
    monkeypatch.setattr(
        cli.transport, "connect", lambda _, **kwargs: nullcontext(device)
    )
    snapshot = str(binary.with_suffix(".snapshot.json"))
    base = ["--motor", "2", "--serial", "adapter"]
    options = base + ["--isolated", "--uid", device.uid.hex(), "--snapshot", snapshot]
    upload = [
        str(binary),
        "--sha256",
        hashlib.sha256(binary.read_bytes()).hexdigest(),
        *options,
    ]
    return device, base, options, upload


def confirm(monkeypatch, answer="FLASH RS10P 2 0102030405060708 0.10.0.7"):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda: answer)


def test_full_workflow(bench, monkeypatch, binary, capsys):
    device, base, options, upload = bench
    assert cli.main(["info", *base]) == 0
    assert device.frames == 2
    assert cli.main(["backup", *options]) == 0
    assert cli.main(["backup", *options]) == 1
    capsys.readouterr()
    confirm(monkeypatch)
    assert cli.main(["flash", *upload]) == 0
    assert device.received[:4097] == binary.read_bytes()
    assert json.loads(capsys.readouterr().out)["running_firmware_verified"] is False
    assert cli.main(["check", *upload]) == 1
    device.version = 7
    assert cli.main(["check", *upload]) == 0
    device.register = 6
    assert cli.main(["check", *upload]) == 1


@pytest.mark.parametrize(
    "failure",
    [
        "cancel",
        "noninteractive",
        "changed",
        "fault",
        "wrong_uid",
        "wrong_serial",
        "digest",
        "same",
        "downgrade",
    ],
)
def test_no_start_when_preflight_fails(bench, monkeypatch, failure):
    device, _base, options, upload = bench
    if failure == "same":
        device.version = 7
    if failure == "downgrade":
        device.version = 8
    assert cli.main(["backup", *options]) == 0
    confirm(monkeypatch)
    if failure == "cancel":
        confirm(monkeypatch, "no")
    elif failure == "noninteractive":
        monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    elif failure == "changed":
        device.register = 4
    elif failure == "fault":
        device.flags = 1
    elif failure == "wrong_uid":
        upload[upload.index("--uid") + 1] = "aa" * 8
    elif failure == "wrong_serial":
        upload[upload.index("--serial") + 1] = "other"
    elif failure == "digest":
        upload[2] = "ab" * 32
    assert cli.main(["flash", *upload]) == 1
    assert device.stage == 11


def test_isolation_confirmation_requires_full_flag(offline):
    with pytest.raises(SystemExit) as error:
        cli.parser().parse_args(
            [
                "backup",
                "--serial",
                "adapter",
                "--motor",
                "2",
                "--uid",
                Receiver.uid.hex(),
                "--snapshot",
                "motor.snapshot.json",
                "--i",
            ]
        )
    assert error.value.code == 2
    offline.assert_not_called()


@pytest.mark.parametrize("uid", ["0" * 16, "FF" * 8])
def test_invalid_uid_rejected_before_connection(offline, uid, tmp_path):
    assert (
        cli.main(
            [
                "backup",
                "--serial",
                "adapter",
                "--motor",
                "2",
                "--uid",
                uid,
                "--snapshot",
                str(tmp_path / "motor.snapshot.json"),
                "--isolated",
            ]
        )
        == 1
    )
    offline.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_retry_start_is_opt_in_and_output_is_json(bench, monkeypatch, capsys, enabled):
    device, _, options, upload = bench
    assert cli.main(["backup", *options]) == 0
    capsys.readouterr()
    confirm(monkeypatch)
    connect = Mock(return_value=nullcontext(device))
    monkeypatch.setattr(cli.transport, "connect", connect)
    if enabled:
        upload.append("--retry-start")
    assert cli.main(["flash", *upload]) == 0
    connect.assert_called_once_with("adapter", retry_start=enabled)
    out = capsys.readouterr()
    assert "Type FLASH" in out.err
    assert json.loads(out.out)["transfer"] == "END acknowledged"


@pytest.mark.parametrize("failure", [BrokenPipeError(), ValueError("closed")])
def test_lost_progress_output_does_not_interrupt_transfer(monkeypatch, failure):
    device = Receiver()
    image = Image(b"test data", "fixture")
    stream = Mock()
    stream.write.side_effect = failure
    monkeypatch.setattr(cli.sys, "stderr", stream)
    Target(device, 2).transfer(image, device.uid.hex(), cli.progress)
    stream.write.assert_called()
    assert device.stage is None
    assert device.received[: len(image.data)] == image.data
