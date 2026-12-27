import { useEffect, useState } from "react";
import {
  Ban,
  Eraser,
  Flame,
  MoreHorizontal,
  RefreshCw,
  RotateCcw,
  Search,
  Star,
  X,
  Zap,
} from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import {
  api,
  type ArtistAction,
  type TasteArtist,
  type TasteTrack,
  type TrackAction,
} from "../api/client";
import { invalidateQuery, useCachedQuery } from "../api/store";
import { useToast } from "../components/AppShell";
import { AccountFilterPill } from "../components/AccountFilterPill";
import { affinityLabel, formatEpoch, sourceLabel, timeAgo } from "../lib/format";
import {
  Card,
  EmptyState,
  GlassSelect,
  Page,
  SegmentedControl,
  TableSkeleton,
  TrackArtwork,
} from "../components/ui";
import RingStats, { type RingStat } from "../components/ui/ring-stats";

/* Ring colours: solid system hexes (the component appends an alpha suffix,
   which CSS vars can't take). Readable on both themes. */
const RING_COLORS = ["#30d158", "#0a84ff", "#bf5af2", "#ff9f0a"];

type Tab = "tracks" | "artists" | "cache";

const PAGE_SIZE = 50;

export function TastePage() {
  const [tab, setTab] = useState<Tab>("tracks");
  const [selectedUser, setSelectedUser] = useState("admin");

  /* Genre affinity rings from the taste overview (top genres only). */
  const { data: overview } = useCachedQuery(
    `taste:overview:${selectedUser}`,
    () => api.tasteOverview(selectedUser),
    { pollMs: 120_000 },
  );
  const genreRings: RingStat[] = (overview?.topGenres ?? [])
    .slice(0, 4)
    .map((g, i) => ({
      label: g.genre,
      percent: Math.max(2, Math.min(100, (g.affinity / 10) * 100)),
      value: Number(g.affinity.toFixed(1)),
      caption: `${g.total_events} listening events`,
      color: RING_COLORS[i % RING_COLORS.length],
    }));

  return (
    <Page wide>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <SegmentedControl
          layoutId="taste-tab-seg"
          ariaLabel="Taste section"
          value={tab}
          onChange={setTab}
          options={[
            { id: "tracks", label: "Tracks" },
            { id: "artists", label: "Artists" },
            { id: "cache", label: "Radio memory" },
          ]}
        />
        <AccountFilterPill value={selectedUser} onChange={setSelectedUser} />
      </div>

      {genreRings.length > 0 && (
        <div className="mb-4">
          <RingStats stats={genreRings} className="max-w-none" />
        </div>
      )}

      {tab === "tracks" && <TracksTab user={selectedUser} />}
      {tab === "artists" && <ArtistsTab user={selectedUser} />}
      {tab === "cache" && <CacheTab />}
    </Page>
  );
}

/* ----------------------------- Track Inspector Drawer ----------------------------- */

function TrackInspectorDrawer({
  track,
  onClose,
  onAct,
  onPurge,
}: {
  track: TasteTrack | null;
  onClose: () => void;
  onAct: (trackId: string, action: TrackAction) => Promise<void>;
  onPurge: (trackId: string) => Promise<void>;
}) {
  useEffect(() => {
    if (!track) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [track, onClose]);

  return (
    <AnimatePresence>
      {track && (
        <motion.div
          role="dialog"
          aria-modal="true"
          aria-label="Track Inspector"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16 }}
          className="fixed inset-0 z-40 flex justify-end"
          style={{ background: "rgba(0,0,0,0.28)", backdropFilter: "blur(3px)" }}
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) onClose();
          }}
        >
          <motion.aside
            initial={{ x: "100%" }}
            animate={{ x: 0 }}
            exit={{ x: "100%" }}
            transition={{ type: "spring", stiffness: 420, damping: 38, mass: 0.8 }}
            className="glass-panel flex h-full w-[380px] max-w-[92vw] flex-col rounded-none border-l p-6"
            style={{ borderRadius: 0 }}
            onMouseDown={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3.5">
                <TrackArtwork coverArt={track.cover_art} title={track.title} size={68} radius={10} />
                <div className="min-w-0">
                  <div className="t-caption" style={{ color: "var(--label-3)" }}>
                    TRACK INSPECTOR
                  </div>
                  <h2 className="t-title2 mt-0.5 truncate" style={{ color: "var(--label)" }}>
                    {track.title || track.track_id}
                  </h2>
                  <div className="t-callout truncate" style={{ color: "var(--label-2)" }}>
                    {track.artist || "Unknown artist"}
                    {track.album ? ` · ${track.album}` : ""}
                  </div>
                </div>
              </div>
              <button
                onClick={onClose}
                className="btn-ghost grid h-7 w-7 shrink-0 place-items-center rounded-full"
                aria-label="Close inspector"
              >
                <X size={15} />
              </button>
            </div>

            <div className="mt-5 grid grid-cols-2 gap-2.5">
              {[
                ["Match", `${affinityLabel(track.affinity_score)} (${track.affinity_score.toFixed(1)})`],
                ["Plays", String(track.play_count)],
                ["Early skips", String(track.skip_count)],
                ["Manual boost", track.manual_boost > 0 ? `+${track.manual_boost.toFixed(0)}` : "0"],
              ].map(([lbl, val]) => (
                <div
                  key={lbl}
                  className="rounded-[10px] px-3 py-2.5"
                  style={{ background: "var(--fill-2)" }}
                >
                  <div className="t-caption" style={{ color: "var(--label-3)" }}>
                    {lbl}
                  </div>
                  <div className="t-title3 tnum mt-0.5" style={{ color: "var(--label)" }}>
                    {val}
                  </div>
                </div>
              ))}
            </div>

            <div
              className="t-footnote mt-4 flex flex-col gap-1.5 rounded-[10px] px-3 py-2.5"
              style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
            >
              <div className="flex justify-between gap-2">
                <span style={{ color: "var(--label-3)" }}>Last played</span>
                <span className="tnum">{timeAgo(track.last_played_at)}</span>
              </div>
              <div className="flex justify-between gap-2">
                <span style={{ color: "var(--label-3)" }}>Source</span>
                <span>{sourceLabel(track.track_id)}</span>
              </div>
              <div className="flex justify-between gap-2">
                <span style={{ color: "var(--label-3)" }}>Status</span>
                <span>
                  {track.banned === 1 ? "Banned" : track.starred === 1 ? "Starred" : "Active"}
                </span>
              </div>
              <div className="flex justify-between gap-2">
                <span style={{ color: "var(--label-3)" }}>Track ID</span>
                <span className="truncate font-mono text-[11px]">{track.track_id}</span>
              </div>
            </div>

            <div className="mt-6 flex flex-col gap-2">
              <div className="t-caption mb-0.5" style={{ color: "var(--label-3)" }}>
                ACTIONS
              </div>
              <button
                onClick={() => void onAct(track.track_id, "boost")}
                className="btn justify-start"
              >
                <Flame size={14} style={{ color: "var(--accent)" }} />
                Boost affinity (+25)
              </button>
              {track.manual_boost > 0 && (
                <button
                  onClick={() => void onAct(track.track_id, "reset_boost")}
                  className="btn justify-start"
                >
                  <RotateCcw size={14} />
                  Reset manual boost
                </button>
              )}
              <button
                onClick={() => void onAct(track.track_id, "forgive_skips")}
                className="btn justify-start"
              >
                <Zap size={14} style={{ color: "var(--sys-green)" }} />
                Forgive early skips
              </button>
              <button
                onClick={() => void onPurge(track.track_id)}
                className="btn justify-start"
              >
                <RefreshCw size={14} style={{ color: "var(--sys-orange)" }} />
                Purge audio cache &amp; re-resolve
              </button>
              <button
                onClick={() => void onAct(track.track_id, track.banned === 1 ? "unban" : "ban")}
                className="btn justify-start"
                style={{ color: track.banned === 1 ? "var(--sys-green)" : "var(--sys-red)" }}
              >
                <Ban size={14} />
                {track.banned === 1 ? "Unban track" : "Ban from recommendations"}
              </button>
              <button
                onClick={() => {
                  if (window.confirm(`Remove "${track.title || track.track_id}" from your listening memory?`)) {
                    void onAct(track.track_id, "remove").then(onClose);
                  }
                }}
                className="btn justify-start"
                style={{ color: "var(--sys-red)" }}
              >
                <Eraser size={14} />
                Remove from taste DB
              </button>
            </div>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

/* ----------------------------- Tracks tab ----------------------------- */

function TracksTab({ user }: { user: string }) {
  const toast = useToast();
  const [offset, setOffset] = useState(0);
  const [sort, setSort] = useState("affinity");
  const [filter, setFilter] = useState("");
  const [q, setQ] = useState(() => {
    try {
      const pending = sessionStorage.getItem("cadence_pending_taste_search") ?? "";
      if (pending) sessionStorage.removeItem("cadence_pending_taste_search");
      return pending;
    } catch {
      return "";
    }
  });
  const [searchInput, setSearchInput] = useState(q);
  const [selectedTrackId, setSelectedTrackId] = useState<string | null>(null);

  useEffect(() => {
    const onSearch = (e: Event) => {
      const detail = (e as CustomEvent<string>).detail;
      if (typeof detail === "string") {
        setSearchInput(detail);
        setQ(detail);
        setOffset(0);
      }
    };
    window.addEventListener("cadence:taste-search", onSearch);
    return () => window.removeEventListener("cadence:taste-search", onSearch);
  }, []);

  useEffect(() => {
    const id = setTimeout(() => {
      setQ(searchInput);
      setOffset(0);
    }, 300);
    return () => clearTimeout(id);
  }, [searchInput]);

  const { data, loading, refresh } = useCachedQuery(
    `taste:tracks:${user}:${offset}:${sort}:${q}:${filter}`,
    () =>
      api.tasteTracks({
        limit: PAGE_SIZE,
        offset,
        sort,
        q: q || undefined,
        filter: filter || undefined,
        user,
      }),
  );

  const tracks = data?.tracks ?? [];
  const total = data?.total ?? 0;
  const inspectedTrack = tracks.find((t) => t.track_id === selectedTrackId) ?? null;

  const act = async (trackId: string, action: TrackAction) => {
    try {
      await api.trackAction(trackId, action, user);
      toast(`${action.replace("_", " ")} applied`, "success");
      invalidateQuery("taste:");
      await refresh();
    } catch (e) {
      toast(e instanceof Error ? e.message : "Action failed", "error");
    }
  };

  const purge = async (trackId: string) => {
    try {
      const res = await api.purgeTrack(trackId);
      toast(
        res.reResolved
          ? `Purged & re-resolved from ${res.newSource ?? "upstream"}`
          : "Purged (no new source resolved)",
        "success",
      );
      await refresh();
    } catch (e) {
      toast(e instanceof Error ? e.message : "Purge failed", "error");
    }
  };

  const canPrev = offset > 0;
  const canNext = offset + PAGE_SIZE < total;

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative">
          <Search
            size={14}
            className="absolute left-2.5 top-1/2 -translate-y-1/2"
            style={{ color: "var(--label-3)" }}
          />
          <input
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="Search tracks…"
            className="h-8 w-56 rounded-[8px] pl-8 pr-2.5 text-[13px] outline-none placeholder:text-[var(--label-3)]"
            style={{ background: "var(--fill-2)", border: "none", color: "var(--label)" }}
          />
        </div>

        <GlassSelect
          ariaLabel="Sort tracks"
          value={sort}
          onChange={(v) => {
            setSort(v);
            setOffset(0);
          }}
          options={[
            { value: "affinity", label: "Sort: Affinity" },
            { value: "plays", label: "Sort: Plays" },
            { value: "skips", label: "Sort: Skips" },
            { value: "last_played", label: "Sort: Last played" },
          ]}
        />

        <GlassSelect
          ariaLabel="Filter tracks"
          value={filter}
          onChange={(v) => {
            setFilter(v);
            setOffset(0);
          }}
          options={[
            { value: "", label: "Filter: All" },
            { value: "starred", label: "Starred" },
            { value: "high_skip", label: "High skip" },
            { value: "banned", label: "Banned" },
            { value: "forgiven", label: "Forgiven" },
          ]}
        />

        <div className="ml-auto flex items-center gap-2">
          <span className="t-footnote tnum" style={{ color: "var(--label-3)" }}>
            {total} tracks
          </span>
        </div>
      </div>

      <Card>
        <div className="overflow-x-auto px-6 pb-4 pt-1">
          <table className="w-full text-left">
            <thead>
              <tr
                className="t-caption"
                style={{ color: "var(--label-3)", borderBottom: "1px solid var(--border)" }}
              >
                <th className="py-2 pr-2 font-normal">Track</th>
                <th className="hidden px-2 py-2 font-normal xl:table-cell">Source</th>
                <th className="px-2 py-2 text-right font-normal">Match</th>
                <th className="px-2 py-2 text-right font-normal">Plays</th>
                <th className="px-2 py-2 text-right font-normal">Skips</th>
                <th className="whitespace-nowrap px-2 py-2 font-normal">Last played</th>
                <th className="whitespace-nowrap py-2 pl-2 text-right font-normal">Inspect</th>
              </tr>
            </thead>
            <tbody>
              {loading && tracks.length === 0 && <TableSkeleton rows={10} cols={7} />}
              {!loading && tracks.length === 0 && (
                <tr>
                  <td colSpan={7}>
                    <EmptyState
                      title="No tracks match"
                      hint="Scrobble some music, or clear the search and filters."
                    />
                  </td>
                </tr>
              )}
              {tracks.map((t) => (
                <tr
                  key={t.track_id}
                  onClick={() => setSelectedTrackId(t.track_id)}
                  className="cursor-pointer transition-colors hover:bg-[color:var(--fill-2)]"
                  style={{ borderTop: "1px solid var(--border)" }}
                >
                  <td className="max-w-[320px] py-2 pr-2">
                    <div className="flex items-center gap-3">
                      <TrackArtwork coverArt={t.cover_art} trackId={t.track_id} title={t.title} size={40} radius={7} />
                      <div className="min-w-0 flex-1">
                        <div className="t-callout truncate font-medium" style={{ color: "var(--label)" }}>
                          {t.starred === 1 && (
                            <Star
                              size={11}
                              className="mr-1.5 inline"
                              style={{ color: "var(--accent)" }}
                            />
                          )}
                          {t.banned === 1 && (
                            <span className="t-caption mr-1.5" style={{ color: "var(--sys-red)" }}>
                              banned
                            </span>
                          )}
                          {t.manual_boost > 0 && (
                            <span className="t-caption mr-1.5" style={{ color: "var(--accent)" }}>
                              +{t.manual_boost.toFixed(0)}
                            </span>
                          )}
                          {t.title || t.track_id}
                        </div>
                        <div className="t-footnote truncate" style={{ color: "var(--label-2)" }}>
                          {t.artist || "Unknown artist"}
                          {t.album ? ` · ${t.album}` : ""}
                        </div>
                      </div>
                    </div>
                  </td>
                  <td className="hidden whitespace-nowrap px-2 py-2 xl:table-cell">
                    <span
                      className="t-caption rounded-full px-2 py-0.5"
                      style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
                    >
                      {sourceLabel(t.track_id)}
                    </span>
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2 text-right"
                    style={{ color: "var(--label)" }}
                  >
                    <span
                      className="t-caption rounded-full px-2 py-0.5"
                      style={{
                        background: t.affinity_score >= 3 ? "var(--accent-soft)" : "var(--fill-2)",
                        color: t.affinity_score >= 3 ? "var(--accent)" : "var(--label-2)",
                      }}
                    >
                      {affinityLabel(t.affinity_score)} · {t.affinity_score.toFixed(1)}
                    </span>
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2.5 text-right"
                    style={{ color: "var(--label-2)" }}
                  >
                    {t.play_count}
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2.5 text-right"
                    style={{
                      color: t.skip_count > 0 ? "var(--sys-orange)" : "var(--label-2)",
                    }}
                  >
                    {t.skip_count}
                  </td>
                  <td
                    className="t-callout whitespace-nowrap px-2 py-2.5"
                    style={{ color: "var(--label-2)" }}
                  >
                    {timeAgo(t.last_played_at)}
                  </td>
                  <td
                    className="whitespace-nowrap py-2.5 pl-2 text-right"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <button
                      onClick={() => setSelectedTrackId(t.track_id)}
                      title="Inspect & manage track"
                      aria-label={`Inspect ${t.title || t.track_id}`}
                      className="btn-ghost inline-grid h-7 w-7 place-items-center rounded-[6px]"
                    >
                      <MoreHorizontal size={14} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      <div className="flex items-center justify-end gap-2">
        <button
          onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
          disabled={!canPrev || loading}
          className="btn"
        >
          Previous
        </button>
        <button
          onClick={() => setOffset((o) => o + PAGE_SIZE)}
          disabled={!canNext || loading}
          className="btn"
        >
          Next
        </button>
      </div>

      <TrackInspectorDrawer
        track={inspectedTrack}
        onClose={() => setSelectedTrackId(null)}
        onAct={act}
        onPurge={purge}
      />
    </div>
  );
}

/* ----------------------------- Artists tab ----------------------------- */

function ArtistInspectorDrawer({
  artist,
  onClose,
  onAct,
}: {
  artist: TasteArtist | null;
  onClose: () => void;
  onAct: (artistNorm: string, action: ArtistAction) => Promise<void>;
}) {
  useEffect(() => {
    if (!artist) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [artist, onClose]);

  return (
    <AnimatePresence>
      {artist && (
        <motion.div
          role="dialog"
          aria-modal="true"
          aria-label="Artist Inspector"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16 }}
          className="fixed inset-0 z-40 flex justify-end"
          style={{ background: "rgba(0,0,0,0.28)", backdropFilter: "blur(3px)" }}
          onMouseDown={(e) => {
            if (e.target === e.currentTarget) onClose();
          }}
        >
          <motion.aside
            initial={{ x: "100%" }}
            animate={{ x: 0 }}
            exit={{ x: "100%" }}
            transition={{ type: "spring", stiffness: 420, damping: 38, mass: 0.8 }}
            className="glass-panel flex h-full w-[380px] max-w-[92vw] flex-col rounded-none border-l p-6"
            style={{ borderRadius: 0 }}
            onMouseDown={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-center gap-3.5">
                <div
                  className="t-title2 grid h-14 w-14 shrink-0 place-items-center rounded-full font-semibold"
                  style={{
                    background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
                    border: "1px solid var(--border)",
                    color: "var(--label-2)",
                  }}
                >
                  {(artist.display_name || "?").trim().slice(0, 1).toUpperCase()}
                </div>
                <div className="min-w-0">
                  <div className="t-caption" style={{ color: "var(--label-3)" }}>
                    ARTIST INSPECTOR
                  </div>
                  <h2 className="t-title2 mt-0.5 truncate" style={{ color: "var(--label)" }}>
                    {artist.display_name}
                  </h2>
                  <div className="t-callout" style={{ color: "var(--label-2)" }}>
                    {artist.banned === 1 ? "Banned from mixes" : "Active in mixes"}
                  </div>
                </div>
              </div>
              <button
                onClick={onClose}
                className="btn-ghost grid h-7 w-7 shrink-0 place-items-center rounded-full"
                aria-label="Close inspector"
              >
                <X size={15} />
              </button>
            </div>

            <div className="mt-5 grid grid-cols-2 gap-2.5">
              {[
                ["Match", `${affinityLabel(artist.affinity_score)} (${artist.affinity_score.toFixed(1)})`],
                ["Plays", String(artist.play_count)],
                ["Early skips", String(artist.skip_count)],
                ["Last played", timeAgo(artist.last_played_at)],
              ].map(([lbl, val]) => (
                <div
                  key={lbl}
                  className="rounded-[10px] px-3 py-2.5"
                  style={{ background: "var(--fill-2)" }}
                >
                  <div className="t-caption" style={{ color: "var(--label-3)" }}>
                    {lbl}
                  </div>
                  <div className="t-title3 tnum mt-0.5" style={{ color: "var(--label)" }}>
                    {val}
                  </div>
                </div>
              ))}
            </div>

            <div className="mt-6 flex flex-col gap-2">
              <div className="t-caption mb-0.5" style={{ color: "var(--label-3)" }}>
                ACTIONS
              </div>
              <button
                onClick={() => void onAct(artist.artist_norm, "boost")}
                className="btn justify-start"
              >
                <Flame size={14} style={{ color: "var(--accent)" }} />
                Boost artist (+25)
              </button>
              <button
                onClick={() => void onAct(artist.artist_norm, "reset_boost")}
                className="btn justify-start"
              >
                <RotateCcw size={14} />
                Reset manual boost
              </button>
              <button
                onClick={() => void onAct(artist.artist_norm, "forgive_skips")}
                className="btn justify-start"
              >
                <Zap size={14} style={{ color: "var(--sys-green)" }} />
                Forgive early skips
              </button>
              <button
                onClick={() =>
                  void onAct(artist.artist_norm, artist.banned === 1 ? "unban" : "ban")
                }
                className="btn justify-start"
                style={{ color: artist.banned === 1 ? "var(--sys-green)" : "var(--sys-red)" }}
              >
                <Ban size={14} />
                {artist.banned === 1 ? "Unban artist" : "Ban from recommendations"}
              </button>
            </div>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

function ArtistsTab({ user }: { user: string }) {
  const toast = useToast();
  const [q, setQ] = useState("");
  const [searchInput, setSearchInput] = useState("");
  const [selectedArtistNorm, setSelectedArtistNorm] = useState<string | null>(null);

  useEffect(() => {
    const id = setTimeout(() => {
      setQ(searchInput);
    }, 300);
    return () => clearTimeout(id);
  }, [searchInput]);

  const { data, loading, refresh } = useCachedQuery(
    `taste:artists:${user}:${q}`,
    () => api.tasteArtists({ limit: 200, q: q || undefined, user }),
  );
  const artists = data?.artists ?? [];

  const act = async (artistNorm: string, action: ArtistAction) => {
    try {
      await api.artistAction(artistNorm, action, user);
      toast(`${action.replace("_", " ")} applied`, "success");
      invalidateQuery("taste:");
      await refresh();
    } catch (e) {
      toast(e instanceof Error ? e.message : "Action failed", "error");
    }
  };

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative">
          <Search
            size={14}
            className="absolute left-2.5 top-1/2 -translate-y-1/2"
            style={{ color: "var(--label-3)" }}
          />
          <input
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="Search artists…"
            className="h-8 w-56 rounded-[8px] pl-8 pr-2.5 text-[13px] outline-none placeholder:text-[var(--label-3)]"
            style={{
              background: "var(--fill-2)",
              border: "none",
              color: "var(--label)",
            }}
          />
        </div>

        <div className="ml-auto flex items-center gap-2">
          <span className="t-footnote tnum" style={{ color: "var(--label-3)" }}>
            {artists.length} artists
          </span>
        </div>
      </div>

      <Card>
        <div className="overflow-x-auto px-6 pb-4 pt-1">
          <table className="w-full text-left">
            <thead>
              <tr
                className="t-caption"
                style={{ color: "var(--label-3)", borderBottom: "1px solid var(--border)" }}
              >
                <th className="py-2 pr-2 font-normal">Artist</th>
                <th className="px-2 py-2 text-right font-normal">Match</th>
                <th className="px-2 py-2 text-right font-normal">Plays</th>
                <th className="px-2 py-2 text-right font-normal">Skips</th>
                <th className="whitespace-nowrap px-2 py-2 font-normal">Last played</th>
                <th className="whitespace-nowrap py-2 pl-3 text-right font-normal">Inspect</th>
              </tr>
            </thead>
            <tbody>
              {loading && artists.length === 0 && <TableSkeleton rows={10} cols={6} />}
              {!loading && artists.length === 0 && (
                <tr>
                  <td colSpan={6}>
                    <EmptyState title="No artists match" hint="Try a different search term." />
                  </td>
                </tr>
              )}
              {artists.map((a) => (
                <tr
                  key={a.artist_norm}
                  onClick={() => setSelectedArtistNorm(a.artist_norm)}
                  className="cursor-pointer transition-colors hover:bg-[color:var(--fill-2)]"
                  style={{ borderTop: "1px solid var(--border)" }}
                >
                  <td
                    className="t-callout max-w-[320px] truncate py-2.5 pr-2 font-medium"
                    style={{ color: "var(--label)" }}
                  >
                    {a.banned === 1 && (
                      <span className="t-caption mr-1.5" style={{ color: "var(--sys-red)" }}>
                        banned
                      </span>
                    )}
                    {a.display_name}
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2.5 text-right"
                    style={{ color: "var(--label)" }}
                  >
                    <span
                      className="t-caption rounded-full px-2 py-0.5"
                      style={{
                        background: a.affinity_score >= 3 ? "var(--accent-soft)" : "var(--fill-2)",
                        color: a.affinity_score >= 3 ? "var(--accent)" : "var(--label-2)",
                      }}
                    >
                      {affinityLabel(a.affinity_score)} · {a.affinity_score.toFixed(1)}
                    </span>
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2.5 text-right"
                    style={{ color: "var(--label-2)" }}
                  >
                    {a.play_count}
                  </td>
                  <td
                    className="t-callout tnum px-2 py-2.5 text-right"
                    style={{
                      color: a.skip_count > 0 ? "var(--sys-orange)" : "var(--label-2)",
                    }}
                  >
                    {a.skip_count}
                  </td>
                  <td
                    className="t-callout whitespace-nowrap px-2 py-2.5"
                    style={{ color: "var(--label-2)" }}
                  >
                    {timeAgo(a.last_played_at)}
                  </td>
                  <td
                    className="whitespace-nowrap py-2.5 pl-3 text-right"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <button
                      onClick={() => setSelectedArtistNorm(a.artist_norm)}
                      title={`Inspect ${a.display_name}`}
                      aria-label={`Inspect ${a.display_name}`}
                      className="btn-ghost inline-grid h-7 w-7 place-items-center rounded-[6px]"
                    >
                      <MoreHorizontal size={14} />
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>

      <ArtistInspectorDrawer
        artist={artists.find((x) => x.artist_norm === selectedArtistNorm) ?? null}
        onClose={() => setSelectedArtistNorm(null)}
        onAct={act}
      />
    </div>
  );
}

/* ---------------------------- Similarity cache tab ---------------------------- */

function CacheTab() {
  const toast = useToast();
  const { data, loading, refresh } = useCachedQuery(
    "taste:similar-cache",
    () => api.similarCache(50),
  );
  const entries = data?.entries ?? [];

  const invalidate = async (seedKey?: string) => {
    try {
      const res = await api.invalidateSimilarCache(seedKey);
      toast(
        `Invalidated${seedKey ? ` “${seedKey}”` : " all seeds"} (${res.removed} removed)`,
        "success",
      );
      await refresh();
    } catch (e) {
      toast(e instanceof Error ? e.message : "Invalidate failed", "error");
    }
  };

  const ageLabel = (sec: number) =>
    sec >= 86_400
      ? `${(sec / 86_400).toFixed(1)}d`
      : sec >= 3_600
        ? `${(sec / 3_600).toFixed(1)}h`
        : `${Math.max(0, Math.round(sec))}m`;

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="t-footnote tnum" style={{ color: "var(--label-2)" }}>
          {loading && entries.length === 0 ? "Loading cached seeds…" : `${entries.length} cached seeds`}
        </span>
        <button
          onClick={() => {
            if (window.confirm("Clear all cached radio neighborhoods? They will rebuild automatically as you listen.")) {
              void invalidate();
            }
          }}
          disabled={loading || entries.length === 0}
          className="btn ml-auto"
        >
          Clear all
        </button>
      </div>

      <Card>
        <div className="overflow-x-auto px-6 pb-4 pt-1">
          <table className="w-full text-left">
            <thead>
              <tr
                className="t-caption"
                style={{ color: "var(--label-3)", borderBottom: "1px solid var(--border)" }}
              >
                <th className="py-2 pr-2 font-normal">Seed key</th>
                <th className="px-2 py-2 text-right font-normal">Candidates</th>
                <th className="px-2 py-2 text-right font-normal">Age</th>
                <th className="px-2 py-2 font-normal">Updated</th>
                <th className="py-2 pl-3 text-right font-normal">Actions</th>
              </tr>
            </thead>
            <tbody>
              {loading && entries.length === 0 && <TableSkeleton rows={8} cols={5} />}
              {!loading && entries.length === 0 && (
                <tr>
                  <td colSpan={5}>
                    <EmptyState
                      title="Similarity cache is empty"
                      hint="Co-play edges accumulate here as listening history grows."
                    />
                  </td>
                </tr>
              )}
              {entries.map((item) => (
                <tr
                  key={item.seedKey}
                  className="transition-colors hover:bg-[color:var(--fill-2)]"
                  style={{ borderTop: "1px solid var(--border)" }}
                >
                  <td
                    className="max-w-[360px] truncate py-2.5 pr-2 font-mono text-[12px]"
                    style={{ color: "var(--label)" }}
                  >
                    {item.seedKey}
                  </td>
                  <td
                    className="tnum px-2 py-2.5 text-right"
                    style={{ color: "var(--label-2)" }}
                  >
                    {item.candidateCount}
                  </td>
                  <td
                    className="tnum px-2 py-2.5 text-right"
                    style={{ color: "var(--label-2)" }}
                  >
                    {ageLabel(item.ageSec)}
                  </td>
                  <td
                    className="whitespace-nowrap px-2 py-2.5"
                    style={{ color: "var(--label-2)" }}
                  >
                    {formatEpoch(item.updatedAt)}
                  </td>
                  <td className="whitespace-nowrap py-2.5 pl-3 text-right">
                    <button
                      onClick={() => invalidate(item.seedKey)}
                      className="btn"
                      title={`Invalidate seed ${item.seedKey}`}
                    >
                      Invalidate
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>
    </div>
  );
}
