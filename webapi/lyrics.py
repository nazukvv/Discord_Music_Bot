"""Тексти пісень з LRCLIB (https://lrclib.net): безкоштовно, без ключа; синхронізовані по рядках, якщо є.

Назви на YouTube «брудні» («Artist - Song (Official Video) [4K]»), тож спершу вгадуємо виконавця й назву,
потім шукаємо в LRCLIB і беремо найкращий збіг: із синхронізованим текстом і схожою тривалістю.
"""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp

from youtube import Track

log = logging.getLogger(__name__)

LRCLIB = "https://lrclib.net/api"
# Без назви чи адреси проєкту: LRCLIB просить лише якийсь User-Agent.
USER_AGENT = "LyricsClient/1.0"
CACHE_TTL = 24 * 3600
MISS_TTL = 6 * 3600  # «не знайшли» теж кешуємо, щоб не смикати LRCLIB на кожне відкриття
CACHE_SIZE = 300
MAX_DURATION = 15 * 60  # мікси й концерти на годину — без тексту
MAX_DURATION_DIFF = 90  # кліп буває довшим за трек (інтро), але не на півтори хвилини

_BRACKETS = re.compile(r"[(\[{【「][^)\]}】」]*[)\]}】」]")
_NOISE = re.compile(
    r"\b(official|music|lyrics?|lyric|video|audio|visualizer|clip|mv|hd|hq|4k|remaster(ed)?|премьера|кліп|клип)\b",
    re.I,
)
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring|при уч\.?)\s+.*$", re.I)
_CHANNEL_NOISE = re.compile(r"(\s*-\s*topic$|vevo$|\s*official$|\s*music$)", re.I)
_DASHES = re.compile(r"\s+[-–—]\s+")
_LRC_STAMP = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")


@dataclass(slots=True)
class Lyrics:
    synced: list[tuple[float, str]]  # (секунда, рядок), за зростанням
    plain: str | None
    artist: str
    title: str

    def json(self) -> dict[str, Any]:
        return {
            "found": True,
            "synced": [{"t": round(t, 2), "text": text} for t, text in self.synced],
            "plain": self.plain,
            "artist": self.artist,
            "title": self.title,
            "source": "LRCLIB",
        }


def _clean(text: str) -> str:
    text = _NOISE.sub(" ", text)
    text = _FEAT.sub("", text)
    return re.sub(r"\s{2,}", " ", text).strip(" -–—|\"'«»")


def guess(title: str, channel: str | None) -> tuple[str, str]:
    """(виконавець, назва) з назви відео YouTube і каналу."""
    base = _BRACKETS.sub(" ", title).split("|")[0]
    parts = _DASHES.split(base, maxsplit=1)
    if len(parts) == 2:
        artist, name = parts
    else:
        artist, name = _CHANNEL_NOISE.sub("", channel or ""), base
    return _clean(artist), _clean(name)


def parse_lrc(text: str) -> list[tuple[float, str]]:
    lines: list[tuple[float, str]] = []
    for raw in text.splitlines():
        stamps = _LRC_STAMP.findall(raw)
        if not stamps:
            continue
        lyric = _LRC_STAMP.sub("", raw).strip()
        for minutes, seconds in stamps:
            lines.append((int(minutes) * 60 + float(seconds.replace(":", ".")), lyric))
    lines.sort(key=lambda item: item[0])
    return lines


def _score(record: dict[str, Any], duration: int | None) -> float | None:
    if record.get("instrumental") or not (record.get("syncedLyrics") or record.get("plainLyrics")):
        return None
    score = 2.0 if record.get("syncedLyrics") else 0.0
    if duration and record.get("duration"):
        diff = abs(float(record["duration"]) - duration)
        if diff > MAX_DURATION_DIFF:
            return None
        score += 3 if diff <= 3 else 1.5 if diff <= 10 else 0.5 if diff <= 30 else 0
    return score


class LyricsService:
    def __init__(self, session: Callable[[], aiohttp.ClientSession | None]) -> None:
        self._session = session
        self._cache: OrderedDict[str, tuple[float, Lyrics | None]] = OrderedDict()

    async def get(self, track: Track) -> Lyrics | None:
        if track.is_live or (track.duration and track.duration > MAX_DURATION):
            return None
        cached = self._cache.get(track.id)
        if cached:
            stored_at, lyrics = cached
            if time.monotonic() - stored_at < (CACHE_TTL if lyrics else MISS_TTL):
                return lyrics
        lyrics = await self._lookup(track)
        self._cache[track.id] = (time.monotonic(), lyrics)
        self._cache.move_to_end(track.id)
        while len(self._cache) > CACHE_SIZE:
            self._cache.popitem(last=False)
        return lyrics

    async def _lookup(self, track: Track) -> Lyrics | None:
        artist, name = guess(track.title, track.channel)
        if not name:
            return None
        queries: list[dict[str, str]] = []
        if artist:
            queries.append({"track_name": name, "artist_name": artist})
        queries.append({"q": f"{artist} {name}".strip()})
        for params in queries:
            records = await self._search(params)
            scored = [(s, r) for r in records if (s := _score(r, track.duration)) is not None]
            if scored:
                _, best = max(scored, key=lambda item: item[0])
                synced = parse_lrc(best.get("syncedLyrics") or "")
                return Lyrics(
                    synced=synced,
                    plain=best.get("plainLyrics") or None,
                    artist=str(best.get("artistName") or artist),
                    title=str(best.get("trackName") or name),
                )
        log.info("Текст не знайдено: %s — %s (%s)", artist, name, track.id)
        return None

    async def _search(self, params: dict[str, str]) -> list[dict[str, Any]]:
        session = self._session()
        if session is None:
            return []
        try:
            async with session.get(
                f"{LRCLIB}/search",
                params=params,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    log.warning("LRCLIB відповів %s на %s", resp.status, params)
                    return []
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            log.warning("LRCLIB недоступний: %s", exc)
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
