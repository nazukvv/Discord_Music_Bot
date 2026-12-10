"""YouTube: пошук, розбір посилань і витягування прямого аудіо-URL через yt-dlp.

yt-dlp синхронний, тому всі виклики йдуть у окремий ThreadPoolExecutor.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.utils import DownloadError

from config import BASE_DIR, COOKIES_FILE

log = logging.getLogger(__name__)

SEARCH_SIZE = 20  # завжди шукаємо 20 (стільки ж часу, що й 10): кеш підходить автокомпліту, /search і Activity
SEARCH_CACHE_TTL = 15 * 60
SEARCH_CACHE_MAX = 300
PLAYLIST_LIMIT = 500

_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}
_URL_RE = re.compile(r"^(https?://)?([\w-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/", re.I)
_VIDEO_ID_RE = re.compile(r"^[\w-]{11}$")
_HIDDEN_TITLES = {"[Private video]", "[Deleted video]", "[Unavailable video]"}
_COOKIES_RUNTIME_DIR = BASE_DIR / "data" / "cookies"


class YouTubeError(Exception):
    """Помилка, текст якої можна показати користувачу."""


@dataclass(slots=True)
class Track:
    id: str
    title: str
    duration: int | None  # секунди; None — невідомо або стрім
    channel: str | None
    thumbnail: str | None = None
    is_live: bool = False
    requester_id: int | None = None
    autoplay: bool = False  # додав сам бот (автоплей / радіо), а не людина

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.id}"

    @property
    def thumb_small(self) -> str:
        # mqdefault: 16:9 без чорних смуг — і для мініатюр, і для обчислення кольору.
        return f"https://i.ytimg.com/vi/{self.id}/mqdefault.jpg"

    @property
    def thumb_large(self) -> str:
        return self.thumbnail or f"https://i.ytimg.com/vi/{self.id}/hqdefault.jpg"

    def for_requester(self, user_id: int) -> Track:
        return dataclasses.replace(self, requester_id=user_id)


@dataclass(slots=True)
class Resolved:
    tracks: list[Track]
    playlist_title: str | None = None
    playlist_url: str | None = None


@dataclass(slots=True)
class Stream:
    url: str
    duration: int | None
    is_live: bool
    thumbnail: str | None
    fetched_at: float  # time.monotonic()
    # YouTube віддає аудіо тільки після «передролу» (~5 с): до цього моменту googlevideo
    # відповідає 403. yt-dlp при завантаженні сам чекає; ми стрімимо, тож чекаємо самі.
    available_at: float = 0.0  # time.time()

    def wait_seconds(self) -> float:
        return max(0.0, self.available_at - time.time())


@dataclass(slots=True)
class VideoStream:
    """Окремий відеопотік (без звуку) для показу кліпу в Activity: звук і так грає бот у войсі."""

    url: str
    mime: str
    width: int | None
    height: int | None
    filesize: int | None
    fetched_at: float  # time.monotonic()
    available_at: float = 0.0  # time.time(), як у Stream

    def wait_seconds(self) -> float:
        return max(0.0, self.available_at - time.time())


# 480p H.264 (MP4) грає скрізь, зокрема в Discord на iOS, і бере ~1 Мбіт/с на глядача; далі — будь-яке відео до 480p.
# Лише звичайні файли (protocol=https): HLS-маніфест (web_safari) проксі кліпу по Range не віддасть.
VIDEO_FORMAT = (
    "bestvideo[height<=480][vcodec^=avc1][protocol=https]/bestvideo[height<=480][ext=mp4][protocol=https]"
    "/bestvideo[height<=480][ext=webm][protocol=https]/bestvideo[height<=480][protocol=https]"
    # mweb / android_vr часто дають лише формат 18: 360p зі звуком — для кліпу теж годиться
    "/best[height<=480][protocol=https]"
)
ROUTE_PREFER_FOR = 30 * 60  # що спрацювало після «потрібен вхід» — стільки секунд пробуємо першим
COOKIES_WARN_EVERY = 30 * 60  # як часто нагадувати в лозі, що кукі треба оновити
# Провайдер PO-токенів (bgutil-ytdlp-pot-provider): HTTP-сервер на сервері бота, плагін yt-dlp знаходить його сам.
POT_ADDRESS = ("127.0.0.1", 4416)
POT_CHECK_EVERY = 60
VIDEO_TTL = 2 * 3600  # посилання googlevideo живуть ~6 год; беремо з запасом
VIDEO_CACHE_SIZE = 32


def looks_like_url(text: str) -> bool:
    text = text.strip()
    return text.lower().startswith(("http://", "https://")) or bool(_URL_RE.match(text))


def is_youtube_url(text: str) -> bool:
    text = text.strip()
    if not text.lower().startswith(("http://", "https://")):
        text = "https://" + text
    host = (urlparse(text).hostname or "").lower()
    for prefix in ("www.", "m.", "music."):
        host = host.removeprefix(prefix)
    return host in _YOUTUBE_HOSTS


def video_id_from_url(url: str) -> str | None:
    """ID відео з простого посилання (watch?v=, youtu.be/, shorts/), інакше None."""
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    candidate: str | None = None
    if host.endswith("youtu.be"):
        candidate = parsed.path.strip("/").split("/")[0]
    elif parsed.path == "/watch":
        candidate = parse_qs(parsed.query).get("v", [None])[0]
    elif parsed.path.startswith(("/shorts/", "/live/")):
        candidate = parsed.path.split("/")[2]
    return candidate if candidate and _VIDEO_ID_RE.match(candidate) else None


def _normalize_query(query: str) -> str:
    return " ".join(query.lower().split())


class _YtdlLogger:
    """Перенаправляє вивід yt-dlp у logging (а не в stdout)."""

    _log = logging.getLogger("yt_dlp")

    def debug(self, msg: str) -> None:
        self._log.debug(msg)

    def info(self, msg: str) -> None:
        self._log.debug(msg)

    def warning(self, msg: str) -> None:
        if "cookies are no longer valid" in msg.lower():
            _cookies.mark_dead()
        self._log.warning(msg)

    def error(self, msg: str) -> None:
        self._log.debug(msg)  # помилки й так прилетять як DownloadError


class _CookieState:
    """cookies.txt — останній запасний варіант (див. _extract). Якщо yt-dlp каже, що кукі вже недійсні,
    цей файл більше не використовуємо, поки його не замінять, і граємо без нього."""

    def __init__(self) -> None:
        self.dead_mtime: float | None = None  # mtime cookies.txt, який YouTube відкинув
        self._warned_at = 0.0

    @staticmethod
    def _mtime() -> float | None:
        try:
            return COOKIES_FILE.stat().st_mtime
        except OSError:
            return None

    def usable(self) -> bool:
        mtime = self._mtime()
        return mtime is not None and mtime != self.dead_mtime

    def dead(self) -> bool:
        mtime = self._mtime()
        return mtime is not None and mtime == self.dead_mtime

    def mark_dead(self) -> None:
        mtime = self._mtime()
        if mtime is not None and mtime != self.dead_mtime:
            self.dead_mtime = mtime
            log.error(
                "cookies.txt більше не діє (YouTube відкинув кукі) — експортуй нові й заміни файл; поки що граю без кукі"
            )

    def warn_login(self) -> None:
        """YouTube вимагає вхід навіть з тим, що є, — нагадати в лозі, але не частіше раза на COOKIES_WARN_EVERY."""
        now = time.monotonic()
        if now - self._warned_at > COOKIES_WARN_EVERY:
            self._warned_at = now
            state = "протух" if self.dead() else "не допоміг" if COOKIES_FILE.is_file() else "відсутній"
            log.error("YouTube вимагає вхід («не бот»), а cookies.txt %s — онови кукі (див. README)", state)


_cookies = _CookieState()


def _needs_login(exc: Exception) -> bool:
    low = str(exc).lower()
    return (
        "sign in to confirm" in low
        or "not a bot" in low
        or "confirm your age" in low
        or "age-restricted" in low
        or "inappropriate for some users" in low
    )


_PLAIN, _ALT, _POT, _COOKIES = "без кукі", "інші клієнти", "PO-токен", "кукі"
# Клієнти YouTube, яким не потрібен PO-токен: перевірка «не бот» часто стосується лише частини клієнтів.
ALT_CLIENTS = ["android_vr", "web_safari"]
_pot_state = {"checked": 0.0, "up": False}
_route = {"strategy": _PLAIN, "until": 0.0}


def _pot_available() -> bool:
    """Чи запущено провайдер PO-токенів (перевіряємо не частіше раза на POT_CHECK_EVERY)."""
    now = time.monotonic()
    if now - _pot_state["checked"] > POT_CHECK_EVERY:
        try:
            with socket.create_connection(POT_ADDRESS, timeout=0.3):
                up = True
        except OSError:
            up = False
        _pot_state.update(checked=now, up=up)
    return bool(_pot_state["up"])


def _reason(exc: Exception) -> str:
    """Суть помилки yt-dlp без «ERROR: [youtube] id:» і хвоста з порадами — для лога."""
    text = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    text = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?", "", text)
    return text[:120]


def _plan() -> list[str]:
    """Сходинки: без кукі → інші клієнти → mweb із PO-токеном (якщо є провайдер) → кукі (якщо живі).
    Те, що спрацювало останнім після відмови, ставимо першим на ROUTE_PREFER_FOR секунд."""
    plan = [_PLAIN, _ALT]
    if _pot_available():
        plan.append(_POT)
    if _cookies.usable():
        plan.append(_COOKIES)
    preferred = _route["strategy"]
    if preferred in plan and preferred != plan[0] and time.monotonic() < float(_route["until"]):
        plan.remove(preferred)
        plan.insert(0, preferred)
    return plan


def _extract(target: str, **opts: Any) -> dict[str, Any] | None:
    """extract_info, що переживає «Sign in to confirm you're not a bot» (див. _plan). Кидає DownloadError."""
    plan = _plan()
    for index, strategy in enumerate(plan):
        extra = dict(opts)
        if strategy == _ALT:
            extra["extractor_args"] = {"youtube": {"player_client": ALT_CLIENTS}}
        if strategy == _POT:
            # mweb бере PO-токен у провайдера bgutil; формати там бідніші, але звук і 360p є.
            extra["extractor_args"] = {"youtube": {"player_client": ["mweb"]}}
        try:
            with yt_dlp.YoutubeDL(_options(cookies=strategy == _COOKIES, **extra)) as ydl:
                info = ydl.extract_info(target, download=False)
        except DownloadError as exc:
            fallthrough = _needs_login(exc) or (
                strategy in (_ALT, _POT) and "format is not available" in str(exc).lower()
            )
            if not fallthrough:
                raise
            if index == len(plan) - 1:
                _cookies.warn_login()
                raise
            log.info("YouTube не пустив (%s: %s) — пробую: %s", strategy, _reason(exc), plan[index + 1])
            continue
        if index > 0:
            _route.update(strategy=strategy, until=time.monotonic() + ROUTE_PREFER_FOR)
            log.info("YouTube пускає через «%s» — наступні %d хв пробую так одразу", strategy, ROUTE_PREFER_FOR // 60)
        return info
    return None


def _cookie_file_for_thread() -> str | None:
    """yt-dlp перезаписує cookiefile при закритті. Щоб паралельні потоки не зіпсували
    оригінальний cookies.txt, кожен потік працює зі своєю копією."""
    if not COOKIES_FILE.is_file():
        return None
    _COOKIES_RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    target = _COOKIES_RUNTIME_DIR / f"{threading.current_thread().name}.txt"
    shutil.copyfile(COOKIES_FILE, target)
    return str(target)


def _options(*, cookies: bool = False, **extra: Any) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 10,
        "extractor_retries": 2,
        # IPv4: з IPv6 YouTube частіше показує капчу/403.
        "source_address": "0.0.0.0",
        # JS-челенджі YouTube: використає Deno або Node.js, що знайде.
        "js_runtimes": {"deno": {}, "node": {}},
        "logger": _YtdlLogger(),
    }
    if cookies and (cookiefile := _cookie_file_for_thread()):
        opts["cookiefile"] = cookiefile
    opts.update(extra)
    return opts


def _friendly_error(exc: Exception) -> YouTubeError:
    text = str(exc)
    low = text.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        msg = (
            "YouTube просить підтвердити, що це не бот, а `cookies.txt` уже не діє — онови кукі (див. README)."
            if _cookies.dead()
            else "YouTube просить підтвердити, що це не бот. Поклади свіжий `cookies.txt` поруч із ботом (див. README)."
        )
    elif "age" in low and ("restricted" in low or "confirm your age" in low):
        msg = "Відео з віковим обмеженням — потрібен `cookies.txt` з акаунта 18+."
    elif "private video" in low:
        msg = "Це приватне відео."
    elif "members-only" in low or "join this channel" in low:
        msg = "Відео тільки для спонсорів каналу."
    elif "video unavailable" in low or "not available" in low:
        msg = "Відео недоступне (видалене або заблоковане в регіоні)."
    elif "premieres in" in low or "live event will begin" in low:
        msg = "Прем'єра/трансляція ще не почалась."
    else:
        msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?", "", text).strip()
        msg = msg[:300] or "Невідома помилка yt-dlp."
    return YouTubeError(msg)


def _thumbnail_exists(url: str) -> bool:
    """yt-dlp перелічує maxresdefault і для старих відео, де його нема; тоді i.ytimg.com віддає 404
    з картинкою-заглушкою (сірий прямокутник), яку браузер і Discord показали б як «обкладинку»."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=3) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False


def _best_thumbnail(info: dict[str, Any]) -> str | None:
    """Найкраща JPG-мініатюра, що реально існує (webp Discord теж показує, але JPG надійніший).

    Викликається лише в потоках yt-dlp (не в event loop), тож короткі HEAD-перевірки тут дозволені.
    """
    thumbs = info.get("thumbnails") or []
    candidates = [
        url
        for thumb in reversed(thumbs)  # yt-dlp сортує за зростанням якості
        if (url := thumb.get("url") or "").endswith(".jpg") and "vi_webp" not in url
    ]
    for url in candidates[:3]:
        if _thumbnail_exists(url):
            return url
    video_id = info.get("id")
    if isinstance(video_id, str) and _VIDEO_ID_RE.match(video_id):
        return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"  # є завжди
    return info.get("thumbnail")


def _track_from_entry(entry: dict[str, Any] | None) -> Track | None:
    if not entry:
        return None
    video_id = entry.get("id") or ""
    if entry.get("ie_key") not in (None, "Youtube") or not _VIDEO_ID_RE.match(video_id):
        return None
    title = entry.get("title") or video_id
    if title in _HIDDEN_TITLES:
        return None
    duration = entry.get("duration")
    live = entry.get("live_status") == "is_live" or bool(entry.get("is_live"))
    return Track(
        id=video_id,
        title=title,
        duration=int(duration) if duration and not live else None,
        channel=entry.get("channel") or entry.get("uploader"),
        is_live=live,
    )


class YouTube:
    def __init__(self, workers: int = 4) -> None:
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ytdl")
        self._cache: OrderedDict[str, tuple[float, list[Track]]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[list[Track]]] = {}
        # Треки з недавніх пошуків: посилання з автокомпліту не треба витягувати вдруге.
        self._known: OrderedDict[str, Track] = OrderedDict()
        # Відеопотоки для Activity: кеш і запити, що вже в дорозі (кілька глядачів — один запит до YouTube).
        self._videos: OrderedDict[str, VideoStream] = OrderedDict()
        self._video_inflight: dict[str, asyncio.Future[VideoStream]] = {}

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    async def _run[T](self, func: Any, *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, func, *args)

    # ---------- пошук ----------

    def known(self, video_id: str) -> Track | None:
        """Трек із недавніх пошуків (метадані з YouTube, без нового запиту)."""
        return self._known.get(video_id)

    def cached_search(self, query: str) -> list[Track] | None:
        key = _normalize_query(query)
        hit = self._cache.get(key)
        if hit is None:
            return None
        stamp, tracks = hit
        if time.monotonic() - stamp > SEARCH_CACHE_TTL:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return tracks

    def _remember(self, key: str, tracks: list[Track]) -> None:
        self._cache[key] = (time.monotonic(), tracks)
        self._cache.move_to_end(key)
        while len(self._cache) > SEARCH_CACHE_MAX:
            self._cache.popitem(last=False)
        for track in tracks:
            self._known[track.id] = track
            self._known.move_to_end(track.id)
        while len(self._known) > SEARCH_CACHE_MAX * SEARCH_SIZE:
            self._known.popitem(last=False)

    async def search(self, query: str, limit: int = SEARCH_SIZE) -> list[Track]:
        """Пошук з кешем; однакові запити, що летять одночасно, виконуються один раз."""
        key = _normalize_query(query)
        if not key:
            return []
        if (cached := self.cached_search(key)) is not None:
            return cached[:limit]

        future = self._inflight.get(key)
        if future is None:
            loop = asyncio.get_running_loop()
            future = loop.run_in_executor(self._pool, self._search_sync, key)
            self._inflight[key] = future

            def _done(fut: asyncio.Future[list[Track]], key: str = key) -> None:
                self._inflight.pop(key, None)
                if not fut.cancelled() and fut.exception() is None:
                    self._remember(key, fut.result())

            future.add_done_callback(_done)

        # shield: якщо автокомпліт перестане чекати, пошук усе одно доповнить кеш.
        tracks = await asyncio.shield(future)
        return tracks[:limit]

    def _search_sync(self, query: str) -> list[Track]:
        started = time.perf_counter()
        try:
            info = _extract(f"ytsearch{SEARCH_SIZE}:{query}", extract_flat=True)
        except DownloadError as exc:
            raise _friendly_error(exc) from exc
        tracks = [t for e in (info or {}).get("entries") or [] if (t := _track_from_entry(e))]
        log.debug("Пошук %r: %d рез. за %.2fс", query, len(tracks), time.perf_counter() - started)
        return tracks

    # ---------- посилання ----------

    async def resolve(self, query: str, *, playlist_limit: int = PLAYLIST_LIMIT) -> Resolved:
        """Посилання на відео/плейлист або текстовий запит (перший результат пошуку)."""
        query = query.strip()
        if looks_like_url(query):
            if not is_youtube_url(query):
                raise YouTubeError("Підтримується тільки YouTube.")
            if not query.lower().startswith(("http://", "https://")):
                query = "https://" + query
            video_id = video_id_from_url(query)
            if video_id and (known := self._known.get(video_id)) is not None:
                return Resolved(tracks=[known])
            return await self._run(self._resolve_url_sync, query, playlist_limit)

        results = await self.search(query, limit=1)
        if not results:
            raise YouTubeError(f"Нічого не знайшов за запитом «{query[:80]}».")
        return Resolved(tracks=[results[0]])

    def _resolve_url_sync(self, url: str, playlist_limit: int = PLAYLIST_LIMIT) -> Resolved:
        try:
            info = _extract(url, extract_flat="in_playlist", playlistend=playlist_limit, format="bestaudio/best")
        except DownloadError as exc:
            raise _friendly_error(exc) from exc
        if not info:
            raise YouTubeError("Не вдалося прочитати посилання.")

        if info.get("_type") == "playlist" or "entries" in info:
            tracks = [t for e in info.get("entries") or [] if (t := _track_from_entry(e))]
            if not tracks:
                raise YouTubeError("У плейлисті нема доступних відео.")
            return Resolved(
                tracks=tracks,
                playlist_title=info.get("title") or "Плейлист",
                playlist_url=info.get("webpage_url") or url,
            )

        track = _track_from_entry({**info, "ie_key": "Youtube"})
        if track is None:
            raise YouTubeError("За посиланням нема відео.")
        track.thumbnail = _best_thumbnail(info)
        return Resolved(tracks=[track])

    # ---------- автоплей ----------

    async def mix(self, video_id: str, limit: int = 25) -> list[Track]:
        """Схожі треки з YouTube Mix («радіо» за треком). Перший у списку — сам трек."""
        if not _VIDEO_ID_RE.match(video_id):
            raise YouTubeError("Неправильний id відео.")
        return await self._run(self._mix_sync, video_id, limit)

    def _mix_sync(self, video_id: str, limit: int) -> list[Track]:
        url = f"https://www.youtube.com/watch?v={video_id}&list=RD{video_id}"
        try:
            info = _extract(url, extract_flat="in_playlist", playlistend=limit, noplaylist=False)
        except DownloadError as exc:
            raise _friendly_error(exc) from exc
        return [t for e in (info or {}).get("entries") or [] if (t := _track_from_entry(e))]

    # ---------- стрім ----------

    async def stream(self, track: Track) -> Stream:
        """Свіже пряме аудіо-посилання. Викликати безпосередньо перед відтворенням."""
        return await self._run(self._stream_sync, track.url)

    # ---------- відео (кліп в Activity) ----------

    async def video(self, video_id: str, *, fresh: bool = False) -> VideoStream:
        """Відеопотік без звуку ≤480p. З кешу, якщо посилання ще свіже; fresh — витягнути заново (після 403)."""
        if not _VIDEO_ID_RE.match(video_id):
            raise YouTubeError("Неправильний id відео.")
        cached = self._videos.get(video_id)
        if cached and not fresh and time.monotonic() - cached.fetched_at < VIDEO_TTL:
            return cached
        if (pending := self._video_inflight.get(video_id)) is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future[VideoStream] = asyncio.get_running_loop().create_future()
        self._video_inflight[video_id] = future
        try:
            stream: VideoStream = await self._run(self._video_sync, video_id)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as exc:
            future.set_exception(exc)
            future.exception()  # позначаємо як оброблену, якщо ніхто більше не чекав
            raise
        finally:
            self._video_inflight.pop(video_id, None)
        future.set_result(stream)
        self._videos[video_id] = stream
        self._videos.move_to_end(video_id)
        while len(self._videos) > VIDEO_CACHE_SIZE:
            self._videos.popitem(last=False)
        return stream

    def forget_video(self, video_id: str) -> None:
        self._videos.pop(video_id, None)

    def _video_sync(self, video_id: str) -> VideoStream:
        started = time.perf_counter()
        try:
            info = _extract(f"https://www.youtube.com/watch?v={video_id}", format=VIDEO_FORMAT)
        except DownloadError as exc:
            raise _friendly_error(exc) from exc
        if not info:
            raise YouTubeError("yt-dlp нічого не повернув.")
        if info.get("is_live"):
            raise YouTubeError("Для трансляцій відео не показуємо.")
        fmt = (
            info
            if info.get("url")
            else next((f for f in info.get("requested_formats") or [] if f.get("vcodec") not in (None, "none")), {})
        )
        url = fmt.get("url")
        if not url or fmt.get("vcodec") in (None, "none"):
            raise YouTubeError("У цього відео нема відеодоріжки.")
        ext = fmt.get("ext") or "mp4"
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        stream = VideoStream(
            url=url,
            mime="video/webm" if ext == "webm" else "video/mp4",
            width=fmt.get("width"),
            height=fmt.get("height"),
            filesize=int(size) if size else None,
            fetched_at=time.monotonic(),
            available_at=float(fmt.get("available_at") or info.get("available_at") or 0),
        )
        log.debug(
            "Відео %s (%s, %sp) за %.2fс", video_id, fmt.get("format_id"), stream.height, time.perf_counter() - started
        )
        return stream

    def _stream_sync(self, url: str) -> Stream:
        started = time.perf_counter()
        try:
            info = _extract(url, format="bestaudio[acodec=opus]/bestaudio/best")
        except DownloadError as exc:
            raise _friendly_error(exc) from exc
        if not info:
            raise YouTubeError("yt-dlp нічого не повернув.")

        stream_url = info.get("url")
        available_at = info.get("available_at") or 0
        if not stream_url:
            for fmt in info.get("requested_formats") or []:
                if fmt.get("acodec") not in (None, "none"):
                    stream_url = fmt.get("url")
                    available_at = fmt.get("available_at") or available_at
                    break
        if not stream_url:
            raise YouTubeError("Не знайшов аудіо-потік для цього відео.")

        live = bool(info.get("is_live"))
        duration = info.get("duration")
        stream = Stream(
            url=stream_url,
            duration=int(duration) if duration and not live else None,
            is_live=live,
            thumbnail=_best_thumbnail(info),
            fetched_at=time.monotonic(),
            available_at=float(available_at),
        )
        log.debug(
            "Стрім %s (%s) за %.2fс, доступний через %.1fс",
            info.get("id"),
            info.get("format_id"),
            time.perf_counter() - started,
            stream.wait_seconds(),
        )
        return stream
