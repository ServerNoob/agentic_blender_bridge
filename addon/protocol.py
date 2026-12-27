# Wire format shared with the Roblox plugin: JSON header line + optional base64 payload (zstd when z == 1)

import base64
import hashlib
import itertools
import json

try:
    import zstandard as _zstd
    _COMPRESSOR = _zstd.ZstdCompressor(level=3)
except Exception:
    _zstd = None
    _COMPRESSOR = None

PROTOCOL_VERSION = 1
CHUNK_SIZE = 4 * 1024 * 1024
_part_ids = itertools.count(1)


def has_zstd():
    return _COMPRESSOR is not None


def content_key(*parts):
    h = hashlib.blake2b(digest_size=12)
    for p in parts:
        if isinstance(p, str):
            p = p.encode("utf-8")
        elif not isinstance(p, (bytes, bytearray, memoryview)):
            p = json.dumps(p, separators=(",", ":"), sort_keys=True).encode("utf-8")
        h.update(len(p).to_bytes(8, "little"))
        h.update(p)
    return h.hexdigest()


def encode(header, payload=None, compress=True):
    if payload is not None:
        z = 0
        if compress and _COMPRESSOR is not None and len(payload) > 128:
            payload = _COMPRESSOR.compress(bytes(payload))
            z = 1
        header = dict(header, z=z)
        return _dumps(header) + "\n" + base64.b64encode(payload).decode("ascii")
    return _dumps(header)


def split(text):
    # -- Large messages are sent as ordered "part" messages the plugin reassembles
    if len(text) <= CHUNK_SIZE:
        return [text]
    pid = next(_part_ids)
    n = (len(text) + CHUNK_SIZE - 1) // CHUNK_SIZE
    return [
        _dumps({"t": "part", "id": pid, "i": i, "n": n}) + "\n" + text[i * CHUNK_SIZE:(i + 1) * CHUNK_SIZE]
        for i in range(n)
    ]


def decode(text):
    head, _, _ = text.partition("\n")
    return json.loads(head)


def _dumps(obj):
    return json.dumps(obj, separators=(",", ":"))
