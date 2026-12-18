"""Small, short-lived review plans. Never store document text across requests."""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass

from server import pdf_ops


@dataclass(frozen=True)
class Plan:
    geometry: dict
    scanned: frozenset[int]
    unreadable: frozenset[int]


def prepare(coords, spans):
    scanned, read = set(), set()
    for c in coords:
        if c.from_ocr:
            scanned.add(c.page_index)
            if c.rect is not None:
                read.add(c.page_index)
    return Plan(pdf_ops.span_rectangles(coords, spans), frozenset(scanned),
                frozenset(scanned - read))


# The random bearer token belongs only to the reviewer who received it.
# The content and OCR configuration must also match before coordinates apply.
_TTL = 600
_lock = threading.Lock()
_plans = {}


def expire():
    now = time.monotonic()
    with _lock:
        for token, (deadline, _, _) in list(_plans.items()):
            if now >= deadline:
                del _plans[token]


def register(path, plan):
    if (not plan.scanned or not plan.geometry or len(plan.geometry) > 20000
            or sum(map(len, plan.geometry.values())) > 20000):
        return None
    key = pdf_ops._cache_key(path)
    if not key:
        return None
    token = secrets.token_hex(24)
    expire()
    with _lock:
        if len(_plans) >= 4:
            del _plans[next(iter(_plans))]
        _plans[token] = (time.monotonic() + _TTL, key, plan)
    return token


def lookup(token, path, spans):
    expire()
    with _lock:
        entry = _plans.get(token)
    if not entry or entry[1] != pdf_ops._cache_key(path):
        return None
    plan = entry[2]
    if all((s.start, s.end) in plan.geometry for s in spans):
        return plan
    return None


def discard(token):
    with _lock:
        _plans.pop(token, None)
