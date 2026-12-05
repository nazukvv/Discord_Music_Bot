import { Radio } from "lucide-react";
import { control } from "../../lib/actions";
import type { PlayerState } from "../../lib/types";

/** Перемикач «📻 Автоплей»: коли черга закінчиться, бот сам добирає схожі треки (YouTube Mix). */
export function AutoplayToggle({ player, disabled }: { player: PlayerState | null; disabled: boolean }) {
  const on = !!player?.autoplay;
  return (
    <button
      type="button"
      role="switch"
      aria-checked={on}
      disabled={disabled || !player}
      onClick={() => void control({ action: "autoplay", value: !on })}
      title={on ? "Автоплей увімкнено: коли черга закінчиться, додам схожі треки" : "Увімкнути автоплей: схожі треки, коли черга закінчиться"}
      className={`inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full px-2.5 text-[11px] font-semibold transition disabled:cursor-not-allowed disabled:opacity-40 ${
        on ? "bg-green/15 text-green" : "bg-white/[0.06] text-dim hover:text-white"
      }`}
    >
      <Radio className="size-3.5" />
      Автоплей
      <span className={`relative h-3.5 w-6 rounded-full transition ${on ? "bg-green" : "bg-white/20"}`}>
        <span className={`absolute top-0.5 size-2.5 rounded-full bg-white transition-all ${on ? "left-3" : "left-0.5"}`} />
      </span>
    </button>
  );
}
