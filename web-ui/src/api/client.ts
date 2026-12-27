/* Typed fetch client for the Cadence Gateway management API.
 * In dev, Vite proxies /api and /rest to http://127.0.0.1:4533.
 * In production the SPA is served by the gateway itself (same origin).
 * Inside Tauri the frontend runs on a custom protocol, so we target the
 * gateway explicitly at http://127.0.0.1:4533.
 */

const isTauri = typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
const BASE = isTauri ? "http://127.0.0.1:4533" : "";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    ...init,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body?.detail ?? body?.message ?? detail;
    } catch {
      /* keep statusText */
    }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

const get = <T,>(path: string) => request<T>(path);
const post = <T,>(path: string, body?: unknown) =>
  request<T>(path, {
    method: "POST",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
const patch = <T,>(path: string, body?: unknown) =>
  request<T>(path, {
    method: "PATCH",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
const del = <T,>(path: string) => request<T>(path, { method: "DELETE" });

/* ----------------------------- Types ----------------------------- */

export interface TailscaleStatus {
  available: boolean;
  dnsName: string | null;
  hostname: string | null;
}

export interface PairingInfo {
  lanAddresses: string[];
  port: number;
  tailscale: TailscaleStatus;
  subsonicUrls: string[];
  username: string;
  note?: string;
}

export interface HistoryEvent {
  id: number;
  track_id: string;
  artist: string;
  title: string;
  album: string;
  genre: string;
  event_type: "play_start" | "play_complete" | "skip_early" | "star" | "unstar";
  elapsed_sec: number | null;
  ts: number;
  starred: number;
  banned: number;
  cover_art?: string | null;
}

export interface SessionEvent {
  id: number;
  track_id: string;
  artist_norm: string;
  title_norm: string;
  genre_norm: string;
  event_type: string;
  elapsed_sec: number | null;
  ts: number;
}

export interface ListeningSession {
  sessionId: string;
  startedAt: number;
  endedAt: number;
  trackCount: number;
  completedCount: number;
  skipCount: number;
  events: SessionEvent[];
}

export interface TasteTrack {
  track_id: string;
  artist: string;
  artist_norm: string;
  title: string;
  title_norm: string;
  album: string;
  genre: string;
  genre_norm: string;
  duration: number;
  year: number;
  play_count: number;
  complete_count: number;
  skip_count: number;
  starred: number;
  last_played_at: number;
  last_completed_at: number;
  last_skipped_at: number;
  last_served_at: number;
  affinity_score: number;
  banned: number;
  manual_boost: number;
  cover_art?: string | null;
}

export interface TasteArtist {
  artist_norm: string;
  display_name: string;
  play_count: number;
  complete_count: number;
  skip_count: number;
  star_count: number;
  last_played_at: number;
  last_skipped_at: number;
  affinity_score: number;
  banned: number;
  manual_boost: number;
  cover_art?: string | null;
}

export interface TasteOverview {
  stats: Record<string, number>;
  topTracks: TasteTrack[];
  topArtists: TasteArtist[];
  topGenres: { genre: string; total_events: number; affinity: number }[];
  similarityCacheCount: number;
}

export interface TasteTrackList {
  tracks: TasteTrack[];
  total: number;
  limit: number;
  offset: number;
}

export interface TasteArtistList {
  artists: TasteArtist[];
  limit: number;
}

export interface OverrideResult {
  ok: boolean;
  action: string;
  trackId?: string;
  artistNorm?: string;
  stat?: TasteTrack | TasteArtist | null;
  removed?: boolean;
}

export interface SimilarCacheEntry {
  seedKey: string;
  candidateCount: number;
  updatedAt: number;
  ageSec: number;
  candidates: unknown[];
}

export interface CacheDirStats {
  files: number;
  bytes: number;
}

export interface CacheStats {
  audioCache: CacheDirStats & { maxBytes: number };
  headCache: CacheDirStats;
  imageCache: CacheDirStats;
  topCachedTracks: { trackId: string; title: string; artist: string; cachedAt: number }[];
}

export interface YtmSyncResult {
  ok: boolean;
  cookiesPresent: boolean;
  cookiesPath: string;
  ytmusicReachable: boolean | null;
  syncedEvents: number;
  message: string;
}

export interface YtmImportResult {
  ok: boolean;
  cookiesPresent: boolean;
  likedImported: number;
  historyImported: number;
  total: number;
  message: string;
}

export interface SpotifyHistoryResult {
  ok: boolean;
  events: number;
  completed: number;
  skipped: number;
  starts: number;
  coPlayEdges: number;
  artists: number;
}

export interface PreviewTrack {
  trackId: string;
  title: string;
  artist: string;
  album: string;
  durationSeconds: number;
  coverArtUrl: string | null;
  isrc: string | null;
  inLibrary: boolean;
  selected: boolean;
  previewUrl: string | null;
}

export interface PlaylistPreviewResult {
  previewId: string;
  source: string;
  sourceUrl: string;
  name: string;
  description: string;
  coverArtUrl: string | null;
  totalTracks: number;
  inLibraryCount: number;
  missingCount: number;
  expiresAt: number;
  tracks: PreviewTrack[];
}

export interface ConfirmImportResult {
  success: boolean;
  playlistId: string;
  name: string;
  description: string;
  trackCount: number;
  inLibraryCount: number;
  missingCount: number;
  autoDownloadEnqueued: number;
  ok?: boolean;
  totalTracks?: number;
  starredSeeded?: number;
}

export type TrackAction =
  | "forgive_skips"
  | "ban"
  | "unban"
  | "boost"
  | "reset_boost"
  | "remove";
export type ArtistAction = "ban" | "unban" | "forgive_skips" | "boost" | "reset_boost";

export interface PurgeResult {
  ok: boolean;
  trackId: string;
  purged: boolean;
  reResolved: boolean;
  newSource: string | null;
  newUrl: string | null;
}

export interface TestStreamStep {
  stage: string;
  ms: number;
  detail: string;
}

export interface TestStreamResult {
  ok: boolean;
  query: string;
  trackId?: string;
  title?: string | null;
  artist?: string | null;
  tier?: string;
  protocol?: string;
  contentType?: string;
  totalSizeBytes?: number;
  cacheState?: "full_audio_cache" | "head_cache_512kb" | "cold_upstream";
  extractMs?: number;
  firstByteMs?: number | null;
  totalMs?: number;
  bytesProbed?: number;
  chunkSpeedKbps?: number;
  steps?: TestStreamStep[];
  error?: string;
}

/* ------------------------------ API ------------------------------ */

export interface GatewayStatus {
  status: string;
  serverVersion: string;
  navidromeUrl: string;
  navidromeReachable: boolean;
  metadata: Record<string, number>;
  streaming: Record<string, unknown>;
  precache: {
    running: boolean;
    p0Queued: number;
    p1Queued: number;
    activeWorkers: number;
    stats: Record<string, number>;
  };
  taste: Record<string, number>;
  soulseek: Record<string, unknown>;
}

export interface ManualLogLine {
  ts: string;
  msg: string;
}

export interface UserAccount {
  id: string;
  username: string;
  name: string;
  isAdmin: boolean;
  hasPassword: boolean;
  createdAt: string;
}

export interface LibraryFolder {
  id: number;
  name: string;
  path: string;
  isDefault: boolean;
}

export interface LibraryStatus {
  libraryMode: "navidrome" | "native";
  dbPath: string;
  importedAt: string | null;
  navidromeDbPath: string | null;
  scanning: boolean;
  lastScanAt: string | null;
  folders: LibraryFolder[];
  downloadsDir: string | null;
  stats: {
    folders: number;
    users: number;
    artists: number;
    albums: number;
    tracks: number;
    duplicates: number;
    playlists: number;
    annotations: number;
  };
}

export interface ConnectedClient {
  id: string;
  user: string;
  clientName: string;
  ip: string;
  userAgent: string;
  firstSeenAt: number;
  lastSeenAt: number;
  requestCount: number;
  lastEndpoint: string;
  currentTrack?: { trackId: string; title: string; artist: string } | null;
  blocked: boolean;
  allowDownloads: boolean;
}

export interface YouTubeSearchResult {
  videoId: string;
  title: string;
  channel: string;
  durSec?: number;
  thumb?: string;
}

export interface QueuePeerCandidate {
  username: string;
  filename: string;
  basename: string;
  extension: string;
  sizeBytes: number;
  sizeMb: string;
  queueLength?: number | null;
}

export interface ManualQueueItem {
  id: string;
  key?: string;
  artist: string;
  title: string;
  album?: string | null;
  durationSeconds?: number | null;
  trackId?: string | null;
  status: "pending" | "searching" | "downloading" | "paused" | "succeeded" | "failed";
  progress?: number;
  bytesTransferred?: number;
  totalBytes?: number;
  speedBps?: number;
  candidates?: QueuePeerCandidate[];
  activeCandidateIdx?: number;
  attempts: number;
  logs: ManualLogLine[];
  createdAt: number;
}

export interface ManualQueueState {
  enabled: boolean;
  running: boolean;
  items: ManualQueueItem[];
}

export interface CatalogSong {
  id: string;
  title: string;
  artist: string;
  album?: string;
  duration?: number;
  track?: number;
  coverArt?: string;
}

export const api = {
  pairing: () => get<PairingInfo>("/api/cadence/pairing"),

  /** Full gateway status snapshot (health, precache stats, taste summary). */
  cadenceStatus: () => get<GatewayStatus>("/api/cadence/status"),

  history: (params: { limit?: number; offset?: number; eventType?: string; user?: string } = {}) => {
    const qs = new URLSearchParams();
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.offset !== undefined) qs.set("offset", String(params.offset));
    if (params.eventType) qs.set("eventType", params.eventType);
    if (params.user) qs.set("user", params.user);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<{ events: HistoryEvent[]; limit: number; offset: number }>(
      `/api/cadence/history${suffix}`,
    );
  },

  sessions: (params: { limit?: number; gapSeconds?: number; user?: string } = {}) => {
    const qs = new URLSearchParams();
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.gapSeconds !== undefined) qs.set("gapSeconds", String(params.gapSeconds));
    if (params.user) qs.set("user", params.user);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<{ sessions: ListeningSession[]; limit: number }>(
      `/api/cadence/sessions${suffix}`,
    );
  },

  tasteOverview: (user?: string) =>
    get<TasteOverview>(
      user ? `/api/cadence/taste/overview?user=${encodeURIComponent(user)}` : "/api/cadence/taste/overview",
    ),

  tasteTracks: (
    params: { limit?: number; offset?: number; sort?: string; q?: string; filter?: string; user?: string } = {},
  ) => {
    const qs = new URLSearchParams();
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.offset !== undefined) qs.set("offset", String(params.offset));
    if (params.sort) qs.set("sort", params.sort);
    if (params.q) qs.set("q", params.q);
    if (params.filter) qs.set("filter", params.filter);
    if (params.user) qs.set("user", params.user);
    return get<TasteTrackList>(`/api/cadence/taste/tracks?${qs.toString()}`);
  },

  trackAction: (trackId: string, action: TrackAction, user?: string) =>
    post<OverrideResult>(`/api/cadence/taste/tracks/${encodeURIComponent(trackId)}/action`, {
      action,
      ...(user ? { user } : {}),
    }),

  tasteArtists: (params: { limit?: number; q?: string; user?: string } = {}) => {
    const qs = new URLSearchParams();
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.q) qs.set("q", params.q);
    if (params.user) qs.set("user", params.user);
    return get<TasteArtistList>(`/api/cadence/taste/artists?${qs.toString()}`);
  },

  artistAction: (artistNorm: string, action: ArtistAction, user?: string) =>
    post<OverrideResult>(`/api/cadence/taste/artists/${encodeURIComponent(artistNorm)}/action`, {
      action,
      ...(user ? { user } : {}),
    }),

  similarCache: (limit = 50) =>
    get<{ entries: SimilarCacheEntry[] }>(`/api/cadence/taste/similar-cache?limit=${limit}`),

  invalidateSimilarCache: (seedKey?: string) =>
    del<{ ok: boolean; removed: number }>(
      seedKey
        ? `/api/cadence/taste/similar-cache?seedKey=${encodeURIComponent(seedKey)}`
        : "/api/cadence/taste/similar-cache",
    ),

  cacheStats: () => get<CacheStats>("/api/cadence/cache/stats"),

  ytmSync: () => post<YtmSyncResult>("/api/cadence/taste/ytm-sync"),

  /* Migration importers (Micro-Step 6) */
  ytmImportTaste: () =>
    post<YtmImportResult>("/api/cadence/ytm/import-taste"),
  importSpotifyCsv: (body: { content: string; name?: string; autoDownload?: boolean }) =>
    post<Record<string, unknown>>("/api/cadence/import/spotify-csv", body),
  importSpotifyHistory: (contentBase64: string) =>
    post<SpotifyHistoryResult>("/api/cadence/import/spotify-history", { contentBase64 }),

  testStream: (query: string) =>
    post<TestStreamResult>("/api/cadence/test-stream", { query }),

  getLogs: (limit = 150) =>
    get<{ logs: LogEntry[] }>(`/api/cadence/logs?limit=${limit}`),

  /* Universal Playlist Importer (Connect & Migrate) */
  inspectPlaylist: (input: { url?: string; content?: string }) =>
    post<PlaylistPreviewResult>("/api/cadence/playlists/inspect", input),
  inspectPlaylistUrl: (url: string) =>
    post<PlaylistPreviewResult>("/api/cadence/playlists/inspect-url", { url }),
  playlistPreview: (previewId: string) =>
    get<PlaylistPreviewResult>(`/api/cadence/playlists/preview/${encodeURIComponent(previewId)}`),
  confirmPlaylistImport: (body: {
    previewId: string;
    name?: string;
    description?: string;
    selectedTrackIds?: string[];
    autoDownload?: boolean;
  }) => post<ConfirmImportResult>("/api/cadence/playlists/confirm-import", body),
  listPlaylists: () => get<{ playlists: Record<string, unknown>[] }>("/api/cadence/playlists"),

  dependencies: () => get<Record<string, unknown>>("/api/cadence/dependencies"),
  controlNavidrome: (action: "start" | "stop" | "probe") =>
    post<Record<string, unknown>>("/api/cadence/dependencies/navidrome", { action }),
  clearPrecache: () => post<Record<string, unknown>>("/api/cadence/precache/clear"),
  getConfig: () => get<Record<string, unknown>>("/api/cadence/config"),
  saveConfig: (patch: Record<string, unknown>) =>
    post<Record<string, unknown>>("/api/cadence/config", patch),
  soulseekAddon: () => get<Record<string, unknown>>("/api/cadence/addons/soulseek"),
  toggleSoulseek: (enabled: boolean) =>
    post<Record<string, unknown>>("/api/cadence/addons/soulseek", { enabled }),
  saveCookies: (content: string) =>
    post<{ cookiesPresent: boolean }>("/api/cadence/cookies", { content }),
  deleteCookies: () => del<{ cookiesPresent: boolean }>("/api/cadence/cookies"),
  purgeCache: (query?: string) =>
    post<PurgeResult>("/api/cadence/cache/purge", query ? { trackId: query } : {}),

  purgeTrack: (trackId: string) =>
    post<PurgeResult>("/api/cadence/cache/purge", { trackId }),

  /* Search & Download: zero-auth catalog search + manual Soulseek queue. */
  searchCatalog: (query: string) => {
    const qs = new URLSearchParams({ query, f: "json", c: "cadence-console", includeYouTube: "1" });
    return get<{ "subsonic-response"?: { searchResult3?: { song?: CatalogSong[] } } }>(
      `/rest/search3.view?${qs.toString()}`,
    );
  },

  suggest: (query: string) =>
    get<{ query: string; suggestions: string[] }>(
      `/api/cadence/suggest?q=${encodeURIComponent(query)}`,
    ),

  manualQueue: () => get<ManualQueueState>("/api/cadence/manual-queue"),

  manualAdd: (body: {
    artist?: string;
    title: string;
    album?: string;
    durationSeconds?: number;
    trackId?: string;
  }) => post<{ ok: boolean; item: ManualQueueItem }>("/api/cadence/manual-queue/add", body),

  manualRemove: (id: string) =>
    del<{ ok: boolean }>(`/api/cadence/manual-queue/${encodeURIComponent(id)}`),

  manualRetry: (id: string) =>
    post<{ ok: boolean; item: ManualQueueItem }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/retry`,
    ),

  manualPause: (id: string) =>
    post<{ ok: boolean; item: ManualQueueItem }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/pause`,
    ),

  manualResume: (id: string) =>
    post<{ ok: boolean; item: ManualQueueItem }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/resume`,
    ),

  users: () => get<{ users: string[]; accounts: UserAccount[] }>("/api/cadence/users"),

  libraryStatus: () => get<LibraryStatus>("/api/cadence/library/status"),

  addLibraryFolder: (path: string, isDefault?: boolean) =>
    post<{ ok: boolean; folder: LibraryFolder; folders: LibraryFolder[]; downloadsDir: string | null }>(
      "/api/cadence/library/folders",
      { path, ...(isDefault !== undefined ? { isDefault } : {}) },
    ),

  setDefaultLibraryFolder: (folderId: number) =>
    post<{ ok: boolean; folders: LibraryFolder[]; downloadsDir: string | null }>(
      `/api/cadence/library/folders/${folderId}/default`,
    ),

  removeLibraryFolder: (folderId: number) =>
    del<{ ok: boolean; folders: LibraryFolder[]; downloadsDir: string | null }>(
      `/api/cadence/library/folders/${folderId}`,
    ),

  libraryImportNavidrome: () =>
    post<{ ok: boolean; importedAt: string; stats: LibraryStatus["stats"] }>(
      "/api/cadence/library/import-navidrome",
    ),

  libraryScan: () =>
    post<{ ok: boolean; scanned?: number; skipped?: number; pruned?: number; stats: LibraryStatus["stats"] }>(
      "/api/cadence/library/scan",
    ),

  createUser: (body: { username: string; password: string; name?: string; isAdmin?: boolean }) =>
    post<{ ok: boolean; account: UserAccount }>("/api/cadence/users", body),

  updateUser: (username: string, body: { password?: string; name?: string; isAdmin?: boolean }) =>
    patch<{ ok: boolean; account: UserAccount }>(
      `/api/cadence/users/${encodeURIComponent(username)}`,
      body,
    ),

  deleteUser: (username: string) =>
    del<{ ok: boolean }>(`/api/cadence/users/${encodeURIComponent(username)}`),

  clients: () => get<{ clients: ConnectedClient[] }>("/api/cadence/clients"),

  setClientState: (clientId: string, body: { blocked?: boolean; allowDownloads?: boolean }) =>
    post<{ ok: boolean; client: ConnectedClient }>(
      `/api/cadence/clients/${encodeURIComponent(clientId)}/state`,
      body,
    ),

  removeClient: (clientId: string) =>
    del<{ ok: boolean }>(`/api/cadence/clients/${encodeURIComponent(clientId)}`),

  youtubeSearch: (q: string) =>
    get<{ query: string; results: YouTubeSearchResult[] }>(
      `/api/cadence/youtube/search?q=${encodeURIComponent(q)}`,
    ),

  manualYouTubeFallback: (id: string, videoId?: string) =>
    post<{ ok: boolean; item: ManualQueueItem }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/youtube`,
      videoId ? { videoId } : {},
    ),

  manualClearLogs: (id: string) =>
    post<{ ok: boolean; cleared: number }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/clear-logs`,
    ),

  manualSelectPeer: (id: string, index?: number) =>
    post<{ ok: boolean; item: ManualQueueItem }>(
      `/api/cadence/manual-queue/${encodeURIComponent(id)}/peer`,
      index === undefined ? {} : { index },
    ),

  manualClear: () => post<{ ok: boolean; removed: number }>("/api/cadence/manual-queue/clear"),

  manualSetRunning: (running: boolean) =>
    post<{ ok: boolean; running: boolean }>("/api/cadence/manual-queue/running", { running }),

  /* Library song management: list files on disk, edit tags, lossless/replace. */
  songlibTracks: (params: { limit?: number; offset?: number; q?: string }) => {
    const qs = new URLSearchParams();
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.offset) qs.set("offset", String(params.offset));
    if (params.q) qs.set("q", params.q);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<SongLibPage>(`/api/cadence/songlib/tracks${suffix}`);
  },

  songlibMetadata: (body: {
    path: string;
    title?: string;
    artist?: string;
    album?: string;
    albumArtist?: string;
    track?: number;
    year?: string;
  }) => post<{ ok: boolean; scan: boolean; path: string }>("/api/cadence/songlib/metadata", body),

  songlibDownload: (body: {
    path: string;
    replace?: boolean;
    title?: string;
    artist?: string;
    album?: string;
    durationSeconds?: number;
  }) => post<{ ok: boolean; item: ManualQueueItem }>("/api/cadence/songlib/download", body),

  songlibDelete: (path: string) =>
    post<{ ok: boolean; scan: boolean; path: string }>("/api/cadence/songlib/delete", { path }),

  /* Collection browse over the native LibraryStore (artists/albums/tracks). */
  collectionAlbums: (
    params: { q?: string; filter?: string; sort?: string; limit?: number; offset?: number } = {},
  ) => {
    const qs = new URLSearchParams();
    if (params.q) qs.set("q", params.q);
    if (params.filter && params.filter !== "all") qs.set("filter", params.filter);
    if (params.sort) qs.set("sort", params.sort);
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.offset) qs.set("offset", String(params.offset));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<{ albums: CollectionAlbum[]; total: number }>(
      `/api/cadence/collection/albums${suffix}`,
    );
  },

  collectionTracks: (
    params: {
      q?: string;
      filter?: string;
      sort?: string;
      limit?: number;
      offset?: number;
      albumId?: string;
      artistId?: string;
    } = {},
  ) => {
    const qs = new URLSearchParams();
    if (params.q) qs.set("q", params.q);
    if (params.filter && params.filter !== "all") qs.set("filter", params.filter);
    if (params.sort) qs.set("sort", params.sort);
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.offset) qs.set("offset", String(params.offset));
    if (params.albumId) qs.set("albumId", params.albumId);
    if (params.artistId) qs.set("artistId", params.artistId);
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<{ tracks: CollectionTrack[]; total: number }>(
      `/api/cadence/collection/tracks${suffix}`,
    );
  },

  collectionArtists: (params: { q?: string; limit?: number; offset?: number } = {}) => {
    const qs = new URLSearchParams();
    if (params.q) qs.set("q", params.q);
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.offset) qs.set("offset", String(params.offset));
    const suffix = qs.toString() ? `?${qs.toString()}` : "";
    return get<{ artists: CollectionArtist[]; total: number }>(
      `/api/cadence/collection/artists${suffix}`,
    );
  },

  collectionStats: () => get<CollectionStats>("/api/cadence/collection/stats"),

  collectionDeleteTrack: (path: string) =>
    post<{ ok: boolean; path: string }>("/api/cadence/collection/tracks/delete", { path }),
};

export interface SongLibTrack {
  path: string;
  artist: string;
  album: string;
  title: string;
  track: number | null;
  ext: string;
  lossless: boolean;
  sizeBytes: number;
  sizeMb: string;
  mtimeMs: number;
}

export interface SongLibPage {
  tracks: SongLibTrack[];
  total: number;
  libraryDir: string | null;
  limit: number;
  offset: number;
}

/* --------------------------- Collection browse --------------------------- */

export interface CollectionAlbum {
  id: string;
  name: string;
  artist: string;
  year: number;
  genre: string;
  compilation: boolean;
  songCount: number;
  durationSec: number;
  sizeBytes: number;
  hasArt: boolean;
  losslessCount: number;
  duplicateCount: number;
  updatedAt: string;
}

export interface CollectionTrack {
  id: string;
  path: string;
  title: string;
  artist: string;
  album: string;
  albumId: string;
  artistId: string;
  trackNumber: number;
  discNumber: number;
  year: number;
  durationSec: number;
  bitRate: number;
  sampleRate: number;
  channels: number;
  sizeBytes: number;
  ext: string;
  lossless: boolean;
  hasCoverArt: boolean;
  isDuplicate: boolean;
  genre: string;
  compilation: boolean;
  mtimeMs: number;
}

export interface CollectionArtist {
  id: string;
  name: string;
  albumCount: number;
  songCount: number;
}

export interface CollectionStats {
  tracks: number;
  albums: number;
  artists: number;
  duplicates: number;
  losslessTracks: number;
  losslessPct: number;
  withArt: number;
  untagged: number;
  totalBytes: number;
  totalDurationSec: number;
  folders: number;
}

/* --------------------------- SSE log hook -------------------------- */

export interface LogEntry {
  ts: number;
  level: string;
  message: string;
}

/** Live gateway log stream via SSE. Returns the current buffer + subscription. */
export function openLogStream(onEntry: (entry: LogEntry) => void): EventSource {
  const source = new EventSource(`${BASE}/api/cadence/logs/stream`);
  source.onmessage = (event) => {
    try {
      onEntry(JSON.parse(event.data) as LogEntry);
    } catch {
      /* ignore malformed frames */
    }
  };
  return source;
}