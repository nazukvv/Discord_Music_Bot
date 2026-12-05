"""Кліпи в Activity: бот віддає відео поточного треку (без звуку) через себе.

Звук і так грає бот у войсі; Activity показує відео без звуку й синхронізує його з позицією плеєра.
Напряму з YouTube браузер відео не візьме: посилання googlevideo прив'язані до IP сервера, де їх отримав
yt-dlp, а Discord пускає Activity лише на власний домен (URL mapping «/»). Тому — проксі з Range:
<video> просить шматки, бот бере їх у googlevideo (до 4 МБ за раз — так YouTube не гальмує) і віддає далі.

GET /api/video?guild=&id=   — (сесія) підписане посилання на відео треку, що зараз грає на сервері;
GET /api/video/stream/{id}?t= — (токен із посилання) самі байти, з підтримкою Range.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import web

from webapi import auth
from webapi.errors import ApiError
from youtube import YouTubeError

if TYPE_CHECKING:
    from webapi.server import ActivityServer

log = logging.getLogger(__name__)

VIDEO_ID_RE = re.compile(r"[\w-]{11}")
RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")
TOKEN_TTL = 3 * 3600
CHUNK = 4 * 1024 * 1024  # більший шматок за раз YouTube різко пригальмовує
COPY_BLOCK = 64 * 1024


class VideoApi:
    _video_http: aiohttp.ClientSession | None = None

    def _add_video_routes(self: ActivityServer, r: web.UrlDispatcher) -> None:
        r.add_get("/api/video", self.video_link)
        r.add_get(r"/api/video/stream/{video_id:[\w-]{11}}", self.video_stream)

    def _video_session(self) -> aiohttp.ClientSession:
        # Окрема сесія: у спільної total-таймаут 15 с, а відео віддається довше.
        if self._video_http is None or self._video_http.closed:
            self._video_http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30),
                headers={"User-Agent": "Mozilla/5.0"},
            )
        return self._video_http

    async def _close_video(self) -> None:
        if self._video_http is not None:
            await self._video_http.close()
            self._video_http = None

    async def video_link(self: ActivityServer, request: web.Request) -> web.Response:
        """Посилання на відео треку, що зараз грає (або стоїть наступним) на цьому сервері."""
        identity, guild, _member = await self._context(request)
        self._limit(identity.user_id, "video", 30, 60)
        video_id = request.query.get("id", "")
        if not VIDEO_ID_RE.fullmatch(video_id):
            raise ApiError(400, "Неправильний id відео")
        player = self.bot.players.get(guild.id)
        candidates = [player.current, *player.queue[:1]] if player else []
        track = next((t for t in candidates if t is not None and t.id == video_id), None)
        if track is None:
            raise ApiError(404, "Це відео зараз не грає на сервері")
        if track.is_live:
            raise ApiError(409, "Для трансляцій відео не показуємо", code="live")
        try:
            # Заодно прогріваємо кеш: перший шматок <video> отримає без затримки на yt-dlp.
            await asyncio.wait_for(self.bot.yt.video(video_id), timeout=30)
        except TimeoutError as exc:
            raise ApiError(504, "YouTube довго не відповідає") from exc
        except YouTubeError as exc:
            raise ApiError(409, str(exc), code="no_video") from exc
        token = auth.sign_value(self.secret, f"{guild.id}:{video_id}", TOKEN_TTL)
        return self._json({"url": f"/api/video/stream/{video_id}?t={token}"})

    async def video_stream(self: ActivityServer, request: web.Request) -> web.StreamResponse:
        video_id = request.match_info["video_id"]
        value = auth.check_value(self.secret, request.query.get("t"))
        if value is None or value.rpartition(":")[2] != video_id:
            raise ApiError(403, "Посилання на відео недійсне або застаріло")

        match = RANGE_RE.fullmatch(request.headers.get("Range", "").strip())
        start = int(match.group(1)) if match else 0
        wanted_end = int(match.group(2)) if match and match.group(2) else None

        for attempt in range(2):
            try:
                stream = await self.bot.yt.video(video_id, fresh=attempt > 0)
            except YouTubeError as exc:
                raise ApiError(502, str(exc)) from exc
            if stream.filesize is not None and start >= stream.filesize:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{stream.filesize}"})
            end = start + CHUNK - 1
            if wanted_end is not None:
                end = min(end, wanted_end)
            if stream.filesize is not None:
                end = min(end, stream.filesize - 1)
            if (wait := stream.wait_seconds()) > 0:
                await asyncio.sleep(min(wait, 8))  # «передрол» YouTube: раніше googlevideo дає 403

            upstream = await self._video_session().get(stream.url, headers={"Range": f"bytes={start}-{end}"})
            try:
                if upstream.status == 403 and attempt == 0:
                    log.info("Відео %s: googlevideo 403 — беру свіже посилання", video_id)
                    self.bot.yt.forget_video(video_id)
                    continue
                if upstream.status not in (200, 206):
                    raise ApiError(502, f"YouTube не віддав відео ({upstream.status})")
                headers = {
                    "Content-Type": stream.mime,
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "no-store",
                }
                for name in ("Content-Range", "Content-Length"):
                    if name in upstream.headers:
                        headers[name] = upstream.headers[name]
                response = web.StreamResponse(status=upstream.status, headers=headers)
                await response.prepare(request)
                try:
                    async for block in upstream.content.iter_chunked(COPY_BLOCK):
                        await response.write(block)
                    await response.write_eof()
                except (ConnectionResetError, aiohttp.ClientError, TimeoutError):
                    pass  # глядач перемотав або закрив Activity — <video> кидає старий запит
                return response
            finally:
                upstream.release()
        raise ApiError(502, "YouTube не віддав відео")
