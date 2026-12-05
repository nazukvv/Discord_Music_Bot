import { History, Search } from "lucide-react";
import { useState } from "react";
import { api } from "../../lib/api";
import { timeAgo } from "../../lib/format";
import { useLoad } from "../../lib/hooks";
import { useLibrary } from "../../lib/library";
import type { Perms } from "../../lib/perms";
import { router } from "../../lib/router";
import type { GuildState, HistoryTrack } from "../../lib/types";
import { Pill } from "../ui/Buttons";
import { Avatar } from "../ui/Bits";
import { Hero, Tabs } from "../ui/Hero";
import { TableEmpty, TrackTable } from "../ui/TrackTable";

type Tab = "server" | "mine";
const LIMIT = 100;

/** Історія прослуховувань: усе, що грало на сервері, або лише мої треки — з кнопкою «Повторити». */
export function HistoryPage({ state, perms }: { state: GuildState; perms: Perms }) {
  const lib = useLibrary();
  const [tab, setTab] = useState<Tab>("server");
  const currentKey = state.player?.current?.key ?? null;
  const rows = useLoad(
    (signal) => (tab === "server" ? api.history(signal, LIMIT) : api.recent(signal, LIMIT)).then((r) => r.tracks),
    [tab, currentKey, lib.version],
  );

  return (
    <>
      <Hero
        label="Історія"
        labelIcon={<History />}
        title="Історія прослуховувань"
        subtitle={tab === "server" ? `Що грало на «${state.guild.name}» — останні ${LIMIT}` : "Треки, які вмикав ти, — на будь-якому сервері"}
      />
      <Tabs
        value={tab}
        onChange={setTab}
        items={[
          { value: "server", label: "Сервер" },
          { value: "mine", label: "Мої" },
        ]}
      />
      <div className="border-t border-line pb-8">
        <TrackTable<HistoryTrack>
          tracks={rows.data ?? []}
          state={state}
          perms={perms}
          loading={rows.loading}
          replay
          aside={(track) => (
            <span className="flex items-center gap-2">
              {track.requester && <Avatar src={track.requester.avatar} name={track.requester.name} className="size-5" />}
              <span className="truncate">{timeAgo(track.played_at)}</span>
            </span>
          )}
          empty={
            <div className="pt-8">
              <TableEmpty
                icon={<History />}
                title="Історія порожня"
                text={tab === "server" ? "Щойно на сервері заграє музика, треки з'являться тут." : "Ти ще нічого не вмикав."}
                action={
                  <Pill variant="gray" size="sm" onClick={() => router.go({ name: "search" })}>
                    <Search className="size-3.5" /> Знайти трек
                  </Pill>
                }
              />
            </div>
          }
        />
      </div>
    </>
  );
}
