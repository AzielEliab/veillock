/**
 * Encoded-frame AES-256-GCM. Same bytes as veillock.e2e.
 *
 * Header: VLK1 | version 2 | kind | epoch uint32 le | index uint64 le | channel id (16)
 * Header MAC: HMAC-SHA256(shared root, header) first 16 bytes, checked
 * before any epoch ratchet. AAD is the header. Channel root is
 * HMAC-SHA256(shared root, "veillock-e2e-channel-root-v1" || channel id).
 * Frame key is SHA-256(epochKey || index_le64). Nonce is index_le64 || "VLCK".
 * An epoch claim more than MAX_EPOCH_SKIP past 0 is rejected before the ratchet.
 * Both browsers need this extension and the key.
 *
 * Author: Aziel Eliab.
 */

export const KIND_VIDEO = 1;
export const KIND_AUDIO = 2;
export const MAX_EPOCH_SKIP = 32;
const HEADER_LEN = 34;
const MAC_LEN = 16;
const ZERO_CHANNEL = new Uint8Array(16);

function concat(parts) {
  const size = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(size);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

function u32le(value) {
  const out = new Uint8Array(4);
  new DataView(out.buffer).setUint32(0, value, true);
  return out;
}

function u64le(value) {
  const out = new Uint8Array(8);
  const view = new DataView(out.buffer);
  const big = BigInt(value);
  view.setUint32(0, Number(big & 0xffffffffn), true);
  view.setUint32(4, Number((big >> 32n) & 0xffffffffn), true);
  return out;
}

async function sha256(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return new Uint8Array(digest);
}

async function hmacSha256(keyBytes, data) {
  const key = await crypto.subtle.importKey("raw", keyBytes, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, data));
}

async function channelRoot(shared, channelId) {
  const label = new TextEncoder().encode("veillock-e2e-channel-root-v1");
  return hmacSha256(shared, concat([label, channelId]));
}

async function epochKey(baseKey, epoch) {
  let key = baseKey;
  for (let step = 0; step < epoch; step += 1) {
    const label = new TextEncoder().encode("rotate");
    key = await sha256(concat([key, label, u64le(step)]));
  }
  return key;
}

async function epochKeyFrom(baseKey, start, epoch) {
  if (epoch < start || epoch - start > MAX_EPOCH_SKIP) {
    throw new Error("epoch skip exceeds the receiver budget");
  }
  let key = baseKey;
  for (let step = start; step < epoch; step += 1) {
    const label = new TextEncoder().encode("rotate");
    key = await sha256(concat([key, label, u64le(step)]));
  }
  return key;
}

function headerBytes(kind, epoch, index, channelId) {
  const magic = new TextEncoder().encode("VLK1");
  return concat([magic, new Uint8Array([2, kind]), u32le(epoch), u64le(index), channelId]);
}

function macMatches(mac, expected) {
  if (mac.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i += 1) diff |= mac[i] ^ expected[i];
  return diff === 0;
}

async function aesKey(raw) {
  return crypto.subtle.importKey("raw", raw, "AES-GCM", false, ["encrypt", "decrypt"]);
}

export async function sealEncoded(payload, root, index, epoch, kind, channelId) {
  const id = channelId && channelId.length === 16 ? channelId : ZERO_CHANNEL;
  const header = headerBytes(kind, epoch, index, id);
  const mac = (await hmacSha256(root, header)).slice(0, MAC_LEN);
  const rooted = await channelRoot(root, id);
  const epoched = await epochKey(rooted, epoch);
  const frame = await sha256(concat([epoched, u64le(index)]));
  const nonce = concat([u64le(index), new TextEncoder().encode("VLCK")]);
  const key = await aesKey(frame);
  const cipher = new Uint8Array(
    await crypto.subtle.encrypt({ name: "AES-GCM", iv: nonce, additionalData: header }, key, payload)
  );
  return concat([header, mac, cipher]);
}

export async function openEncoded(blob, root) {
  if (blob.length < HEADER_LEN + MAC_LEN + 16) {
    throw new Error("not a VeilLock encoded frame");
  }
  const magic = new TextDecoder().decode(blob.slice(0, 4));
  if (magic !== "VLK1" || blob[4] !== 2) {
    throw new Error("not a VeilLock encoded frame");
  }
  const kind = blob[5];
  const view = new DataView(blob.buffer, blob.byteOffset, blob.byteLength);
  const epoch = view.getUint32(6, true);
  const index = Number(view.getBigUint64(10, true));
  const channelId = blob.slice(18, HEADER_LEN);
  const header = blob.slice(0, HEADER_LEN);
  if (epoch > MAX_EPOCH_SKIP) {
    throw new Error("epoch skip exceeds the receiver budget");
  }
  const mac = blob.slice(HEADER_LEN, HEADER_LEN + MAC_LEN);
  const expected = (await hmacSha256(root, header)).slice(0, MAC_LEN);
  if (!macMatches(mac, expected)) {
    throw new Error("encoded frame authentication failed");
  }
  const rooted = await channelRoot(root, channelId);
  const epoched = await epochKeyFrom(rooted, 0, epoch);
  const frame = await sha256(concat([epoched, u64le(index)]));
  const nonce = concat([u64le(index), new TextEncoder().encode("VLCK")]);
  const key = await aesKey(frame);
  try {
    const plain = new Uint8Array(
      await crypto.subtle.decrypt(
        { name: "AES-GCM", iv: nonce, additionalData: header },
        key,
        blob.slice(HEADER_LEN + MAC_LEN)
      )
    );
    return { payload: plain, kind };
  } catch (_err) {
    throw new Error("AES-GCM authentication failed");
  }
}

const MIC_LABEL = /veillock|blackhole|cable output/i;

export function pickDevice(devices, kind, lifted) {
  if (!lifted) {
    return { mode: "veil", deviceId: null };
  }
  const match = (devices || []).find((device) => {
    if (device.kind !== kind) return false;
    const label = String(device.label || "");
    if (kind === "videoinput") return /veillock/i.test(label);
    return MIC_LABEL.test(label);
  });
  if (!match) {
    return { mode: "veil", deviceId: null };
  }
  return { mode: "device", deviceId: match.deviceId };
}

export function attachEncodedStreams(sender, sealFrame) {
  if (!sender || typeof sender.createEncodedStreams !== "function") {
    return { attached: false, reason: "createEncodedStreams is not available" };
  }
  const streams = sender.createEncodedStreams();
  const transform = new TransformStream({
    async transform(frame, controller) {
      const data = new Uint8Array(frame.data);
      const sealed = await sealFrame(data);
      frame.data = sealed.buffer.slice(sealed.byteOffset, sealed.byteOffset + sealed.byteLength);
      controller.enqueue(frame);
    },
  });
  const done = streams.readable.pipeThrough(transform).pipeTo(streams.writable);
  return { attached: true, reason: "AES-256-GCM on encoded frames", done };
}
