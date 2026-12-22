"""Slurm host lists, such as ``gpu[01-03,07],login1``."""

from __future__ import annotations

import re

MAX_HOSTS = 4096
_RANGE = re.compile(r"^(\d+)(?:-(\d+))?$")


def _split_top_level(text: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return [p for p in (p.strip() for p in parts) if p]


def _numbers(body: str, limit: int) -> list[str]:
    out: list[str] = []
    for piece in body.split(","):
        match = _RANGE.match(piece.strip())
        if not match:
            raise ValueError(f"bad range {piece!r}")
        low, high = int(match[1]), int(match[2] or match[1])
        if low > high:
            raise ValueError(f"range {piece!r} runs backwards")
        if high - low + 1 + len(out) > limit:
            raise ValueError("host list is too long")
        width = len(match[1])  # gpu[01-10] keeps the zero padding of the low number
        out += [str(n).zfill(width) for n in range(low, high + 1)]
    return out


def _expand_one(item: str, limit: int) -> list[str]:
    """``r[1-2]n[1-2]`` -> r1n1, r1n2, r2n1, r2n2. Iterative, and the size is checked before each step."""
    hosts = [""]
    pending = ""  # literal text not yet added to every host: added once, before the next real range
    rest = item
    while rest:
        start = rest.find("[")
        if start < 0:
            pending += rest
            break
        end = rest.find("]", start)
        if end < 0:
            raise ValueError(f"unclosed bracket in {item!r}")
        numbers = _numbers(rest[start + 1 : end], limit)
        pending += rest[:start]
        if len(numbers) == 1:
            pending += numbers[0]
        else:
            if len(hosts) * len(numbers) > limit:
                raise ValueError("host list is too long")
            hosts = [h + pending + n for h in hosts for n in numbers]
            pending = ""
        rest = rest[end + 1 :]
    return [h + pending for h in hosts]


def expand_hostlist(text: str, limit: int = MAX_HOSTS) -> list[str]:
    """``gpu[01-02],cpu7`` -> ``["gpu01", "gpu02", "cpu7"]``. Raises ValueError for anything malformed."""
    if len(text) > 10_000:
        raise ValueError("host list is too long")
    hosts: dict[str, None] = {}
    for item in _split_top_level(text):
        hosts.update(dict.fromkeys(_expand_one(item, limit)))
        if len(hosts) > limit:
            raise ValueError("host list is too long")
    if not hosts:
        raise ValueError("empty host list")
    return list(hosts)
