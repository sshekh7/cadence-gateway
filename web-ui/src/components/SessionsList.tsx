import { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Music2 } from "lucide-react";
import { api, type ListeningSession } from "../api/client";
import { formatEpoch, formatDuration } from "../lib/format";
import { EmptyState, SkeletonLine } from "./ui";

export function SessionsList({ user = "admin" }: { user?: string }) {
  const [sessions, setSessions] = useState<ListeningSession[]>([]);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    api
      .sessions({ limit: 20, user })
      .then((d) => !cancelled && setSessions(d.sessions))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Failed to load"))
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, [user]);

  if (loading) {
    return (
      <div className="flex flex-col gap-3 px-6 py-4">
        {Array.from({ length: 5 }).map((_, i) => (
          <div key={i} className="flex flex-col gap-1.5">
            <SkeletonLine width={`${70 - (i % 3) * 8}%`} height={12} />
            <SkeletonLine width={`${38 + (i % 2) * 10}%`} height={10} />
          </div>
        ))}
      </div>
    );
  }
  if (error) {
    return (
      <div className="t-footnote px-6 py-4" style={{ color: "var(--sys-red)" }}>
        {error}
      </div>
    );
  }
  if (sessions.length === 0) {
    return (
      <EmptyState
        title="No listening sessions yet"
        hint="Sessions appear here once the gateway records playback events."
      />
    );
  }

  return (
    <div className="flex flex-col px-6 pb-2">
      {sessions.map((s, idx) => {
        const open = expanded === s.sessionId;
        return (
          <div key={s.sessionId}>
            <button
              onClick={() => setExpanded(open ? null : s.sessionId)}
              className="flex w-full items-center gap-3 py-3 text-left transition-colors hover:bg-[color:var(--fill-2)]"
              style={{ borderTop: idx ? "1px solid var(--border)" : "none" }}
              aria-expanded={open}
            >
              {open ? (
                <ChevronDown size={14} style={{ color: "var(--label-3)" }} />
              ) : (
                <ChevronRight size={14} style={{ color: "var(--label-3)" }} />
              )}
              <div className="min-w-0 flex-1">
                <div className="t-callout" style={{ color: "var(--label)" }}>
                  {formatEpoch(s.startedAt)} → {formatEpoch(s.endedAt)}
                </div>
                <div
                  className="t-footnote tnum mt-0.5 flex gap-3"
                  style={{ color: "var(--label-2)" }}
                >
                  <span>{s.trackCount} {s.trackCount === 1 ? "track" : "tracks"}</span>
                  <span>{s.completedCount} completed</span>
                  <span>{s.skipCount} skipped</span>
                </div>
              </div>
            </button>

            {open && (
              <div
                className="mb-1 rounded-[10px] px-4 py-2"
                style={{ background: "var(--fill-3)" }}
              >
                {s.events.map((ev) => {
                  const badge =
                    ev.event_type === "play_complete"
                      ? { label: "Completed", color: "var(--sys-green)" }
                      : ev.event_type === "skip_early"
                        ? {
                            label: `Skipped${ev.elapsed_sec != null ? ` (${ev.elapsed_sec.toFixed(1)}s)` : ""}`,
                            color: "var(--sys-orange)",
                          }
                        : ev.event_type === "star"
                          ? { label: "Starred", color: "var(--accent)" }
                          : { label: "Started", color: "var(--label-3)" };
                  return (
                    <div
                      key={ev.id}
                      className="flex items-center gap-2 py-1 text-[11px]"
                    >
                      <Music2 size={11} style={{ color: "var(--label-3)" }} />
                      <span className="tnum w-16 shrink-0" style={{ color: "var(--label-3)" }}>
                        {formatEpoch(ev.ts).split(",")[1] ?? formatEpoch(ev.ts)}
                      </span>
                      <span className="truncate" style={{ color: "var(--label)" }}>
                        {ev.title_norm || ev.track_id}
                        {ev.artist_norm ? (
                          <span style={{ color: "var(--label-2)" }}> · {ev.artist_norm}</span>
                        ) : null}
                      </span>
                      <span
                        className="ml-auto shrink-0"
                        style={{ color: badge.color }}
                      >
                        {badge.label}
                      </span>
                      {ev.elapsed_sec != null && ev.event_type !== "skip_early" && (
                        <span className="tnum shrink-0" style={{ color: "var(--label-3)" }}>
                          {formatDuration(ev.elapsed_sec)}
                        </span>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}