import { Clapperboard, Image, LoaderCircle, TriangleAlert } from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { type ClipMode, setClipMode, useClipMode } from "../lib/clip";
import { live } from "../lib/store";
import type { PlayerState, Track } from "../lib/types";
import { Cover } from "./Cover";

/** На скільки звук у войсі відстає від позиції плеєра (мережа + буфер Discord). */
const VOICE_LAG = 0.3;
/** Розсинхрон, після якого відео перемотується (менший підтягуємо швидкістю). */
const MAX_DRIFT = 0.5;
/** Перемотуючи вперед, ставимо відео трохи попереду: поки воно довантажується, звук наздожене. */
const SEEK_LEAD = 0.6;
const SEEK_COOLDOWN_MS = 2000;

/**
 * Кліп поточного треку без звуку (звук грає бот у войсі), синхронізований з позицією плеєра.
 * Поки відео вантажиться або не вдалось — показує обкладинку.
 */
export function VideoClip({ track, player, className = "" }: { track: Track; player: PlayerState | null; className?: string }) {
  const [src, setSrc] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [buffering, setBuffering] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const video = useRef<HTMLVideoElement>(null);
  const lastSeek = useRef(0);

  useEffect(() => setAttempt(0), [track.id]);

  useEffect(() => {
    let cancelled = false;
    let retry: number | undefined;
    setSrc(null);
    setError(null);
    setReady(false);
    api
      .video(track.id)
      .then((res) => !cancelled && setSrc(res.url))
      .catch((err: unknown) => {
        if (cancelled) return;
        if (attempt === 0) retry = window.setTimeout(() => setAttempt(1), 3000);
        else setError(err instanceof Error ? err.message : "Кліп недоступний");
      });
    return () => {
      cancelled = true;
      window.clearTimeout(retry);
    };
  }, [track.id, attempt]);

  const paused = !player || player.paused || player.preparing;

  useEffect(() => {
    const el = video.current;
    if (!el || !src) return;
    el.muted = true;
    const seek = (to: number) => {
      lastSeek.current = performance.now();
      el.playbackRate = 1;
      el.currentTime = Math.max(0, to);
    };
    const tick = () => {
      if (el.readyState < 1 || el.seeking) return; // ще нема метаданих або вже перемотується
      const target = Math.max(0, live.position() - VOICE_LAG);
      if (Number.isFinite(el.duration) && target >= el.duration) return;
      const drift = el.currentTime - target; // > 0 — відео попереду звуку
      const cooled = performance.now() - lastSeek.current > SEEK_COOLDOWN_MS;

      if (paused) {
        if (!el.paused) el.pause();
        if (Math.abs(drift) > MAX_DRIFT && cooled) seek(target);
        return;
      }
      if (drift < -MAX_DRIFT) {
        // Відстало (довантаження, перемотка у плеєрі): стрибаємо трохи вперед.
        if (cooled) seek(target + SEEK_LEAD);
        if (el.paused) void el.play().catch(() => {});
        return;
      }
      if (drift > MAX_DRIFT) {
        // Попереду: недалеко — просто чекаємо на паузі, поки звук наздожене; далеко — перемотуємо назад.
        if (drift < 3) {
          if (!el.paused) el.pause();
        } else if (cooled) {
          seek(target);
        }
        return;
      }
      el.playbackRate = Math.abs(drift) > 0.08 ? (drift > 0 ? 0.95 : 1.05) : 1;
      if (el.paused) void el.play().catch(() => {});
    };
    tick();
    const id = window.setInterval(tick, 250);
    return () => window.clearInterval(id);
  }, [src, paused]);

  return (
    <div className={`relative overflow-hidden bg-black ${className}`}>
      {!ready && <Cover src={track.thumbnail} fallbackSrc={track.thumbnail_small} alt="" className="absolute inset-0 size-full" rounded="" />}
      {src && !error && (
        <video
          ref={video}
          key={src}
          src={src}
          muted
          playsInline
          preload="auto"
          disablePictureInPicture
          onLoadedData={() => setReady(true)}
          onWaiting={() => setBuffering(true)}
          onPlaying={() => setBuffering(false)}
          onCanPlay={() => setBuffering(false)}
          onError={() => (attempt === 0 ? setAttempt(1) : setError("Не вдалося завантажити кліп"))}
          className={`absolute inset-0 size-full object-contain transition-opacity duration-500 ${ready ? "opacity-100" : "opacity-0"}`}
        />
      )}
      {!error && (buffering || !ready) && (
        <div className="pointer-events-none absolute inset-0 grid place-items-center">
          <span className="grid size-10 place-items-center rounded-full bg-black/60">
            <LoaderCircle className="size-5 animate-spin" />
          </span>
        </div>
      )}
      {error && (
        <span
          className="absolute bottom-2 left-2 inline-flex items-center gap-1.5 rounded-full bg-black/70 px-2.5 py-1 text-[11px] text-dim"
          title={error}
        >
          <TriangleAlert className="size-3.5" /> Кліп недоступний
        </span>
      )}
    </div>
  );
}

/** Перемикач «Обкладинка / Кліп». compact — лише іконки (поверх картинки). */
export function ClipToggle({ compact = false, className = "" }: { compact?: boolean; className?: string }) {
  const mode = useClipMode();
  const item = (value: ClipMode, label: string, icon: ReactNode) => (
    <button
      type="button"
      role="radio"
      aria-checked={mode === value}
      aria-label={label}
      title={label}
      onClick={(e) => {
        e.stopPropagation();
        setClipMode(value);
      }}
      className={`inline-flex items-center gap-1.5 rounded-full font-semibold transition [&>svg]:size-3.5 ${
        compact ? "size-7 justify-center" : "h-8 px-3.5 text-xs"
      } ${mode === value ? "bg-white text-[#111]" : "text-white/80 hover:text-white"}`}
    >
      {icon}
      {!compact && label}
    </button>
  );
  return (
    <div role="radiogroup" aria-label="Що показувати" className={`inline-flex rounded-full bg-black/60 p-0.5 backdrop-blur ${className}`}>
      {item("cover", "Обкладинка", <Image />)}
      {item("clip", "Кліп", <Clapperboard />)}
    </div>
  );
}
