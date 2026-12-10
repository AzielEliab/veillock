"""Encoded-frame AES-256-GCM. A relay sees ciphertext. A wrong key fails closed."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

from veillock.callkeys import agree_e2e, agree_x25519, generate_x25519
from veillock.crypto import DecryptError, derive_frame_key, derive_nonce, rotate_session_key
from veillock.e2e import (
    KIND_AUDIO,
    KIND_VIDEO,
    MAX_EPOCH_SKIP,
    EncodedChannel,
    EncodedReceiver,
    decode_pcm,
    decode_picture,
    encode_pcm,
    encode_picture,
    exchange_over_relay,
    header_mac,
    open_encoded,
    pack_header,
    seal_encoded,
    tcp_relay,
)
from veillock.pulse import HaltedError

ROOT = Path(__file__).resolve().parents[1]
NODE = "/exec-daemon/node"
ROUNDTRIP = ROOT / "tests" / "e2e_roundtrip.mjs"


class FailPulse:
    def pci(self) -> str:
        return "FAIL"


def _node(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([NODE, str(ROUNDTRIP), *args], check=False, capture_output=True, text=True)


def test_encoded_roundtrip_rotation_and_wrong_key() -> None:
    root = bytes(range(32))
    channel = EncodedChannel(root, rotation_interval=60)
    payloads = [f"nal-{i}".encode() for i in range(61)]
    blobs = [channel.seal(payload, KIND_VIDEO) for payload in payloads]
    assert blobs[0][6:10] != blobs[60][6:10]
    for payload, blob in zip(payloads, blobs):
        opened, kind = open_encoded(blob, root)
        assert kind == KIND_VIDEO
        assert opened == payload
        assert payload not in blob
    with pytest.raises(DecryptError):
        open_encoded(blobs[0], bytes([7] * 32))
    with pytest.raises(HaltedError):
        open_encoded(blobs[0], root, pulse=FailPulse())


def test_relay_sees_ciphertext_and_consent_gates_the_camera() -> None:
    root = bytes(range(32))
    camera = b"camera-encoded-frame-secret"
    veil = b"veil-encoded-frame"
    opened, relay = exchange_over_relay([camera], root, veil=veil, lifted=False)
    assert opened == [veil]
    assert relay.saw_plaintext(camera) is False
    assert relay.saw_plaintext(veil) is False
    lifted, lifted_relay = exchange_over_relay([camera], root, veil=veil, lifted=True)
    assert lifted == [camera]
    assert lifted_relay.saw_plaintext(camera) is False
    quiet, quiet_relay = exchange_over_relay([camera], root, veil=veil, lifted=True, pulse_ok=False)
    assert quiet == []
    assert quiet_relay.forwarded == []
    with pytest.raises(DecryptError):
        exchange_over_relay([camera], root, veil=veil, lifted=True, peer_key=bytes([3] * 32))


def test_picture_and_audio_survive_the_tcp_relay() -> None:
    root = bytes(range(32))
    frame = np.zeros((16, 16, 3), dtype=np.uint8)
    frame[2:10, 3:12] = (20, 180, 40)
    pcm = np.arange(320, dtype=np.int16)
    channel = EncodedChannel(root, rotation_interval=60)
    blobs = [
        channel.seal(encode_picture(frame), KIND_VIDEO),
        channel.seal(encode_pcm(pcm), KIND_AUDIO),
    ]
    forwarded = tcp_relay(blobs)
    assert forwarded == blobs
    assert frame.tobytes() not in b"".join(forwarded)
    picture, kind_v = open_encoded(forwarded[0], root)
    audio, kind_a = open_encoded(forwarded[1], root)
    assert kind_v == KIND_VIDEO and kind_a == KIND_AUDIO
    np.testing.assert_array_equal(decode_picture(picture), frame)
    np.testing.assert_array_equal(decode_pcm(audio), pcm)


def test_x25519_e2e_label_is_not_the_scramble_key() -> None:
    priv_a, pub_a = generate_x25519()
    priv_b, pub_b = generate_x25519()
    scramble_a = agree_x25519(priv_a, pub_b)
    scramble_b = agree_x25519(priv_b, pub_a)
    e2e_a = agree_e2e(priv_a, pub_b)
    e2e_b = agree_e2e(priv_b, pub_a)
    assert scramble_a == scramble_b
    assert e2e_a == e2e_b
    assert e2e_a != scramble_a
    blob = seal_encoded(b"encoded", e2e_a, index=0, epoch=0, kind=KIND_VIDEO)
    assert open_encoded(blob, e2e_b)[0] == b"encoded"


def test_browser_crypto_matches_python_and_refuses_a_wrong_key() -> None:
    root = bytes(range(32))
    payload = b"vp8-encoded-payload"
    blob = seal_encoded(payload, root, index=4, epoch=2, kind=KIND_VIDEO)
    opened = _node("open", blob.hex(), root.hex())
    assert opened.returncode == 0
    assert bytes.fromhex(opened.stdout) == payload
    sealed = _node("seal", payload.hex(), root.hex(), "4", "2", "1")
    assert sealed.returncode == 0
    assert bytes.fromhex(sealed.stdout) == blob
    denied = _node("open", blob.hex(), bytes([9] * 32).hex())
    assert denied.returncode == 1
    assert "authentication failed" in denied.stderr


def _frame(root: bytes, epoch: int, *, mac: bytes | None = None, index: int = 0) -> bytes:
    header = pack_header(KIND_VIDEO, epoch, index)
    tag = header_mac(root, header) if mac is None else mac
    return header + tag + b"\x00" * 16


def test_sec046_bad_epoch_is_rejected_before_the_ratchet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A claimed epoch must not run the ratchet before the frame is authenticated."""
    calls = {"n": 0}
    real = rotate_session_key

    def counting(key: bytes, epoch_index: int) -> bytes:
        calls["n"] += 1
        return real(key, epoch_index)

    monkeypatch.setattr("veillock.e2e.rotate_session_key", counting)
    root = bytes(range(32))

    good = seal_encoded(b"ok", root, index=0, epoch=0, kind=KIND_VIDEO)
    calls["n"] = 0
    assert open_encoded(good, root)[0] == b"ok"
    assert calls["n"] == 0

    calls["n"] = 0
    with pytest.raises(DecryptError, match="epoch skip exceeds the receiver budget"):
        open_encoded(_frame(root, 10_000), root)
    assert calls["n"] == 0

    calls["n"] = 0
    with pytest.raises(DecryptError, match="encoded frame authentication failed"):
        open_encoded(_frame(root, 1, mac=b"\x00" * 16), root)
    assert calls["n"] == 0

    sealed_next = seal_encoded(b"next", root, index=3, epoch=1, kind=KIND_VIDEO)
    calls["n"] = 0
    opened = open_encoded(sealed_next, root)
    assert opened[0] == b"next"
    assert calls["n"] == 1

    channel_id = bytes(range(16))
    receiver = EncodedReceiver(root)
    for epoch in range(MAX_EPOCH_SKIP + 1):
        blob = seal_encoded(b"x", root, index=epoch, epoch=epoch, kind=KIND_VIDEO, channel_id=channel_id)
        assert receiver.open(blob)[0] == b"x"
    far = seal_encoded(
        b"y",
        root,
        index=MAX_EPOCH_SKIP + 1,
        epoch=MAX_EPOCH_SKIP + 1,
        kind=KIND_VIDEO,
        channel_id=channel_id,
    )
    calls["n"] = 0
    with pytest.raises(DecryptError, match="epoch skip exceeds the receiver budget"):
        open_encoded(far, root)
    assert calls["n"] == 0
    assert receiver.open(far)[0] == b"y"


def test_sec047_each_channel_has_its_own_root_and_replay_is_rejected() -> None:
    """Parallel channels and a later channel must not reuse a key with the same nonce."""
    shared = bytes(range(32))
    first = EncodedChannel(shared, rotation_interval=60)
    second = EncodedChannel(shared, rotation_interval=60)
    assert first.channel_id != second.channel_id
    assert first.root != second.root
    assert first.root != shared
    nonce = derive_nonce(0)
    pair_a = (derive_frame_key(first.root, 0), nonce)
    pair_b = (derive_frame_key(second.root, 0), nonce)
    assert pair_a != pair_b

    blob_a = first.seal(b"same", KIND_VIDEO)
    blob_b = second.seal(b"same", KIND_VIDEO)
    assert blob_a != blob_b
    restarted = EncodedChannel(shared, rotation_interval=60)
    pair_c = (derive_frame_key(restarted.root, 0), nonce)
    assert pair_c not in (pair_a, pair_b)
    assert restarted.seal(b"same", KIND_VIDEO) not in (blob_a, blob_b)

    receiver = EncodedReceiver(shared)
    assert receiver.open(blob_a)[0] == b"same"
    with pytest.raises(DecryptError, match="encoded frame index replay"):
        receiver.open(blob_a)
    assert receiver.open(blob_b)[0] == b"same"
    with pytest.raises(ValueError, match="channel root already issued"):
        EncodedChannel(shared, rotation_interval=60, channel_id=first.channel_id)


def test_extension_picks_veillock_only_after_the_veil_is_lifted(tmp_path: Path) -> None:
    devices = [
        {"kind": "videoinput", "label": "Built-in Camera", "deviceId": "cam"},
        {"kind": "videoinput", "label": "VeilLock", "deviceId": "veilcam"},
        {"kind": "audioinput", "label": "Built-in Mic", "deviceId": "mic"},
        {"kind": "audioinput", "label": "VeilLock Microphone", "deviceId": "veilmic"},
    ]
    path = tmp_path / "devices.json"
    path.write_text(json.dumps(devices), encoding="utf-8")
    closed = json.loads(_node("pick", str(path), "0").stdout)
    assert closed["video"]["mode"] == "veil"
    assert closed["audio"]["mode"] == "veil"
    lifted = json.loads(_node("pick", str(path), "1").stdout)
    assert lifted["video"] == {"mode": "device", "deviceId": "veilcam"}
    assert lifted["audio"] == {"mode": "device", "deviceId": "veilmic"}
    streams = json.loads(_node("streams").stdout)
    assert streams["attached"] is True
    assert streams["length"] == 5 and streams["last"] == 9
    missing = json.loads(_node("no-streams").stdout)
    assert missing["attached"] is False
