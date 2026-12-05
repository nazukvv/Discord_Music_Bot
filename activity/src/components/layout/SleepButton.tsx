import { Moon } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { useEffect, useRef, useState } from "react";
import { control } from "../../lib/actions";
import type { PlayerState } from "../../lib/types";
import { IconButton } from "../ui/Buttons";

const OPTIONS = [15, 30, 45, 60, 90];

function remaining(player: PlayerState | null): string | null {
  const sleep = player?.sleep;
  if (!sleep) return null;
  if (sleep.after_track && !sleep.at) return "після цього треку";
  if (!sleep.at) return null;
  const minutes = Math.max(1, Math.ceil((sleep.at - Date.now() / 1000) / 60));
  return `через ${minutes} хв`;
}

/** Таймер сну: 🌙 у плеєрі → «вимкнути через 15/30/…/90 хв» або «після цього треку». */
export function SleepButton({ player, disabled }: { player: PlayerState | null; disabled: boolean }) {
  const [open, setOpen] = useState(false);
  const [, tick] = useState(0);
  const wrap = useRef<HTMLDivElement>(null);
  const left = remaining(player);

  useEffect(() => {
    if (!player?.sleep?.at) return;
    const id = window.setInterval(() => tick((n) => n + 1), 15_000); // хвилини в підписі
    return () => window.clearInterval(id);
  }, [player?.sleep?.at]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (!wrap.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    return () => document.removeEventListener("pointerdown", onDown);
  }, [open]);

  const set = (value: number | "track") => {
    setOpen(false);
    void control({ action: "sleep", value });
  };

  return (
    <div ref={wrap} className="relative">
      <IconButton
        label={left ? `Таймер сну: вимкну ${left}` : "Таймер сну"}
        active={!!left}
        disabled={disabled}
        onClick={() => setOpen((o) => !o)}
      >
        <Moon className="size-[18px]" />
      </IconButton>
      <AnimatePresence>
        {open && (
          <motion.div
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 4 }}
            transition={{ duration: 0.12 }}
            role="menu"
            className="absolute right-0 bottom-full z-40 mb-2 w-56 rounded-xl border border-white/[0.08] bg-raise p-1.5 shadow-2xl"
          >
            <p className="px-3 pt-1.5 pb-2 text-xs text-dim">{left ? `Вимкну музику ${left}` : "Вимкнути музику…"}</p>
            {OPTIONS.map((minutes) => (
              <MenuRow key={minutes} onClick={() => set(minutes)}>
                {`через ${minutes} хв`}
              </MenuRow>
            ))}
            <MenuRow onClick={() => set("track")}>після цього треку</MenuRow>
            {left && (
              <MenuRow danger onClick={() => set(0)}>
                Скасувати таймер
              </MenuRow>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

function MenuRow({ children, onClick, danger = false }: { children: string; onClick: () => void; danger?: boolean }) {
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      className={`block w-full rounded-lg px-3 py-2 text-left text-[13px] font-medium transition hover:bg-white/[0.08] ${
        danger ? "text-[#ff6b5e]" : "text-white"
      }`}
    >
      {children}
    </button>
  );
}
