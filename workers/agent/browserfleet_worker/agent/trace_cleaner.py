"""Copies a finished trace without what only the operator of this host may know.

That is the proxy that job pages go through, and the folders of the worker and of its
browser driver. Playwright records, for each response, the address it came from: behind
a proxy that is the proxy's. It has no switch for this.
"""

from __future__ import annotations

import json
import re
import time
import zipfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import IO, BinaryIO

import playwright

import browserfleet_worker

# A 200 MB recording takes about half a minute, nearly all of it to compress it again.
REWRITE_SECONDS = 120.0

_PIECE_BYTES = 256 * 1024
# What is kept back from each piece, in case a match goes on in the next one. Longer
# than any match, what is looked at around it included.
_OVERLAP_BYTES = 4096
# Files of one JSON object to a line. The others are what the pages loaded.
_RECORDS = (".trace", ".network", ".stacks")
_HIDDEN = b"redacted"  # which is also a valid host in an address

_ADDRESS = rb'(?P<address>"serverIPAddress":)"[^"\\]{0,100}"'
_PORT = rb'(?P<port>"_serverPort":)[0-9]{1,5}'
# A whole name, as in ``public_error``; in JSON an escape can come right before it.
_BEFORE = rb"(?:(?<![\w-])|(?<=\\[nrtbf])|(?<=\\u[0-9a-f]{4}))"
_AFTER = rb"(?![\w-])"
_NOT_A_KEY = rb'(?![^"\\]{0,200}":)'

_FOLDERS = [
    Path(playwright.__file__).parent,
    Path(browserfleet_worker.__file__).parent,
]


class _Hider:
    """Finds and replaces, in a stream, what must not be in a trace."""

    def __init__(self, proxies: Sequence[tuple[str, int | None]], records: bool):
        words: set[bytes] = set()  # one of them is in every match, in small letters
        patterns: list[bytes] = []
        for folder in _FOLDERS:
            name = str(folder)
            # The driver writes a letter such as "\u00f6" as it is, Python's JSON does not.
            in_json = {json.dumps(name, ensure_ascii=only) for only in (True, False)}
            for text in {name, folder.as_posix(), *(text[1:-1] for text in in_json)}:
                words.add(text.encode().lower())
                patterns.append(re.escape(text.encode()))
        for host, port in proxies:
            words.add(host.encode().lower())
            with_port = rb"(?:\]?:%d(?![0-9]))?" % port if port else b""
            patterns.append(
                _BEFORE
                + re.escape(host.encode())
                + with_port
                + _AFTER
                + (_NOT_A_KEY if records else b"")
            )
        patterns.sort(key=len, reverse=True)  # the longer of two names
        if records:
            words |= {b'"serveripaddress"', b'"_serverport"'}
            patterns += [_ADDRESS, _PORT]
        self._words = sorted(words)
        self._pattern = re.compile(b"|".join(patterns), re.IGNORECASE)

    @staticmethod
    def _replacement(match: re.Match[bytes]) -> bytes:
        found = match.groupdict()
        if address := found.get("address"):
            return address + b'""'
        if port := found.get("port"):
            return port + b"0"
        return _HIDDEN

    def pieces(self, source: Iterator[bytes]) -> Iterator[bytes]:
        kept = b""
        done = 0  # how much of ``kept`` is written; it is there to be looked at
        for piece in source:
            text = kept + piece
            # A match that begins after this is left to the next round.
            end = max(done, len(text) - _OVERLAP_BYTES)
            hidden, end = self._hide(text, done, end)
            yield hidden
            start = max(0, end - 16)
            kept, done = text[start:], end - start
        yield self._hide(kept, done, len(kept))[0]

    def _hide(self, text: bytes, start: int, end: int) -> tuple[bytes, int]:
        """``text[start:end]`` without what is hidden, and where it really ends."""
        small = text.lower()
        if not any(word in small for word in self._words):  # much faster
            return text[start:end], end
        parts: list[bytes] = []
        for match in self._pattern.finditer(text, start):
            if match.start() >= end:
                break
            parts += (text[start : match.start()], self._replacement(match))
            start = match.end()
        end = max(start, end)
        parts.append(text[start:end])
        return b"".join(parts), end


def clean_trace(
    source: BinaryIO,
    target: BinaryIO,
    *,
    proxies: Sequence[tuple[str, int | None]],
    max_bytes: int,
) -> None:
    """Copy the zip file, piece by piece. Raises if it fails or takes too long."""
    stop_at = time.monotonic() + REWRITE_SECONDS

    def check_limits() -> None:
        if time.monotonic() > stop_at:
            raise TimeoutError("the trace took too long to copy")
        if target.tell() > max_bytes:
            raise ValueError("the trace is too large")

    def read(entry: IO[bytes]) -> Iterator[bytes]:
        while piece := entry.read(_PIECE_BYTES):
            yield piece

    hiders: dict[bool, Callable[[Iterator[bytes]], Iterator[bytes]]] = {
        records: _Hider(proxies, records).pieces for records in (True, False)
    }
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, "w") as new:
        for info in old.infolist():
            copy = zipfile.ZipInfo(info.filename, info.date_time)
            copy.compress_type = info.compress_type
            copy.external_attr = info.external_attr
            with old.open(info) as entry, new.open(copy, "w") as written:
                first = entry.read(_PIECE_BYTES)
                pieces = _with_first(first, read(entry))
                records = info.filename.endswith(_RECORDS)
                # Pictures and fonts have a zero byte near their start; a change could
                # only break them.
                if records or b"\0" not in first[:1024]:
                    pieces = hiders[records](pieces)
                for piece in pieces:  # at least one, also of an empty file
                    check_limits()
                    written.write(piece)
    if target.tell() > max_bytes:
        raise ValueError("the trace is too large")


def _with_first(first: bytes, rest: Iterator[bytes]) -> Iterator[bytes]:
    yield first
    yield from rest
