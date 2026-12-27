import { useMemo, useState } from "react";
import { api, type HistoryEvent } from "../api/client";
import ContributionSkyline from "../components/ui/contribution-skyline";
import { invalidateQuery, useCachedQuery } from "../api/store";
import { formatEpoch } from "../lib/format";
import { Ban, Check, Star, X } from "lucide-react";
import { SessionsList } from "../components/SessionsList";
import { AccountFilterPill } from "../components/AccountFilterPill";
import SortableDataTable, { type Column } from "../components/ui/sortable-data-table";
import {
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  Page,
  SegmentedControl,
  TableSkeleton,
  TrackArtwork,
} from "../components/ui";

const EVENT_META: Record<string, { label: string; color: string }> = {
  play_start: { label: "Started", color: "var(--label-3)" },
  play_complete: { label: "Completed", color: "var(--sys-green)" },
  skip_early: { label: "Skipped", color: "var(--sys-orange)" },
  star: { label: "Starred", color: "var(--accent)" },
  unstar: { label: "Unstarred", color: "var(--label-3)" },
};

const PAGE_SIZE = 100;
type View = "timeline" | "sessions";
type Filter = "all" | "play_complete" | "skip_early" | "star";

export function HistoryPage() {
  const [view, setView] = useState<View>("timeline");
  const [selectedUser, setSelectedUser] = useState("admin");

  return (
    <Page wide>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <SegmentedControl
          layoutId="history-view-seg"
          ariaLabel="History view"
          value={view}
          onChange={setView}
          options={[
            { id: "timeline", label: "Timeline" },
            { id: "sessions", label: "Sessions" },
          ]}
        />
        <AccountFilterPill value={selectedUser} onChange={setSelectedUser} />
      </div>

      {view === "timeline" ? <TimelineView user={selectedUser} /> : <SessionsView user={selectedUser} />}
    </Page>
  );
}

/* ---------------------------- Timeline view ---------------------------- */

function TimelineView({ user }: { user: string }) {
  const [offset, setOffset] = useState(0);
  const [filter, setFilter] = useState<Filter>("all");
  const [flash, setFlash] = useState<string | null>(null);

  const apiFilter = filter === "all" ? undefined : filter;
  const { data, loading, error, refresh } = useCachedQuery(
    `history:${user}:${offset}:${apiFilter ?? "all"}`,
    () => api.history({ limit: PAGE_SIZE, offset, eventType: apiFilter, user }),
  );
  const events = data?.events ?? [];

  /* Daily play counts for the contribution skyline (separate full-year query). */
  const { data: histAll } = useCachedQuery(
    `skyline:${user}`,
    () => api.history({ limit: 2000, user }),
    { pollMs: 120_000 },
  );
  const skylineData = useMemo(() => {
    const byDay = new Map<string, number>();
    for (const ev of histAll?.events ?? []) {
      if (ev.event_type !== "play_start") continue;
      const d = new Date(ev.ts * 1000);
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
        d.getDate(),
      ).padStart(2, "0")}`;
      byDay.set(key, (byDay.get(key) ?? 0) + 1);
    }
    return [...byDay.entries()]
      .map(([date, count]) => ({ date, count }))
      .sort((a, b) => a.date.localeCompare(b.date));
  }, [histAll]);

  const rowAction = async (ev: HistoryEvent, action: "ban" | "unban" | "forgive_skips") => {
    try {
      await api.trackAction(ev.track_id, action, user);
      setFlash(`${action.replace("_", " ")} → ${ev.title || ev.track_id}`);
      invalidateQuery("taste:");
      await refresh();
      setTimeout(() => setFlash(null), 2200);
    } catch (e) {
      setFlash(e instanceof Error ? e.message : "Action failed");
      setTimeout(() => setFlash(null), 3000);
    }
  };

  const canPrev = offset > 0;
  const canNext = events.length === PAGE_SIZE;

  const columns: Column<HistoryEvent>[] = [
    {
      key: "ts",
      header: "When",
      render: (ev) => (
        <span className="tnum" style={{ color: "var(--label-2)" }}>
          {formatEpoch(ev.ts)}
        </span>
      ),
    },
    {
      key: "event_type",
      header: "Event",
      render: (ev) => {
        const meta = EVENT_META[ev.event_type] ?? {
          label: ev.event_type,
          color: "var(--label-3)",
        };
        return (
          <span className="flex items-center gap-1.5" style={{ color: meta.color }}>
            <span
              className="inline-block h-1.5 w-1.5 rounded-full"
              style={{ background: meta.color }}
            />
            {meta.label}
          </span>
        );
      },
    },
    {
      key: "title",
      header: "Track",
      render: (ev) => (
        <div className="flex items-center gap-2.5">
          <TrackArtwork coverArt={ev.cover_art} title={ev.title} size={34} radius={6} />
          <div className="min-w-0 flex-1">
            <div className="truncate font-medium" style={{ color: "var(--label)" }}>
              {ev.starred === 1 && (
                <Star size={11} className="mr-1 inline" style={{ color: "var(--accent)" }} />
              )}
              {ev.title || (
                <span className="italic" style={{ color: "var(--label-3)" }}>
                  unknown title
                </span>
              )}
            </div>
          </div>
        </div>
      ),
    },
    {
      key: "artist",
      header: "Artist",
      render: (ev) => (
        <span className="block max-w-[180px] truncate" style={{ color: "var(--label-2)" }}>
          {ev.artist || "—"}
        </span>
      ),
    },
    {
      key: "album",
      header: "Album",
      render: (ev) => (
        <span className="block max-w-[180px] truncate" style={{ color: "var(--label-2)" }}>
          {ev.album || "—"}
        </span>
      ),
    },
    {
      key: "id",
      header: "Actions",
      sortable: false,
      render: (ev) => (
        <span className="inline-flex items-center">
          {ev.banned === 1 ? (
            <button
              onClick={() => rowAction(ev, "unban")}
              title="Unban track"
              className="btn-ghost grid h-7 w-7 place-items-center rounded-[6px]"
              style={{ color: "var(--sys-green)" }}
            >
              <X size={13} />
            </button>
          ) : (
            <button
              onClick={() => rowAction(ev, "ban")}
              title="Ban track"
              className="btn-ghost grid h-7 w-7 place-items-center rounded-[6px]"
              style={{ color: "var(--sys-red)" }}
            >
              <Ban size={13} />
            </button>
          )}
          <button
            onClick={() => rowAction(ev, "forgive_skips")}
            title="Forgive skips for this track"
            className="btn-ghost ml-0.5 grid h-7 w-7 place-items-center rounded-[6px]"
            style={{ color: "var(--label-2)" }}
          >
            <Check size={13} />
          </button>
        </span>
      ),
    },
  ];

  return (
    <div className="flex flex-col gap-3">
      {histAll && skylineData.length > 0 && (
        <ContributionSkyline
          data={skylineData}
          unit="play"
          title="Listening activity — last year"
          palette="mono"
        />
      )}

      <div className="flex flex-wrap items-center gap-2">
        <SegmentedControl
          layoutId="history-filter-seg"
          ariaLabel="Event filter"
          value={filter}
          onChange={(id) => {
            setFilter(id);
            setOffset(0);
          }}
          options={[
            { id: "all", label: "All" },
            { id: "play_complete", label: "Completed" },
            { id: "skip_early", label: "Skips" },
            { id: "star", label: "Stars" },
          ]}
        />

        <div className="ml-auto flex items-center gap-2">
          {flash && (
            <span className="t-footnote" style={{ color: "var(--label-2)" }}>
              {flash}
            </span>
          )}
          <button
            onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
            disabled={!canPrev || loading}
            className="btn"
          >
            Newer
          </button>
          <button
            onClick={() => setOffset((o) => o + PAGE_SIZE)}
            disabled={!canNext || loading}
            className="btn"
          >
            Older
          </button>
        </div>
      </div>

      {error && (
        <div className="t-footnote" style={{ color: "var(--sys-red)" }}>
          {error}
        </div>
      )}

      {loading && events.length === 0 ? (
        <Card>
          <div className="overflow-x-auto px-6 pb-4 pt-1">
            <table className="w-full text-left">
              <tbody>
                <TableSkeleton rows={10} cols={6} />
              </tbody>
            </table>
          </div>
        </Card>
      ) : events.length === 0 ? (
        <Card>
          <CardBody>
            <EmptyState
              title="No listening events yet"
              hint="Plays, skips and stars recorded by the gateway will appear here."
            />
          </CardBody>
        </Card>
      ) : (
        <SortableDataTable
          rows={events}
          columns={columns}
          searchKeys={["title", "artist", "album"]}
          pageSize={25}
          selectable={false}
          className="max-w-none rounded-[14px]"
        />
      )}

      <div className="t-footnote text-center" style={{ color: "var(--label-3)" }}>
        {events.length} events loaded on this page — sorting and search apply to loaded events;
        use Newer / Older to page through history.
      </div>
    </div>
  );
}

/* ---------------------------- Sessions view ---------------------------- */

function SessionsView({ user }: { user: string }) {
  return (
    <Card>
      <CardHeader
        title="Listening Sessions"
        description="Events grouped into sessions; a gap of 30+ minutes starts a new session. Expand a session to see the exact playback chain."
      />
      <SessionsList user={user} />
    </Card>
  );
}