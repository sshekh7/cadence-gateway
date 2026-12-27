import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowDownCircle, CheckCircle2, ChevronDown, Circle, Pause, Play, Smartphone, X } from "lucide-react";
import { api, type ConnectedClient, type HistoryEvent } from "../api/client";
import HoverInsightAreaChart, { type ChartDatum } from "../components/ui/hover-insight-area-chart";
import { CountUpStats, type Stat } from "../components/ui/count-up-stats";
import { useCachedQuery } from "../api/store";
import { useToast } from "../components/AppShell";
import { StreamDiagnostics } from "../components/StreamDiagnostics";
import { LiveConsole } from "../components/LiveConsole";
import { AccountFilterPill } from "../components/AccountFilterPill";
import {
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ListSkeleton,
  Page,
  SkeletonLine,
  TextLink,
  TrackArtwork,
} from "../components/ui";
import { useHashRoute } from "../hooks/useHashRoute";
import { affinityLabel } from "../lib/format";

function StatCard({
  label,
  value,
  sub,
  tone,
  right,
  loading = false,
}: {
  label: string;
  value: string;
  sub?: string;
  tone?: string;
  right?: React.ReactNode;
  loading?: boolean;
}) {
  return (
    <Card>
      <CardBody className="pt-5">
        <div className="flex items-center justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="t-footnote" style={{ color: "var(--label-2)" }}>
              {label}
            </div>
            {loading ? (
              <div className="mt-2 flex flex-col gap-2">
                <SkeletonLine width="72px" height={26} />
                <SkeletonLine width="110px" height={10} />
              </div>
            ) : (
              <>
                <div className="t-title1 tnum mt-1.5" style={{ color: tone ?? "var(--label)" }}>
                  {value}
                </div>
                {sub && (
                  <div className="t-caption tnum mt-1.5 truncate" style={{ color: "var(--label-3)" }}>
                    {sub}
                  </div>
                )}
              </>
            )}
          </div>
          {!loading && right}
        </div>
      </CardBody>
    </Card>
  );
}

/* Aggregate history events into a 90-day daily series for the area chart. */
function buildActivityData(events: HistoryEvent[]): ChartDatum[] {
  const byDay = new Map<string, { plays: number; skips: number }>();
  for (const e of events) {
    const d = new Date(e.ts * 1000);
    const key = `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
    const rec = byDay.get(key) ?? { plays: 0, skips: 0 };
    if (e.event_type === "play_start" || e.event_type === "play_complete") rec.plays += 1;
    else if (e.event_type === "skip_early") rec.skips += 1;
    byDay.set(key, rec);
  }
  const out: ChartDatum[] = [];
  const today = new Date();
  for (let i = 89; i >= 0; i--) {
    const d = new Date(today.getFullYear(), today.getMonth(), today.getDate() - i);
    const rec = byDay.get(`${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`) ?? { plays: 0, skips: 0 };
    out.push({
      label: d.toLocaleDateString("en-US", { month: "short", day: "numeric" }),
      values: { plays: rec.plays, skips: rec.skips },
    });
  }
  return out;
}

function formatRelativeTime(tsMs: number): string {
  const sec = Math.max(0, Math.floor((Date.now() - tsMs) / 1000));
  if (sec < 45) return "Just now";
  const min = Math.floor(sec / 60);
  if (min < 60) return `${min}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  return `${Math.floor(hr / 24)}d ago`;
}

/* Quiet status line item: a small tone dot + muted text. Replaces the
   colored pill badges so service state reads as calm meta, not chips. */
function QuietStatus({ tone, label }: { tone: "ok" | "warn" | "off"; label: string }) {
  const color =
    tone === "ok" ? "var(--sys-green)" : tone === "warn" ? "var(--sys-orange)" : "var(--label-3)";
  return (
    <span className="t-footnote inline-flex items-center gap-1.5">
      <span className="h-1.5 w-1.5 shrink-0 rounded-full" style={{ background: color }} />
      <span className="tnum" style={{ color: "var(--label-2)" }}>
        {label}
      </span>
    </span>
  );
}

export function OverviewPage() {
  const { navigate } = useHashRoute();
  const toast = useToast();
  const [latencyHistory, setLatencyHistory] = useState<number[]>([]);
  const [selectedUser, setSelectedUser] = useState("admin");
  const [clients, setClients] = useState<ConnectedClient[] | null>(null);
  const [showDevTools, setShowDevTools] = useState<boolean>(() => {
    try {
      return localStorage.getItem("cadence_show_dev_tools") === "1";
    } catch {
      return false;
    }
  });
  const [guideDismissed, setGuideDismissed] = useState<boolean>(() => {
    try {
      return localStorage.getItem("cadence_onboarding_dismissed") === "1";
    } catch {
      return false;
    }
  });
  const lastSampleTs = useRef(0);

  const { data: status } = useCachedQuery(
    "cadence:status",
    async () => {
      const t0 = performance.now();
      const res = await api.cadenceStatus();
      const ms = Math.max(1, Math.round(performance.now() - t0));
      if (Date.now() - lastSampleTs.current > 1000) {
        lastSampleTs.current = Date.now();
        setLatencyHistory((prev) => [...prev.slice(-11), ms]);
      }
      return res;
    },
    { pollMs: 15_000 },
  );

  const { data: overview } = useCachedQuery(
    `taste:overview:${selectedUser}`,
    () => api.tasteOverview(selectedUser),
    { pollMs: 20_000 },
  );
  const { data: cache } = useCachedQuery("cache:stats", () => api.cacheStats(), {
    pollMs: 20_000,
  });
  const { data: pairing } = useCachedQuery("pairing:info", () => api.pairing());
  const { data: historyRes } = useCachedQuery(
    "overview:activity",
    () => api.history({ limit: 2000 }),
    { pollMs: 60_000 },
  );
  const activityData = useMemo(() => buildActivityData(historyRes?.events ?? []), [historyRes]);
  const activityTotal = useMemo(
    () => activityData.reduce((a, d) => a + d.values.plays + d.values.skips, 0),
    [activityData],
  );

  const refreshClients = useCallback(() => {
    api
      .clients()
      .then((res) => setClients(res.clients ?? []))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refreshClients();
    const id = setInterval(refreshClients, 5000);
    return () => clearInterval(id);
  }, [refreshClients]);

  useEffect(() => {
    if (status && latencyHistory.length === 0) {
      setLatencyHistory([12, 14]);
    }
  }, [status, latencyHistory.length]);

  const gatewayMs = latencyHistory[latencyHistory.length - 1];
  const navOk = status?.navidromeReachable === true;
  const slsk = status?.soulseek as { enabled?: boolean } | undefined;
  const hasTaste = (status?.taste.events ?? 0) > 0;
  const setupComplete = navOk && hasTaste;

  const pairingDone = Boolean(pairing?.tailscale?.available || pairing?.subsonicUrls?.length);
  const setupSteps = [
    {
      done: navOk,
      title: "Local music library",
      desc: navOk ? "Connected and ready." : "Start or check your local library in Settings.",
      cta: "Open settings",
      onClick: () => navigate("settings"),
    },
    {
      done: hasTaste,
      title: "Import your music",
      desc: hasTaste ? "Your listening taste is active." : "Bring playlists from Spotify or YouTube Music.",
      cta: "Import music",
      onClick: () => navigate("connect"),
    },
    {
      done: pairingDone,
      title: "Connect iPhone or Mac",
      desc: "Scan the QR code inside the Cadence app.",
      cta: "View QR code",
      onClick: () => document.getElementById("pairing-anchor")?.scrollIntoView({ behavior: "smooth" }),
    },
  ];
  const setupDone = setupSteps.filter((s) => s.done).length;

  const toggleDevTools = () => {
    setShowDevTools((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("cadence_show_dev_tools", next ? "1" : "0");
      } catch {
        /* ignore */
      }
      return next;
    });
  };

  const dismissGuide = () => {
    setGuideDismissed(true);
    try {
      localStorage.setItem("cadence_onboarding_dismissed", "1");
    } catch {
      /* ignore */
    }
  };

  return (
    <Page wide>
      {!guideDismissed && !setupComplete && (
        <Card className="mb-5">
          <div className="flex items-center justify-between gap-3 px-5 pt-4">
            <div className="flex items-baseline gap-2.5">
              <span className="t-title3" style={{ color: "var(--label)" }}>
                Set up Cadence
              </span>
              <span className="t-caption tnum" style={{ color: "var(--label-3)" }}>
                {setupDone} of {setupSteps.length} complete
              </span>
            </div>
            <button
              onClick={dismissGuide}
              className="btn-ghost grid h-7 w-7 place-items-center rounded-full"
              title="Dismiss checklist"
              aria-label="Dismiss checklist"
            >
              <X size={14} />
            </button>
          </div>
          <CardBody className="pt-2">
            <div className="flex flex-col">
              {setupSteps.map((step, i) => (
                <div
                  key={step.title}
                  className="flex items-center gap-3 py-2.5"
                  style={i > 0 ? { borderTop: "1px solid var(--border)" } : undefined}
                >
                  {step.done ? (
                    <CheckCircle2 size={16} strokeWidth={1.8} className="shrink-0" style={{ color: "var(--sys-green)" }} />
                  ) : (
                    <Circle size={16} strokeWidth={1.8} className="shrink-0" style={{ color: "var(--label-3)" }} />
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="t-body truncate" style={{ color: step.done ? "var(--label-2)" : "var(--label)" }}>
                      {step.title}
                    </div>
                    <div className="t-footnote truncate" style={{ color: "var(--label-3)" }}>
                      {step.desc}
                    </div>
                  </div>
                  <TextLink onClick={step.onClick}>{step.cta}</TextLink>
                </div>
              ))}
            </div>
          </CardBody>
        </Card>
      )}

      {status === undefined ? (
        <div className="grid grid-cols-2 gap-4 xl:grid-cols-4">
          <StatCard label="Gateway latency" loading value="—" />
          <StatCard label="Audio cache" loading value="—" />
          <StatCard label="Listening events" loading value="—" />
          <StatCard label="Cached tracks" loading value="—" />
        </div>
      ) : (
        <CountUpStats
          stats={
            [
              { value: gatewayMs ?? 0, label: "Gateway latency", suffix: " ms" },
              {
                value: (cache?.audioCache.bytes ?? 0) / 1048576,
                label: "Audio cache",
                suffix: " MB",
                decimals: 1,
              },
              { value: status?.taste.events ?? 0, label: "Listening events" },
              { value: cache?.audioCache.files ?? 0, label: "Cached tracks" },
            ] satisfies Stat[]
          }
          duration={1200}
          className="max-w-none rounded-[14px]"
        />
      )}

      {status === undefined ? (
        <div className="mt-4">
          <SkeletonLine width="340px" height={14} />
        </div>
      ) : (
        <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-1.5">
          <QuietStatus tone="ok" label={`Gateway v${status.serverVersion}`} />
          <QuietStatus tone={navOk ? "ok" : "off"} label={navOk ? "Navidrome connected" : "Navidrome offline"} />
          {slsk && (
            <QuietStatus
              tone={slsk.enabled ? "ok" : "off"}
              label={slsk.enabled ? "Soulseek on" : "Soulseek off"}
            />
          )}
          {status.precache && (status.precache.running || status.precache.p0Queued > 0) && (
            <QuietStatus
              tone={status.precache.running ? "warn" : "off"}
              label={
                status.precache.running
                  ? `Pre-cache running · ${status.precache.activeWorkers} workers`
                  : `Pre-cache · ${status.precache.p0Queued} queued`
              }
            />
          )}
        </div>
      )}

      <div className="mt-5">
        {historyRes === undefined ? (
          <Card>
            <CardBody className="pt-5">
              <SkeletonLine width="180px" height={14} />
              <div className="mt-4">
                <SkeletonLine width="100%" height={220} />
              </div>
            </CardBody>
          </Card>
        ) : activityTotal === 0 ? (
          <Card>
            <CardBody>
              <EmptyState
                title="No listening activity yet"
                hint="Play something in Cadence — your daily plays and skips will chart here."
              />
            </CardBody>
          </Card>
        ) : (
          <HoverInsightAreaChart
            title="Listening Activity"
            description="Plays and early skips per day, last 90 days"
            data={activityData}
            series={[
              { key: "plays", label: "Plays", color: "var(--chart-2)" },
              { key: "skips", label: "Skips", color: "var(--chart-5)" },
            ]}
            ranges={[
              { label: "90 days", points: 90 },
              { label: "30 days", points: 30 },
              { label: "7 days", points: 7 },
            ]}
            formatValue={(v) => v.toLocaleString("en-US")}
            className="w-full max-w-none rounded-[14px]"
          />
        )}
      </div>

      <div className="mt-5">
        <Card>
          <CardHeader
            title="Clients"
            description="Devices connected to your gateway. Pause access, toggle downloads, or forget a device."
          />
          <CardBody>
            {!clients && <ListSkeleton rows={3} />}
            {clients && clients.length === 0 && (
              <EmptyState
                title="No clients connected yet"
                hint="Connect cadence-ios, Amperfy, or Feishin to :4533 to see and control devices here."
              />
            )}
            {clients && clients.length > 0 && (
              <div className="flex flex-col">
                {clients.map((c, i) => {
                  const recent = Date.now() - c.lastSeenAt < 5 * 60 * 1000;
                  const dotColor = c.blocked
                    ? "var(--sys-red)"
                    : recent
                      ? "var(--sys-green)"
                      : "var(--label-3)";
                  return (
                    <div
                      key={c.id}
                      className="flex items-center gap-3 py-2.5"
                      style={i > 0 ? { borderTop: "1px solid var(--separator)" } : undefined}
                    >
                      <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: dotColor }} />
                      <div
                        className="grid h-8 w-8 shrink-0 place-items-center rounded-[8px]"
                        style={{ background: "var(--fill-3)", color: "var(--label-2)" }}
                      >
                        <Smartphone size={15} strokeWidth={1.8} />
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <span className="truncate text-[13px] font-medium" style={{ color: "var(--label)" }}>
                            {c.clientName}
                          </span>
                          <span
                            className="t-caption shrink-0 rounded-full px-2 py-0.5"
                            style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
                          >
                            {c.user}
                          </span>
                          {c.blocked && (
                            <span
                              className="t-caption shrink-0 rounded-full px-2 py-0.5"
                              style={{
                                background: "color-mix(in srgb, var(--sys-red) 14%, transparent)",
                                color: "var(--sys-red)",
                              }}
                            >
                              Paused
                            </span>
                          )}
                        </div>
                        <div className="t-footnote truncate" style={{ color: "var(--label-2)" }}>
                          {c.ip} · {formatRelativeTime(c.lastSeenAt)}
                          {c.currentTrack
                            ? ` · ${c.currentTrack.title}${c.currentTrack.artist ? ` — ${c.currentTrack.artist}` : ""}`
                            : ""}
                        </div>
                      </div>
                      <button
                        type="button"
                        onClick={() => {
                          api
                            .setClientState(c.id, { allowDownloads: !c.allowDownloads })
                            .then(() => {
                              refreshClients();
                              toast(
                                c.allowDownloads
                                  ? `Disabled downloads for ${c.clientName}`
                                  : `Enabled downloads for ${c.clientName}`,
                                "success",
                              );
                            })
                            .catch((err) =>
                              toast(err instanceof Error ? err.message : "Update failed", "error"),
                            );
                        }}
                        className="btn-ghost grid h-8 w-8 shrink-0 place-items-center rounded-full"
                        style={{
                          color: c.allowDownloads ? "var(--label)" : "var(--label-3)",
                          opacity: c.allowDownloads ? 1 : 0.55,
                        }}
                        title={c.allowDownloads ? "Disable downloads" : "Enable downloads"}
                        aria-label={c.allowDownloads ? `Disable downloads for ${c.clientName}` : `Enable downloads for ${c.clientName}`}
                      >
                        <ArrowDownCircle size={16} strokeWidth={1.85} />
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          api
                            .setClientState(c.id, { blocked: !c.blocked })
                            .then(() => {
                              refreshClients();
                              toast(
                                c.blocked ? `Resumed ${c.clientName}` : `Paused ${c.clientName}`,
                                "success",
                              );
                            })
                            .catch((err) =>
                              toast(err instanceof Error ? err.message : "Update failed", "error"),
                            );
                        }}
                        className="btn-ghost grid h-8 w-8 shrink-0 place-items-center rounded-full"
                        style={{ color: c.blocked ? "var(--sys-green)" : "var(--label)" }}
                        title={c.blocked ? "Resume" : "Pause"}
                        aria-label={c.blocked ? `Resume ${c.clientName}` : `Pause ${c.clientName}`}
                      >
                        {c.blocked ? <Play size={14} strokeWidth={2} /> : <Pause size={14} strokeWidth={2} />}
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          api
                            .removeClient(c.id)
                            .then(() => refreshClients())
                            .catch((err) =>
                              toast(err instanceof Error ? err.message : "Remove failed", "error"),
                            );
                        }}
                        className="btn-ghost grid h-8 w-8 shrink-0 place-items-center rounded-full"
                        title="Forget"
                        aria-label={`Forget ${c.clientName}`}
                      >
                        <X size={14} strokeWidth={1.9} />
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </CardBody>
        </Card>
      </div>

      <div className="mt-5">
        <Card>
          <CardHeader
            title="Your Top Music"
            description="Songs and artists Cadence prioritizes for your mixes."
            action={
              <div className="flex items-center gap-2.5">
                <AccountFilterPill value={selectedUser} onChange={setSelectedUser} />
                <TextLink onClick={() => navigate("taste")}>See All</TextLink>
              </div>
            }
          />
          <CardBody>
            {!overview && <ListSkeleton rows={6} />}
            {overview && (
              <div className="grid grid-cols-1 gap-8 lg:grid-cols-2">
                <div className="min-w-0">
                  <div className="t-footnote mb-2" style={{ color: "var(--label-2)" }}>
                    Top Songs
                  </div>
                  {overview.topTracks.slice(0, 6).map((t, i) => (
                    <div
                      key={t.track_id}
                      className="flex min-h-[52px] items-center gap-3 py-1.5"
                      style={{ borderTop: i === 0 ? "none" : "1px solid var(--border)" }}
                    >
                      <TrackArtwork coverArt={t.cover_art} trackId={t.track_id} title={t.title} size={38} radius={7} />
                      <div className="min-w-0 flex-1">
                        <div className="t-body truncate font-medium" style={{ color: "var(--label)" }}>
                          {t.title || t.track_id}
                        </div>
                        <div className="t-footnote truncate" style={{ color: "var(--label-2)" }}>
                          {t.artist || "Unknown artist"}
                        </div>
                      </div>
                      <span
                        className="t-caption shrink-0 rounded-full px-2.5 py-0.5"
                        style={{
                          background: t.affinity_score >= 3 ? "var(--accent-soft)" : "var(--fill-2)",
                          color: t.affinity_score >= 3 ? "var(--accent)" : "var(--label-2)",
                        }}
                      >
                        {affinityLabel(t.affinity_score)}
                      </span>
                    </div>
                  ))}
                </div>
                <div className="min-w-0">
                  <div className="t-footnote mb-2" style={{ color: "var(--label-2)" }}>
                    Top Artists
                  </div>
                  {overview.topArtists.slice(0, 6).map((a, i) => {
                    const initial = (a.display_name || "?").trim().slice(0, 1).toUpperCase();
                    return (
                      <div
                        key={a.artist_norm}
                        className="flex min-h-[52px] items-center gap-3 py-1.5"
                        style={{ borderTop: i === 0 ? "none" : "1px solid var(--border)" }}
                      >
                        <div
                          className="t-callout grid h-[38px] w-[38px] shrink-0 place-items-center rounded-full font-semibold"
                          style={{
                            background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
                            border: "1px solid var(--border)",
                            color: "var(--label-2)",
                          }}
                        >
                          {initial}
                        </div>
                        <div className="min-w-0 flex-1">
                          <div className="t-body truncate font-medium" style={{ color: "var(--label)" }}>
                            {a.display_name}
                          </div>
                          <div className="t-footnote tnum truncate" style={{ color: "var(--label-2)" }}>
                            {a.play_count} {a.play_count === 1 ? "play" : "plays"}
                          </div>
                        </div>
                        <span
                          className="t-caption shrink-0 rounded-full px-2.5 py-0.5"
                          style={{
                            background: a.affinity_score >= 3 ? "var(--accent-soft)" : "var(--fill-2)",
                            color: a.affinity_score >= 3 ? "var(--accent)" : "var(--label-2)",
                          }}
                        >
                          {affinityLabel(a.affinity_score)}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </CardBody>
        </Card>
      </div>

      <div className="mt-6">
        <button
          onClick={toggleDevTools}
          className="t-footnote flex items-center gap-1.5 px-1 py-1 transition-opacity hover:opacity-80"
          style={{ color: "var(--label-2)" }}
          aria-expanded={showDevTools}
        >
          <ChevronDown
            size={14}
            className="transition-transform duration-150"
            style={{ transform: showDevTools ? "rotate(0deg)" : "rotate(-90deg)" }}
          />
          Developer Diagnostics &amp; Live Logs
        </button>

        {showDevTools && (
          <div className="mt-3 grid grid-cols-1 gap-5 xl:grid-cols-2">
            <StreamDiagnostics />
            <LiveConsole />
          </div>
        )}
      </div>
    </Page>
  );
}
