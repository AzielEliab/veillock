"""AES-256-GCM for encoded media between two VeilLock users.

The call app's own stream is not this. That stream is the veil or the
keyed scramble, which is obfuscation. This module seals bytes that an
encoder already produced: a browser's encoded frame, or the deflate
elementary stream from ``encode_picture``. Raw pixels are not the
plaintext.

Wire header, then a 16-byte header MAC, then AES-256-GCM ciphertext
including the tag:

    VLK1 | version=2 | kind | epoch uint32 le | index uint64 le | channel id (16)
    header MAC = HMAC-SHA256(shared root, header)[:16]
    AAD is the header. The header MAC is checked before any epoch ratchet.

The channel root is HMAC-SHA256(shared root, b"veillock-e2e-channel-root-v1" || channel id).
The frame key is SHA-256(epoch_key || index_le64). The nonce is
index_le64 || b"VLCK". Epoch keys ratchet with the same rotate_session_key
as the rest of VeilLock. Both ends need the shared root. A new channel
draws a fresh channel id, so index and epoch can start at 0 without
reusing a frame key under that nonce. A wrong key fails closed.
PulseCheck failure produces no plaintext.

A receiver ratchets at most ``MAX_EPOCH_SKIP`` steps past the last
authenticated epoch on that channel (or past epoch 0 if it has not
authenticated one yet). A farther claim is rejected before the ratchet.

Author: Aziel Eliab.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import socket
import struct
import threading
import zlib
from dataclasses import dataclass

import numpy as np

from veillock.crypto import (
    DecryptError,
    aes_gcm_decrypt,
    aes_gcm_encrypt,
    derive_frame_key,
    derive_nonce,
    rotate_session_key,
    zero_bytearray,
)
from veillock.pulse import AlwaysPass, HaltedError, PulseCheck

MAGIC = b"VLK1"
VERSION = 2
KIND_VIDEO = 1
KIND_AUDIO = 2
ELEMENTARY_MAGIC = b"VLZ1"
CHANNEL_ID_LEN = 16
MAC_LEN = 16
HEADER_LEN = 18 + CHANNEL_ID_LEN
# Cold start, or a gap after the last authenticated epoch. Each step is one SHA-256.
MAX_EPOCH_SKIP = 32
_CHANNEL_ROOT_LABEL = b"veillock-e2e-channel-root-v1"
_ISSUED_LABEL = b"veillock-e2e-channel-issued-v1"
_ZERO_CHANNEL = b"\x00" * CHANNEL_ID_LEN


def derive_channel_root(shared: bytes, channel_id: bytes) -> bytes:
    """32-byte root for one channel. A different id is a different root."""
    if len(shared) != 32:
        raise ValueError("root key must be 32 bytes")
    if len(channel_id) != CHANNEL_ID_LEN:
        raise ValueError("channel id must be 16 bytes")
    return hmac.new(bytes(shared), _CHANNEL_ROOT_LABEL + bytes(channel_id), hashlib.sha256).digest()


def header_mac(shared: bytes, header: bytes) -> bytes:
    """16-byte MAC over the header. This does not depend on the epoch ratchet."""
    if len(shared) != 32:
        raise ValueError("root key must be 32 bytes")
    return hmac.new(bytes(shared), bytes(header), hashlib.sha256).digest()[:MAC_LEN]


def key_at_epoch(root: bytes, epoch: int) -> bytes:
    """Ratchet the root key ``epoch`` times. Epoch 0 is the root.

    Callers that ratchet a peer-supplied epoch must refuse a jump larger
    than ``MAX_EPOCH_SKIP`` before calling this. The sender uses its own
    counter, which advances one epoch at a time.
    """
    if len(root) != 32:
        raise ValueError("root key must be 32 bytes")
    count = int(epoch)
    if count < 0:
        raise ValueError("epoch out of range")
    key = bytes(root)
    for step in range(count):
        key = rotate_session_key(key, step)
    return key


def advance_epoch_key(key: bytes, start: int, end: int) -> bytes:
    """Ratchet from ``start`` to ``end``, at most ``MAX_EPOCH_SKIP`` steps."""
    begin = int(start)
    stop = int(end)
    if stop < begin or stop - begin > MAX_EPOCH_SKIP:
        raise DecryptError("epoch skip exceeds the receiver budget")
    current = bytes(key)
    for step in range(begin, stop):
        current = rotate_session_key(current, step)
    return current


def pack_header(kind: int, epoch: int, index: int, channel_id: bytes = _ZERO_CHANNEL) -> bytes:
    if int(kind) not in (KIND_VIDEO, KIND_AUDIO):
        raise ValueError("kind must be video or audio")
    if not 0 <= int(epoch) <= 0xFFFFFFFF:
        raise ValueError("epoch out of range")
    if not 0 <= int(index) <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("index out of range")
    if len(channel_id) != CHANNEL_ID_LEN:
        raise ValueError("channel id must be 16 bytes")
    return (
        MAGIC
        + bytes((VERSION, int(kind)))
        + struct.pack("<IQ", int(epoch), int(index))
        + bytes(channel_id)
    )


def seal_encoded(
    payload: bytes,
    root: bytes,
    *,
    index: int,
    epoch: int,
    kind: int,
    channel_id: bytes | None = None,
) -> bytes:
    """Seal one already-encoded blob. The payload is not a raw picture.

    ``root`` is the shared root. ``channel_id`` selects the channel root.
    The default id is the all-zero channel, for a one-shot vector. A
    session channel uses ``EncodedChannel``, which draws a fresh id.
    """
    if channel_id is None:
        channel_id = _ZERO_CHANNEL
    header = pack_header(kind, epoch, index, channel_id)
    mac = header_mac(root, header)
    channel_root = derive_channel_root(root, channel_id)
    frame_key = derive_frame_key(key_at_epoch(channel_root, epoch), int(index))
    nonce = derive_nonce(int(index))
    return header + mac + aes_gcm_encrypt(frame_key, nonce, bytes(payload), header)


def open_encoded(
    blob: bytes,
    root: bytes,
    *,
    pulse: PulseCheck | None = None,
    receiver: EncodedReceiver | None = None,
) -> tuple[bytes, int]:
    """Return (encoded payload, kind). Wrong key, tamper, or a bad header fails closed.

    The header MAC is checked before the epoch ratchet. The ratchet walks
    at most ``MAX_EPOCH_SKIP`` steps from epoch 0, or from the last
    authenticated epoch when ``receiver`` is set. ``receiver`` also
    rejects a repeated or older index on that channel.
    """
    gate = pulse if pulse is not None else AlwaysPass()
    if gate.pci() != "PASS":
        raise HaltedError("PCI did not PASS; encoded plaintext is not produced")
    if len(root) != 32:
        raise ValueError("root key must be 32 bytes")
    raw = bytes(blob)
    if len(raw) < HEADER_LEN + MAC_LEN + 16 or not raw.startswith(MAGIC):
        raise DecryptError("not a VeilLock encoded frame")
    if raw[4] != VERSION:
        raise DecryptError("unsupported encoded-frame version")
    kind = raw[5]
    if kind not in (KIND_VIDEO, KIND_AUDIO):
        raise DecryptError("unknown encoded-frame kind")
    epoch, index = struct.unpack_from("<IQ", raw, 6)
    channel_id = raw[18:HEADER_LEN]
    header = raw[:HEADER_LEN]
    mac = raw[HEADER_LEN : HEADER_LEN + MAC_LEN]
    body = raw[HEADER_LEN + MAC_LEN :]

    state = receiver._channels.get(channel_id) if receiver is not None else None
    base = state.epoch if state is not None else 0
    if epoch < base or epoch - base > MAX_EPOCH_SKIP:
        raise DecryptError("epoch skip exceeds the receiver budget")

    # Authenticate the header before any epoch-dependent derivation.
    if not hmac.compare_digest(mac, header_mac(root, header)):
        raise DecryptError("encoded frame authentication failed")
    if state is not None and index <= state.high_index:
        raise DecryptError("encoded frame index replay")

    channel_root = derive_channel_root(root, channel_id)
    if state is not None:
        epoch_key = advance_epoch_key(bytes(state.epoch_key), base, epoch)
    else:
        epoch_key = advance_epoch_key(channel_root, 0, epoch)
    frame_key = derive_frame_key(epoch_key, index)
    try:
        payload = aes_gcm_decrypt(frame_key, derive_nonce(index), body, header)
    except DecryptError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DecryptError("AES-GCM authentication failed") from exc
    if receiver is not None:
        receiver._accept(channel_id, epoch, epoch_key, index)
    return payload, kind


@dataclass
class _ChannelRecv:
    """Current epoch only. The previous epoch key is wiped on advance."""

    epoch: int
    epoch_key: bytearray
    high_index: int


class EncodedReceiver:
    """Open frames under one shared root, one state block per channel id."""

    def __init__(self, root: bytes) -> None:
        if len(root) != 32:
            raise ValueError("root key must be 32 bytes")
        self.root = bytes(root)
        self._channels: dict[bytes, _ChannelRecv] = {}

    def open(self, blob: bytes, *, pulse: PulseCheck | None = None) -> tuple[bytes, int]:
        return open_encoded(blob, self.root, pulse=pulse, receiver=self)

    def _accept(self, channel_id: bytes, epoch: int, epoch_key: bytes, index: int) -> None:
        fresh = bytearray(epoch_key)
        state = self._channels.get(channel_id)
        if state is None:
            self._channels[channel_id] = _ChannelRecv(epoch=int(epoch), epoch_key=fresh, high_index=int(index))
            return
        if state.epoch != int(epoch):
            zero_bytearray(state.epoch_key)
        else:
            zero_bytearray(fresh)
            fresh = state.epoch_key
        state.epoch = int(epoch)
        state.epoch_key = fresh
        state.high_index = int(index)


class EncodedChannel:
    """Sender state for one channel.

    Index and epoch start at 0. The channel root is derived from the
    shared root and a 16-byte channel id. The default id is random, so
    a new channel, including one created after a restart, does not reuse
    a frame key with the index-derived nonce. Passing a channel id that
    this process already issued is refused.
    """

    _issued: set[bytes] = set()
    _issue_lock = threading.Lock()

    def __init__(
        self,
        root: bytes,
        *,
        rotation_interval: int = 120,
        pulse: PulseCheck | None = None,
        channel_id: bytes | None = None,
    ) -> None:
        if len(root) != 32:
            raise ValueError("root key must be 32 bytes")
        interval = int(rotation_interval)
        if not 60 <= interval <= 240:
            raise ValueError("rotation_interval must be in [60, 240]")
        if channel_id is None:
            channel_id = secrets.token_bytes(CHANNEL_ID_LEN)
        elif len(channel_id) != CHANNEL_ID_LEN:
            raise ValueError("channel id must be 16 bytes")
        self.shared = bytes(root)
        self.channel_id = bytes(channel_id)
        self.root = derive_channel_root(self.shared, self.channel_id)
        self._claim()
        self.rotation_interval = interval
        self.pulse: PulseCheck = pulse if pulse is not None else AlwaysPass()
        self.index = 0
        self.epoch = 0
        self._in_epoch = 0

    def _claim(self) -> None:
        marker = hashlib.sha256(_ISSUED_LABEL + self.shared + self.channel_id).digest()
        with EncodedChannel._issue_lock:
            if marker in EncodedChannel._issued:
                raise ValueError("channel root already issued; a new channel would reset index and epoch onto it")
            EncodedChannel._issued.add(marker)

    def seal(self, payload: bytes, kind: int = KIND_VIDEO) -> bytes:
        if self.pulse.pci() != "PASS":
            raise HaltedError("PCI did not PASS; encoded plaintext is not sealed")
        blob = seal_encoded(
            payload,
            self.shared,
            index=self.index,
            epoch=self.epoch,
            kind=kind,
            channel_id=self.channel_id,
        )
        self.index += 1
        self._in_epoch += 1
        if self._in_epoch >= self.rotation_interval:
            self.epoch += 1
            self._in_epoch = 0
        return blob


def choose_payload(camera: bytes, veil: bytes, *, lifted: bool, pulse_ok: bool) -> bytes | None:
    """What may be sealed. Pulse failure seals nothing. A closed veil seals the veil, not the camera."""
    if not pulse_ok:
        return None
    if not lifted:
        return bytes(veil)
    return bytes(camera)


def encode_picture(frame: np.ndarray) -> bytes:
    """Deflate elementary stream. This is not H.264, VP8, or VP9.

    The VeilLock TCP channel has no lossy codec in the middle, so AES-GCM
    of this stream is the encryption. The browser path instead seals the
    encoded frames the browser already produced.
    """
    image = np.ascontiguousarray(frame, dtype=np.uint8)
    if image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("frame must be HxWx3")
    height, width = int(image.shape[0]), int(image.shape[1])
    if height > 65535 or width > 65535:
        raise ValueError("frame dimension out of range")
    body = zlib.compress(image.tobytes(), 9)
    return ELEMENTARY_MAGIC + struct.pack("<HH", width, height) + body


def decode_picture(blob: bytes) -> np.ndarray:
    raw = bytes(blob)
    if len(raw) < 8 or not raw.startswith(ELEMENTARY_MAGIC):
        raise ValueError("not a VeilLock elementary picture")
    width, height = struct.unpack_from("<HH", raw, 4)
    pixels = zlib.decompress(raw[8:])
    frame = np.frombuffer(pixels, dtype=np.uint8)
    expected = int(width) * int(height) * 3
    if frame.size != expected:
        raise ValueError("elementary picture has the wrong size")
    return frame.reshape((height, width, 3)).copy()


def encode_pcm(samples: np.ndarray) -> bytes:
    pcm = np.ascontiguousarray(samples, dtype=np.int16).ravel()
    return b"VLA1" + struct.pack("<I", int(pcm.shape[0])) + zlib.compress(pcm.tobytes(), 9)


def decode_pcm(blob: bytes) -> np.ndarray:
    raw = bytes(blob)
    if len(raw) < 8 or not raw.startswith(b"VLA1"):
        raise ValueError("not a VeilLock elementary audio blob")
    count = struct.unpack_from("<I", raw, 4)[0]
    pcm = np.frombuffer(zlib.decompress(raw[8:]), dtype=np.int16)
    if int(pcm.shape[0]) != int(count):
        raise ValueError("elementary audio has the wrong size")
    return pcm.copy()


@dataclass
class RelayCapture:
    """Bytes a relay or observer forwarded. This is the ciphertext, not the camera."""

    forwarded: list[bytes]

    def saw_plaintext(self, secret: bytes) -> bool:
        raw = bytes(secret)
        return any(raw in blob for blob in self.forwarded)


def exchange_over_relay(
    payloads: list[bytes],
    root: bytes,
    *,
    kind: int = KIND_VIDEO,
    veil: bytes | None = None,
    lifted: bool = False,
    pulse_ok: bool = True,
    rotation_interval: int = 120,
    peer_key: bytes | None = None,
) -> tuple[list[bytes], RelayCapture]:
    """Seal, let a relay copy the blobs, then open them with the peer key.

    The relay's copies are what an observer sees. ``peer_key`` defaults to
    the sender root. A different key fails closed on open.
    """
    channel = EncodedChannel(root, rotation_interval=rotation_interval)
    wire: list[bytes] = []
    for payload in payloads:
        chosen = choose_payload(payload, veil if veil is not None else b"", lifted=lifted, pulse_ok=pulse_ok)
        if chosen is None:
            continue
        wire.append(channel.seal(chosen, kind))
    relay = RelayCapture(forwarded=[bytes(blob) for blob in wire])
    opener = peer_key if peer_key is not None else root
    receiver = EncodedReceiver(opener)
    opened: list[bytes] = []
    for blob in relay.forwarded:
        payload, got_kind = receiver.open(blob)
        if got_kind != kind:
            raise DecryptError("encoded frame kind changed in transit")
        opened.append(payload)
    return opened, relay


def send_blobs(sock: socket.socket, blobs: list[bytes]) -> None:
    for blob in blobs:
        sock.sendall(struct.pack(">I", len(blob)) + blob)
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def recv_blobs(sock: socket.socket) -> list[bytes]:
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf.extend(chunk)
    out: list[bytes] = []
    offset = 0
    while offset + 4 <= len(buf):
        size = struct.unpack_from(">I", buf, offset)[0]
        offset += 4
        if size > 8_000_000 or offset + size > len(buf):
            raise ValueError("truncated encoded frame on the link")
        out.append(bytes(buf[offset : offset + size]))
        offset += size
    return out


def tcp_relay(blobs: list[bytes]) -> list[bytes]:
    """Localhost sender → copying relay → receiver. The relay keeps the ciphertext."""
    received: list[bytes] = []
    ready = threading.Event()
    holder: dict[str, socket.socket] = {}

    def _recv() -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        holder["port"] = srv
        ready.set()
        conn, _addr = srv.accept()
        try:
            received.extend(recv_blobs(conn))
        finally:
            conn.close()
            srv.close()

    thread = threading.Thread(target=_recv, daemon=True)
    thread.start()
    ready.wait(2)
    port = holder["port"].getsockname()[1]
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.connect(("127.0.0.1", port))
    try:
        send_blobs(client, blobs)
    finally:
        client.close()
    thread.join(2)
    return received
