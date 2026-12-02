"""
Primary-key generation.

All tables use ``VARCHAR(26)`` IDs. We generate ULID-format identifiers: 26
Crockford base32 characters encoding a 48-bit millisecond timestamp followed by
80 random bits. Compared with a random ``uuid4().hex[:26]`` they are the same
length, but they sort by creation time, which keeps B-tree index inserts
sequential on high-write tables (``calls``, ``campaign_contacts``,
``webhook_deliveries``) instead of scattering them across the index.
"""

import os
import time
from typing import Final

ID_LENGTH: Final[int] = 26
_CROCKFORD_ALPHABET: Final[str] = "0123456789abcdefghjkmnpqrstvwxyz"


def new_id() -> str:
    """Return a new 26-character, time-sortable, lowercase ULID."""
    timestamp_ms = time.time_ns() // 1_000_000
    randomness = int.from_bytes(os.urandom(10), "big")
    value = (timestamp_ms << 80) | randomness
    chars = ["0"] * ID_LENGTH
    for index in range(ID_LENGTH - 1, -1, -1):
        chars[index] = _CROCKFORD_ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


def is_valid_id(value: str) -> bool:
    """True if ``value`` has the shape of an ID produced by :func:`new_id`."""
    return len(value) == ID_LENGTH and all(char in _CROCKFORD_ALPHABET for char in value)
