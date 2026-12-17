"""One-way result transport. The private key never enters the runner."""

import json
import os
from pathlib import Path


def seal(data, public_hex):
    from nacl.public import PublicKey, SealedBox

    msg = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    return SealedBox(PublicKey(bytes.fromhex(public_hex))).encrypt(msg)


def publish(data, key, dest):
    path = Path(dest)
    part = path.with_suffix(".part")
    blob = seal(data, key)
    with part.open("wb") as f:
        f.write(blob)
    os.replace(part, path)
