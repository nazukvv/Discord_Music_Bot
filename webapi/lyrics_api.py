"""GET /api/lyrics?guild=&id= — текст пісні, що зараз грає (LRCLIB, синхронізований по рядках, якщо є)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from aiohttp import web

from webapi.errors import ApiError
from webapi.lyrics import LyricsService

if TYPE_CHECKING:
    from webapi.server import ActivityServer

VIDEO_ID_RE = re.compile(r"[\w-]{11}")


class LyricsApi:
    _lyrics: LyricsService | None = None

    def _add_lyrics_routes(self: ActivityServer, r: web.UrlDispatcher) -> None:
        r.add_get("/api/lyrics", self.lyrics)

    def _lyrics_service(self: ActivityServer) -> LyricsService:
        if self._lyrics is None:
            self._lyrics = LyricsService(lambda: self.http)
        return self._lyrics

    async def lyrics(self: ActivityServer, request: web.Request) -> web.Response:
        identity, guild, _member = await self._context(request)
        self._limit(identity.user_id, "lyrics", 20, 60)
        video_id = request.query.get("id", "")
        if not VIDEO_ID_RE.fullmatch(video_id):
            raise ApiError(400, "Неправильний id відео")
        player = self.bot.players.get(guild.id)
        candidates = [player.current, *player.queue[:1]] if player else []
        track = next((t for t in candidates if t is not None and t.id == video_id), None)
        if track is None:
            raise ApiError(404, "Цей трек зараз не грає на сервері")
        found = await self._lyrics_service().get(track)
        return self._json(found.json() if found else {"found": False})
