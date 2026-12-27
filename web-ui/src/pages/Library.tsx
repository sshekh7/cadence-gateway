import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Check,
  Download,
  ListMusic,
  Loader2,
  Pencil,
  Replace,
  Search,
  Trash2,
  Users,
  X,
} from "lucide-react";
import {
  api,
  type CacheStats,
  type CollectionAlbum,
  type CollectionArtist,
  type CollectionTrack,
  type PurgeResult,
  type SongLibTrack,
} from "../api/client";
import { invalidateQuery, useCachedQuery } from "../api/store";
import {
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  GlassSelect,
  Page,
  PageHeader,
  SegmentedControl,
  SkeletonLine,
  TableSkeleton,
} from "../components/ui";
import { useToast } from "../components/AppShell";
import { formatBytes, formatDuration, formatEpoch } from "../lib/format";
import { CountUpStats, type Stat } from "../components/ui/count-up-stats";
import { SortableDataTable, type Column } from "../components/ui/sortable-data-table";
import SpringDialog from "../components/ui/spring-dialog";

type Tab = "collection" | "downloads" | "cached";
type CollectionView = "albums" | "artists" | "files";
type CollectionFilter = "all" | "duplicates" | "lossy" | "noart" | "untagged";

const FILTERS: { id: CollectionFilter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "duplicates", label: "Duplicates" },
  { id: "lossy", label: "Lossy" },
  { id: "noart", label: "No cover art" },
  { id: "untagged", label: "Missing year" },
];

const ALBUM_SORTS = [
  { value: "recent", label: "Recently added" },
  { value: "artist", label: "Artist A–Z" },
  { value: "year", label: "Year (newest)" },
  { value: "name", label: "Album A–Z" },
  { value: "size", label: "Largest first" },
] as const;

/* ------------------------------------------------------------------ */

export function LibraryPage() {
  const [tab, setTab] = useState<Tab>("collection");

  return (
    <Page wide>
      <PageHeader
        title="Library"
        subtitle="Your collection, download inbox and streamed cache."
      />
      <div className="mb-4">
        <SegmentedControl
          layoutId="library-tab-seg"
          ariaLabel="Library section"
          value={tab}
          onChange={setTab}
          options={[
            { id: "collection", label: "Collection" },
            { id: "downloads", label: "Downloads" },
            { id: "cached", label: "Cached" },
          ]}
        />
      </div>

      {tab === "collection" && <CollectionTab />}
      {tab === "downloads" && <DownloadsTab />}
      {tab === "cached" && <CachedTab />}
    </Page>
  );
}

/* ---------------------------- collection ---------------------------- */

function albumMatchesFilter(a: CollectionAlbum, f: CollectionFilter): boolean {
  switch (f) {
    case "duplicates":
      return a.duplicateCount > 0;
    case "lossy":
      return a.losslessCount < a.songCount;
    case "noart":
      return !a.hasArt;
    case "untagged":
      return a.year === 0 || !a.artist || a.name === "Unknown Album";
    default:
      return true;
  }
}

function trackMatchesFilter(t: CollectionTrack, f: CollectionFilter): boolean {
  switch (f) {
    case "duplicates":
      return t.isDuplicate;
    case "lossy":
      return !t.lossless;
    case "noart":
      return !t.hasCoverArt;
    case "untagged":
      return t.year === 0;
    default:
      return true;
  }
}

function qualityChip(a: CollectionAlbum): { label: string; color: string } {
  if (a.songCount > 0 && a.losslessCount === a.songCount)
    return { label: "Lossless", color: "var(--sys-green)" };
  if (a.losslessCount > 0) return { label: "Mixed", color: "var(--sys-orange)" };
  return { label: "Lossy", color: "var(--label-2)" };
}

/* Album cover with a monogram fallback (no art → gradient + initial). */
function AlbumArt({
  albumId,
  name,
  size,
  radius = 10,
}: {
  albumId: string;
  name: string;
  size: number;
  radius?: number;
}) {
  const [failed, setFailed] = useState(false);
  const src = `/rest/getCoverArt.view?id=${encodeURIComponent(albumId)}&size=${Math.max(200, size * 2)}`;
  return (
    <div
      className="relative grid shrink-0 place-items-center overflow-hidden"
      style={{
        width: size,
        height: size,
        borderRadius: radius,
        background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
        border: "1px solid var(--border)",
      }}
    >
      {!failed ? (
        <img
          src={src}
          alt={`${name} cover`}
          loading="lazy"
          decoding="async"
          onError={() => setFailed(true)}
          className="h-full w-full object-cover"
        />
      ) : (
        <span
          className="t-title2 font-semibold"
          style={{ color: "var(--label-3)", fontSize: Math.max(18, size * 0.32) }}
        >
          {(name.trim()[0] ?? "?").toUpperCase()}
        </span>
      )}
    </div>
  );
}

function FilterChips({
  value,
  onChange,
}: {
  value: CollectionFilter;
  onChange: (f: CollectionFilter) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {FILTERS.map((f) => {
        const active = value === f.id;
        return (
          <button
            key={f.id}
            onClick={() => onChange(f.id)}
            aria-pressed={active}
            className="h-7 rounded-full px-3 text-[12px] font-medium transition-colors"
            style={
              active
                ? {
                    background: "var(--accent)",
                    color: "var(--accent-contrast)",
                    border: "1px solid transparent",
                  }
                : {
                    background: "var(--fill-2)",
                    color: "var(--label-2)",
                    border: "1px solid var(--border)",
                  }
            }
          >
            {f.label}
          </button>
        );
      })}
    </div>
  );
}

/* Floating bulk-action bar shown while rows are selected. */
function BulkBar({
  count,
  onDelete,
  onLossless,
  onReplace,
  onClear,
  busy,
}: {
  count: number;
  onDelete: () => void;
  onLossless: () => void;
  onReplace: () => void;
  onClear: () => void;
  busy: boolean;
}) {
  return (
    <div className="pointer-events-none fixed inset-x-0 bottom-5 z-40 flex justify-center px-4">
      <div
        className="glass anim-pop pointer-events-auto flex items-center gap-2 rounded-[14px] px-3.5 py-2.5"
        style={{ border: "1px solid var(--border)", boxShadow: "var(--shadow-2)" }}
      >
        <span className="t-footnote mr-1" style={{ color: "var(--label-2)" }}>
          {count} selected
        </span>
        <button className="btn" onClick={onLossless} disabled={busy}>
          <Download size={13} strokeWidth={1.8} /> Lossless
        </button>
        <button className="btn" onClick={onReplace} disabled={busy}>
          <Replace size={13} strokeWidth={1.8} /> Replace
        </button>
        <button
          className="btn"
          onClick={onDelete}
          disabled={busy}
          style={{ color: "var(--sys-red)" }}
        >
          <Trash2 size={13} strokeWidth={1.8} /> Delete
        </button>
        <button className="btn btn-ghost" onClick={onClear} disabled={busy}>
          <X size={13} strokeWidth={1.8} /> Clear
        </button>
      </div>
    </div>
  );
}

function CollectionTab() {
  const toast = useToast();
  const [view, setView] = useState<CollectionView>("albums");
  const [filter, setFilter] = useState<CollectionFilter>("all");
  const [albumSort, setAlbumSort] = useState<(typeof ALBUM_SORTS)[number]["value"]>("recent");
  const [search, setSearch] = useState("");
  const [artistFilter, setArtistFilter] = useState<CollectionArtist | null>(null);

  const [selectedAlbums, setSelectedAlbums] = useState<Set<string>>(new Set());
  const [selectedTracks, setSelectedTracks] = useState<string[]>([]);
  const [confirmDelete, setConfirmDelete] = useState<null | { kind: "albums" | "tracks"; count: number }>(null);
  const [openAlbum, setOpenAlbum] = useState<CollectionAlbum | null>(null);
  const [editing, setEditing] = useState<CollectionTrack | null>(null);
  const [busy, setBusy] = useState(false);

  const { data: stats } = useCachedQuery("collection:stats", () => api.collectionStats(), {
    pollMs: 60_000,
  });
  const { data: albumData, loading: albumsLoading } = useCachedQuery(
    "collection:albums",
    () => api.collectionAlbums({ limit: 2000 }),
    { pollMs: 120_000 },
  );
  const { data: artistData, loading: artistsLoading } = useCachedQuery(
    "collection:artists",
    () => api.collectionArtists({ limit: 1000 }),
    { pollMs: 120_000 },
  );
  const { data: fileData, loading: filesLoading } = useCachedQuery(
    "collection:files",
    () => api.collectionTracks({ limit: 5000 }),
    { pollMs: 120_000 },
  );

  const albums = albumData?.albums ?? [];
  const artists = artistData?.artists ?? [];
  const allTracks = fileData?.tracks ?? [];

  /* Client-side filtering = instant search, no debounce round-trips. */
  const visibleAlbums = useMemo(() => {
    const q = search.trim().toLowerCase();
    let rows = albums.filter(
      (a) =>
        albumMatchesFilter(a, filter) &&
        (!artistFilter || a.artist === artistFilter.name) &&
        (!q ||
          a.name.toLowerCase().includes(q) ||
          a.artist.toLowerCase().includes(q) ||
          a.genre.toLowerCase().includes(q)),
    );
    rows = [...rows].sort((x, y) => {
      switch (albumSort) {
        case "artist":
          return x.artist.localeCompare(y.artist) || x.name.localeCompare(y.name);
        case "year":
          return y.year - x.year || x.name.localeCompare(y.name);
        case "name":
          return x.name.localeCompare(y.name);
        case "size":
          return y.sizeBytes - x.sizeBytes;
        default:
          return y.updatedAt.localeCompare(x.updatedAt) || x.name.localeCompare(y.name);
      }
    });
    return rows;
  }, [albums, filter, artistFilter, search, albumSort]);

  const visibleTracks = useMemo(() => {
    const q = search.trim().toLowerCase();
    return allTracks.filter(
      (t) =>
        trackMatchesFilter(t, filter) &&
        (!artistFilter || t.artist === artistFilter.name) &&
        (!q ||
          t.title.toLowerCase().includes(q) ||
          t.artist.toLowerCase().includes(q) ||
          t.album.toLowerCase().includes(q)),
    );
  }, [allTracks, filter, artistFilter, search]);

  const refreshCollection = useCallback(() => {
    invalidateQuery("collection:");
  }, []);

  /* ------------------------------ actions ------------------------------ */

  const downloadTracks = async (tracks: CollectionTrack[], replace: boolean) => {
    setBusy(true);
    let ok = 0;
    for (const t of tracks) {
      try {
        await api.songlibDownload({
          path: t.path,
          replace,
          title: t.title,
          artist: t.artist,
          album: t.album,
          durationSeconds: Math.round(t.durationSec),
        });
        ok += 1;
      } catch {
        /* per-row failures are non-fatal for the batch */
      }
    }
    setBusy(false);
    toast(
      `Queued ${ok} ${ok === 1 ? "song" : "songs"}${
        replace ? " with file replacement" : " for lossless download"
      }.`,
      "success",
    );
  };

  const downloadAlbums = async (albumIds: string[], replace: boolean) => {
    setBusy(true);
    let ok = 0;
    try {
      for (const id of albumIds) {
        const res = await api.collectionTracks({ albumId: id, limit: 500 });
        for (const t of res.tracks) {
          try {
            await api.songlibDownload({
              path: t.path,
              replace,
              title: t.title,
              artist: t.artist,
              album: t.album,
              durationSeconds: Math.round(t.durationSec),
            });
            ok += 1;
          } catch {
            /* skip */
          }
        }
      }
    } finally {
      setBusy(false);
    }
    toast(
      `Queued ${ok} ${ok === 1 ? "song" : "songs"}${
        replace ? " with file replacement" : " for lossless download"
      }.`,
      "success",
    );
  };

  const deleteTracks = async (tracks: CollectionTrack[]) => {
    setBusy(true);
    let ok = 0;
    for (const t of tracks) {
      try {
        await api.collectionDeleteTrack(t.path);
        ok += 1;
      } catch {
        /* skip */
      }
    }
    setBusy(false);
    setConfirmDelete(null);
    refreshCollection();
    toast(`Deleted ${ok} ${ok === 1 ? "file" : "files"}.`, "success");
  };

  const selectedAlbumTracks = useCallback(
    async (ids: string[]): Promise<CollectionTrack[]> => {
      const out: CollectionTrack[] = [];
      for (const id of ids) {
        const res = await api.collectionTracks({ albumId: id, limit: 500 });
        out.push(...res.tracks);
      }
      return out;
    },
    [],
  );

  /* ------------------------------ stats strip ------------------------------ */

  const statCards: Stat[] | null = stats
    ? ([
        { value: stats.tracks, label: "Tracks" },
        { value: stats.albums, label: "Albums" },
        { value: stats.artists, label: "Artists" },
        { value: stats.losslessPct, label: "Lossless", suffix: "%", decimals: 0 },
        { value: stats.duplicates, label: "Duplicates" },
        {
          value: stats.totalBytes / (1024 * 1024 * 1024),
          label: "On disk",
          suffix: " GB",
          decimals: 1,
        },
      ] satisfies Stat[])
    : null;

  const empty = !albumsLoading && albums.length === 0 && !filesLoading && allTracks.length === 0;

  return (
    <div className="flex flex-col gap-4">
      {statCards && stats && stats.tracks > 0 && (
        <CountUpStats stats={statCards} duration={900} className="max-w-none rounded-[14px]" />
      )}

      {empty ? (
        <Card>
          <CardBody>
            <EmptyState
              title="Your collection is empty"
              hint="Add music folders under Import Music, run a scan, and albums will appear here with cover art, quality and duplicate analysis."
            />
          </CardBody>
        </Card>
      ) : (
        <>
          {/* toolbar */}
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl
              layoutId="library-view-seg"
              ariaLabel="Collection view"
              value={view}
              onChange={setView}
              options={[
                { id: "albums", label: "Albums" },
                { id: "artists", label: "Artists" },
                { id: "files", label: "Files" },
              ]}
            />
            <div
              className="search-shell flex h-8 min-w-[200px] flex-1 items-center gap-2 rounded-[9px] px-2.5 sm:max-w-xs"
              style={{ background: "var(--fill-2)" }}
            >
              <Search size={13} strokeWidth={1.8} style={{ color: "var(--label-3)" }} />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search collection…"
                className="min-w-0 flex-1 bg-transparent text-[13px] outline-none"
                style={{ color: "var(--label)" }}
              />
              {search && (
                <button
                  onClick={() => setSearch("")}
                  aria-label="Clear search"
                  className="grid h-4 w-4 shrink-0 place-items-center"
                  style={{ color: "var(--label-3)" }}
                >
                  <X size={12} />
                </button>
              )}
            </div>
            <FilterChips value={filter} onChange={setFilter} />
            {view === "albums" && (
              <div className="ml-auto">
                <GlassSelect
                  value={albumSort}
                  onChange={setAlbumSort}
                  options={ALBUM_SORTS.map((o) => ({ value: o.value, label: o.label }))}
                  ariaLabel="Sort albums"
                />
              </div>
            )}
          </div>

          {artistFilter && (
            <div className="flex items-center gap-2">
              <span className="t-footnote" style={{ color: "var(--label-2)" }}>
                Filtered by artist:
              </span>
              <button
                onClick={() => setArtistFilter(null)}
                className="flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[12px] font-medium"
                style={{ background: "var(--accent-soft)", color: "var(--accent)" }}
              >
                {artistFilter.name} <X size={11} />
              </button>
            </div>
          )}

          {/* views */}
          {view === "albums" && (
            <AlbumGridView
              albums={visibleAlbums}
              loading={albumsLoading}
              selected={selectedAlbums}
              onToggle={(id) =>
                setSelectedAlbums((prev) => {
                  const next = new Set(prev);
                  if (next.has(id)) next.delete(id);
                  else next.add(id);
                  return next;
                })
              }
              onOpen={setOpenAlbum}
            />
          )}

          {view === "artists" && (
            <ArtistListView
              artists={artists}
              loading={artistsLoading}
              onPick={(a) => {
                setArtistFilter(a);
                setView("albums");
                setSearch("");
              }}
            />
          )}

          {view === "files" && (
            <FilesView
              tracks={visibleTracks}
              loading={filesLoading}
              onSelectionChange={setSelectedTracks}
              onEdit={setEditing}
              onDownload={(t, replace) => downloadTracks([t], replace)}
            />
          )}
        </>
      )}

      {/* bulk bars */}
      {view === "albums" && selectedAlbums.size > 0 && (
        <BulkBar
          count={selectedAlbums.size}
          busy={busy}
          onLossless={() => downloadAlbums([...selectedAlbums], false)}
          onReplace={() => downloadAlbums([...selectedAlbums], true)}
          onDelete={() =>
            setConfirmDelete({ kind: "albums", count: selectedAlbums.size })
          }
          onClear={() => setSelectedAlbums(new Set())}
        />
      )}
      {view === "files" && selectedTracks.length > 0 && (
        <BulkBar
          count={selectedTracks.length}
          busy={busy}
          onLossless={async () => {
            const rows = allTracks.filter((t) => selectedTracks.includes(t.id));
            await downloadTracks(rows, false);
            setSelectedTracks([]);
          }}
          onReplace={async () => {
            const rows = allTracks.filter((t) => selectedTracks.includes(t.id));
            await downloadTracks(rows, true);
            setSelectedTracks([]);
          }}
          onDelete={() => setConfirmDelete({ kind: "tracks", count: selectedTracks.length })}
          onClear={() => setSelectedTracks([])}
        />
      )}

      {/* delete confirmation */}
      <SpringDialog
        open={confirmDelete != null}
        onOpenChange={(o) => {
          if (!o) setConfirmDelete(null);
        }}
        title={
          confirmDelete?.kind === "albums"
            ? `Delete ${confirmDelete.count} album${confirmDelete.count === 1 ? "" : "s"}?`
            : `Delete ${confirmDelete?.count ?? 0} file${confirmDelete?.count === 1 ? "" : "s"}?`
        }
        description="Files are removed from disk and empty folders are pruned. Tags stay in Navidrome until the next scan."
        className="max-w-md rounded-[14px]"
        footer={
          <>
            <button className="btn btn-ghost" onClick={() => setConfirmDelete(null)}>
              Cancel
            </button>
            <button
              className="btn"
              style={{ background: "var(--sys-red)", color: "#fff", borderColor: "transparent" }}
              disabled={busy}
              onClick={async () => {
                if (!confirmDelete) return;
                if (confirmDelete.kind === "tracks") {
                  const rows = allTracks.filter((t) => selectedTracks.includes(t.id));
                  await deleteTracks(rows);
                } else {
                  const rows = await selectedAlbumTracks([...selectedAlbums]);
                  await deleteTracks(rows);
                }
                setSelectedAlbums(new Set());
                setSelectedTracks([]);
              }}
            >
              {busy ? "Deleting…" : "Delete"}
            </button>
          </>
        }
      />

      {/* album detail */}
      {openAlbum && (
        <AlbumDetailDialog
          album={openAlbum}
          onClose={() => setOpenAlbum(null)}
          onEdit={setEditing}
          onDownload={(tracks, replace) => downloadTracks(tracks, replace)}
          onDelete={async (tracks) => {
            await deleteTracks(tracks);
            setOpenAlbum(null);
          }}
        />
      )}

      {/* metadata editor */}
      {editing && (
        <MetadataSheet
          track={{
            path: editing.path,
            title: editing.title,
            artist: editing.artist,
            album: editing.album,
            trackNumber: editing.trackNumber || null,
          }}
          onClose={() => setEditing(null)}
          onSaved={(msg) => {
            setEditing(null);
            toast(msg, "success");
            refreshCollection();
          }}
        />
      )}
    </div>
  );
}

/* ----------------------------- album grid ----------------------------- */

function AlbumGridView({
  albums,
  loading,
  selected,
  onToggle,
  onOpen,
}: {
  albums: CollectionAlbum[];
  loading: boolean;
  selected: Set<string>;
  onToggle: (id: string) => void;
  onOpen: (a: CollectionAlbum) => void;
}) {
  if (loading) {
    return (
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
        {[0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11].map((i) => (
          <div key={i} className="flex flex-col gap-2">
            <div
              className="aspect-square w-full rounded-[10px]"
              style={{ background: "var(--fill-2)" }}
            />
            <SkeletonLine width="80%" height={11} />
            <SkeletonLine width="55%" height={9} />
          </div>
        ))}
      </div>
    );
  }

  if (albums.length === 0) {
    return (
      <Card>
        <CardBody>
          <EmptyState title="No albums match" hint="Adjust the filter or search." />
        </CardBody>
      </Card>
    );
  }

  return (
    <div className="grid grid-cols-2 gap-x-4 gap-y-6 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
      {albums.map((a) => {
        const isSel = selected.has(a.id);
        const q = qualityChip(a);
        return (
          <div key={a.id} className="group relative">
            <button
              onClick={() => onOpen(a)}
              className="block w-full text-left"
              aria-label={`Open ${a.name} by ${a.artist}`}
            >
              <div className="relative">
                <div className="aspect-square w-full transition-transform duration-200 group-hover:scale-[1.02]">
                  <AlbumArt albumId={a.id} name={a.name} size={260} radius={10} />
                </div>
                {/* selection checkbox (always visible when selected, hover otherwise) */}
                <button
                  onClick={(e) => {
                    e.stopPropagation();
                    onToggle(a.id);
                  }}
                  aria-label={isSel ? `Deselect ${a.name}` : `Select ${a.name}`}
                  className={`absolute left-2 top-2 grid h-6 w-6 place-items-center rounded-[7px] transition-opacity ${
                    isSel ? "opacity-100" : "opacity-0 group-hover:opacity-100"
                  }`}
                  style={{
                    background: isSel ? "var(--accent)" : "color-mix(in srgb, var(--bg-canvas) 70%, transparent)",
                    border: isSel ? "1px solid transparent" : "1px solid var(--border)",
                    backdropFilter: "blur(6px)",
                  }}
                >
                  {isSel && <Check size={13} strokeWidth={2.6} style={{ color: "var(--accent-contrast)" }} />}
                </button>
                {a.duplicateCount > 0 && (
                  <span
                    className="absolute right-2 top-2 flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold"
                    style={{
                      background: "color-mix(in srgb, var(--sys-red) 85%, transparent)",
                      color: "#fff",
                    }}
                    title={`${a.duplicateCount} duplicate ${a.duplicateCount === 1 ? "copy" : "copies"}`}
                  >
                    <AlertTriangle size={10} /> {a.duplicateCount}
                  </span>
                )}
              </div>
              <div className="mt-2 min-w-0">
                <div
                  className="t-callout truncate font-medium"
                  style={{ color: "var(--label)" }}
                  title={a.name}
                >
                  {a.name}
                </div>
                <div className="t-footnote truncate" style={{ color: "var(--label-2)" }} title={a.artist}>
                  {a.artist}
                </div>
                <div className="t-caption mt-0.5 flex items-center gap-1.5" style={{ color: "var(--label-3)" }}>
                  {a.year > 0 && <span className="tnum">{a.year}</span>}
                  {a.year > 0 && <span>·</span>}
                  <span className="tnum">
                    {a.songCount} {a.songCount === 1 ? "track" : "tracks"}
                  </span>
                  <span
                    className="ml-auto rounded-[4px] px-1 py-px text-[9px] font-semibold uppercase"
                    style={{ color: q.color, background: "var(--fill-2)" }}
                  >
                    {q.label}
                  </span>
                </div>
              </div>
            </button>
          </div>
        );
      })}
    </div>
  );
}

/* ----------------------------- artist list ----------------------------- */

function ArtistListView({
  artists,
  loading,
  onPick,
}: {
  artists: CollectionArtist[];
  loading: boolean;
  onPick: (a: CollectionArtist) => void;
}) {
  if (loading) {
    return (
      <Card>
        <CardBody>
          <div className="flex flex-col gap-3">
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <SkeletonLine key={i} width={`${88 - i * 8}%`} height={14} />
            ))}
          </div>
        </CardBody>
      </Card>
    );
  }

  if (artists.length === 0) {
    return (
      <Card>
        <CardBody>
          <EmptyState title="No artists" hint="Scan your music folders to build the artist directory." />
        </CardBody>
      </Card>
    );
  }

  return (
    <Card>
      <CardBody>
        <div className="grid gap-1 sm:grid-cols-2">
          {artists.map((a) => (
            <button
              key={a.id}
              onClick={() => onPick(a)}
              className="flex items-center gap-3 rounded-[10px] px-2.5 py-2 text-left transition-colors hover:bg-[color:var(--fill-2)]"
            >
              <span
                className="grid h-10 w-10 shrink-0 place-items-center rounded-full text-[15px] font-semibold"
                style={{
                  background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
                  color: "var(--accent)",
                  border: "1px solid var(--border)",
                }}
              >
                {(a.name.trim()[0] ?? "?").toUpperCase()}
              </span>
              <span className="min-w-0 flex-1">
                <span className="t-body block truncate" style={{ color: "var(--label)" }}>
                  {a.name}
                </span>
                <span className="t-footnote block" style={{ color: "var(--label-3)" }}>
                  {a.albumCount} {a.albumCount === 1 ? "album" : "albums"} ·{" "}
                  {a.songCount} {a.songCount === 1 ? "song" : "songs"}
                </span>
              </span>
              <Users size={14} style={{ color: "var(--label-3)" }} />
            </button>
          ))}
        </div>
      </CardBody>
    </Card>
  );
}

/* ------------------------------ files view ------------------------------ */

function FilesView({
  tracks,
  loading,
  onSelectionChange,
  onEdit,
  onDownload,
}: {
  tracks: CollectionTrack[];
  loading: boolean;
  onSelectionChange: (ids: string[]) => void;
  onEdit: (t: CollectionTrack) => void;
  onDownload: (t: CollectionTrack, replace: boolean) => void;
}) {
  if (loading) {
    return (
      <Card>
        <div className="overflow-x-auto px-6 pb-4 pt-1">
          <table className="w-full text-left">
            <tbody>
              <TableSkeleton rows={12} cols={7} />
            </tbody>
          </table>
        </div>
      </Card>
    );
  }

  if (tracks.length === 0) {
    return (
      <Card>
        <CardBody>
          <EmptyState title="No files match" hint="Adjust the filter or search." />
        </CardBody>
      </Card>
    );
  }

  const columns: Column<CollectionTrack>[] = [
    {
      key: "trackNumber",
      header: "#",
      align: "right",
      render: (t) => (
        <span className="tnum" style={{ color: "var(--label-3)" }}>
          {t.trackNumber || "–"}
        </span>
      ),
    },
    {
      key: "title",
      header: "Title",
      render: (t) => (
        <span className="flex items-center gap-1.5">
          <span className="truncate font-medium" style={{ color: "var(--label)" }}>
            {t.title}
          </span>
          {t.isDuplicate && (
            <span
              className="shrink-0 rounded-[4px] px-1 py-px text-[9px] font-semibold uppercase"
              style={{ background: "color-mix(in srgb, var(--sys-red) 14%, transparent)", color: "var(--sys-red)" }}
              title="Duplicate copy"
            >
              dup
            </span>
          )}
        </span>
      ),
    },
    {
      key: "artist",
      header: "Artist",
      render: (t) => (
        <span className="block max-w-[180px] truncate" style={{ color: "var(--label-2)" }}>
          {t.artist}
        </span>
      ),
    },
    {
      key: "album",
      header: "Album",
      render: (t) => (
        <span className="block max-w-[180px] truncate" style={{ color: "var(--label-2)" }}>
          {t.album}
        </span>
      ),
    },
    {
      key: "durationSec",
      header: "Length",
      align: "right",
      render: (t) => (
        <span className="tnum" style={{ color: "var(--label-3)" }}>
          {formatDuration(t.durationSec)}
        </span>
      ),
    },
    {
      key: "ext",
      header: "Format",
      render: (t) => (
        <span
          className="rounded-[4px] px-1.5 py-0.5 text-[10px] font-semibold uppercase"
          style={
            t.lossless
              ? {
                  background: "color-mix(in srgb, var(--sys-green) 14%, transparent)",
                  color: "var(--sys-green)",
                }
              : { background: "var(--fill-3)", color: "var(--label-2)" }
          }
        >
          {t.ext}
          {t.bitRate > 0 && t.lossless ? "" : t.bitRate > 0 ? ` ${t.bitRate}k` : ""}
        </span>
      ),
    },
    {
      key: "sizeBytes",
      header: "Size",
      align: "right",
      render: (t) => (
        <span className="tnum" style={{ color: "var(--label-3)" }}>
          {formatBytes(t.sizeBytes)}
        </span>
      ),
    },
    {
      key: "id",
      header: "Actions",
      sortable: false,
      render: (t) => (
        <span className="inline-flex items-center gap-0.5">
          <button
            className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
            style={{ color: "var(--label-2)" }}
            title="Edit metadata"
            aria-label={`Edit metadata for ${t.title}`}
            onClick={() => onEdit(t)}
          >
            <Pencil size={13} strokeWidth={1.8} />
          </button>
          <button
            className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
            style={{ color: "var(--label-2)" }}
            title="Download a lossless version via Soulseek"
            aria-label={`Download lossless ${t.title}`}
            onClick={() => onDownload(t, false)}
          >
            <Download size={13} strokeWidth={1.8} />
          </button>
          <button
            className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
            style={{ color: "var(--label-2)" }}
            title="Replace this file once the download lands"
            aria-label={`Replace file for ${t.title}`}
            onClick={() => onDownload(t, true)}
          >
            <Replace size={13} strokeWidth={1.8} />
          </button>
        </span>
      ),
    },
  ];

  return (
    <SortableDataTable
      rows={tracks}
      columns={columns}
      searchKeys={["title", "artist", "album"]}
      pageSize={50}
      selectable
      onSelectionChange={onSelectionChange}
      className="max-w-none rounded-[14px]"
    />
  );
}

/* --------------------------- album detail --------------------------- */

function AlbumDetailDialog({
  album,
  onClose,
  onEdit,
  onDownload,
  onDelete,
}: {
  album: CollectionAlbum;
  onClose: () => void;
  onEdit: (t: CollectionTrack) => void;
  onDownload: (tracks: CollectionTrack[], replace: boolean) => void;
  onDelete: (tracks: CollectionTrack[]) => Promise<void>;
}) {
  const { data, loading } = useCachedQuery(
    `collection:album:${album.id}`,
    () => api.collectionTracks({ albumId: album.id, limit: 500 }),
  );
  const tracks = useMemo(
    () =>
      [...(data?.tracks ?? [])].sort(
        (a, b) => a.discNumber - b.discNumber || a.trackNumber - b.trackNumber,
      ),
    [data],
  );
  const q = qualityChip(album);

  return (
    <SpringDialog
      open
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={album.name}
      description={`${album.artist}${album.year > 0 ? ` · ${album.year}` : ""}${
        album.genre ? ` · ${album.genre}` : ""
      }`}
      className="w-[760px] max-w-[94vw] rounded-[14px] max-h-[86vh] overflow-y-auto"
      footer={
        <>
          <button className="btn btn-ghost" onClick={onClose}>
            Close
          </button>
          <button
            className="btn"
            style={{ color: "var(--sys-red)" }}
            onClick={() => onDelete(tracks)}
          >
            <Trash2 size={13} strokeWidth={1.8} /> Delete album
          </button>
          <button className="btn" onClick={() => onDownload(tracks, true)}>
            <Replace size={13} strokeWidth={1.8} /> Replace all
          </button>
          <button className="btn btn-primary" onClick={() => onDownload(tracks, false)}>
            <Download size={13} strokeWidth={1.8} /> Lossless album
          </button>
        </>
      }
    >
      <div className="flex gap-4">
        <AlbumArt albumId={album.id} name={album.name} size={148} radius={10} />
        <div className="min-w-0 flex-1">
          <div className="t-footnote flex flex-wrap items-center gap-x-3 gap-y-1" style={{ color: "var(--label-2)" }}>
            <span
              className="rounded-[4px] px-1.5 py-0.5 text-[10px] font-semibold uppercase"
              style={{ color: q.color, background: "var(--fill-2)" }}
            >
              {q.label}
            </span>
            <span className="tnum">
              {album.songCount} {album.songCount === 1 ? "track" : "tracks"}
            </span>
            <span className="tnum">{formatDuration(album.durationSec)}</span>
            <span className="tnum">{formatBytes(album.sizeBytes)}</span>
            {album.duplicateCount > 0 && (
              <span style={{ color: "var(--sys-red)" }}>
                {album.duplicateCount} duplicate{album.duplicateCount === 1 ? "" : "s"} flagged
              </span>
            )}
          </div>
          <p className="t-footnote mt-2" style={{ color: "var(--label-3)" }}>
            Per-track actions below: fix tags, pull a lossless copy over Soulseek, replace the
            file, or delete it. Bulk buttons queue the whole album.
          </p>
        </div>
      </div>

      <div className="mt-4 overflow-hidden rounded-[10px]" style={{ border: "1px solid var(--border)" }}>
        {loading && (
          <div className="flex flex-col gap-2 p-3">
            {[0, 1, 2].map((i) => (
              <SkeletonLine key={i} width={`${90 - i * 12}%`} height={12} />
            ))}
          </div>
        )}
        {!loading && tracks.length === 0 && (
          <div className="t-footnote p-4 text-center" style={{ color: "var(--label-3)" }}>
            No tracks found for this album.
          </div>
        )}
        {!loading &&
          tracks.map((t) => (
            <div
              key={t.id}
              className="flex items-center gap-2.5 px-3 py-2 transition-colors hover:bg-[color:var(--fill-2)]"
              style={{ borderBottom: "1px solid var(--border)" }}
            >
              <span className="tnum w-6 shrink-0 text-right text-[12px]" style={{ color: "var(--label-3)" }}>
                {t.trackNumber || "–"}
              </span>
              <span className="min-w-0 flex-1">
                <span className="t-body block truncate" style={{ color: "var(--label)" }}>
                  {t.title}
                </span>
                <span className="t-caption block" style={{ color: "var(--label-3)" }}>
                  {t.discNumber > 1 ? `Disc ${t.discNumber} · ` : ""}
                  {formatDuration(t.durationSec)} · {t.ext.toUpperCase()}
                  {t.bitRate > 0 ? ` · ${t.bitRate} kbps` : ""}
                  {t.sampleRate > 0 ? ` · ${Math.round(t.sampleRate / 1000)} kHz` : ""} ·{" "}
                  {formatBytes(t.sizeBytes)}
                </span>
              </span>
              <button
                className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
                style={{ color: "var(--label-2)" }}
                title="Edit metadata"
                onClick={() => onEdit(t)}
              >
                <Pencil size={13} strokeWidth={1.8} />
              </button>
              <button
                className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
                style={{ color: "var(--label-2)" }}
                title="Download lossless"
                onClick={() => onDownload([t], false)}
              >
                <Download size={13} strokeWidth={1.8} />
              </button>
              <button
                className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
                style={{ color: "var(--label-2)" }}
                title="Replace file"
                onClick={() => onDownload([t], true)}
              >
                <Replace size={13} strokeWidth={1.8} />
              </button>
              <button
                className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
                style={{ color: "var(--sys-red)" }}
                title="Delete file"
                onClick={() => onDelete([t])}
              >
                <Trash2 size={13} strokeWidth={1.8} />
              </button>
            </div>
          ))}
      </div>
    </SpringDialog>
  );
}

/* ------------------------- downloads (songlib) ------------------------- */

const DL_PAGE_SIZE = 200;
const DL_COLS = "20px 40px minmax(0,1fr) 64px 76px 112px";

/* File-path cover thumbnail (embedded / sidecar art via the gateway). */
function CoverImage({ path, album, size = 40 }: { path: string; album: string; size?: number }) {
  const [failed, setFailed] = useState(false);
  const src = `/api/cadence/collection/cover?path=${encodeURIComponent(path)}`;
  return (
    <div
      className="grid shrink-0 place-items-center overflow-hidden rounded-[6px]"
      style={{
        width: size,
        height: size,
        background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
        border: "1px solid var(--border)",
      }}
    >
      {!failed ? (
        <img
          src={src}
          alt=""
          loading="lazy"
          decoding="async"
          onError={() => setFailed(true)}
          className="h-full w-full object-cover"
        />
      ) : (
        <span
          className="font-semibold"
          style={{ color: "var(--label-3)", fontSize: Math.max(12, size * 0.36) }}
        >
          {(album.trim()[0] ?? "?").toUpperCase()}
        </span>
      )}
    </div>
  );
}

function DownloadsTab() {
  const toast = useToast();
  const [query, setQuery] = useState("");
  const [committed, setCommitted] = useState("");
  const [tracks, setTracks] = useState<SongLibTrack[]>([]);
  const [total, setTotal] = useState(0);
  const [libraryDir, setLibraryDir] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(true);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [editing, setEditing] = useState<SongLibTrack | null>(null);
  const [busyPaths, setBusyPaths] = useState<Set<string>>(new Set());

  const load = useCallback((off: number, q: string, append: boolean) => {
    setLoading(true);
    api
      .songlibTracks({ limit: DL_PAGE_SIZE, offset: off, q: q || undefined })
      .then((res) => {
        setTracks((prev) => (append ? [...prev, ...res.tracks] : res.tracks));
        setTotal(res.total);
        setLibraryDir(res.libraryDir);
        setOffset(off + res.tracks.length);
      })
      .catch(() => {
        if (!append) {
          setTracks([]);
          setTotal(0);
        }
      })
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    const t = setTimeout(() => {
      setSelected(new Set());
      load(0, committed, false);
    }, 220);
    return () => clearTimeout(t);
  }, [committed, load]);

  const queueDownload = async (track: SongLibTrack, replace: boolean) => {
    setBusyPaths((prev) => new Set(prev).add(track.path));
    try {
      await api.songlibDownload({ path: track.path, replace });
      toast(
        replace
          ? `Queued "${track.title}" — replaces the ${track.ext.toUpperCase()} file on success.`
          : `Queued "${track.title}" for a lossless Soulseek download.`,
        "success",
      );
    } catch {
      toast(`Could not queue "${track.title}".`, "error");
    } finally {
      setBusyPaths((prev) => {
        const next = new Set(prev);
        next.delete(track.path);
        return next;
      });
    }
  };

  const bulkDownload = async (replace: boolean) => {
    const rows = tracks.filter((t) => selected.has(t.path));
    for (const row of rows) {
      try {
        await api.songlibDownload({ path: row.path, replace });
      } catch {
        /* per-row failures are non-fatal for the batch */
      }
    }
    toast(
      `Queued ${rows.length} ${rows.length === 1 ? "song" : "songs"}${
        replace ? " with file replacement" : " for lossless download"
      }.`,
      "success",
    );
  };

  return (
    <>
      <Card>
        <CardHeader
          title="Download inbox (slskd library dir)"
          description={
            libraryDir
              ? `${total} ${total === 1 ? "file" : "files"} under ${libraryDir}`
              : "No download directory configured"
          }
          action={
            selected.size > 0 ? (
              <div className="flex items-center gap-2">
                <span className="t-footnote" style={{ color: "var(--label-2)" }}>
                  {selected.size} selected
                </span>
                <button className="btn" onClick={() => bulkDownload(false)}>
                  <Download size={13} strokeWidth={1.8} /> Lossless
                </button>
                <button className="btn" onClick={() => bulkDownload(true)}>
                  <Replace size={13} strokeWidth={1.8} /> Replace
                </button>
                <button className="btn btn-ghost" onClick={() => setSelected(new Set())}>
                  <X size={13} strokeWidth={1.8} /> Clear
                </button>
              </div>
            ) : (
              <div
                className="search-shell flex h-8 w-56 items-center gap-2 rounded-[9px] px-2.5 transition-shadow"
                style={{ background: "var(--fill-2)" }}
              >
                <Search size={13} strokeWidth={1.8} style={{ color: "var(--label-3)" }} />
                <input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") setCommitted(query);
                  }}
                  onBlur={() => setCommitted(query)}
                  placeholder="Filter songs…"
                  className="min-w-0 flex-1 bg-transparent text-[13px] outline-none"
                  style={{ color: "var(--label)" }}
                />
              </div>
            )
          }
        />
        <CardBody>
          {!libraryDir && !loading && (
            <EmptyState
              title="No download directory"
              hint="Set slskd.libraryDir in Settings, then restart the gateway to list songs."
            />
          )}

          {loading && tracks.length === 0 && (
            <div className="flex flex-col gap-3">
              {[0, 1, 2, 3, 4].map((i) => (
                <SkeletonLine key={i} width={`${92 - i * 7}%`} height={14} />
              ))}
            </div>
          )}

          {libraryDir && !loading && tracks.length === 0 && (
            <EmptyState
              title="No songs found"
              hint="Adjust the filter, or find music on the Search page."
            />
          )}

          {tracks.length > 0 && (
            <div className="flex flex-col">
              <div
                className="t-caption grid items-center gap-3 border-b px-2 pb-2"
                style={{ gridTemplateColumns: DL_COLS, color: "var(--label-3)", borderColor: "var(--border)" }}
              >
                <span />
                <span />
                <span>Title</span>
                <span>Format</span>
                <span className="text-right">Size</span>
                <span />
              </div>
              <div className="mt-1 flex flex-col gap-0.5">
                {tracks.map((track) => {
                  const isSel = selected.has(track.path);
                  const busy = busyPaths.has(track.path);
                  return (
                    <div
                      key={track.path}
                      className="grid items-center gap-3 rounded-[8px] px-2 py-1.5 transition-colors hover:bg-[color:var(--fill-2)]"
                      style={{
                        gridTemplateColumns: DL_COLS,
                        ...(isSel
                          ? { background: "color-mix(in srgb, var(--accent) 10%, transparent)" }
                          : {}),
                      }}
                    >
                      <button
                        onClick={() =>
                          setSelected((prev) => {
                            const next = new Set(prev);
                            if (next.has(track.path)) next.delete(track.path);
                            else next.add(track.path);
                            return next;
                          })
                        }
                        className="grid h-4 w-4 shrink-0 place-items-center rounded-[4px] transition-colors"
                        style={{
                          background: isSel ? "var(--accent)" : "var(--fill-3)",
                          border: "1px solid var(--border)",
                        }}
                        aria-label={`Select ${track.title}`}
                      >
                        {isSel && (
                          <Check size={11} strokeWidth={2.6} style={{ color: "var(--accent-contrast)" }} />
                        )}
                      </button>
                      <CoverImage path={track.path} album={track.album} size={40} />
                      <div className="min-w-0">
                        <div className="t-body truncate font-medium" style={{ color: "var(--label)" }} title={track.title}>
                          {track.title}
                        </div>
                        <div
                          className="t-footnote truncate"
                          style={{ color: "var(--label-2)" }}
                          title={`${track.artist} · ${track.album}`}
                        >
                          {track.artist} · {track.album}
                        </div>
                      </div>
                      <span
                        className="shrink-0 rounded-[5px] px-1.5 py-0.5 text-center text-[10px] font-semibold"
                        style={
                          track.lossless
                            ? {
                                background: "color-mix(in srgb, var(--sys-green) 16%, transparent)",
                                color: "var(--sys-green)",
                              }
                            : { background: "var(--fill-3)", color: "var(--label-2)" }
                        }
                      >
                        {track.ext.toUpperCase()}
                      </span>
                      <span className="t-footnote shrink-0 text-right" style={{ color: "var(--label-3)" }}>
                        {track.sizeMb} MB
                      </span>
                      <div className="flex shrink-0 items-center justify-end gap-0.5">
                        <button
                          className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)]"
                          style={{ color: "var(--label-2)" }}
                          title="Edit metadata"
                          aria-label={`Edit metadata for ${track.title}`}
                          onClick={() => setEditing(track)}
                        >
                          <Pencil size={14} strokeWidth={1.8} />
                        </button>
                        <button
                          className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)] disabled:opacity-40"
                          style={{ color: "var(--label-2)" }}
                          title="Download a lossless version via Soulseek"
                          aria-label={`Download lossless ${track.title}`}
                          disabled={busy}
                          onClick={() => queueDownload(track, false)}
                        >
                          <Download size={14} strokeWidth={1.8} />
                        </button>
                        <button
                          className="grid h-7 w-7 place-items-center rounded-[7px] transition-colors hover:bg-[color:var(--fill-2)] disabled:opacity-40"
                          style={{ color: "var(--label-2)" }}
                          title="Replace this file once the download lands"
                          aria-label={`Replace file for ${track.title}`}
                          disabled={busy}
                          onClick={() => queueDownload(track, true)}
                        >
                          <Replace size={14} strokeWidth={1.8} />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {tracks.length > 0 && offset < total && (
            <button className="btn mt-3 w-full" disabled={loading} onClick={() => load(offset, committed, true)}>
              <ListMusic size={13} strokeWidth={1.8} /> Load more ({offset} / {total})
            </button>
          )}
        </CardBody>
      </Card>

      {editing && (
        <MetadataSheet
          track={{
            path: editing.path,
            title: editing.title,
            artist: editing.artist,
            album: editing.album,
            trackNumber: editing.track,
          }}
          onClose={() => setEditing(null)}
          onSaved={(msg) => {
            setEditing(null);
            toast(msg, "success");
            load(0, committed, false);
          }}
        />
      )}
    </>
  );
}

/* ------------------------------- cached ------------------------------- */

function CachedTab() {
  const toast = useToast();
  const [cache, setCache] = useState<CacheStats | null>(null);
  const [purging, setPurging] = useState<string | null>(null);

  const loadCache = useCallback(() => {
    api
      .cacheStats()
      .then(setCache)
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    loadCache();
  }, [loadCache]);

  const onPurgeTrack = async (trackId: string, label: string) => {
    setPurging(trackId);
    try {
      const res: PurgeResult = await api.purgeTrack(trackId);
      toast(
        res.reResolved
          ? `Purged ${label} — re-resolved via ${res.newSource ?? "new source"}`
          : `Purged ${label}`,
        "success",
      );
      loadCache();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Purge failed", "error");
    } finally {
      setPurging(null);
    }
  };

  const audioPct =
    cache && cache.audioCache.maxBytes > 0
      ? Math.min(100, (cache.audioCache.bytes / cache.audioCache.maxBytes) * 100)
      : 0;

  return (
    <Card>
      <CardHeader
        title="Cached Audio"
        description="Inspect streamed audio storage and purge individual cached tracks."
      />
      <CardBody>
        {!cache ? (
          <div className="flex flex-col gap-3">
            {[0, 1, 2].map((i) => (
              <SkeletonLine key={i} width={`${85 - i * 10}%`} height={14} />
            ))}
          </div>
        ) : (
          <>
            <div className="mb-4 grid gap-3 md:grid-cols-3">
              {(
                [
                  ["Audio cache", cache.audioCache, cache.audioCache.maxBytes],
                  ["HEAD cache", cache.headCache, 0],
                  ["Image cache", cache.imageCache, 0],
                ] as const
              ).map(([label, stats, max]) => (
                <div
                  key={label}
                  className="rounded-[10px] p-3"
                  style={{ background: "var(--fill-2)" }}
                >
                  <div className="t-footnote" style={{ color: "var(--label-2)" }}>
                    {label}
                  </div>
                  <div className="t-callout tnum mt-1" style={{ color: "var(--label)" }}>
                    {formatBytes(stats.bytes)}
                    {max > 0 && (
                      <span className="t-caption ml-1" style={{ color: "var(--label-3)" }}>
                        {" "}/ {formatBytes(max)}
                      </span>
                    )}
                  </div>
                  <div className="t-caption tnum" style={{ color: "var(--label-3)" }}>
                    {stats.files} files
                  </div>
                  {max > 0 && (
                    <div
                      className="mt-2 h-[3px] overflow-hidden rounded-full"
                      style={{ background: "var(--fill-3)" }}
                    >
                      <div
                        className="h-full rounded-full"
                        style={{
                          width: `${Math.min(100, (stats.bytes / max) * 100)}%`,
                          background: "var(--accent)",
                        }}
                      />
                    </div>
                  )}
                </div>
              ))}
            </div>

            <div
              className="t-footnote mb-2 flex items-center justify-between"
              style={{ color: "var(--label-2)" }}
            >
              <span>Audio cache at {audioPct.toFixed(1)}% of budget</span>
              <span>Most recently cached tracks</span>
            </div>
            <div
              className="overflow-hidden rounded-[10px]"
              style={{ background: "var(--fill-2)" }}
            >
              {(cache.topCachedTracks ?? []).length === 0 && (
                <div className="t-footnote px-3 py-4 text-center" style={{ color: "var(--label-3)" }}>
                  No cached tracks yet.
                </div>
              )}
              {(cache.topCachedTracks ?? []).map((t) => (
                <div
                  key={t.trackId}
                  className="t-caption flex items-center gap-2 px-3 py-1.5"
                  style={{ borderBottom: "1px solid var(--border)" }}
                >
                  <span className="w-44 truncate" style={{ color: "var(--label)" }}>
                    {t.artist}
                  </span>
                  <span className="flex-1 truncate" style={{ color: "var(--label-2)" }}>
                    {t.title}
                  </span>
                  <span className="tnum" style={{ color: "var(--label-3)" }}>
                    {formatEpoch(t.cachedAt)}
                  </span>
                  <button
                    onClick={() => onPurgeTrack(t.trackId, `${t.artist} — ${t.title}`)}
                    disabled={purging === t.trackId}
                    className="btn-ghost grid h-7 w-7 place-items-center rounded-[6px] disabled:opacity-40"
                    title="Purge cached audio & re-resolve"
                    style={{ color: "var(--sys-red)" }}
                  >
                    {purging === t.trackId ? (
                      <Loader2 size={13} className="animate-spin" />
                    ) : (
                      <Trash2 size={13} />
                    )}
                  </button>
                </div>
              ))}
            </div>
          </>
        )}
      </CardBody>
    </Card>
  );
}

/* --------------------------- metadata editor --------------------------- */

interface EditableTrack {
  path: string;
  title: string;
  artist: string;
  album: string;
  trackNumber?: number | null;
}

function MetadataSheet({
  track,
  onClose,
  onSaved,
}: {
  track: EditableTrack;
  onClose: () => void;
  onSaved: (msg: string) => void;
}) {
  const [title, setTitle] = useState(track.title);
  const [artist, setArtist] = useState(track.artist);
  const [album, setAlbum] = useState(track.album);
  const [trackNum, setTrackNum] = useState(
    track.trackNumber != null ? String(track.trackNumber) : "",
  );
  const [year, setYear] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const res = await api.songlibMetadata({
        path: track.path,
        title: title || undefined,
        artist: artist || undefined,
        album: album || undefined,
        track: trackNum ? Number(trackNum) : undefined,
        year: year || undefined,
      });
      onSaved(res.scan ? "Metadata saved; Navidrome is rescanning." : "Metadata saved to file tags.");
    } catch {
      setError("Could not write tags — check the file is writable.");
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/45 p-4" onClick={onClose}>
      <div
        className="anim-pop w-full max-w-md rounded-[14px] p-4"
        style={{
          background: "var(--bg-surface)",
          border: "1px solid var(--border)",
          boxShadow: "var(--shadow-2)",
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="t-title3" style={{ color: "var(--label)" }}>
          Edit metadata
        </div>
        <p className="t-footnote mt-0.5 truncate" style={{ color: "var(--label-3)" }}>
          {track.path}
        </p>
        <div className="mt-3 grid gap-2">
          {(
            [
              ["Title", title, setTitle],
              ["Artist", artist, setArtist],
              ["Album", album, setAlbum],
              ["Track number", trackNum, setTrackNum],
              ["Year", year, setYear],
            ] as const
          ).map(([label, value, setter]) => (
            <label key={label} className="grid gap-1">
              <span className="t-footnote" style={{ color: "var(--label-2)" }}>
                {label}
              </span>
              <input
                value={value}
                onChange={(e) => setter(e.target.value)}
                className="h-8 rounded-[8px] px-2.5 text-[13px] outline-none"
                style={{
                  background: "var(--fill-2)",
                  color: "var(--label)",
                  border: "1px solid var(--border)",
                }}
              />
            </label>
          ))}
        </div>
        {error && (
          <p className="t-footnote mt-2" style={{ color: "var(--sys-red)" }}>
            {error}
          </p>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <button className="btn btn-ghost" onClick={onClose}>
            Cancel
          </button>
          <button className="btn btn-primary" disabled={saving} onClick={save}>
            {saving ? "Saving…" : "Save tags"}
          </button>
        </div>
      </div>
    </div>
  );
}