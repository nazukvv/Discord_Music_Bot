"""Черга і плеєр: окремий GuildPlayer на кожен сервер."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import logging
import math
import random
import time
from collections import deque
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

import discord

from ui import embeds, panels
from ui.panels import MAX_VOLUME, NO_PINGS, NowPlayingPanel, legacy_edit_kwargs
from youtube import Stream, Track, YouTubeError

if TYPE_CHECKING:
    from bot import Adolfik

log = logging.getLogger(__name__)

ALONE_TIMEOUT = 120  # нікого в каналі
IDLE_TIMEOUT = 300  # черга порожня
PROGRESS_INTERVAL = 12  # як часто оновлювати прогрес-бар (rate limit!)
PREFETCH_DELAY = 2  # через скільки секунд після старту треку брати URL наступного
PREFETCH_BEFORE_END = 25  # для довгих треків: за скільки секунд до кінця
PREFETCH_MAX_AGE = 30 * 60  # старіші передзавантажені URL не використовуємо (живуть вони ~6 год)
PANEL_RESEND_AFTER = 4  # стільки нових повідомлень під панеллю — переносимо її вниз
PANEL_MIN_INTERVAL = 2.5  # мінімум секунд між редагуваннями панелі (Discord обмежує частоту → 429)
ACTION_TTL = 90  # скільки секунд показувати «хто що натиснув» у футері
MAX_QUEUE = 1000
FRAME_SECONDS = 0.02  # discord.py читає PCM кадрами по 20 мс
AUTOPLAY_BATCH = 5  # скільки схожих треків додає автоплей за раз
AUTOPLAY_MAX_DURATION = 15 * 60  # мікси на годину автоплей не бере
AUTOPLAY_RECENT = 50  # не повторювати треки, що грали недавно
SKIP_VOTE_MIN_LISTENERS = 3  # з такої кількості людей у войсі скіп — голосуванням (50%)

FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
FFMPEG_OPTIONS = "-vn"

_background_tasks: set[asyncio.Task[None]] = set()


def spawn(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """create_task, який тримає посилання на таск, щоб його не прибрав GC посеред роботи."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


class LoopMode(enum.IntEnum):
    OFF = 0
    TRACK = 1
    QUEUE = 2

    @property
    def label(self) -> str:
        return ("Вимкнено", "Трек", "Вся черга")[self]

    @property
    def emoji(self) -> str:
        return ("🔁", "🔂", "🔁")[self]

    def next(self) -> LoopMode:
        return LoopMode((self + 1) % 3)


class TrackedSource(discord.PCMVolumeTransformer[discord.FFmpegPCMAudio]):
    """PCM-джерело з гучністю, що рахує відтворені кадри — звідси точна позиція треку."""

    def __init__(self, original: discord.FFmpegPCMAudio, volume: float, start_at: float = 0.0) -> None:
        super().__init__(original, volume=volume)
        self.start_at = start_at
        self.frames = 0

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames += 1
        return data

    @property
    def position(self) -> float:
        return self.start_at + self.frames * FRAME_SECONDS


class GuildPlayer:
    def __init__(self, bot: Adolfik, guild: discord.Guild, text_channel: discord.abc.Messageable) -> None:
        self.bot = bot
        self.guild = guild
        self.text_channel = text_channel

        self.queue: list[Track] = []
        self.current: Track | None = None
        self.source: TrackedSource | None = None
        self.loop_mode = LoopMode.OFF
        self.volume = bot.settings.default_volume
        self.color = bot.settings.embed_color

        self.panel: discord.Message | None = None
        self.messages_since_panel = 0
        self._last_action: tuple[str, float] | None = None

        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._track_end = asyncio.Event()
        self._interrupt = asyncio.Event()  # skip/stop, поки трек ще готується
        self._play_error: Exception | None = None
        self._skip = False
        self._stop = False
        self._seek_to: float | None = None  # ⏮ / перемотування: з якої секунди перезапустити трек
        self._pause_after_seek = False
        self._auto_paused = False
        self.closing = False
        # Таймер сну: коли (time.time()) вийти з войсу, або «після цього треку».
        self.sleep_at: float | None = None
        self.sleep_after_track = False
        self._sleep_task: asyncio.Task[None] | None = None
        # Голосування за скіп поточного треку (id учасників) і що грало недавно (для автоплею).
        self.skip_votes: set[int] = set()
        self._recent_ids: deque[str] = deque(maxlen=AUTOPLAY_RECENT)
        self._autoplay_task: asyncio.Task[None] | None = None
        self._panel_lock = asyncio.Lock()
        self._panel_waiting = False  # оновлення панелі вже в черзі — нові запити зливаються в нього
        self._panel_new_track = False
        self._panel_resend = False
        self._panel_edited_at = 0.0

        self._prefetch: tuple[str, asyncio.Task[Stream]] | None = None
        self._prefetch_timer: asyncio.Task[None] | None = None
        self._alone_task: asyncio.Task[None] | None = None
        self._main_task = asyncio.create_task(self._run(), name=f"player-{guild.id}")
        self._progress_task = asyncio.create_task(self._progress_loop(), name=f"progress-{guild.id}")

    # ---------- стан ----------

    @property
    def voice(self) -> discord.VoiceClient | None:
        vc = self.guild.voice_client
        return vc if isinstance(vc, discord.VoiceClient) else None

    @property
    def is_paused(self) -> bool:
        if self._seek_to is not None:
            return self._pause_after_seek  # трек перезапускається з нової секунди — показуємо запитаний стан
        vc = self.voice
        return bool(vc and vc.is_paused())

    @property
    def position(self) -> float:
        return self.source.position if self.source else 0.0

    @property
    def queue_duration(self) -> int:
        return sum(t.duration or 0 for t in self.queue)

    @property
    def last_action(self) -> str | None:
        if self._last_action and time.monotonic() - self._last_action[1] < ACTION_TTL:
            return self._last_action[0]
        return None

    @last_action.setter
    def last_action(self, text: str | None) -> None:
        self._last_action = (text, time.monotonic()) if text else None
        self._notify()

    def _notify(self) -> None:
        """Стан плеєра змінився — повідомити підписників (Activity) через PlayerManager."""
        if not self.closing:
            self.bot.players.notify(self.guild.id)

    def upcoming(self) -> Track | None:
        """Що заграє після поточного треку з урахуванням режиму повтору."""
        if self.loop_mode is LoopMode.TRACK and self.current:
            return self.current
        if self.queue:
            return self.queue[0]
        if self.loop_mode is LoopMode.QUEUE:
            return self.current
        return None

    def eta(self, queue_position: int) -> int | None:
        """Через скільки секунд заграє трек на позиції queue_position (1 = наступний)."""
        total = 0.0
        if self.current:
            if not self.current.duration:
                return None
            total += max(0.0, self.current.duration - self.position)
        for track in self.queue[: queue_position - 1]:
            if not track.duration:
                return None
            total += track.duration
        return int(total)

    # ---------- керування ----------

    def add(self, tracks: list[Track], *, warm: asyncio.Task[Stream] | None = None) -> tuple[int, int]:
        """Додає треки в кінець черги. Повертає (позиція першого, скільки додано).

        warm — уже запущене витягування стріму для першого трека (паралельно з підключенням до войсу).
        """
        free = MAX_QUEUE - len(self.queue)
        tracks = tracks[: max(0, free)]
        # Треки від автоплею завжди в кінці: те, що замовили люди, стає перед ними.
        by_people = any(not t.autoplay for t in tracks)
        insert_at = (
            next((i for i, t in enumerate(self.queue) if t.autoplay), len(self.queue)) if by_people else len(self.queue)
        )
        position = insert_at + 1
        if warm is not None:
            if tracks and self.current is None and not self.queue and self._prefetch is None:
                self._prefetch = (tracks[0].id, warm)
            else:
                warm.cancel()
        self.queue[insert_at:insert_at] = tracks
        if tracks:
            self._wake.set()
            self._ensure_prefetch()
            self._notify()
        return position, len(tracks)

    def toggle_pause(self) -> bool | None:
        """Повертає новий стан паузи або None, якщо нічого не грає."""
        vc = self.voice
        if vc is None:
            return None
        self._auto_paused = False
        if self._seek_to is not None:
            # Трек саме перезапускається з нової секунди: пауза застосується, щойно він заграє.
            self._pause_after_seek = not self._pause_after_seek
            self._notify()
            return self._pause_after_seek
        if vc.is_paused():
            vc.resume()
            self._notify()
            return False
        if vc.is_playing():
            vc.pause()
            self._notify()
            return True
        return None

    # ---------- голосування за скіп ----------

    def listeners(self) -> list[discord.Member]:
        """Люди (не боти) у голосовому каналі бота."""
        vc = self.voice
        channel = getattr(vc, "channel", None) if vc else None
        return [m for m in getattr(channel, "members", []) if not m.bot]

    def skip_needed(self) -> int:
        """Скільки голосів треба для скіпу: 1, якщо людей менше трьох, інакше половина (з округленням угору)."""
        count = len(self.listeners())
        return 1 if count < SKIP_VOTE_MIN_LISTENERS else math.ceil(count / 2)

    def vote_skip(self, member: discord.abc.User) -> tuple[bool, int, int]:
        """Голос за скіп поточного треку. Повертає (пропущено?, голосів, потрібно).

        Без голосування пропускає той, хто замовив трек, і модератори (переміщення учасників / керування сервером).
        """
        track = self.current
        if track is None:
            return False, 0, 0
        needed = self.skip_needed()
        perms = getattr(member, "guild_permissions", None)
        boss = member.id == track.requester_id or bool(perms and (perms.move_members or perms.manage_guild))
        present = {m.id for m in self.listeners()}
        self.skip_votes = {uid for uid in self.skip_votes if uid in present}
        self.skip_votes.add(member.id)
        votes = len(self.skip_votes)
        if boss or votes >= needed:
            self.skip()
            return True, votes, needed
        self._notify()
        return False, votes, needed

    def skip(self) -> bool:
        if self.current is None:
            return False
        self.skip_votes = set()
        self._skip = True
        self._interrupt.set()
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        self._notify()
        return True

    def set_sleep(self, minutes: int | None, *, after_track: bool = False) -> None:
        """Таймер сну: вийти через minutes хвилин або після поточного треку; без аргументів — скасувати."""
        if self._sleep_task:
            self._sleep_task.cancel()
            self._sleep_task = None
        self.sleep_at = None
        self.sleep_after_track = after_track
        if minutes:
            self.sleep_at = time.time() + minutes * 60
            self._sleep_task = asyncio.create_task(self._sleep_timer(minutes * 60))
        self._notify()

    async def _sleep_timer(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self.bot.players.destroy(self.guild.id, "😴 Таймер сну: вимикаю музику. На добраніч!")

    # ---------- автоплей ----------

    @property
    def autoplay(self) -> bool:
        # Налаштування живе в PlayerManager: не губиться, коли бот вийде з войсу й повернеться.
        return self.guild.id in self.bot.players.autoplay_guilds

    def set_autoplay(self, on: bool) -> bool:
        """Увімкнути/вимкнути автоплей. Вимкнення прибирає з черги треки, які додав автоплей."""
        if on:
            self.bot.players.autoplay_guilds.add(self.guild.id)
            if self.current is not None:
                self._maybe_autoplay(self.current)
        else:
            self.bot.players.autoplay_guilds.discard(self.guild.id)
            if self._autoplay_task:
                self._autoplay_task.cancel()
            self.queue[:] = [t for t in self.queue if not t.autoplay]
            self._ensure_prefetch()
        self._notify()
        return on

    def _maybe_autoplay(self, seed: Track) -> None:
        """Черга порожня, а автоплей увімкнено — у фоні добираємо схожі треки, поки грає поточний."""
        if not self.autoplay or self.queue or self.closing:
            return
        if self._autoplay_task and not self._autoplay_task.done():
            return
        self._autoplay_task = asyncio.create_task(self._autoplay_fill(seed))

    async def _autoplay_fill(self, seed: Track) -> None:
        try:
            candidates = await self.bot.yt.mix(seed.id)
        except YouTubeError as exc:
            log.warning("[%s] Автоплей: не вдалося взяти схожі треки для %s: %s", self.guild.name, seed.id, exc)
            return
        if self.closing or not self.autoplay or self.queue:
            return  # поки шукали, автоплей вимкнули або люди самі щось додали
        recent = {seed.id, *self._recent_ids}
        picks = [
            dataclasses.replace(t, autoplay=True, requester_id=None)
            for t in candidates
            if t.id not in recent and not t.is_live and (t.duration or 0) <= AUTOPLAY_MAX_DURATION
        ][:AUTOPLAY_BATCH]
        if not picks:
            log.info("[%s] Автоплей: нема нових схожих треків для %s", self.guild.name, seed.id)
            return
        self.add(picks)
        self.last_action = f"📻 Автоплей: додав {len(picks)} схожих треків"
        spawn(self.update_panel())

    def stop(self) -> None:
        self.queue.clear()
        self._stop = True
        self._interrupt.set()
        self._cancel_prefetch()
        vc = self.voice
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        self._notify()

    def seek(self, seconds: float) -> bool:
        """Перемотати поточний трек: той самий (ще свіжий) стрім, новий ffmpeg з `-ss`.

        Пауза зберігається: якщо трек стояв на паузі, після перемотування він теж стоїть.
        """
        vc = self.voice
        track = self.current
        if track is None or track.is_live or self.source is None or vc is None:
            return False
        pending = self._seek_to is not None  # попереднє перемотування ще виконується
        if not pending and not (vc.is_playing() or vc.is_paused()):
            return False
        target = max(0.0, float(seconds))
        if track.duration:
            target = min(target, max(0.0, track.duration - 1.0))
        if not pending:
            self._pause_after_seek = vc.is_paused() and not self._auto_paused
        self._seek_to = target
        self._auto_paused = False
        if not pending:
            vc.stop()  # _play_track побачить _seek_to і запустить трек з потрібної секунди
        return True

    def restart(self) -> bool:
        """⏮ Поточний трек — з початку."""
        return self.seek(0)

    def jump(self, position: int, track_id: str | None = None) -> Track | None:
        """Перейти на трек із черги (1 = наступний): прибрати треки перед ним і скіпнути поточний.

        track_id — захист від зсуву черги, поки меню було відкрите: якщо на позиції інший трек,
        шукаємо потрібний за id. У режимі «вся черга» пропущені треки йдуть у кінець черги.
        """
        index = position - 1
        if track_id is not None and not (0 <= index < len(self.queue) and self.queue[index].id == track_id):
            index = next((i for i, t in enumerate(self.queue) if t.id == track_id), -1)
        if not 0 <= index < len(self.queue):
            return None
        target = self.queue[index]
        skipped = self.queue[:index]
        del self.queue[:index]
        if self.loop_mode is LoopMode.QUEUE:
            self.queue.extend(skipped)
        if not self.skip():
            self._wake.set()
        self._notify()
        return target

    def move(self, from_pos: int, to_pos: int) -> Track | None:
        """Перемістити трек у черзі (позиції з 1)."""
        if not (1 <= from_pos <= len(self.queue) and 1 <= to_pos <= len(self.queue)):
            return None
        track = self.queue.pop(from_pos - 1)
        self.queue.insert(to_pos - 1, track)
        self._ensure_prefetch()
        self._notify()
        return track

    def set_volume(self, value: int) -> int:
        self.volume = max(0, min(MAX_VOLUME, value))
        if self.source:
            self.source.volume = self.volume / 100
        self._notify()
        return self.volume

    def set_loop(self, mode: LoopMode) -> LoopMode:
        self.loop_mode = mode
        self._ensure_prefetch()
        self._notify()
        return mode

    def cycle_loop(self) -> LoopMode:
        return self.set_loop(self.loop_mode.next())

    def shuffle(self) -> int:
        random.shuffle(self.queue)
        self._ensure_prefetch()
        self._notify()
        return len(self.queue)

    def remove(self, position: int) -> Track | None:
        if 1 <= position <= len(self.queue):
            track = self.queue.pop(position - 1)
            self._ensure_prefetch()
            self._notify()
            return track
        return None

    # ---------- головний цикл ----------

    async def _run(self) -> None:
        try:
            while not self.closing:
                if not self.queue and self.current is not None and not self._stop:
                    # Автоплей: зазвичай треки вже додані на старті попереднього; це — запасний шлях.
                    self._maybe_autoplay(self.current)
                    if self._autoplay_task and not self._autoplay_task.done():
                        await asyncio.wait({self._autoplay_task})
                    if self.queue:
                        continue
                if not self.queue:
                    self.current = None
                    self.source = None
                    self._notify()
                    await self._render_idle()
                    self._wake.clear()
                    try:
                        await asyncio.wait_for(self._wake.wait(), IDLE_TIMEOUT)
                    except TimeoutError:
                        await self.bot.players.destroy(self.guild.id, "Черга порожня вже 5 хвилин — виходжу 👋")
                        return
                    continue

                if not await self._wait_for_voice():
                    await self.bot.players.destroy(self.guild.id, "Втратив з'єднання з голосовим каналом 😕")
                    return

                track = self.queue.pop(0)
                self._skip = self._stop = False
                self._seek_to = None
                self._pause_after_seek = False
                played = await self._play_track(track)
                if self.sleep_after_track and not self.closing:
                    await self.bot.players.destroy(
                        self.guild.id, "😴 Таймер сну: трек дограв — вимикаю музику. На добраніч!"
                    )
                    return
                if self._stop or self.closing or not played:
                    continue
                if self.loop_mode is LoopMode.TRACK and not self._skip:
                    self.queue.insert(0, track)
                elif self.loop_mode is LoopMode.QUEUE:
                    self.queue.append(track)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Плеєр сервера %s впав", self.guild.id)
            await self.bot.players.destroy(self.guild.id, "Внутрішня помилка плеєра 😵 Спробуй /play ще раз.")

    async def _wait_for_voice(self, timeout: int = 15) -> bool:
        """discord.py сам перепідключається до войсу; даємо йому трохи часу."""
        for _ in range(timeout):
            vc = self.voice
            if vc and vc.is_connected():
                return True
            await asyncio.sleep(1)
        return False

    async def _play_track(self, track: Track) -> bool:
        """Грає трек до кінця. Повертає False, якщо трек так і не вдалося відтворити."""
        self.current = track
        self.source = None
        self.skip_votes = set()
        self._interrupt.clear()
        color_task = asyncio.create_task(self.bot.colors.color_for(track.id, track.thumb_small))
        try:
            stream = await self._take_stream(track)
        except YouTubeError as exc:
            color_task.cancel()
            await self._report_error(track, str(exc))
            return False
        if self._skip or self._stop or self.closing:
            color_task.cancel()
            return False

        track.is_live = stream.is_live
        track.duration = stream.duration or track.duration
        track.thumbnail = track.thumbnail or stream.thumbnail

        start_at = 0.0
        retried = False
        started = False
        source: TrackedSource | None = None
        while True:
            if not await self._wait_until_available(stream):
                color_task.cancel()
                return False
            if not started:
                self.color = await color_task  # колір рахувався паралельно з очікуванням
            vc = self.voice
            if vc is None or not vc.is_connected():
                # Зв'язок з войсом пропав: повертаємо трек у чергу, _run дочекається перепідключення.
                log.warning("Нема голосового з'єднання на %s, відкладаю %s", self.guild.id, track.id)
                self.queue.insert(0, track)
                return False
            try:
                source = self._make_source(stream, start_at)
            except discord.ClientException as exc:
                await self._report_error(track, f"ffmpeg не запустився: {exc}")
                return False

            self._track_end.clear()
            self._play_error = None
            self.source = source
            try:
                vc.play(source, after=self._after_play, signal_type="music")
            except discord.ClientException as exc:
                source.cleanup()
                await self._report_error(track, f"Не вдалося почати відтворення: {exc}")
                return False
            if self._pause_after_seek:
                self._pause_after_seek = False
                vc.pause()
            if not started:
                started = True
                log.info("[%s] ▶ %s (%s)", self.guild.name, track.title, track.id)
                self.bot.players.track_started(self, track)
                self._recent_ids.append(track.id)
                self._maybe_autoplay(track)  # черга спорожніла — добрати схожі, поки грає цей
                spawn(self.update_panel(new_track=True))  # не чекаємо: панель може стояти в черзі до 2.5 с
                self._schedule_prefetch(track)
            else:
                spawn(self.update_panel())  # після перемотування або повторного запиту стріму
            self._notify()

            await self._track_end.wait()
            if self._skip or self._stop or self.closing:
                return True
            if self._seek_to is not None:
                # ⏮ / перемотування: той самий стрім, ffmpeg з потрібної секунди (як при відновленні обриву).
                start_at, self._seek_to = self._seek_to, None
                continue

            position = source.position
            error = self._play_error
            ended_early = bool(not stream.is_live and track.duration and position < track.duration - 5)
            if (error or ended_early or source.frames == 0) and not retried:
                # Посилання протухло або обірвався стрім: один раз беремо свіже і продовжуємо з тієї ж секунди.
                retried = True
                log.warning("Стрім %s обірвався на %.1fс (%r) — перезапитую URL", track.id, position, error)
                try:
                    stream = await self.bot.yt.stream(track)
                except YouTubeError as exc:
                    await self._report_error(track, str(exc))
                    return source.frames > 0
                if self._skip or self._stop or self.closing:
                    return True
                start_at = 0.0 if stream.is_live else position
                continue

            if source.frames == 0:
                await self._report_error(track, "Стрім не віддає звук навіть після повторної спроби.")
                return False
            return True

    async def _wait_until_available(self, stream: Stream) -> bool:
        """Чекаємо, поки YouTube «відкриє» аудіо (див. Stream.available_at). False — якщо скіпнули."""
        delay = stream.wait_seconds()
        if delay <= 0:
            return not (self._skip or self._stop or self.closing)
        log.debug("Чекаю %.1fс, поки YouTube відкриє стрім", delay)
        try:
            await asyncio.wait_for(self._interrupt.wait(), timeout=delay + 0.3)
        except TimeoutError:
            pass
        return not (self._skip or self._stop or self.closing)

    def _make_source(self, stream: Stream, start_at: float) -> TrackedSource:
        before = FFMPEG_BEFORE
        if start_at >= 1:
            before = f"-ss {start_at:.2f} {before}"
        audio = discord.FFmpegPCMAudio(
            stream.url,
            executable=self.bot.settings.ffmpeg or "ffmpeg",
            before_options=before,
            options=FFMPEG_OPTIONS,
        )
        return TrackedSource(audio, volume=self.volume / 100, start_at=start_at)

    def _after_play(self, error: Exception | None) -> None:
        # Викликається з аудіо-потоку discord.py — повертаємось в event loop.
        self._loop.call_soon_threadsafe(self._on_play_end, error)

    def _on_play_end(self, error: Exception | None) -> None:
        if error:
            log.warning("Помилка відтворення на %s: %r", self.guild.id, error)
        self._play_error = error
        self._track_end.set()

    async def _report_error(self, track: Track, message: str) -> None:
        log.warning("[%s] Не вдалося відтворити %s: %s", self.guild.name, track.id, message)
        with contextlib.suppress(discord.HTTPException):
            await self.text_channel.send(embed=embeds.track_failed(track, message), delete_after=60)

    # ---------- передзавантаження URL наступного треку ----------

    def _schedule_prefetch(self, current: Track) -> None:
        if self._prefetch_timer:
            self._prefetch_timer.cancel()
        self._prefetch_timer = asyncio.create_task(self._prefetch_later(current))

    def _ensure_prefetch(self) -> None:
        """Черга змінилась — якщо «наступний» трек тепер інший, підтягнемо його URL заново."""
        if self.current is None or self.closing or self.source is None:
            return
        if self._prefetch_timer and not self._prefetch_timer.done():
            return  # таймер ще чекає і сам візьме актуальний «наступний»
        nxt = self.upcoming()
        if nxt is None or (self._prefetch and self._prefetch[0] == nxt.id):
            return
        self._prefetch_timer = asyncio.create_task(self._prefetch_later(self.current, delay=2))

    async def _prefetch_later(self, current: Track, delay: float = PREFETCH_DELAY) -> None:
        """URL наступного треку беремо заздалегідь, щоб не було тиші (YouTube ще й тримає ~5 с «передролу»).

        Звичайні треки — через кілька секунд після старту (тоді й skip майже миттєвий).
        Довгі — за ~25 с до кінця, щоб посилання не встигло постаріти.
        """
        duration = current.duration
        if duration and duration > PREFETCH_MAX_AGE - 60:
            while self.current is current:  # під час паузи позиція стоїть — це враховано
                remaining = duration - self.position
                if remaining <= PREFETCH_BEFORE_END:
                    break
                await asyncio.sleep(min(remaining - PREFETCH_BEFORE_END, 15))
        else:
            await asyncio.sleep(delay)
        nxt = self.upcoming()
        if self.current is not current or nxt is None or self.closing:
            return
        if self._prefetch and self._prefetch[0] == nxt.id:
            return
        self._cancel_prefetch()
        task = asyncio.create_task(self.bot.yt.stream(nxt))
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # без «exception never retrieved»
        self._prefetch = (nxt.id, task)
        log.debug("Передзавантажую стрім %s", nxt.id)

    def _cancel_prefetch(self) -> None:
        if self._prefetch:
            self._prefetch[1].cancel()
        self._prefetch = None

    async def _take_stream(self, track: Track) -> Stream:
        prefetched, self._prefetch = self._prefetch, None
        if prefetched:
            track_id, task = prefetched
            if track_id == track.id and not task.cancelled():
                try:
                    stream = await task
                    if time.monotonic() - stream.fetched_at < PREFETCH_MAX_AGE:
                        return stream
                except YouTubeError:
                    pass  # спробуємо ще раз нижче
            else:
                task.cancel()
        return await self.bot.yt.stream(track)

    # ---------- панель «Зараз грає» ----------

    async def update_panel(self, *, new_track: bool = False, resend: bool = False) -> None:
        """Оновити панель «Зараз грає».

        Часті виклики (кнопки, Activity, прогрес) зливаються: у черзі щонайбільше одне оновлення, а між
        редагуваннями — щонайменше PANEL_MIN_INTERVAL с. Без цього Discord відповідав 429, а запити, що
        чекали під замком, бот потім ще довго «доганяв». Оновлення з черги малює найсвіжіший стан.
        """
        if self.closing or self.current is None:
            return
        self._panel_new_track |= new_track
        self._panel_resend |= resend
        if self._panel_waiting:
            return  # оновлення вже чекає своєї черги — воно покаже і цю зміну
        self._panel_waiting = True
        started = False
        try:
            async with self._panel_lock:
                delay = PANEL_MIN_INTERVAL - (time.monotonic() - self._panel_edited_at)
                if delay > 0:
                    await asyncio.sleep(delay)
                # З цього моменту нові виклики ставлять наступне оновлення, а це малює стан «на зараз».
                self._panel_waiting = False
                started = True
                new_track, self._panel_new_track = self._panel_new_track, False
                resend, self._panel_resend = self._panel_resend, False
                if self.closing or self.current is None:
                    return
                try:
                    await self._render_panel(new_track=new_track, resend=resend)
                finally:
                    self._panel_edited_at = time.monotonic()
        finally:
            if not started:
                self._panel_waiting = False  # скасували, поки чекали черги

    async def _render_panel(self, *, new_track: bool, resend: bool) -> None:
        """Одне редагування (або перевідправлення) панелі. Викликати лише під _panel_lock."""
        view = NowPlayingPanel(self)
        if self.bot.stations.get(self.guild.id):
            # Є музичний канал — панель живе там, завжди одне й те саме повідомлення.
            message = await self.bot.stations.show(self.guild, view)
            if message is not None:
                self.panel = message
                return
        panel = self.panel
        resend = (
            resend
            or panel is None
            or panel.channel.id != getattr(self.text_channel, "id", None)
            or (new_track and self.messages_since_panel >= PANEL_RESEND_AFTER)
        )
        if not resend and panel is not None:
            try:
                self.panel = await panel.edit(view=view, allowed_mentions=NO_PINGS, **legacy_edit_kwargs(panel))
                return
            except discord.NotFound:
                pass  # панель видалили — надішлемо нову
            except discord.HTTPException as exc:
                if panel.flags.components_v2:
                    log.warning("Не вдалося оновити панель на %s: %s", self.guild.id, exc)
                    return
                # Стару embed-панель Discord не дав перетворити на Components V2 — замінимо новою.
                log.info(
                    "[%s] Стару embed-панель не вдалося перетворити на V2 (%s) — надсилаю нову",
                    self.guild.name,
                    exc,
                )
        if panel is not None:
            with contextlib.suppress(discord.HTTPException):
                await panel.delete()
        try:
            self.panel = await self.text_channel.send(view=view, allowed_mentions=NO_PINGS)
        except discord.HTTPException as exc:
            log.warning("Не можу надіслати панель на %s: %s", self.guild.id, exc)
            self.panel = None
            return
        self.messages_since_panel = 0

    async def _render_idle(self) -> None:
        if self.closing:
            return
        if self.bot.stations.get(self.guild.id):
            async with self._panel_lock:
                await self.bot.stations.show_welcome(self.guild, self.last_action or "черга закінчилась — напиши ще 🎧")
                self._panel_edited_at = time.monotonic()
            return
        if self.panel is None:
            return
        async with self._panel_lock:
            with contextlib.suppress(discord.HTTPException):
                await self.panel.edit(
                    view=panels.idle(self), allowed_mentions=NO_PINGS, **legacy_edit_kwargs(self.panel)
                )
            self._panel_edited_at = time.monotonic()

    async def _progress_loop(self) -> None:
        while not self.closing:
            await asyncio.sleep(PROGRESS_INTERVAL)
            try:
                vc = self.voice
                if self.current and self.source and vc and vc.is_playing():
                    await self.update_panel()
            except Exception:
                log.exception("Помилка оновлення прогресу на %s", self.guild.id)

    # ---------- автовихід ----------

    def on_voice_change(self) -> None:
        """Викликається, коли хтось зайшов/вийшов з каналу бота."""
        vc = self.voice
        if self.closing or vc is None or vc.channel is None:
            return
        listeners = [m for m in vc.channel.members if not m.bot]
        if listeners:
            if self._alone_task:
                self._alone_task.cancel()
                self._alone_task = None
            if self._auto_paused and vc.is_paused():
                vc.resume()
                self._auto_paused = False
                self.last_action = "▶️ Продовжую — у каналі знову є люди"
                spawn(self.update_panel())
        elif self._alone_task is None:
            if vc.is_playing():
                vc.pause()
                self._auto_paused = True
                self.last_action = "⏸ Пауза — у каналі нікого"
                spawn(self.update_panel())
            self._alone_task = asyncio.create_task(self._leave_when_alone())

    async def _leave_when_alone(self) -> None:
        await asyncio.sleep(ALONE_TIMEOUT)
        await self.bot.players.destroy(self.guild.id, "У каналі нікого вже 2 хвилини — виходжу 👋")

    async def close(self, reason: str | None) -> None:
        if self.closing:
            return
        self.closing = True
        me = asyncio.current_task()
        self._cancel_prefetch()
        for task in (
            self._main_task,
            self._progress_task,
            self._alone_task,
            self._prefetch_timer,
            self._sleep_task,
            self._autoplay_task,
        ):
            if task and task is not me:
                task.cancel()
        self.queue.clear()
        vc = self.voice
        if vc:
            with contextlib.suppress(Exception):
                await vc.disconnect(force=True)
        if self.bot.stations.get(self.guild.id):
            self.current = None
            await self.bot.stations.show_welcome(self.guild, reason)
        elif self.panel:
            with contextlib.suppress(discord.HTTPException):
                await self.panel.edit(
                    view=panels.goodbye(reason), allowed_mentions=NO_PINGS, **legacy_edit_kwargs(self.panel)
                )
        self.current = None
        self.source = None


class PlayerManager:
    def __init__(self, bot: Adolfik) -> None:
        self.bot = bot
        self._players: dict[int, GuildPlayer] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self.autoplay_guilds: set[int] = set()  # сервери з увімкненим автоплеєм (до перезапуску бота)
        self._listeners: list[Callable[[int], None]] = []
        self._track_listeners: list[Callable[[GuildPlayer, Track], None]] = []

    # ---------- підписка на зміни (Activity) ----------

    def subscribe(self, callback: Callable[[int], None]) -> Callable[[], None]:
        """callback(guild_id) викликається при будь-якій зміні плеєра на сервері: трек, пауза, черга,
        гучність, повтор, підключення/вихід бота. Має бути швидким і не блокувати (лише позначити «змінилось»).
        Повертає функцію відписки."""
        self._listeners.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(callback)

        return unsubscribe

    def on_track_start(self, callback: Callable[[GuildPlayer, Track], None]) -> Callable[[], None]:
        """callback(player, track) — трек щойно заграв (історія відтворення). Має бути швидким."""
        self._track_listeners.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._track_listeners.remove(callback)

        return unsubscribe

    def track_started(self, player: GuildPlayer, track: Track) -> None:
        for callback in list(self._track_listeners):
            try:
                callback(player, track)
            except Exception:
                log.exception("Помилка підписника старту треку")

    def all(self) -> list[GuildPlayer]:
        return [p for p in self._players.values() if not p.closing]

    def notify(self, guild_id: int) -> None:
        for callback in list(self._listeners):
            try:
                callback(guild_id)
            except Exception:
                log.exception("Помилка підписника плеєра")

    def get(self, guild_id: int | None) -> GuildPlayer | None:
        if guild_id is None:
            return None
        player = self._players.get(guild_id)
        return player if player and not player.closing else None

    async def join(
        self,
        channel: discord.VoiceChannel | discord.StageChannel,
        text_channel: discord.abc.Messageable,
    ) -> GuildPlayer:
        guild = channel.guild
        station_channel = self.bot.stations.channel(guild)
        if station_channel is not None:
            text_channel = station_channel
        async with self._locks.setdefault(guild.id, asyncio.Lock()):
            vc = guild.voice_client
            if vc is None:
                await channel.connect(self_deaf=True, timeout=20, reconnect=True)
                log.info("[%s] Підключився до %s", guild.name, channel.name)
            elif isinstance(vc, discord.VoiceClient) and vc.channel != channel:
                await vc.move_to(channel)

            player = self.get(guild.id)
            if player is None:
                player = GuildPlayer(self.bot, guild, text_channel)
                self._players[guild.id] = player
            else:
                player.text_channel = text_channel
            player.on_voice_change()
            self.notify(guild.id)
            return player

    async def destroy(self, guild_id: int, reason: str | None = None) -> None:
        player = self._players.pop(guild_id, None)
        if player:
            log.info("[%s] Плеєр закрито: %s", player.guild.name, reason)
            await player.close(reason)
            self.notify(guild_id)
            return
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client:
            with contextlib.suppress(Exception):
                await guild.voice_client.disconnect(force=True)

    async def shutdown(self) -> None:
        for guild_id in list(self._players):
            await self.destroy(guild_id, "Бот вимикається. До зустрічі! 👋")
