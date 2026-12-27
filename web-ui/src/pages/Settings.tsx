import { useCallback, useEffect, useState } from "react";
import {
  Check,
  ChevronDown,
  Database,
  FolderPlus,
  KeyRound,
  Loader2,
  Package,
  Play,
  Plus,
  RotateCcw,
  Save,
  Shield,
  Square,
  Star,
  Trash2,
  Users,
  Waves,
} from "lucide-react";
import {
  api,
  ApiError,
  type GatewayStatus,
  type LibraryStatus,
  type UserAccount,
} from "../api/client";
import { invalidateQuery } from "../api/store";
import { useToast } from "../components/AppShell";
import { GlassSelect, Page, SegmentedControl } from "../components/ui";
import ToggleSwitch from "../components/ui/toggle-switch-glass";
import { useTheme } from "../theme/ThemeProvider";

function shortToolVersion(raw: unknown): string {
  const s = String(raw ?? "?").trim();
  const cut = s.split(/Copyright|\(c\)|built with/i)[0] ?? s;
  const cleaned = cut.replace(/^(?:ffmpeg|ffprobe)\s+version\s+/i, "").trim();
  return cleaned.length > 28 ? `${cleaned.slice(0, 28)}…` : cleaned || "?";
}

/* ------------------------------- helpers ------------------------------- */

function errMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return String(err);
}

interface ConfigDraft {
  navidromeUrl: string;
  cacheMaxGb: number;
  primaryTiers: string[];
  metadataTtlDays: number;
  searchDebounceMs: number;
  soulseekDelaySeconds: number;
  starWhenSlskdDisabled: string;
  precache: {
    headBytes: number;
    maxAlbumTracks: number;
    ytWorkers: number;
    queueLookahead: number;
    longTrackMaxSeconds: number;
    longTrackMaxMb: number;
  };
  slskd: {
    enabled: boolean;
    url: string;
    username: string;
    password: string;
    downloadsDir: string;
    libraryDir: string;
    autoStart: boolean;
  };
}

import { SkeletonLine } from "../components/ui";

function Card({
  icon,
  title,
  subtitle,
  children,
  actions,
}: {
  icon: React.ReactNode;
  title: string;
  subtitle: string;
  children: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <section
      className="rounded-[14px] p-5"
      style={{ background: "var(--bg-surface)", boxShadow: "var(--shadow-0)" }}
    >
      <div className="mb-4 flex items-center gap-2.5">
        <span className="flex items-center" style={{ color: "var(--label-2)" }}>
          {icon}
        </span>
        <div className="flex-1">
          <h2 className="t-title3" style={{ color: "var(--label)" }}>
            {title}
          </h2>
          <p className="t-footnote" style={{ color: "var(--label-2)" }}>
            {subtitle}
          </p>
        </div>
        {actions}
      </div>
      {children}
    </section>
  );
}

function Field({
  label,
  children,
  hint,
}: {
  label: string;
  children: React.ReactNode;
  hint?: string;
}) {
  return (
    <label className="flex flex-col gap-1">
      <span className="t-footnote" style={{ color: "var(--label-2)" }}>
        {label}
      </span>
      {children}
      {hint && (
        <span className="t-caption" style={{ color: "var(--label-3)" }}>
          {hint}
        </span>
      )}
    </label>
  );
}

const inputStyle: React.CSSProperties = {
  background: "var(--fill-2)",
  border: "none",
  color: "var(--label)",
};

function TextInput({
  value,
  onChange,
  type = "text",
}: {
  value: string;
  onChange: (v: string) => void;
  type?: string;
}) {
  return (
    <input
      type={type}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      className="w-full min-w-0 rounded-[8px] px-2.5 py-1.5 text-[13px] outline-none"
      style={inputStyle}
    />
  );
}

function NumberInput({ value, onChange }: { value: number; onChange: (v: number) => void }) {
  return (
    <input
      type="number"
      value={Number.isFinite(value) ? value : 0}
      onChange={(e) => onChange(Number(e.target.value))}
      className="tnum w-full min-w-0 flex-1 rounded-[8px] px-2.5 py-1.5 text-[13px] outline-none"
      style={inputStyle}
    />
  );
}

function SaveButton({
  onClick,
  busy,
  disabled,
}: {
  onClick: () => void;
  busy?: boolean;
  disabled?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      disabled={busy || disabled}
      className="btn btn-primary"
    >
      {busy ? <Loader2 size={13} className="animate-spin" /> : <Save size={13} />} Save
    </button>
  );
}

function GhostButton({
  children,
  onClick,
  disabled,
  danger,
}: {
  children: React.ReactNode;
  onClick: () => void;
  disabled?: boolean;
  danger?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      className={danger ? "btn btn-danger" : "btn"}
    >
      {children}
    </button>
  );
}

function Pill({ ok, text }: { ok: boolean | null; text: string }) {
  return (
    <span
      className="t-caption flex items-center gap-1.5 rounded-full px-2 py-0.5"
      style={{
        background: "var(--fill-3)",
        color: ok == null ? "var(--label-3)" : ok ? "var(--sys-green)" : "var(--sys-red)",
      }}
    >
      <span
        className="inline-block h-1.5 w-1.5 rounded-full"
        style={{
          background:
            ok == null ? "var(--label-3)" : ok ? "var(--sys-green)" : "var(--sys-red)",
        }}
      />
      <span style={{ color: "var(--label-2)" }}>{text}</span>
    </span>
  );
}

/* --------------------------------- page -------------------------------- */

export function SettingsPage() {
  const toast = useToast();
  const { resolvedTheme } = useTheme();
  const [config, setConfig] = useState<ConfigDraft | null>(null);
  const [tiersText, setTiersText] = useState("");
  const [status, setStatus] = useState<GatewayStatus | null>(null);
  const [deps, setDeps] = useState<Record<string, Record<string, unknown>> | null>(null);
  const [slskd, setSlskd] = useState<Record<string, unknown> | null>(null);
  const [saving, setSaving] = useState<string | null>(null);
  const [navBusy, setNavBusy] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState<boolean>(() => {
    try {
      return localStorage.getItem("cadence_show_advanced_settings") === "1";
    } catch {
      return false;
    }
  });

  const loadAll = useCallback(async () => {
    try {
      const [cfg, st, dp, sk] = await Promise.all([
        api.getConfig(),
        api.cadenceStatus(),
        api.dependencies(),
        api.soulseekAddon(),
      ]);
      const c = cfg.config as unknown as ConfigDraft;
      setConfig(c);
      setTiersText((c.primaryTiers ?? []).join(", "));
      setStatus(st);
      setDeps(dp as unknown as Record<string, Record<string, unknown>>);
      setSlskd(sk);
    } catch (err) {
      toast(errMessage(err), "error");
    }
  }, [toast]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const patchConfig = async (section: string, patch: Record<string, unknown>) => {
    setSaving(section);
    try {
      const res = await api.saveConfig(patch);
      const c = res.config as unknown as ConfigDraft;
      setConfig(c);
      setTiersText((c.primaryTiers ?? []).join(", "));
      toast(`${section} saved`, "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setSaving(null);
    }
  };

  const saveStreaming = () => {
    if (!config) return;
    patchConfig("Streaming & tiers", {
      navidromeUrl: config.navidromeUrl,
      primaryTiers: tiersText
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean),
      metadataTtlDays: config.metadataTtlDays,
      searchDebounceMs: config.searchDebounceMs,
      soulseekDelaySeconds: config.soulseekDelaySeconds,
      starWhenSlskdDisabled: config.starWhenSlskdDisabled,
    });
  };

  const savePrecache = () => {
    if (!config) return;
    patchConfig("Cache engine", { cacheMaxGb: config.cacheMaxGb, precache: config.precache });
  };

  const saveSlskd = () => {
    if (!config) return;
    patchConfig("Soulseek add-on", { slskd: config.slskd });
  };

  const onNavidrome = async (action: "start" | "stop") => {
    setNavBusy(true);
    try {
      await api.controlNavidrome(action);
      toast(`Navidrome ${action} sent`, "info");
      await loadAll();
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setNavBusy(false);
    }
  };

  const onToggleSoulseek = async (enabled: boolean) => {
    try {
      await api.toggleSoulseek(enabled);
      toast(`Soulseek ${enabled ? "enabled" : "disabled"}`, "info");
      await loadAll();
    } catch (err) {
      toast(errMessage(err), "error");
    }
  };

  const onClearPrecache = async () => {
    try {
      await api.clearPrecache();
      toast("Precache queue cleared", "success");
      await loadAll();
    } catch (err) {
      toast(errMessage(err), "error");
    }
  };

  if (!config) {
    return (
      <Page wide>
        {Array.from({ length: 3 }).map((_, i) => (
          <div
            key={i}
            className="rounded-[14px] p-5"
            style={{ background: "var(--bg-surface)", boxShadow: "var(--shadow-0)" }}
          >
            <SkeletonLine width="180px" height={14} />
            <div className="mt-5 grid grid-cols-2 gap-4">
              {Array.from({ length: 4 }).map((_, j) => (
                <div key={j} className="flex flex-col gap-2">
                  <SkeletonLine width="55%" height={10} />
                  <SkeletonLine width="100%" height={30} />
                </div>
              ))}
            </div>
          </div>
        ))}
      </Page>
    );
  }

  const navOk = status?.navidromeReachable === true;
  const slskdEnabled = Boolean(slskd?.enabled);

  const ytdlp = deps?.ytdlp ?? {};
  const ffmpeg = deps?.ffmpeg ?? {};
  const ffprobe = deps?.ffprobe ?? {};

  return (
    <Page wide>
      <div className="flex flex-col gap-5">
      <div className="flex items-center justify-between">
        <span className="t-footnote" style={{ color: "var(--label-2)" }}>
          Point Cadence to your music folders and manage accounts.
        </span>
        <button
          onClick={() => {
            setShowAdvanced((prev) => {
              const next = !prev;
              try {
                localStorage.setItem("cadence_show_advanced_settings", next ? "1" : "0");
              } catch {
                /* ignore */
              }
              return next;
            });
          }}
          className="btn shrink-0"
          aria-expanded={showAdvanced}
        >
          <ChevronDown
            size={13}
            className="transition-transform duration-150"
            style={{ transform: showAdvanced ? "rotate(0deg)" : "rotate(-90deg)" }}
          />
          {showAdvanced ? "Hide advanced" : "Advanced settings"}
        </button>
      </div>

      <MusicFoldersCard />

      <AccountsCard />

      <Card
        icon={<Package size={16} />}
        title="Downloads & Sources"
        subtitle="One-click lossless Soulseek and YouTube downloads"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <Pill
              ok={slskd?.reachable === true}
              text={
                slskd?.reachable
                  ? "Soulseek ready"
                  : slskd?.installed
                    ? "Soulseek paused"
                    : "Soulseek not started"
              }
            />
            <Pill
              ok={Boolean(ytdlp.installed)}
              text={ytdlp.installed ? "YouTube ready" : "YouTube unavailable"}
            />
          </div>
          <div
            className="flex items-center gap-2.5"
            style={slskd == null ? { opacity: 0.5, pointerEvents: "none" } : undefined}
            title={slskd == null ? "Soulseek state unavailable" : undefined}
          >
            <span className="t-footnote" style={{ color: "var(--label-2)" }}>
              {slskdEnabled ? "Soulseek on" : "Soulseek paused"}
            </span>
            <ToggleSwitch
              isActive={slskdEnabled}
              onChange={(v) => onToggleSoulseek(v)}
              darkMode={resolvedTheme === "dark"}
              size="sm"
              colorTheme="success"
            />
          </div>
        </div>
      </Card>

      {showAdvanced && (
        <>
          <NativeLibraryCard />

          {/* ------------------------- Streaming & tiers ------------------------ */}
      <Card
        icon={<Waves size={16} />}
        title="Streaming & Tiers"
        subtitle="Navidrome endpoint, resolution tier order, and taste timing"
        actions={<SaveButton onClick={saveStreaming} busy={saving === "Streaming & tiers"} />}
      >
        <div className="grid gap-3 md:grid-cols-2">
          <Field label="Navidrome URL" hint="Subsonic/OpenSubsonic API endpoint">
            <TextInput value={config.navidromeUrl} onChange={(v) => setConfig({ ...config, navidromeUrl: v })} />
          </Field>
          <Field label="Primary tiers" hint="Comma-separated resolution order (e.g. local, qobuz, tidal)">
            <TextInput value={tiersText} onChange={setTiersText} />
          </Field>
          <Field label="Metadata TTL (days)">
            <NumberInput
              value={config.metadataTtlDays}
              onChange={(v) => setConfig({ ...config, metadataTtlDays: v })}
            />
          </Field>
          <Field label="Search debounce (ms)">
            <NumberInput
              value={config.searchDebounceMs}
              onChange={(v) => setConfig({ ...config, searchDebounceMs: v })}
            />
          </Field>
          <Field label="Soulseek fallback delay (seconds)">
            <NumberInput
              value={config.soulseekDelaySeconds}
              onChange={(v) => setConfig({ ...config, soulseekDelaySeconds: v })}
            />
          </Field>
          <Field label="When Soulseek is disabled">
            <GlassSelect
              ariaLabel="When Soulseek is disabled"
              className="w-full"
              value={config.starWhenSlskdDisabled}
              onChange={(v) => setConfig({ ...config, starWhenSlskdDisabled: v })}
              options={[
                { value: "virtual_only", label: "Stream only (no download)" },
                { value: "promote_cached", label: "Save cached tracks to library" },
              ]}
            />
          </Field>
        </div>
      </Card>

      {/* --------------------------- Precache & cache ----------------------- */}
      <Card
        icon={<Database size={16} />}
        title="Precache & Cache Engine"
        subtitle="Audio cache budget and precache scheduler limits"
        actions={
          <div className="flex items-center gap-2">
            <GhostButton onClick={onClearPrecache}>
              <span className="flex items-center gap-1.5">
                <RotateCcw size={13} /> Clear precache queue
              </span>
            </GhostButton>
            <SaveButton onClick={savePrecache} busy={saving === "Cache engine"} />
          </div>
        }
      >
        <div className="grid gap-3 md:grid-cols-3">
          <Field label="Audio cache budget (GB)">
            <NumberInput
              value={config.cacheMaxGb}
              onChange={(v) => setConfig({ ...config, cacheMaxGb: v })}
            />
          </Field>
          <Field label="Precache head bytes">
            <NumberInput
              value={config.precache.headBytes}
              onChange={(v) =>
                setConfig({ ...config, precache: { ...config.precache, headBytes: v } })
              }
            />
          </Field>
          <Field label="Max album tracks">
            <NumberInput
              value={config.precache.maxAlbumTracks}
              onChange={(v) =>
                setConfig({ ...config, precache: { ...config.precache, maxAlbumTracks: v } })
              }
            />
          </Field>
          <Field label="YouTube workers">
            <NumberInput
              value={config.precache.ytWorkers}
              onChange={(v) =>
                setConfig({ ...config, precache: { ...config.precache, ytWorkers: v } })
              }
            />
          </Field>
          <Field label="Queue lookahead">
            <NumberInput
              value={config.precache.queueLookahead}
              onChange={(v) =>
                setConfig({ ...config, precache: { ...config.precache, queueLookahead: v } })
              }
            />
          </Field>
          <Field label="Long-track max (seconds / MB)">
            <div className="flex gap-2">
              <NumberInput
                value={config.precache.longTrackMaxSeconds}
                onChange={(v) =>
                  setConfig({ ...config, precache: { ...config.precache, longTrackMaxSeconds: v } })
                }
              />
              <NumberInput
                value={config.precache.longTrackMaxMb}
                onChange={(v) =>
                  setConfig({ ...config, precache: { ...config.precache, longTrackMaxMb: v } })
                }
              />
            </div>
          </Field>
        </div>
      </Card>
        </>
      )}

      {showAdvanced && (
      <>
      {/* --------------------- Navidrome & Soulseek (Pro) ------------------- */}
      <Card
        icon={<Package size={16} />}
        title="Navidrome & Soulseek Connection"
        subtitle="Upstream Navidrome process and slskd credentials"
        actions={<SaveButton onClick={saveSlskd} busy={saving === "Soulseek add-on"} />}
      >
        <div className="flex flex-wrap items-center gap-2">
          <Pill ok={navOk} text={navOk ? "Local Library connected" : "Local Library offline"} />
          {navOk ? (
            <GhostButton onClick={() => onNavidrome("stop")} disabled={navBusy} danger>
              <span className="flex items-center gap-1.5">
                <Square size={13} /> Stop
              </span>
            </GhostButton>
          ) : (
            <GhostButton onClick={() => onNavidrome("start")} disabled={navBusy}>
              <span className="flex items-center gap-1.5">
                <Play size={13} /> Start
              </span>
            </GhostButton>
          )}
          <span className="mx-2 h-4 w-px" style={{ background: "var(--border)" }} />
          <Pill
            ok={slskd?.reachable === true}
            text={
              slskd?.reachable
                ? "Auto-downloads ready"
                : slskd?.installed
                  ? "Downloader installed, paused"
                  : "Downloader not installed"
            }
          />
          <div
            className="flex items-center gap-2.5"
            style={slskd == null ? { opacity: 0.5, pointerEvents: "none" } : undefined}
            title={slskd == null ? "Soulseek state unavailable" : undefined}
          >
            <span className="t-footnote" style={{ color: "var(--label-2)" }}>
              {slskdEnabled ? "Auto-downloads on" : "Auto-downloads off"}
            </span>
            <ToggleSwitch
              isActive={slskdEnabled}
              onChange={(v) => onToggleSoulseek(v)}
              darkMode={resolvedTheme === "dark"}
              size="sm"
              colorTheme="success"
            />
          </div>
        </div>

            <div className="mt-4 grid gap-3 md:grid-cols-3">
              <Field label="slskd URL">
                <TextInput
                  value={config.slskd.url}
                  onChange={(v) => setConfig({ ...config, slskd: { ...config.slskd, url: v } })}
                />
              </Field>
              <Field label="slskd username">
                <TextInput
                  value={config.slskd.username}
                  onChange={(v) => setConfig({ ...config, slskd: { ...config.slskd, username: v } })}
                />
              </Field>
              <Field label="slskd password">
                <TextInput
                  type="password"
                  value={config.slskd.password}
                  onChange={(v) => setConfig({ ...config, slskd: { ...config.slskd, password: v } })}
                />
              </Field>
              <Field label="Downloads directory">
                <TextInput
                  value={config.slskd.downloadsDir}
                  onChange={(v) =>
                    setConfig({ ...config, slskd: { ...config.slskd, downloadsDir: v } })
                  }
                />
              </Field>
              <Field label="Library directory">
                <TextInput
                  value={config.slskd.libraryDir}
                  onChange={(v) =>
                    setConfig({ ...config, slskd: { ...config.slskd, libraryDir: v } })
                  }
                />
              </Field>
              <Field label="Soulseek username (optional)">
                <TextInput
                  value={String((slskd?.soulseekUsername as string) ?? "")}
                  onChange={() => undefined}
                />
              </Field>
            </div>

            <div className="mt-3 flex items-center justify-end">
              <SaveButton onClick={saveSlskd} busy={saving === "Soulseek add-on"} />
            </div>

            <div className="mt-4 rounded-[10px] p-3" style={{ background: "var(--fill-2)" }}>
              <div className="t-callout mb-2" style={{ color: "var(--label)" }}>
                Media tooling
              </div>
              <div className="flex flex-wrap gap-2">
                <Pill
                  ok={typeof ytdlp.version === "string" && ytdlp.version !== "unknown"}
                  text={`yt-dlp ${String(ytdlp.version ?? "?")}`}
                />
                <Pill ok={Boolean((ffmpeg as Record<string, unknown>).found ?? (ffmpeg as Record<string, unknown>).version)} text={`ffmpeg ${shortToolVersion((ffmpeg as Record<string, unknown>).version)}`} />
                <Pill ok={Boolean((ffprobe as Record<string, unknown>).found ?? (ffprobe as Record<string, unknown>).version)} text={`ffprobe ${shortToolVersion((ffprobe as Record<string, unknown>).version)}`} />
                <Pill ok={Boolean((deps?.bonjour as Record<string, unknown>)?.available)} text="Bonjour/mDNS" />
              </div>
            </div>

            {Array.isArray(slskd?.transfers) && (slskd!.transfers as unknown[]).length > 0 && (
              <div className="mt-4">
                <div
                  className="t-footnote mb-1.5"
                  style={{ color: "var(--label-2)" }}
                >
                  Recent transfers
                </div>
                <div
                  className="overflow-hidden rounded-[10px]"
                  style={{ background: "var(--fill-2)" }}
                >
                  {(slskd!.transfers as Record<string, unknown>[]).slice(0, 10).map((t, i) => (
                    <div
                      key={String(t.id ?? i)}
                      className="t-caption flex items-center gap-2 px-3 py-1.5"
                      style={{ borderBottom: "1px solid var(--border)" }}
                    >
                      <span className="min-w-0 flex-1 truncate" style={{ color: "var(--label)" }}>
                        {String(t.filename ?? "?")}
                      </span>
                      <span className="tnum shrink-0" style={{ color: "var(--label-2)" }}>
                        {String(t.percentComplete ?? 0)}%
                      </span>
                      <span className="shrink-0" style={{ color: "var(--label-3)" }}>{String(t.state ?? "")}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
      </Card>
      </>
      )}

      <div className="t-caption pb-2 text-center" style={{ color: "var(--label-3)" }}>
        <Check size={11} className="mr-1 inline" />
        Config is persisted to the gateway config file and applied live.
      </div>
      </div>
    </Page>
  );
}

function MusicFoldersCard() {
  const toast = useToast();
  const [lib, setLib] = useState<LibraryStatus | null>(null);
  const [newPath, setNewPath] = useState("");
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  const refresh = useCallback(() => {
    api
      .libraryStatus()
      .then(setLib)
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const onAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newPath.trim()) return;
    setBusy("add");
    try {
      await api.addLibraryFolder(newPath.trim());
      setNewPath("");
      setAdding(false);
      refresh();
      toast("Music folder added — click Scan Library to index", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const onSetDefault = async (folderId: number) => {
    setBusy(`def-${folderId}`);
    try {
      await api.setDefaultLibraryFolder(folderId);
      refresh();
      toast("Updated default download folder", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const onRemove = async (folderId: number) => {
    setBusy(`rem-${folderId}`);
    try {
      await api.removeLibraryFolder(folderId);
      refresh();
      toast("Folder removed", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const onScan = async () => {
    setBusy("scan");
    try {
      const res = await api.libraryScan();
      refresh();
      toast(
        `Scan complete: ${res.scanned ?? 0} updated, ${res.skipped ?? 0} unchanged`,
        "success",
      );
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const folders = lib?.folders ?? [];

  return (
    <Card
      icon={<Database size={16} />}
      title="Music Library"
      subtitle="Add your music folders; new downloads save into Cadence Downloads inside your default folder"
      actions={
        <div className="flex items-center gap-2">
          {!adding && (
            <button type="button" onClick={() => setAdding(true)} className="btn">
              <FolderPlus size={13} />
              Add Folder
            </button>
          )}
          <button
            type="button"
            disabled={busy !== null}
            onClick={onScan}
            className="btn btn-primary"
          >
            {busy === "scan" ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
            Scan Library
          </button>
        </div>
      }
    >
      {adding && (
        <form
          onSubmit={onAdd}
          className="mb-3 flex flex-wrap items-center gap-2 rounded-[10px] p-2.5"
          style={{ background: "var(--fill-2)" }}
        >
          <input
            type="text"
            value={newPath}
            onChange={(e) => setNewPath(e.target.value)}
            placeholder="Folder path (e.g. D:\Music or /Users/you/Music)"
            autoFocus
            className="t-callout min-w-[220px] flex-1 rounded-[7px] px-2.5 py-1.5 outline-none"
            style={{
              background: "var(--bg-card)",
              color: "var(--label)",
              border: "1px solid var(--border)",
            }}
          />
          <button
            type="submit"
            disabled={busy !== null || !newPath.trim()}
            className="btn btn-primary"
          >
            Add
          </button>
          <button
            type="button"
            onClick={() => {
              setAdding(false);
              setNewPath("");
            }}
            className="btn-ghost rounded-[7px] px-2.5 py-1.5 text-[12px]"
          >
            Cancel
          </button>
        </form>
      )}

      <div className="overflow-hidden rounded-[10px]" style={{ background: "var(--fill-2)" }}>
        {folders.length === 0 && (
          <div className="t-footnote px-3 py-4 text-center" style={{ color: "var(--label-3)" }}>
            No music folders added yet. Click Add Folder to point Cadence at your music.
          </div>
        )}
        {folders.map((f, idx) => (
          <div
            key={f.id}
            className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5"
            style={{ borderTop: idx === 0 ? "none" : "1px solid var(--border)" }}
          >
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="t-callout font-medium" style={{ color: "var(--label)" }}>
                  {f.name}
                </span>
                {f.isDefault && (
                  <span
                    className="t-caption inline-flex items-center gap-1 rounded-full px-2 py-0.5"
                    style={{ background: "var(--accent-soft)", color: "var(--accent)" }}
                  >
                    <Star size={10} /> Default
                  </span>
                )}
              </div>
              <div className="t-caption truncate" style={{ color: "var(--label-2)" }}>
                {f.path}
              </div>
            </div>

            <div className="flex items-center gap-1.5">
              {!f.isDefault && (
                <button
                  type="button"
                  disabled={busy !== null}
                  onClick={() => onSetDefault(f.id)}
                  className="btn"
                >
                  Set Default
                </button>
              )}
              <button
                type="button"
                disabled={busy !== null}
                onClick={() => onRemove(f.id)}
                className="btn-ghost grid h-8 w-8 place-items-center rounded-[7px]"
                style={{ color: "var(--sys-red)" }}
                title={`Remove ${f.path}`}
              >
                <Trash2 size={13} />
              </button>
            </div>
          </div>
        ))}
      </div>

      {lib && (
        <div
          className="t-footnote tnum mt-3 flex flex-wrap items-center justify-between gap-2 pt-2"
          style={{ color: "var(--label-2)" }}
        >
          <span>
            {lib.stats.tracks.toLocaleString()} tracks · {lib.stats.albums.toLocaleString()} albums ·{" "}
            {lib.stats.artists.toLocaleString()} artists
            {lib.stats.duplicates > 0 ? ` · ${lib.stats.duplicates} duplicates hidden` : ""}
          </span>
          {lib.downloadsDir && (
            <span className="t-caption truncate" style={{ color: "var(--label-3)" }}>
              Downloads → {lib.downloadsDir}
            </span>
          )}
        </div>
      )}
    </Card>
  );
}

function NativeLibraryCard() {
  const toast = useToast();
  const [lib, setLib] = useState<LibraryStatus | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const refresh = useCallback(() => {
    api
      .libraryStatus()
      .then(setLib)
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const setMode = async (mode: "navidrome" | "native") => {
    if (busy || lib?.libraryMode === mode) return;
    setBusy("mode");
    try {
      await api.saveConfig({ libraryMode: mode });
      refresh();
      toast(mode === "native" ? "Switched to Built-in Library" : "Switched to Navidrome", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const onImport = async () => {
    setBusy("import");
    try {
      const res = await api.libraryImportNavidrome();
      refresh();
      toast(`Imported ${res.stats.tracks} tracks from Navidrome`, "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  const onScan = async () => {
    setBusy("scan");
    try {
      const res = await api.libraryScan();
      refresh();
      toast(
        `Scan complete: ${res.scanned ?? 0} updated, ${res.skipped ?? 0} unchanged`,
        "success",
      );
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(null);
    }
  };

  return (
    <Card
      icon={<Database size={16} />}
      title="Music Library"
      subtitle="Choose how Cadence indexes and serves your local music files"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <SegmentedControl
          layoutId="settings-lib-mode-seg"
          ariaLabel="Library mode"
          value={lib?.libraryMode ?? "navidrome"}
          onChange={setMode}
          options={[
            { id: "navidrome", label: "Navidrome" },
            { id: "native", label: "Built-in" },
          ]}
        />

        <div className="flex flex-wrap items-center gap-2">
          {lib?.navidromeDbPath && (
            <button
              type="button"
              disabled={busy !== null}
              onClick={onImport}
              className="btn"
            >
              {busy === "import" ? <Loader2 size={13} className="animate-spin" /> : <RotateCcw size={13} />}
              Import from Navidrome
            </button>
          )}
          <button
            type="button"
            disabled={busy !== null}
            onClick={onScan}
            className="btn btn-primary"
          >
            {busy === "scan" ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
            Scan Library
          </button>
        </div>
      </div>

      {lib && (
        <div
          className="t-footnote tnum mt-3 flex flex-wrap items-center gap-x-2 gap-y-1 pt-3"
          style={{ borderTop: "1px solid var(--border)", color: "var(--label-2)" }}
        >
          <span>{lib.stats.tracks.toLocaleString()} tracks</span>
          <span style={{ color: "var(--label-3)" }}>·</span>
          <span>{lib.stats.albums.toLocaleString()} albums</span>
          <span style={{ color: "var(--label-3)" }}>·</span>
          <span>{lib.stats.artists.toLocaleString()} artists</span>
          <span style={{ color: "var(--label-3)" }}>·</span>
          <span>{lib.stats.playlists.toLocaleString()} playlists</span>
        </div>
      )}
    </Card>
  );
}

function AccountsCard() {
  const toast = useToast();
  const { resolvedTheme } = useTheme();
  const [accounts, setAccounts] = useState<UserAccount[]>([]);
  const [adding, setAdding] = useState(false);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [isAdmin, setIsAdmin] = useState(false);
  const [busy, setBusy] = useState(false);
  const [resetUser, setResetUser] = useState<string | null>(null);
  const [resetPw, setResetPw] = useState("");

  const refresh = useCallback(() => {
    api
      .users()
      .then((res) => setAccounts(res.accounts ?? []))
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const onCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!username.trim() || !password) return;
    setBusy(true);
    try {
      await api.createUser({ username: username.trim(), password, isAdmin });
      setUsername("");
      setPassword("");
      setIsAdmin(false);
      setAdding(false);
      invalidateQuery("cadence:users");
      refresh();
      toast("Account created", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(false);
    }
  };

  const onResetPassword = async (target: string) => {
    if (!resetPw) return;
    setBusy(true);
    try {
      await api.updateUser(target, { password: resetPw });
      setResetUser(null);
      setResetPw("");
      refresh();
      toast(`Password updated for ${target}`, "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(false);
    }
  };

  const onDelete = async (target: string) => {
    setBusy(true);
    try {
      await api.deleteUser(target);
      invalidateQuery("cadence:users");
      refresh();
      toast(`Removed ${target}`, "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      icon={<Users size={16} />}
      title="Accounts"
      subtitle="Manage who can sign in and keep separate listening taste"
      actions={
        !adding ? (
          <button type="button" onClick={() => setAdding(true)} className="btn">
            <Plus size={13} />
            Add Account
          </button>
        ) : undefined
      }
    >
      {adding && (
        <form
          onSubmit={onCreate}
          className="mb-3 flex flex-wrap items-center gap-2 rounded-[10px] p-2.5"
          style={{ background: "var(--fill-2)" }}
        >
          <input
            type="text"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="Username"
            autoFocus
            className="t-callout min-w-[140px] flex-1 rounded-[7px] px-2.5 py-1.5 outline-none"
            style={{
              background: "var(--bg-card)",
              color: "var(--label)",
              border: "1px solid var(--border)",
            }}
          />
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="Password"
            className="t-callout min-w-[140px] flex-1 rounded-[7px] px-2.5 py-1.5 outline-none"
            style={{
              background: "var(--bg-card)",
              color: "var(--label)",
              border: "1px solid var(--border)",
            }}
          />
          <div className="flex items-center gap-2 px-1.5">
            <span className="t-footnote" style={{ color: "var(--label-2)" }}>
              Admin
            </span>
            <ToggleSwitch
              isActive={isAdmin}
              onChange={setIsAdmin}
              darkMode={resolvedTheme === "dark"}
              size="sm"
            />
          </div>
          <button
            type="submit"
            disabled={busy || !username.trim() || !password}
            className="btn btn-primary"
          >
            Save
          </button>
          <button
            type="button"
            onClick={() => {
              setAdding(false);
              setUsername("");
              setPassword("");
            }}
            className="btn-ghost rounded-[7px] px-2.5 py-1.5 text-[12px]"
          >
            Cancel
          </button>
        </form>
      )}

      <div className="overflow-hidden rounded-[10px]" style={{ background: "var(--fill-2)" }}>
        {accounts.length === 0 && (
          <div className="t-footnote px-3 py-4 text-center" style={{ color: "var(--label-3)" }}>
            No accounts yet.
          </div>
        )}
        {accounts.map((acc, idx) => (
          <div
            key={acc.id}
            className="flex flex-wrap items-center justify-between gap-2 px-3 py-2.5"
            style={{ borderTop: idx === 0 ? "none" : "1px solid var(--border)" }}
          >
            <div className="flex min-w-0 items-center gap-2.5">
              <span
                className="inline-block h-2 w-2 shrink-0 rounded-full"
                style={{ background: acc.hasPassword ? "var(--sys-green)" : "var(--sys-orange)" }}
                title={acc.hasPassword ? "Password set" : "No password set"}
              />
              <span className="t-callout font-medium" style={{ color: "var(--label)" }}>
                {acc.username}
              </span>
              {acc.isAdmin && (
                <span
                  className="t-caption inline-flex items-center gap-1 rounded-full px-2 py-0.5"
                  style={{ background: "var(--accent-soft)", color: "var(--accent)" }}
                >
                  <Shield size={10} /> Admin
                </span>
              )}
            </div>

            <div className="flex items-center gap-1.5">
              {resetUser === acc.username ? (
                <div className="flex items-center gap-1.5">
                  <input
                    type="password"
                    value={resetPw}
                    onChange={(e) => setResetPw(e.target.value)}
                    placeholder="New password"
                    autoFocus
                    className="t-caption w-36 rounded-[7px] px-2.5 py-1 outline-none"
                    style={{
                      background: "var(--bg-card)",
                      color: "var(--label)",
                      border: "1px solid var(--border)",
                    }}
                  />
                  <button
                    type="button"
                    disabled={busy || !resetPw}
                    onClick={() => onResetPassword(acc.username)}
                    className="btn btn-primary"
                  >
                    Save
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setResetUser(null);
                      setResetPw("");
                    }}
                    className="btn-ghost rounded-[7px] px-2 py-1 text-[12px]"
                  >
                    Cancel
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setResetUser(acc.username);
                    setResetPw("");
                  }}
                  className="btn"
                >
                  <KeyRound size={12} />
                  {acc.hasPassword ? "Reset Password" : "Set Password"}
                </button>
              )}
              {acc.username !== "admin" && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => onDelete(acc.username)}
                  className="btn-ghost grid h-8 w-8 place-items-center rounded-[7px]"
                  style={{ color: "var(--sys-red)" }}
                  title={`Remove ${acc.username}`}
                >
                  <Trash2 size={13} />
                </button>
              )}
            </div>
          </div>
        ))}
      </div>
    </Card>
  );
}