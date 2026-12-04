"""A small, deterministic ZIP writer that can also encrypt a member.

``/hashibackup`` has to produce a password-protected package without adding a
dependency and without a build step, and :mod:`zipfile` cannot *write* an
encrypted member.  So exactly that one gap is filled here; reading stays in the
standard library, which means CPython's own decryptor verifies what this module
writes.

Encryption is the traditional PKZIP scheme (ZipCrypto).  It keeps the package
out of casual hands and is understood by every common unzip tool - 7-Zip,
WinRAR, Info-ZIP and Windows Explorer - while a WinZip-AES member would be
unreadable to several of them.  It is *not* strong cryptography: with known
plaintext a determined attacker can recover the keystream.  Packages never
carry credentials (``hashibackup`` redacts them), and that trade is stated in
the command's own help rather than hidden here.

Everything is written with deflate, sizes known up front, and no data
descriptor, so a reader can verify each member's CRC without guessing.
"""

from __future__ import annotations

import binascii
import os
import struct
import time
import zlib
from typing import Iterable

_LOCAL_HEADER = struct.Struct("<4sHHHHHIIIHH")
_CENTRAL_HEADER = struct.Struct("<4sHHHHHHIIIHHHHHII")
_END_RECORD = struct.Struct("<4sHHHHIIH")
_SIGNATURE_LOCAL = b"PK\x03\x04"
_SIGNATURE_CENTRAL = b"PK\x01\x02"
_SIGNATURE_END = b"PK\x05\x06"

VERSION_NEEDED = 20
_FLAG_ENCRYPTED = 0x0001
_METHOD_DEFLATE = 8
_ENCRYPTION_HEADER_BYTES = 12


class ZipWriteError(ValueError):
    """Raised when an entry cannot be written at all."""


def _crc32_update(crc: int, byte: int) -> int:
    """One step of the PKZIP key schedule (the classic CRC-32 loop)."""

    crc ^= byte
    for _ in range(8):
        crc = (crc >> 1) ^ (0xEDB88320 & -(crc & 1))
    return crc & 0xFFFFFFFF


class _ZipCrypto:
    """PKZIP 2.0 traditional encryption, encryption side only."""

    def __init__(self, password: bytes) -> None:
        if not password:
            raise ZipWriteError("encryption needs a non-empty password")
        self._key0 = 0x12345678
        self._key1 = 0x23456789
        self._key2 = 0x34567890
        for byte in password:
            self._push(byte)

    def _push(self, byte: int) -> None:
        self._key0 = _crc32_update(self._key0, byte)
        self._key1 = (
            (self._key1 + (self._key0 & 0xFF)) * 134775813 + 1
        ) & 0xFFFFFFFF
        self._key2 = _crc32_update(self._key2, (self._key1 >> 24) & 0xFF)

    def _stream_byte(self) -> int:
        temp = (self._key2 | 2) & 0xFFFF
        return ((temp * (temp ^ 1)) >> 8) & 0xFF

    def encrypt(self, data: bytes) -> bytes:
        out = bytearray(len(data))
        for index, byte in enumerate(data):
            out[index] = byte ^ self._stream_byte()
            self._push(byte)
        return bytes(out)


def _dos_datetime(stamp: float) -> tuple[int, int]:
    try:
        parts = time.localtime(stamp)
    except (OverflowError, OSError, ValueError):  # pragma: no cover - absurd input
        parts = time.localtime()
    year = min(2107, max(1980, parts.tm_year))
    dos_time = (parts.tm_hour << 11) | (parts.tm_min << 5) | (parts.tm_sec // 2)
    dos_date = ((year - 1980) << 9) | (parts.tm_mon << 5) | parts.tm_mday
    return dos_time, dos_date


def _deflate(payload: bytes) -> bytes:
    compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
    return compressor.compress(payload) + compressor.flush()


def write_zip(
    target,
    entries: Iterable[tuple[str, bytes]],
    *,
    password: str | None = None,
    stamp: float | None = None,
) -> int:
    """Write ``entries`` as a ZIP archive and return its size in bytes.

    ``entries`` is ``(archive_name, content)`` in the order they should appear.
    Names are stored as UTF-8 with the language-encoding flag set, so non-ASCII
    Agent names survive a round trip.
    """

    when = time.time() if stamp is None else float(stamp)
    dos_time, dos_date = _dos_datetime(when)
    secret = password.encode("utf-8") if password else None

    central: list[bytes] = []
    offset = 0
    written = 0
    seen: set[str] = set()

    handle = open(target, "wb")
    try:
        for name, payload in entries:
            archive_name = str(name or "").replace("\\", "/")
            if not archive_name or archive_name.startswith("/"):
                raise ZipWriteError(f"invalid archive name: {name!r}")
            if ".." in archive_name.split("/"):
                raise ZipWriteError(f"archive name escapes the package: {name!r}")
            if archive_name in seen:
                raise ZipWriteError(f"duplicate archive name: {archive_name}")
            seen.add(archive_name)

            raw = payload if isinstance(payload, bytes) else bytes(payload)
            body = _deflate(raw)
            crc = binascii.crc32(raw) & 0xFFFFFFFF
            flags = 0x0800  # names are UTF-8
            if secret is not None:
                flags |= _FLAG_ENCRYPTED
                # 11 random bytes plus the high byte of the CRC: the reader
                # uses that byte to prove the password before decompressing.
                header = os.urandom(11) + bytes([(crc >> 24) & 0xFF])
                body = _ZipCrypto(secret).encrypt(header + body)

            name_bytes = archive_name.encode("utf-8")
            header_bytes = _LOCAL_HEADER.pack(
                _SIGNATURE_LOCAL,
                VERSION_NEEDED,
                flags,
                _METHOD_DEFLATE,
                dos_time,
                dos_date,
                crc,
                len(body),
                len(raw),
                len(name_bytes),
                0,
            )
            handle.write(header_bytes)
            handle.write(name_bytes)
            handle.write(body)

            central.append(
                _CENTRAL_HEADER.pack(
                    _SIGNATURE_CENTRAL,
                    VERSION_NEEDED,
                    VERSION_NEEDED,
                    flags,
                    _METHOD_DEFLATE,
                    dos_time,
                    dos_date,
                    crc,
                    len(body),
                    len(raw),
                    len(name_bytes),
                    0,
                    0,
                    0,
                    0,
                    0,
                    offset,
                )
                + name_bytes
            )
            offset += len(header_bytes) + len(name_bytes) + len(body)

        directory = b"".join(central)
        handle.write(directory)
        handle.write(
            _END_RECORD.pack(
                _SIGNATURE_END,
                0,
                0,
                len(central),
                len(central),
                len(directory),
                offset,
                0,
            )
        )
        written = offset + len(directory) + _END_RECORD.size
    finally:
        handle.close()
    return written


def password_is_supported(password: str | None) -> bool:
    """Can this archive carry the requested password at all?"""

    return password is None or bool(str(password))
