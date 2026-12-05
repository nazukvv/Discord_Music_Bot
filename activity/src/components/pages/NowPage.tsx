import { Disc3, Headphones, ListPlus, Radio, Search } from "lucide-react";
import { summon } from "../../lib/actions";
import { useClipMode } from "../../lib/clip";
import { openDialog } from "../../lib/dialogs";
import { useLibrary } from "../../lib/library";
import type { Perms } from "../../lib/perms";
import { router } from "../../lib/router";
import type { GuildState } from "../../lib/types";
import { Cover } from "../Cover";
import { Pill } from "../ui/Buttons";
import { Avatar, Equalizer, LikeButton } from "../ui/Bits";
import { Hero } from "../ui/Hero";
import { Lyrics } from "../Lyrics";
import { ClipToggle, VideoClip } from "../VideoClip";

/** «Зараз грає» на всю центральну колонку: великий кліп (або обкладинка) і трек під ним. */
export function NowPage({ state, perms }: { state: GuildState; perms: Perms }) {
  const lib = useLibrary();
  const mode = useClipMode();
  const player = state.player;
  const current = player?.current ?? null;

  if (!state.voice_channel || !current) {
    return (
      <Hero
        label="Зараз грає"
        labelIcon={<Disc3 />}
        title={state.voice_channel ? "Тиша в ефірі" : "Бот не в голосовому каналі"}
        subtitle={state.voice_channel ? "Знайди трек — і тут з'явиться кліп." : "Поклич бота у свій войс, і кліп заграє разом зі звуком."}
        actions={
          state.voice_channel ? (
            <Pill variant="green" onClick={() => router.go({ name: "search" })}>
              <Search className="size-[18px]" /> Знайти трек
            </Pill>
          ) : (
            <Pill
              variant="green"
              disabled={!perms.canSummon || !perms.summonChannel}
              title={perms.canSummon ? undefined : (perms.hint ?? undefined)}
              onClick={() => perms.summonChannel && void summon(perms.summonChannel)}
            >
              <Headphones className="size-[18px]" /> Покликати бота
            </Pill>
          )
        }
      />
    );
  }

  const paused = !!player?.paused || !!player?.preparing;
  const showClip = mode === "clip" && !current.is_live;
  return (
    <section className="mx-auto grid w-full max-w-6xl gap-6 px-4 pt-[80px] pb-8 sm:px-8 sm:pt-[88px] @5xl:grid-cols-[minmax(0,1fr)_300px]">
      <div className="min-w-0">
      <div className="relative aspect-video w-full overflow-hidden rounded-xl bg-black shadow-[0_20px_60px_rgba(0,0,0,0.6)]">
        {showClip ? (
          <VideoClip key={current.id} track={current} player={player} className="size-full" />
        ) : (
          <Cover src={current.thumbnail} fallbackSrc={current.thumbnail_small} alt={current.title} className="absolute inset-0 size-full" rounded="" />
        )}
        {!current.is_live && <ClipToggle className="absolute top-3 right-3" />}
      </div>

      <div className="mt-5 flex flex-col gap-4 @3xl:flex-row @3xl:items-start @3xl:justify-between">
        <div className="min-w-0">
          <p className="flex items-center gap-2 text-xs font-medium text-dim">
            {current.is_live ? <Radio className="size-3.5 text-green" /> : <Equalizer paused={paused} />}
            {current.is_live ? "Пряма трансляція" : "Зараз грає на сервері"}
          </p>
          <h1 className="mt-1.5 line-clamp-2 text-2xl leading-tight font-bold sm:text-[28px]" title={current.title}>
            {current.title}
          </h1>
          <p className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-dim">
            <span className="truncate">{current.channel ?? "—"}</span>
            {current.requester && (
              <span className="inline-flex items-center gap-1.5">
                · <Avatar src={current.requester.avatar} name={current.requester.name} className="size-5" /> замовив{" "}
                <span className="font-medium text-white">{current.requester.name ?? "хтось"}</span>
              </span>
            )}
          </p>
          {current.is_live && <p className="mt-2 text-xs text-faint">Для трансляцій кліп не показуємо — лише обкладинку.</p>}
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <LikeButton track={current} />
          {lib.ready && (
            <Pill variant="outline" size="sm" onClick={() => openDialog({ kind: "add-to-playlist", tracks: [current] })}>
              <ListPlus className="size-3.5" /> В плейлист
            </Pill>
          )}
        </div>
      </div>
      </div>
      <aside className="flex h-[380px] flex-col rounded-xl bg-side p-4 @5xl:h-auto @5xl:max-h-[calc(100vh-200px)]" aria-label="Текст пісні">
        <h2 className="mb-2 text-sm font-semibold">Текст</h2>
        <Lyrics key={current.id} track={current} canSeek={perms.canControl && !!player?.can_seek} className="min-h-0 flex-1" />
      </aside>
    </section>
  );
}
