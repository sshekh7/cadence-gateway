import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import {
  AlertCircle,
  ArrowDownCircle,
  ArrowUpLeft,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  RotateCw,
  Search,
  SkipForward,
  Trash2,
  X,
  XCircle,
  Youtube,
} from "lucide-react";
import {
  api,
  type CatalogSong,
  type ManualQueueItem,
  type ManualQueueState,
  type YouTubeSearchResult,
} from "../api/client";
import {
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  Page,
  SkeletonLine,
  TrackArtwork,
} from "../components/ui";
import { Orb } from "../components/ui/thinking-orbs";
import { useToast } from "../components/AppShell";

const RECENT_KEY = "cadence_recent_searches_v1";
const MAX_RECENTS = 6;

function loadRecents(): string[] {
  try {
    const raw = JSON.parse(localStorage.getItem(RECENT_KEY) ?? "[]");
    return Array.isArray(raw) ? raw.filter((x) => typeof x === "string").slice(0, MAX_RECENTS) : [];
  } catch {
    return [];
  }
}

function saveRecents(list: string[]) {
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(list));
  } catch {
    /* storage unavailable */
  }
}

function fmtDuration(sec?: number | null): string {
  if (!sec || sec <= 0) return "--:--";
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

interface PipelineStage {
  label: string;
  state: "done" | "active" | "failed" | "paused" | "waiting";
  detail?: string;
  progress?: number;
}

function fmtMb(bytes?: number): string {
  if (!bytes || bytes <= 0) return "0 MB";
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function ProgressRing({
  percent,
  size = 24,
  stroke = 2.5,
  color = "var(--accent)",
  trackColor = "color-mix(in srgb, var(--accent) 22%, transparent)",
}: {
  percent: number;
  size?: number;
  stroke?: number;
  color?: string;
  trackColor?: string;
}) {
  const clamped = Math.max(0, Math.min(100, percent));
  const r = (size - stroke) / 2;
  const circ = 2 * Math.PI * r;
  const offset = circ - (clamped / 100) * circ;
  return (
    <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} className="-rotate-90" aria-hidden="true">
      <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke={trackColor} strokeWidth={stroke} />
      <circle
        cx={size / 2}
        cy={size / 2}
        r={r}
        fill="none"
        stroke={color}
        strokeWidth={stroke}
        strokeLinecap="round"
        strokeDasharray={circ}
        strokeDashoffset={offset}
        style={{ transition: "stroke-dashoffset 300ms ease" }}
      />
    </svg>
  );
}

function buildPipelineStages(item: ManualQueueState["items"][number]): PipelineStage[] {
  const allLogs = item.logs ?? [];
  let startIdx = 0;
  for (let i = allLogs.length - 1; i >= 0; i--) {
    const m = allLogs[i].msg;
    if (m.startsWith("Re-queued ") || m.startsWith("Retried ") || m.startsWith("Falling back ")) {
      startIdx = i;
      break;
    }
  }
  const logs = allLogs.slice(startIdx);
  const isYouTube = logs.some((l) => l.msg.startsWith("Falling back to YouTube"));
  const ytMatchLog = [...logs].reverse().find((l) => l.msg.startsWith("Matched YouTube video"));
  const tierLogs = logs.filter((l) => l.msg.startsWith("Tier "));
  const tierLog = tierLogs[tierLogs.length - 1];
  const dlLogs = logs.filter((l) => l.msg.startsWith("Downloading "));
  const lastDlLog = dlLogs[dlLogs.length - 1];
  const importLog = [...logs].reverse().find((l) => l.msg.startsWith("Imported into library:"));
  const lastMsg = logs.length > 0 ? logs[logs.length - 1].msg : "";

  const searchTimeMatch = tierLog?.msg.match(/after (\d+)ms/);
  const searchCountMatch = tierLog?.msg.match(/:\s*(\d+)\s+candidate/);
  const searchDetail = searchCountMatch
    ? `${searchCountMatch[1]} found${searchTimeMatch ? ` · ${(Number(searchTimeMatch[1]) / 1000).toFixed(1)}s` : ""}`
    : undefined;

  const dlFmtMatch = lastDlLog?.msg.match(/\(([^)]+)\)\.?$/);
  const dlDetail =
    dlLogs.length > 1
      ? `${dlFmtMatch ? dlFmtMatch[1] : ""} · try ${dlLogs.length}`.replace(/^ · /, "")
      : dlFmtMatch?.[1];

  const status = item.status;

  // Stage 1: Queued
  const queuedStage: PipelineStage = {
    label: "Queued",
    state: status === "pending" ? "active" : "done",
    detail: logs[0]?.ts,
  };

  // Stage 2: Search
  let searchStage: PipelineStage = { label: isYouTube ? "YouTube" : "Search", state: "waiting" };
  if (isYouTube) {
    if (ytMatchLog) {
      searchStage = { label: "YouTube", state: "done", detail: "Matched" };
    } else if (status === "downloading") {
      searchStage = { label: "YouTube", state: "active", detail: "Resolving" };
    } else if (status === "failed") {
      searchStage = { label: "YouTube", state: "failed", detail: "Not found" };
    }
  } else if (status === "searching") {
    searchStage = { label: "Search", state: "active", detail: "Soulseek" };
  } else if (
    status === "failed" &&
    !lastDlLog &&
    (lastMsg.startsWith("Search error:") || lastMsg.includes("No Soulseek peers"))
  ) {
    searchStage = {
      label: "Search",
      state: "failed",
      detail: tierLogs.length > 0 ? `0 found · ${tierLogs.length} tiers` : "No match",
    };
  } else if (tierLog || lastDlLog || status === "downloading" || status === "succeeded") {
    searchStage = { label: "Search", state: "done", detail: searchDetail };
  } else if (status === "paused") {
    searchStage = { label: "Search", state: tierLog ? "done" : "paused", detail: searchDetail };
  }

  // Stage 3: Download
  let dlStage: PipelineStage = { label: "Download", state: "waiting" };
  if (status === "downloading") {
    const pct = typeof item.progress === "number" ? Math.round(item.progress) : 0;
    const bytesText =
      item.totalBytes && item.totalBytes > 0
        ? `${fmtMb(item.bytesTransferred)} / ${fmtMb(item.totalBytes)}`
        : dlDetail;
    dlStage = {
      label: "Download",
      state: "active",
      progress: pct,
      detail: pct > 0 ? `${pct}% · ${bytesText || ""}`.replace(/ · $/, "") : "Waiting on peer",
    };
  } else if (isYouTube && status === "succeeded") {
    dlStage = { label: "Download", state: "done", detail: "YouTube" };
  } else if (isYouTube && status === "failed" && ytMatchLog) {
    const reason = lastMsg.includes("403")
      ? "Blocked (403)"
      : /bot|cookie|sign in/i.test(lastMsg)
        ? "Cookies needed"
        : "Failed";
    dlStage = { label: "Download", state: "failed", detail: reason };
  } else if (status === "succeeded") {
    dlStage = { label: "Download", state: "done", detail: dlDetail };
  } else if (status === "failed" && lastDlLog) {
    dlStage = {
      label: "Download",
      state: "failed",
      detail: item.attempts > 0 ? `Attempt ${item.attempts}` : "Failed",
    };
  } else if (status === "paused" && (tierLog || lastDlLog)) {
    dlStage = { label: "Download", state: "paused", detail: dlDetail };
  }

  // Stage 4: Library
  let libStage: PipelineStage = { label: "Library", state: "waiting" };
  if (status === "succeeded") {
    libStage = { label: "Library", state: "done", detail: importLog?.ts || "Saved" };
  } else if (status === "failed") {
    libStage = { label: "Library", state: "waiting" };
  }

  return [queuedStage, searchStage, dlStage, libStage];
}

const PIPELINE_GREEN = "#108548";

function PipelineStepper({
  item,
  onTryYouTube,
  onSelectPeer,
  onClearLogs,
}: {
  item: ManualQueueState["items"][number];
  onTryYouTube?: (videoId?: string) => void;
  onSelectPeer?: (index?: number) => void;
  onClearLogs?: () => void;
}) {
  const [showRaw, setShowRaw] = useState(false);
  const [showPeers, setShowPeers] = useState(false);
  const [ytResults, setYtResults] = useState<YouTubeSearchResult[] | null>(null);
  const [ytLoading, setYtLoading] = useState(false);
  const [ytError, setYtError] = useState<string | null>(null);
  const stages = buildPipelineStages(item);
  const peers = item.candidates ?? [];
  const canSwitchPeer =
    peers.length > 1 &&
    (item.status === "downloading" || item.status === "paused" || item.status === "failed");

  const loadYouTubeResults = () => {
    if (ytResults !== null) {
      setYtResults(null);
      return;
    }
    setYtLoading(true);
    setYtError(null);
    const q = `${item.artist} ${item.title}`.trim();
    api
      .youtubeSearch(q)
      .then((res) => setYtResults(res.results ?? []))
      .catch((err) => setYtError(err instanceof Error ? err.message : "YouTube search failed"))
      .finally(() => setYtLoading(false));
  };

  return (
    <motion.div
      initial={{ opacity: 0, height: 0 }}
      animate={{ opacity: 1, height: "auto" }}
      exit={{ opacity: 0, height: 0 }}
      transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
      className="overflow-hidden"
    >
      <div className="pb-3 pt-1">
        <div className="flex items-start">
          {stages.map((stage, idx) => {
            const isLast = idx === stages.length - 1;
            const nextDone = !isLast && stages[idx + 1].state !== "waiting";

            const hasProgress = stage.state === "active" && typeof stage.progress === "number";
            const circleStyle =
              stage.state === "done"
                ? { background: PIPELINE_GREEN, color: "#fff" }
                : hasProgress
                  ? { background: "var(--bg-surface)", color: "var(--accent)" }
                  : stage.state === "active"
                    ? {
                        background: "var(--accent)",
                        color: "#fff",
                        boxShadow: "0 0 0 3px color-mix(in srgb, var(--accent) 22%, transparent)",
                      }
                    : stage.state === "failed"
                      ? { background: "var(--sys-red)", color: "#fff" }
                      : stage.state === "paused"
                        ? { background: "var(--fill)", color: "var(--label-2)" }
                        : {
                            background: "var(--bg-surface)",
                            color: "var(--label-3)",
                            border: "1px solid var(--border)",
                          };

            return (
              <div key={stage.label} className="flex min-w-0 flex-1 flex-col items-center text-center">
                <div className="flex w-full items-center">
                  <div
                    className="h-[2px] flex-1 transition-colors"
                    style={{
                      background:
                        idx === 0
                          ? "transparent"
                          : stage.state !== "waiting"
                            ? PIPELINE_GREEN
                            : "var(--border)",
                    }}
                  />
                  <div
                    className="grid h-6 w-6 shrink-0 place-items-center rounded-full transition-all"
                    style={circleStyle}
                  >
                    {stage.state === "done" && <Check size={12} strokeWidth={2.6} />}
                    {hasProgress && stage.progress! > 0 && (
                      <ProgressRing percent={stage.progress!} size={24} stroke={2.6} />
                    )}
                    {((stage.state === "active" && !hasProgress) ||
                      (hasProgress && stage.progress === 0)) && (
                      <Loader2 size={12} strokeWidth={2.4} className="animate-spin" />
                    )}
                    {stage.state === "failed" && <X size={12} strokeWidth={2.6} />}
                    {stage.state === "paused" && <Pause size={10} strokeWidth={2.4} />}
                    {stage.state === "waiting" && (
                      <span className="h-1.5 w-1.5 rounded-full bg-current opacity-50" />
                    )}
                  </div>
                  <div
                    className="h-[2px] flex-1 transition-colors"
                    style={{
                      background: isLast
                        ? "transparent"
                        : nextDone
                          ? PIPELINE_GREEN
                          : "var(--border)",
                    }}
                  />
                </div>
                <div
                  className="mt-1.5 px-1 text-[11px] font-medium leading-tight"
                  style={{
                    color: stage.state === "waiting" ? "var(--label-3)" : "var(--label)",
                  }}
                >
                  {stage.label}
                </div>
                {stage.detail && (
                  <div
                    className="mt-0.5 max-w-full truncate px-1 text-[10px] leading-tight"
                    style={{ color: "var(--label-2)" }}
                  >
                    {stage.detail}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        {(canSwitchPeer || item.status === "failed" || item.logs.length > 0) && (
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {canSwitchPeer && onSelectPeer && (
                <>
                  <button
                    type="button"
                    onClick={() => onSelectPeer(undefined)}
                    className="inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[11px] font-medium transition-opacity hover:opacity-85"
                    style={{
                      background: "var(--fill-2)",
                      color: "var(--label)",
                    }}
                  >
                    <SkipForward size={12} strokeWidth={2} />
                    <span>Next peer</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => setShowPeers((v) => !v)}
                    className="px-1.5 py-1 text-[11px] font-medium transition-opacity hover:opacity-80"
                    style={{ color: "var(--label-2)" }}
                  >
                    {showPeers ? "Hide peers" : `Peers (${peers.length})`}
                  </button>
                </>
              )}
              {item.status === "failed" && onTryYouTube && (
                <button
                  type="button"
                  onClick={loadYouTubeResults}
                  className="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium transition-opacity hover:opacity-85"
                  style={{
                    background: "var(--accent-soft)",
                    color: "var(--accent)",
                  }}
                >
                  {ytLoading ? (
                    <Loader2 size={12} strokeWidth={2.2} className="animate-spin" />
                  ) : (
                    <Youtube size={13} strokeWidth={2} />
                  )}
                  <span>{ytResults ? "Hide YouTube" : "Download from YouTube instead"}</span>
                </button>
              )}
            </div>
            {item.logs.length > 0 && (
              <div className="ml-auto flex items-center gap-2.5">
                {showRaw && onClearLogs && (
                  <button
                    type="button"
                    onClick={() => {
                      onClearLogs();
                      setShowRaw(false);
                    }}
                    className="text-[11px] font-medium transition-opacity hover:opacity-80"
                    style={{ color: "var(--label-3)" }}
                  >
                    Clear
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setShowRaw((v) => !v)}
                  className="text-[11px] font-medium transition-opacity hover:opacity-80"
                  style={{ color: "var(--label-2)" }}
                >
                  {showRaw ? "Hide logs" : "View logs"}
                </button>
              </div>
            )}
          </div>
        )}

        {ytError && (
          <div className="mt-2 text-[11px]" style={{ color: "var(--sys-red)" }}>
            {ytError}
          </div>
        )}

        {ytResults && onTryYouTube && (
          <div className="mt-2 space-y-1 border-t pt-2" style={{ borderColor: "var(--separator)" }}>
            {ytResults.length === 0 && (
              <div className="py-1 text-[11px]" style={{ color: "var(--label-2)" }}>
                No YouTube videos found.
              </div>
            )}
            {ytResults.map((yt) => (
              <button
                key={yt.videoId}
                type="button"
                onClick={() => {
                  setYtResults(null);
                  onTryYouTube(yt.videoId);
                }}
                className="flex w-full items-center gap-2.5 rounded-[7px] px-2 py-1.5 text-left transition-colors hover:bg-[color:var(--fill-2)]"
              >
                {yt.thumb && (
                  <img
                    src={yt.thumb}
                    alt=""
                    className="h-7 w-10 shrink-0 rounded object-cover"
                    loading="lazy"
                  />
                )}
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[11px] font-medium" style={{ color: "var(--label)" }}>
                    {yt.title}
                  </div>
                  <div className="truncate text-[10px]" style={{ color: "var(--label-2)" }}>
                    {yt.channel}
                    {yt.durSec ? ` · ${fmtDuration(yt.durSec)}` : ""}
                  </div>
                </div>
                <ArrowDownCircle size={15} strokeWidth={1.8} className="shrink-0" style={{ color: "var(--accent)" }} />
              </button>
            ))}
          </div>
        )}

        {showPeers && canSwitchPeer && onSelectPeer && (
          <div className="mt-2 space-y-1 border-t pt-2" style={{ borderColor: "var(--separator)" }}>
            {peers.map((p, idx) => {
              const active = idx === (item.activeCandidateIdx ?? 0);
              return (
                <button
                  key={`${p.username}-${idx}`}
                  type="button"
                  onClick={() => {
                    onSelectPeer(idx);
                    setShowPeers(false);
                  }}
                  className="flex w-full items-center justify-between gap-2 rounded-[7px] px-2 py-1.5 text-left text-[11px] transition-colors hover:bg-[color:var(--fill-2)]"
                  style={{
                    color: active ? "var(--accent)" : "var(--label)",
                  }}
                >
                  <span className="min-w-0 truncate font-medium">
                    {p.username} · {p.basename}
                  </span>
                  <span className="shrink-0 tabular-nums" style={{ color: "var(--label-2)" }}>
                    {p.extension} · {p.sizeMb}
                  </span>
                </button>
              );
            })}
          </div>
        )}

        {showRaw && (
          <div className="mt-2 space-y-0.5 border-t pt-2" style={{ borderColor: "var(--separator)" }}>
            {item.logs.map((line, li) => (
              <div
                key={li}
                className="t-footnote"
                style={{ color: "var(--label-2)", fontFamily: "var(--font-mono, monospace)" }}
              >
                <span style={{ color: "var(--label-3)" }}>[{line.ts}]</span> {line.msg}
              </div>
            ))}
          </div>
        )}
      </div>
    </motion.div>
  );
}

function normText(s: string): string {
  return s
    .toLowerCase()
    .replace(/\s*[\(\[]\s*(feat\.?|ft\.?|featuring)\b[^\)\]]*[\)\]]/gi, "")
    .replace(/[^a-z0-9\s]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function libraryKeyFor(artist: string, title: string): string {
  return `${normText(artist)}::${normText(title)}`;
}

function SourceIcon({ trackId, inLibrary }: { trackId: string; inLibrary: boolean }) {
  if (inLibrary) {
    return (
      <span
        title="In library"
        aria-label="In library"
        className="inline-flex shrink-0 items-center justify-center"
        style={{ color: "var(--sys-green)" }}
      >
        <Check size={16} strokeWidth={2.4} />
      </span>
    );
  }
  if (trackId.startsWith("ext_it_")) {
    return (
      <span
        title="Apple Music"
        aria-label="Apple Music"
        className="inline-flex shrink-0 items-center justify-center"
        style={{ color: "var(--label)" }}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M18.71 19.5c-.83 1.24-1.71 2.45-3.05 2.47-1.34.03-1.77-.79-3.29-.79-1.53 0-2 .77-3.27.82-1.31.05-2.3-1.32-3.14-2.53C4.25 17 2.94 12.45 4.7 9.39c.87-1.52 2.43-2.48 4.12-2.51 1.28-.02 2.5.87 3.29.87.78 0 2.26-1.07 3.81-.91.65.03 2.47.26 3.64 1.98-.09.06-2.17 1.28-2.15 3.81.03 3.02 2.65 4.03 2.68 4.04-.03.07-.42 1.44-1.38 2.83M15.97 6.33c.64-.78 1.08-1.86.96-2.94-.93.04-2.06.62-2.72 1.4-.58.68-1.1 1.78-.96 2.84 1.04.08 2.08-.52 2.72-1.3" />
        </svg>
      </span>
    );
  }
  if (trackId.startsWith("ext_dz_")) {
    return (
      <span
        title="Deezer"
        aria-label="Deezer"
        className="inline-flex shrink-0 items-center justify-center"
        style={{ color: "var(--label)" }}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <rect x="2" y="15" width="3.5" height="5" rx="0.8" />
          <rect x="7.5" y="11" width="3.5" height="9" rx="0.8" />
          <rect x="13" y="7" width="3.5" height="13" rx="0.8" />
          <rect x="18.5" y="4" width="3.5" height="16" rx="0.8" />
        </svg>
      </span>
    );
  }
  if (trackId.startsWith("ext_ytv_")) {
    return (
      <span
        title="YouTube"
        aria-label="YouTube"
        className="inline-flex shrink-0 items-center justify-center"
        style={{ color: "var(--label)" }}
      >
        <svg width="15" height="15" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
          <path d="M21.58 7.19a2.75 2.75 0 0 0-1.94-1.95C17.93 4.75 12 4.75 12 4.75s-5.93 0-7.64.49A2.75 2.75 0 0 0 2.42 7.2 28.6 28.6 0 0 0 2 12a28.6 28.6 0 0 0 .42 4.81 2.75 2.75 0 0 0 1.94 1.95c1.71.49 7.64.49 7.64.49s5.93 0 7.64-.49a2.75 2.75 0 0 0 1.94-1.95A28.6 28.6 0 0 0 22 12a28.6 28.6 0 0 0-.42-4.81ZM10 15.2V8.8l5.5 3.2-5.5 3.2Z" />
        </svg>
      </span>
    );
  }
  return null;
}

interface FlyingTrack {
  id: number;
  song: CatalogSong;
  fromLeft: number;
  fromTop: number;
  fromWidth: number;
  toLeft: number;
  toTop: number;
  toWidth: number;
}

const STATUS_META: Record<
  ManualQueueState["items"][number]["status"],
  { label: string; color: string }
> = {
  pending: { label: "Queued", color: "var(--label-3)" },
  searching: { label: "Searching Soulseek", color: "var(--sys-orange)" },
  downloading: { label: "Downloading", color: "var(--sys-blue)" },
  paused: { label: "Paused", color: "var(--label-3)" },
  succeeded: { label: "In library", color: "var(--sys-green)" },
  failed: { label: "Failed", color: "var(--sys-red)" },
};

/* Search & Download: iOS-style library search (same search3 + suggestions
   stack) with every result wired into the Soulseek acquisition queue. */
export function SearchDownloadPage() {
  const toast = useToast();

  const [query, setQuery] = useState("");
  const [committed, setCommitted] = useState("");
  const [results, setResults] = useState<CatalogSong[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [suggestions, setSuggestions] = useState<string[]>([]);
  const [suggestOpen, setSuggestOpen] = useState(false);
  const [searchFocused, setSearchFocused] = useState(false);
  const [recents, setRecents] = useState<string[]>(loadRecents);
  const [queueByKey, setQueueByKey] = useState<Map<string, ManualQueueItem>>(new Map());
  const [libraryMap, setLibraryMap] = useState<Map<string, string>>(new Map());
  const [libraryLoaded, setLibraryLoaded] = useState(false);
  const [deletedKeys, setDeletedKeys] = useState<Set<string>>(new Set());
  const [deletingPath, setDeletingPath] = useState<string | null>(null);
  const [confirmDeletePath, setConfirmDeletePath] = useState<string | null>(null);

  const [queue, setQueue] = useState<ManualQueueState | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [flying, setFlying] = useState<FlyingTrack | null>(null);

  const searchSeq = useRef(0);
  const suggestSeq = useRef(0);
  const searchContainerRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const downloadsListRef = useRef<HTMLDivElement | null>(null);

  /* Execute catalog search immediately when user submits / picks suggestion. */
  useEffect(() => {
    const q = committed.trim();
    if (!q) {
      setResults(null);
      setSearchError(null);
      setSearching(false);
      return;
    }
    const seq = ++searchSeq.current;
    setSearching(true);
    setSearchError(null);
    api
      .searchCatalog(q)
      .then((res) => {
        if (seq !== searchSeq.current) return;
        const songs = res["subsonic-response"]?.searchResult3?.song ?? [];
        setResults(songs);
      })
      .catch((err) => {
        if (seq !== searchSeq.current) return;
        setSearchError(err instanceof Error ? err.message : "Failed to reach gateway");
        setResults(null);
      })
      .finally(() => {
        if (seq === searchSeq.current) setSearching(false);
      });
  }, [committed]);

  /* Instant suggestions (zero-auth gateway endpoint) with sequence guard. */
  useEffect(() => {
    const q = query.trim();
    if (q.length < 2) {
      setSuggestions([]);
      return;
    }
    const seq = ++suggestSeq.current;
    const t = setTimeout(() => {
      api
        .suggest(q)
        .then((res) => {
          if (seq !== suggestSeq.current) return;
          const next = res.suggestions ?? [];
          if (next.length > 0) {
            setSuggestions(next);
          } else {
            const ql = q.toLowerCase();
            setSuggestions((prev) => prev.filter((s) => s.toLowerCase().includes(ql)));
          }
        })
        .catch(() => {
          if (seq !== suggestSeq.current) return;
          const ql = q.toLowerCase();
          setSuggestions((prev) => prev.filter((s) => s.toLowerCase().includes(ql)));
        });
    }, 140);
    return () => clearTimeout(t);
  }, [query]);

  const refreshLibrary = useCallback(() => {
    api
      .songlibTracks({ limit: 10000 })
      .then((res) => {
        const next = new Map<string, string>();
        for (const t of res.tracks) {
          next.set(libraryKeyFor(t.artist, t.title), t.path);
        }
        setLibraryMap(next);
        setLibraryLoaded(true);
      })
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refreshLibrary();
  }, [refreshLibrary]);

  /* Poll the manual download queue while the page is open. */
  const refreshQueue = useCallback(() => {
    api
      .manualQueue()
      .then((state) => {
        setQueue(state);
        const nextMap = new Map<string, ManualQueueItem>();
        for (const item of state.items) {
          if (item.status !== "succeeded") {
            nextMap.set(`${item.artist} ${item.title}`.toLowerCase(), item);
          }
        }
        setQueueByKey(nextMap);
        if (state.items.some((i) => i.status === "succeeded")) {
          refreshLibrary();
        }
      })
      .catch(() => setQueue(null));
  }, [refreshLibrary]);

  useEffect(() => {
    refreshQueue();
    const id = setInterval(refreshQueue, 1200);
    return () => clearInterval(id);
  }, [refreshQueue]);

  const pushRecent = useCallback((text: string) => {
    const t = text.trim();
    if (!t) return;
    setRecents((prev) => {
      const next = [t, ...prev.filter((x) => x.toLowerCase() !== t.toLowerCase())].slice(
        0,
        MAX_RECENTS,
      );
      saveRecents(next);
      return next;
    });
  }, []);

  const runSearch = useCallback(
    (text: string) => {
      const trimmed = text.trim();
      if (!trimmed) return;
      setQuery(trimmed);
      setCommitted(trimmed);
      setSuggestOpen(false);
      pushRecent(trimmed);
    },
    [pushRecent],
  );

  const queueKeyFor = useCallback(
    (song: CatalogSong) => `${song.artist} ${song.title}`.toLowerCase(),
    [],
  );

  useEffect(() => {
    if (!confirmDeletePath) return;
    const t = setTimeout(() => setConfirmDeletePath(null), 3000);
    return () => clearTimeout(t);
  }, [confirmDeletePath]);

  const deleteLibrarySong = useCallback(
    async (song: CatalogSong, path: string) => {
      setDeletingPath(path);
      try {
        await api.songlibDelete(path);
        const k = libraryKeyFor(song.artist, song.title);
        setConfirmDeletePath(null);
        setDeletedKeys((prev) => new Set(prev).add(k));
        setLibraryMap((prev) => {
          const next = new Map(prev);
          next.delete(k);
          return next;
        });
        toast(`Deleted "${song.title}" from library`, "success");
        refreshLibrary();
      } catch (e) {
        toast(e instanceof Error ? e.message : "Delete failed", "error");
      } finally {
        setDeletingPath((curr) => (curr === path ? null : curr));
      }
    },
    [refreshLibrary, toast],
  );

  const downloadSong = useCallback(
    async (song: CatalogSong, sourceEl?: HTMLElement | null, replacePath?: string) => {
      const reducedMotion =
        typeof window !== "undefined" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      if (!reducedMotion && sourceEl && downloadsListRef.current) {
        const fromRect = sourceEl.getBoundingClientRect();
        const listRect = downloadsListRef.current.getBoundingClientRect();
        const targetTop = Math.max(16, listRect.top);
        setFlying({
          id: Date.now(),
          song,
          fromLeft: fromRect.left,
          fromTop: fromRect.top,
          fromWidth: fromRect.width,
          toLeft: listRect.left,
          toTop: targetTop,
          toWidth: listRect.width,
        });
      }
      const optimisticId = `mq-opt-${Date.now()}`;
      setQueue((prev) => {
        if (!prev) return prev;
        const optimisticItem: ManualQueueItem = {
          id: optimisticId,
          artist: song.artist,
          title: song.title,
          album: song.album,
          durationSeconds: song.duration,
          trackId: song.id,
          status: "pending",
          attempts: 0,
          logs: [],
          createdAt: Date.now(),
        };
        return { ...prev, items: [...prev.items, optimisticItem] };
      });
      try {
        if (replacePath) {
          await api.songlibDownload({
            path: replacePath,
            replace: true,
            title: song.title,
            artist: song.artist,
            album: song.album,
            durationSeconds: song.duration,
          });
          toast(`Queued "${song.title}" for re-download`, "success");
        } else {
          await api.manualAdd({
            artist: song.artist,
            title: song.title,
            album: song.album,
            durationSeconds: song.duration,
            trackId: song.id,
          });
          toast(`Queued "${song.title}" for Soulseek download`, "success");
        }
        refreshQueue();
      } catch (e) {
        setQueue((prev) =>
          prev ? { ...prev, items: prev.items.filter((x) => x.id !== optimisticId) } : prev,
        );
        toast(e instanceof Error ? e.message : "Queue failed", "error");
      }
    },
    [refreshQueue, toast],
  );

  const orderedQueueItems = useMemo(
    () => [...(queue?.items ?? [])].reverse(),
    [queue],
  );

  const visibleRecents = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return recents.slice(0, 3);
    return recents.filter((r) => r.toLowerCase().includes(q)).slice(0, 3);
  }, [recents, query]);

  const visibleSuggestions = useMemo(() => {
    const recentSet = new Set(visibleRecents.map((r) => r.toLowerCase()));
    return suggestions.filter((s) => !recentSet.has(s.toLowerCase()));
  }, [suggestions, visibleRecents]);

  const removeRecent = useCallback((target: string) => {
    setRecents((prev) => {
      const next = prev.filter((x) => x.toLowerCase() !== target.toLowerCase());
      saveRecents(next);
      return next;
    });
  }, []);

  const showDropdown =
    suggestOpen && (visibleRecents.length > 0 || visibleSuggestions.length > 0);
  const activeItems = useMemo(
    () =>
      (queue?.items ?? []).filter(
        (i) => i.status !== "succeeded" && i.status !== "failed",
      ),
    [queue],
  );
  const finishedCount = (queue?.items ?? []).length - activeItems.length;

  return (
    <Page wide>
      <div className="grid gap-5 lg:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)]">
        {/* ------------------------------ Search column ------------------------------ */}
        <Card overflowVisible>
          <CardHeader
            title="Find Music"
            description="Search your library and cloud catalog; download any track for offline lossless playback."
          />
          <CardBody>
            <div
              ref={searchContainerRef}
              onBlur={(e) => {
                const next = e.relatedTarget as Node | null;
                if (!next || !searchContainerRef.current?.contains(next)) {
                  setSearchFocused(false);
                  setSuggestOpen(false);
                }
              }}
              className="relative"
            >
              <div className="flex items-center gap-2.5">
                <div
                  data-searching={searching ? "true" : undefined}
                  className="search-capsule flex h-10 min-w-0 flex-1 items-center gap-2.5 rounded-full px-3.5"
                  style={{
                    background: searchFocused ? "var(--bg-surface)" : "var(--fill-3)",
                  }}
                >
                  <Search
                    size={16}
                    strokeWidth={2}
                    className="shrink-0"
                    style={{ color: searchFocused ? "var(--label)" : "var(--label-2)" }}
                  />
                  <input
                    ref={searchInputRef}
                    value={query}
                    onChange={(e) => {
                      const val = e.target.value;
                      setQuery(val);
                      setSuggestOpen(true);
                      if (!val.trim()) {
                        setCommitted("");
                        setSearchError(null);
                      }
                    }}
                    onFocus={() => {
                      setSearchFocused(true);
                      setSuggestOpen(true);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") {
                        runSearch(query);
                        searchInputRef.current?.blur();
                      }
                      if (e.key === "Escape") {
                        setSuggestOpen(false);
                        searchInputRef.current?.blur();
                      }
                    }}
                    placeholder="Search songs, artists, albums..."
                    className="min-w-0 flex-1 bg-transparent text-[14px] outline-none [box-shadow:none] focus-visible:[box-shadow:none] placeholder:text-[color:var(--label-2)]"
                    style={{ color: "var(--label)" }}
                  />
                  {searching && (
                    <Loader2 size={14} strokeWidth={2} className="shrink-0 animate-spin" style={{ color: "var(--label-2)" }} />
                  )}
                  {query && (
                    <button
                      type="button"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        setQuery("");
                        setCommitted("");
                        setSearchError(null);
                        setSuggestOpen(false);
                        searchInputRef.current?.focus();
                      }}
                      aria-label="Clear search text"
                      className="grid h-[18px] w-[18px] shrink-0 place-items-center rounded-full transition-opacity hover:opacity-85"
                      style={{ background: "var(--label-3)", color: "var(--bg-canvas)" }}
                    >
                      <X size={11} strokeWidth={2.5} />
                    </button>
                  )}
                </div>

                <AnimatePresence initial={false}>
                  {(searchFocused || query.length > 0) && (
                    <motion.button
                      key="dismiss-search"
                      type="button"
                      initial={{ opacity: 0, scale: 0.4, x: -22, width: 0, marginLeft: -10 }}
                      animate={{ opacity: 1, scale: 1, x: 0, width: 40, marginLeft: 0 }}
                      exit={{ opacity: 0, scale: 0.4, x: -22, width: 0, marginLeft: -10 }}
                      transition={{ duration: 0.42, ease: [0.22, 1, 0.36, 1] }}
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => {
                        setQuery("");
                        setCommitted("");
                        setSearchError(null);
                        setSuggestOpen(false);
                        setSearchFocused(false);
                        searchInputRef.current?.blur();
                      }}
                      aria-label="Dismiss search"
                      className="grid h-10 shrink-0 place-items-center overflow-hidden rounded-full transition-opacity hover:opacity-85 active:scale-95"
                      style={{
                        background: "var(--bg-surface)",
                        border: "1px solid var(--border)",
                        color: "var(--label)",
                      }}
                    >
                      <motion.span
                        initial={{ opacity: 0, rotate: -45, scale: 0.6 }}
                        animate={{ opacity: 1, rotate: 0, scale: 1 }}
                        exit={{ opacity: 0, rotate: 45, scale: 0.6 }}
                        transition={{ duration: 0.36, ease: [0.22, 1, 0.36, 1] }}
                        className="flex items-center justify-center"
                      >
                        <X size={16} strokeWidth={2} />
                      </motion.span>
                    </motion.button>
                  )}
                </AnimatePresence>
              </div>

              {showDropdown && (
                <div
                  className="anim-pop absolute inset-x-0 top-full z-40 mt-2 max-h-72 overflow-auto rounded-[12px] py-1"
                  style={{
                    background: "var(--bg-surface)",
                    boxShadow:
                      "0 0 0 1px color-mix(in srgb, var(--border) 60%, transparent), var(--shadow-1)",
                  }}
                >
                  {visibleRecents.map((r) => (
                    <div
                      key={`recent-${r}`}
                      className="flex w-full items-center gap-2 px-3 py-2 text-[14px] transition-colors hover:bg-[color:var(--fill-2)]"
                    >
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          runSearch(r);
                          searchInputRef.current?.blur();
                        }}
                        className="flex min-w-0 flex-1 items-center gap-3 text-left"
                        style={{ color: "var(--label)" }}
                      >
                        <Clock size={14} strokeWidth={1.8} className="shrink-0" style={{ color: "var(--label-2)" }} />
                        <span className="truncate">{r}</span>
                      </button>
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          removeRecent(r);
                        }}
                        aria-label={`Remove "${r}" from recent searches`}
                        className="grid h-6 w-6 shrink-0 place-items-center rounded-md hover:bg-[color:var(--fill-3)]"
                        style={{ color: "var(--label-2)" }}
                      >
                        <X size={13} strokeWidth={1.9} />
                      </button>
                    </div>
                  ))}
                  {visibleSuggestions.map((s) => (
                    <div
                      key={s}
                      className="flex w-full items-center gap-2 px-3 py-2 text-[14px] transition-colors hover:bg-[color:var(--fill-2)]"
                    >
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          runSearch(s);
                        }}
                        className="flex min-w-0 flex-1 items-center gap-3 text-left"
                        style={{ color: "var(--label)" }}
                      >
                        <Search size={14} strokeWidth={1.8} className="shrink-0" style={{ color: "var(--label-2)" }} />
                        <span className="truncate">{s}</span>
                      </button>
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          setQuery(s);
                          searchInputRef.current?.focus();
                        }}
                        aria-label={`Fill "${s}"`}
                        className="grid h-6 w-6 shrink-0 place-items-center rounded-md hover:bg-[color:var(--fill-3)]"
                        style={{ color: "var(--label-2)" }}
                      >
                        <ArrowUpLeft size={14} strokeWidth={1.8} />
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="mt-4">
              {searching && (
                <div className="flex flex-col gap-3">
                  {[0, 1, 2, 3].map((i) => (
                    <SkeletonLine key={i} width={`${88 - i * 9}%`} height={14} />
                  ))}
                </div>
              )}

              {!searching && searchError && (
                <EmptyState
                  title="Search unavailable"
                  hint={searchError}
                />
              )}

              {!searching && !searchError && results && results.length === 0 && (
                <EmptyState
                  title="No matches"
                  hint="Try a different query, or paste a YouTube link to resolve it directly."
                />
              )}

              {!searching && !searchError && results && results.length > 0 && (
                <div className="flex flex-col">
                  {results.map((song, i) => {
                    const queueItem = queueByKey.get(queueKeyFor(song));
                    const qStatus = queueItem?.status;
                    const isBusy =
                      qStatus === "pending" ||
                      qStatus === "searching" ||
                      qStatus === "downloading" ||
                      qStatus === "paused";
                    const libKey = libraryKeyFor(song.artist, song.title);
                    const libPath = libraryMap.get(libKey);
                    const inLibrary =
                      !deletedKeys.has(libKey) &&
                      (libraryLoaded ? Boolean(libPath) : !song.id.startsWith("ext_") || Boolean(libPath));
                    const isDeleting = Boolean(libPath && deletingPath === libPath);
                    const confirmingDelete = Boolean(libPath && confirmDeletePath === libPath);
                    const isDetaching = flying?.song.id === song.id;
                    return (
                      <div
                        key={`${song.id}-${i}`}
                        data-track-row
                        className="flex items-center gap-3 py-2.5 transition-opacity duration-150"
                        style={{
                          ...(i > 0 ? { borderTop: "1px solid var(--separator)" } : undefined),
                          opacity: isDetaching ? 0.25 : 1,
                        }}
                      >
                        <TrackArtwork coverArt={song.coverArt} trackId={song.id} title={song.title} size={38} radius={7} />
                        <div className="min-w-0 flex-1">
                          <div className="truncate text-[13px] font-medium" style={{ color: "var(--label)" }}>
                            {song.title}
                          </div>
                          <div
                            className="t-footnote truncate"
                            style={{ color: "color-mix(in srgb, var(--label) 74%, transparent)" }}
                          >
                            {song.artist}
                            {song.album ? ` · ${song.album}` : ""} · {fmtDuration(song.duration)}
                          </div>
                        </div>
                        <SourceIcon trackId={song.id} inLibrary={inLibrary} />
                        {libPath && (
                          <button
                            type="button"
                            disabled={isDeleting}
                            onClick={() => {
                              if (confirmingDelete) {
                                deleteLibrarySong(song, libPath);
                              } else {
                                setConfirmDeletePath(libPath);
                              }
                            }}
                            title={confirmingDelete ? "Confirm delete" : "Delete"}
                            aria-label={confirmingDelete ? `Confirm delete ${song.title}` : `Delete ${song.title} from library`}
                            className="grid h-9 w-9 shrink-0 place-items-center rounded-full transition-colors hover:bg-[color:var(--fill-3)] active:scale-90 disabled:opacity-60"
                            style={{
                              color: confirmingDelete ? "var(--sys-red)" : "var(--label-2)",
                              background: confirmingDelete
                                ? "color-mix(in srgb, var(--sys-red) 14%, transparent)"
                                : undefined,
                            }}
                          >
                            {isDeleting ? (
                              <Loader2 size={16} strokeWidth={2} className="animate-spin" />
                            ) : (
                              <Trash2 size={17} strokeWidth={1.85} />
                            )}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={(e) => {
                            if (qStatus === "failed" && queueItem) {
                              api
                                .manualRetry(queueItem.id)
                                .then(() => refreshQueue())
                                .catch((err) =>
                                  toast(err instanceof Error ? err.message : "Retry failed", "error"),
                                );
                              return;
                            }
                            const row = e.currentTarget.closest("[data-track-row]") as HTMLElement | null;
                            downloadSong(song, row, libPath);
                          }}
                          disabled={isBusy}
                          title={
                            qStatus === "searching"
                              ? "Searching"
                              : qStatus === "downloading"
                                ? "Downloading"
                                : qStatus === "pending"
                                  ? "Queued"
                                  : qStatus === "paused"
                                    ? "Paused"
                                    : qStatus === "failed"
                                      ? "Retry"
                                      : inLibrary
                                        ? "Re-download"
                                        : "Download"
                          }
                          aria-label={
                            isBusy
                              ? `${song.title} ${qStatus}`
                              : qStatus === "failed"
                                ? `Retry ${song.title}`
                                : inLibrary
                                  ? `Re-download ${song.title}`
                                  : `Download ${song.title}`
                          }
                          className="grid h-9 w-9 shrink-0 place-items-center rounded-full transition-colors hover:bg-[color:var(--fill-3)] active:scale-90 disabled:opacity-90"
                          style={{
                            color:
                              qStatus === "searching"
                                ? "var(--sys-orange)"
                                : qStatus === "downloading"
                                  ? "var(--accent)"
                                  : qStatus === "failed"
                                    ? "var(--sys-red)"
                                    : isBusy
                                      ? "var(--label-2)"
                                      : "var(--label)",
                          }}
                        >
                          {qStatus === "downloading" &&
                          typeof queueItem?.progress === "number" &&
                          queueItem.progress > 0 ? (
                            <ProgressRing percent={queueItem.progress} size={19} stroke={2.4} />
                          ) : qStatus === "searching" || qStatus === "downloading" ? (
                            <Orb
                              state={qStatus === "searching" ? "searching" : "working"}
                              size={18}
                              label={qStatus === "searching" ? "Searching" : "Downloading"}
                            />
                          ) : qStatus === "pending" ? (
                            <Clock size={17} strokeWidth={2} />
                          ) : qStatus === "paused" ? (
                            <Pause size={17} strokeWidth={2} />
                          ) : qStatus === "failed" ? (
                            <AlertCircle size={18} strokeWidth={2} />
                          ) : inLibrary ? (
                            <RotateCw size={17} strokeWidth={1.9} />
                          ) : (
                            <ArrowDownCircle size={20} strokeWidth={1.75} />
                          )}
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}

              {!results && !searching && !searchError && (
                <EmptyState
                  title="Search for a song or artist"
                  hint="Type above to browse your library and cloud catalog."
                />
              )}
            </div>
          </CardBody>
        </Card>

        {/* ------------------------------ Queue column ------------------------------ */}
        <Card>
          <CardHeader
            title="Downloads"
            description="Lossless tracks queued for your library."
            action={
              <div className="flex items-center gap-1.5">
                {queue && queue.items.length > 0 && (
                  <button
                    onClick={() => {
                      api
                        .manualSetRunning(!queue.running)
                        .then(() => refreshQueue())
                        .catch(() => undefined);
                    }}
                    className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                    title={queue.running ? "Pause queue" : "Resume queue"}
                    aria-label={queue.running ? "Pause queue" : "Resume queue"}
                  >
                    {queue.running ? (
                      <Pause size={13} strokeWidth={1.8} />
                    ) : (
                      <Play size={13} strokeWidth={1.8} />
                    )}
                  </button>
                )}
                {finishedCount > 0 && (
                  <button
                    onClick={() => {
                      api
                        .manualClear()
                        .then(() => refreshQueue())
                        .catch((err) =>
                          toast(err instanceof Error ? err.message : "Clear failed", "error"),
                        );
                    }}
                    className="btn-ghost h-7 rounded-[7px] px-2 text-[12px] font-medium"
                    aria-label="Clear finished"
                  >
                    Clear
                  </button>
                )}
              </div>
            }
          />
          <CardBody>
            <div ref={downloadsListRef}>
            {queue && !queue.enabled && (
              <p
                className="t-footnote mb-3 rounded-[8px] px-2.5 py-2"
                style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
              >
                Downloads are disabled. Enable automatic downloads under Settings.
              </p>
            )}

            {queue && queue.enabled && !queue.running && (
              <p
                className="t-footnote mb-3 rounded-[8px] px-2.5 py-2"
                style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
              >
                Queue is paused. Click Play above to resume downloading.
              </p>
            )}

            {!queue && (
              <EmptyState title="Queue unavailable" hint="Gateway offline or queue not loaded." />
            )}

            {queue && queue.items.length === 0 && (
              <EmptyState
                title="Nothing queued"
                hint="Hit Download on any search result to queue a Soulseek acquisition."
              />
            )}

            {queue && (
              <AnimatePresence initial={false}>
                {orderedQueueItems.map((item, i) => {
                  const meta = STATUS_META[item.status] ?? STATUS_META.pending;
                  const open = expanded === item.id;
                  return (
                    <motion.div
                      key={item.id}
                      layout="position"
                      initial={{ opacity: 0, y: -10 }}
                      animate={{ opacity: 1, y: 0 }}
                      exit={{ opacity: 0, height: 0 }}
                      transition={{ duration: 0.38, ease: [0.22, 1, 0.36, 1] }}
                      style={i > 0 ? { borderTop: "1px solid var(--separator)" } : undefined}
                    >
                    <div
                      className="flex cursor-pointer items-center gap-2.5 py-2.5"
                      onClick={(e) => {
                        if ((e.target as HTMLElement).closest("button")) return;
                        setExpanded(open ? null : item.id);
                      }}
                    >
                      <span
                        className="h-2 w-2 shrink-0 rounded-full"
                        style={{ background: meta.color }}
                      />
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[13px] font-medium" style={{ color: "var(--label)" }}>
                          {item.title}
                        </div>
                        <div
                          className="t-footnote truncate"
                          style={{ color: "color-mix(in srgb, var(--label) 70%, transparent)" }}
                        >
                          {item.artist || "Unknown artist"}
                        </div>
                      </div>
                      {(item.status === "pending" ||
                        item.status === "searching" ||
                        item.status === "downloading") && (
                        <button
                          onClick={() => {
                            api
                              .manualPause(item.id)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "Pause failed", "error"),
                              );
                          }}
                          className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                          title="Pause"
                          aria-label={`Pause ${item.title}`}
                        >
                          <Pause size={13} strokeWidth={1.8} />
                        </button>
                      )}
                      {item.status === "paused" && (
                        <button
                          onClick={() => {
                            api
                              .manualResume(item.id)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "Resume failed", "error"),
                              );
                          }}
                          className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                          title="Resume"
                          aria-label={`Resume ${item.title}`}
                        >
                          <Play size={13} strokeWidth={1.8} />
                        </button>
                      )}
                      {item.status === "failed" && (
                        <>
                          <button
                            onClick={() => setExpanded(item.id)}
                            className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                            style={{ color: "var(--accent)" }}
                            title="Try YouTube"
                            aria-label={`Search YouTube for ${item.title}`}
                          >
                            <Youtube size={14} strokeWidth={1.9} />
                          </button>
                          <button
                            onClick={() => {
                              api
                                .manualRetry(item.id)
                                .then(() => refreshQueue())
                                .catch((err) =>
                                  toast(err instanceof Error ? err.message : "Retry failed", "error"),
                                );
                            }}
                            className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                            title="Retry"
                            aria-label={`Retry ${item.title}`}
                          >
                            <RotateCcw size={13} strokeWidth={1.8} />
                          </button>
                        </>
                      )}
                      {item.status === "succeeded" || item.status === "failed" ? (
                        <button
                          onClick={() => {
                            api
                              .manualRemove(item.id)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "Dismiss failed", "error"),
                              );
                          }}
                          className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                          title="Dismiss"
                          aria-label={`Dismiss ${item.title}`}
                        >
                          <X size={13} strokeWidth={1.9} />
                        </button>
                      ) : (
                        <button
                          onClick={() => {
                            api
                              .manualRemove(item.id)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "Cancel failed", "error"),
                              );
                          }}
                          className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px] hover:text-[color:var(--sys-red)]"
                          title="Cancel"
                          aria-label={`Cancel ${item.title}`}
                        >
                          <XCircle size={13} strokeWidth={1.8} />
                        </button>
                      )}
                      <button
                        onClick={() => setExpanded(open ? null : item.id)}
                        className="btn-ghost grid h-7 w-7 place-items-center rounded-[7px]"
                        title={open ? "Hide log" : "Show log"}
                        aria-label={open ? "Hide log" : "Show log"}
                      >
                        {open ? (
                          <ChevronDown size={13} strokeWidth={1.8} />
                        ) : (
                          <ChevronRight size={13} strokeWidth={1.8} />
                        )}
                      </button>
                    </div>
                    <AnimatePresence initial={false}>
                      {open && (
                        <PipelineStepper
                          item={item}
                          onSelectPeer={(idx) => {
                            api
                              .manualSelectPeer(item.id, idx)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "Peer switch failed", "error"),
                              );
                          }}
                          onTryYouTube={(videoId) => {
                            api
                              .manualYouTubeFallback(item.id, videoId)
                              .then(() => refreshQueue())
                              .catch((err) =>
                                toast(err instanceof Error ? err.message : "YouTube fallback failed", "error"),
                              );
                          }}
                          onClearLogs={() => {
                            api
                              .manualClearLogs(item.id)
                              .then(() => refreshQueue())
                              .catch(() => undefined);
                          }}
                        />
                      )}
                    </AnimatePresence>
                    </motion.div>
                  );
                })}
              </AnimatePresence>
            )}
            </div>
          </CardBody>
        </Card>
      </div>
      {typeof document !== "undefined" &&
        createPortal(
          <AnimatePresence>
            {flying && (
              <motion.div
                key={flying.id}
                initial={{
                  x: flying.fromLeft,
                  y: flying.fromTop,
                  width: flying.fromWidth,
                  scale: 1.01,
                  opacity: 1,
                }}
                animate={{
                  x: [flying.fromLeft, flying.toLeft, flying.toLeft],
                  y: [flying.fromTop, flying.fromTop, flying.toTop],
                  width: [flying.fromWidth, flying.toWidth, flying.toWidth],
                  scale: [1.01, 1.01, 1],
                  opacity: 1,
                }}
                transition={{
                  duration: 0.58,
                  times: [0, 0.55, 1],
                  ease: [0.22, 1, 0.36, 1],
                }}
                onAnimationComplete={() => setFlying(null)}
                className="pointer-events-none fixed left-0 top-0 z-50 flex items-center gap-3 rounded-[10px] px-3 py-2.5"
                style={{
                  background: "var(--bg-surface)",
                  border: "1px solid color-mix(in srgb, var(--border) 80%, transparent)",
                  boxShadow: "var(--shadow-1)",
                }}
              >
                <TrackArtwork
                  coverArt={flying.song.coverArt}
                  trackId={flying.song.id}
                  title={flying.song.title}
                  size={34}
                  radius={7}
                />
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[13px] font-medium" style={{ color: "var(--label)" }}>
                    {flying.song.title}
                  </div>
                  <div className="t-footnote truncate" style={{ color: "var(--label-2)" }}>
                    {flying.song.artist} · Queued
                  </div>
                </div>
              </motion.div>
            )}
          </AnimatePresence>,
          document.body,
        )}
    </Page>
  );
}