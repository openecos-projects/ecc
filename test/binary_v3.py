"""Small Binary v3 directories for consumers that never read the payloads."""

import struct


def bundle_directory(*kinds: int, domain: int = 4) -> bytes:
    strides = {0x000E: 40, 0x000F: 96}
    payload = bytearray()
    entries = bytearray()
    for kind in kinds:
        size = strides[kind]
        entries.extend(
            struct.pack("<IHHBxH4xQQQ", kind, 1, 0, 0, size, 64 + len(payload), size, size)
        )
        payload.extend(bytes(size))
    header = struct.pack(
        "<8sH2xHH32xQI4x", b"ECCDB\x03", 3, domain, 0, 64 + len(payload), len(kinds)
    )
    return header + payload + entries
