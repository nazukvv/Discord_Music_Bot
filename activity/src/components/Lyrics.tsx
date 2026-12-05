import { LoaderCircle, MicVocal } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { seek } from "../lib/actions";
import { api } from "../lib/api";
import { live } from "../lib/store";
import type { LyricsResult, Track } from "../lib/types";

/** Звук у войсі приходить трохи пізніше за позицію плеєра — підсвічуємо рядок, який реально чути. */
const VOICE_LAG = 0.3;
/** Після ручної прокрутки не тягнемо текст до поточного рядка кілька секунд. */
const MANUAL_SCROLL_PAUSE_MS = 4000;

/**
 * Текст пісні (LRCLIB). Синхронізований: поточний рядок підсвічено й тримається посередині, клік по рядку —
 * перемотати туди (якщо можна керувати). Несинхронізований — просто текст.
 */
export function Lyrics({ track, canSeek, className = "" }: { track: Track; canSeek: boolean; className?: string }) {
  const [data, setData] = useState<LyricsResult | null>(null);
  const [failed, setFailed] = useState(false);
  const [active, setActive] = useState(-1);
  const box = useRef<HTMLDivElement>(null);
  const manualAt = useRef(0);
  const autoScrolling = useRef(false);

  useEffect(() => {
    const ctrl = new AbortController();
    setData(null);
    setFailed(false);
    setActive(-1);
    api
      .lyrics(track.id, ctrl.signal)
      .then(setData)
      .catch((err: unknown) => {
        if (!(err instanceof DOMException && err.name === "AbortError")) setFailed(true);
      });
    return () => ctrl.abort();
  }, [track.id]);

  const lines = data?.found ? data.synced : [];

  // Поточний рядок — за позицією плеєра (між оновленнями WS вона інтерполюється локально).
  useEffect(() => {
    if (!lines.length) return;
    const tick = () => {
      const pos = live.position() - VOICE_LAG;
      let index = -1;
      for (let i = 0; i < lines.length; i++) {
        if (lines[i]!.t <= pos) index = i;
        else break;
      }
      setActive(index);
    };
    tick();
    const id = window.setInterval(tick, 200);
    return () => window.clearInterval(id);
  }, [lines]);

  useEffect(() => {
    const el = box.current;
    if (!el || active < 0 || performance.now() - manualAt.current < MANUAL_SCROLL_PAUSE_MS) return;
    const line = el.querySelector<HTMLElement>(`[data-line="${active}"]`);
    if (!line) return;
    autoScrolling.current = true;
    el.scrollTo({ top: line.offsetTop - el.clientHeight / 2 + line.clientHeight / 2, behavior: "smooth" });
    window.setTimeout(() => (autoScrolling.current = false), 600);
  }, [active]);

  if (failed) return <Note className={className}>Не вдалося завантажити текст.</Note>;
  if (!data) {
    return (
      <div className={`grid place-items-center text-dim ${className}`}>
        <LoaderCircle className="size-5 animate-spin" />
      </div>
    );
  }
  if (!data.found) return <Note className={className}>Для цього треку тексту не знайшлося.</Note>;

  if (!lines.length) {
    return (
      <div className={`overflow-y-auto ${className}`}>
        <p className="text-[15px] leading-relaxed font-semibold whitespace-pre-line text-white/85">{data.plain}</p>
        <Source />
      </div>
    );
  }

  return (
    <div
      ref={box}
      onScroll={() => {
        if (!autoScrolling.current) manualAt.current = performance.now();
      }}
      className={`relative overflow-y-auto [mask-image:linear-gradient(to_bottom,transparent,black_12%,black_88%,transparent)] ${className}`}
    >
      <div className="py-[35%]">
        {lines.map((line, i) => (
          <button
            key={`${line.t}-${i}`}
            type="button"
            data-line={i}
            disabled={!canSeek}
            onClick={() => void seek(line.t)}
            className={`block w-full py-1.5 text-left text-lg leading-snug font-bold transition-colors duration-300 disabled:cursor-default ${
              i === active ? "text-white" : i < active ? "text-white/40" : "text-white/25"
            } ${canSeek ? "hover:text-white/70" : ""}`}
          >
            {line.text || "♪"}
          </button>
        ))}
        <Source />
      </div>
    </div>
  );
}

function Note({ children, className = "" }: { children: string; className?: string }) {
  return (
    <div className={`flex flex-col items-center justify-center gap-3 px-6 text-center text-sm text-dim ${className}`}>
      <MicVocal className="size-7 text-faint" />
      {children}
    </div>
  );
}

function Source() {
  return <p className="mt-6 text-[11px] text-faint">Текст: LRCLIB</p>;
}
