import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowLeftRight,
  Check,
  Disc3,
  Link2,
  ListMusic,
  Loader2,
  Music2,
  Upload,
  Wand2,
  X,
} from "lucide-react";
import {
  api,
  ApiError,
  type ConfirmImportResult,
  type PlaylistPreviewResult,
  type PreviewTrack,
  type SpotifyHistoryResult,
  type YtmImportResult,
  type YtmSyncResult,
} from "../api/client";
import { useToast } from "../components/AppShell";
import { formatDuration } from "../lib/format";

/* ------------------------------- helpers ------------------------------- */

function readText(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result ?? ""));
    r.onerror = () => reject(r.error ?? new Error("read failed"));
    r.readAsText(file);
  });
}

function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result ?? "").split(",")[1] ?? "");
    r.onerror = () => reject(r.error ?? new Error("read failed"));
    r.readAsDataURL(file);
  });
}

function errMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return String(err);
}

import { Page } from "../components/ui";
import AuroraBackground from "../components/ui/aurora-background";

function Card({
  icon,
  title,
  subtitle,
  children,
}: {
  icon: React.ReactNode;
  title: string;
  subtitle: string;
  children: React.ReactNode;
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
        <div>
          <h2 className="t-title3" style={{ color: "var(--label)" }}>
            {title}
          </h2>
          <p className="t-footnote" style={{ color: "var(--label-2)" }}>
            {subtitle}
          </p>
        </div>
      </div>
      {children}
    </section>
  );
}

function PrimaryButton({
  children,
  onClick,
  disabled,
  busy,
}: {
  children: React.ReactNode;
  onClick: () => void;
  disabled?: boolean;
  busy?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      disabled={disabled || busy}
      className="btn btn-primary"
    >
      {busy ? <Loader2 size={13} className="animate-spin" /> : null}
      {children}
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

function ResultBanner({ ok, text }: { ok: boolean; text: string }) {
  return (
    <div
      className="t-footnote mt-3 flex items-start gap-2 rounded-[10px] px-3 py-2.5"
      style={{
        background: "var(--fill-2)",
        color: ok ? "var(--label)" : "var(--sys-red)",
      }}
    >
      {ok ? (
        <Check size={13} className="mt-px shrink-0" style={{ color: "var(--sys-green)" }} />
      ) : (
        <X size={13} className="mt-px shrink-0" />
      )}
      <span>{text}</span>
    </div>
  );
}

/* ---------------------------- YouTube Music ---------------------------- */

function YtmSection() {
  const toast = useToast();
  const fileRef = useRef<HTMLInputElement>(null);
  const [probe, setProbe] = useState<YtmSyncResult | null>(null);
  const [probing, setProbing] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [importResult, setImportResult] = useState<YtmImportResult | null>(null);

  const runProbe = useCallback(async () => {
    setProbing(true);
    try {
      setProbe(await api.ytmSync());
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setProbing(false);
    }
  }, [toast]);

  useEffect(() => {
    runProbe();
  }, [runProbe]);

  const onUploadCookies = async (file: File | undefined) => {
    if (!file) return;
    try {
      const text = await readText(file);
      await api.saveCookies(text);
      toast(`cookies.txt uploaded (${file.name})`, "success");
      await runProbe();
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  const onSyncTaste = async () => {
    setSyncing(true);
    try {
      const res = await api.ytmImportTaste();
      setImportResult(res);
      toast(res.message, res.total > 0 ? "success" : "info");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setSyncing(false);
    }
  };

  const onDeleteCookies = async () => {
    try {
      await api.deleteCookies();
      toast("cookies.txt removed", "info");
      setImportResult(null);
      await runProbe();
    } catch (err) {
      toast(errMessage(err), "error");
    }
  };

  const reach = probe?.ytmusicReachable;

  return (
    <Card
      icon={<Music2 size={16} />}
      title="YouTube Music"
      subtitle="Connect your YouTube Music session to sync Liked Music & history"
    >
      <div className="flex flex-wrap items-center gap-2">
        <input
          ref={fileRef}
          type="file"
          accept=".txt,.json,text/plain"
          className="hidden"
          onChange={(e) => onUploadCookies(e.target.files?.[0])}
        />
        <GhostButton onClick={() => fileRef.current?.click()}>
          <span className="flex items-center gap-1.5">
            <Upload size={13} /> Upload cookies.txt
          </span>
        </GhostButton>
        <GhostButton onClick={runProbe} disabled={probing}>
          <span className="flex items-center gap-1.5">
            {probing ? <Loader2 size={13} className="animate-spin" /> : <Link2 size={13} />} Probe
          </span>
        </GhostButton>
        <PrimaryButton onClick={onSyncTaste} busy={syncing} disabled={probe?.cookiesPresent === false}>
          <span className="flex items-center gap-1.5">
            <Wand2 size={13} /> Sync taste now
          </span>
        </PrimaryButton>
        <GhostButton onClick={onDeleteCookies} disabled={probe?.cookiesPresent === false} danger>
          Remove cookies
        </GhostButton>
      </div>

      <div className="t-footnote mt-3 flex flex-wrap items-center gap-x-4 gap-y-1.5">
        <span
          className="flex items-center gap-1.5"
          style={{ color: "var(--label-2)" }}
        >
          <span
            className="inline-block h-1.5 w-1.5 rounded-full"
            style={{
              background:
                probe == null
                  ? "var(--label-3)"
                  : probe.cookiesPresent
                    ? "var(--sys-green)"
                    : "var(--sys-red)",
            }}
          />
          {probe == null
            ? "Probing…"
            : probe.cookiesPresent
              ? "cookies.txt present"
              : "No cookies.txt"}
        </span>
        {reach != null && (
          <span
            className="flex items-center gap-1.5"
            style={{ color: reach ? "var(--sys-green)" : "var(--sys-red)" }}
          >
            <span
              className="inline-block h-1.5 w-1.5 rounded-full"
              style={{ background: reach ? "var(--sys-green)" : "var(--sys-red)" }}
            />
            {reach ? "InnerTube reachable" : "InnerTube unreachable"}
          </span>
        )}
        {probe?.cookiesPath && (
          <span
            className="t-caption truncate"
            style={{ color: "var(--label-3)" }}
            title={probe.cookiesPath}
          >
            {probe.cookiesPath}
          </span>
        )}
      </div>

      {!probe?.cookiesPresent && (
        <p className="t-footnote mt-2" style={{ color: "var(--label-2)" }}>
          Export cookies from music.youtube.com (e.g. with a “Get cookies.txt LOCALLY” browser
          extension) and upload them here. Sync imports Liked Music as starred tracks and recent
          history as completed plays.
        </p>
      )}

      {importResult && (
        <ResultBanner ok={importResult.ok && importResult.total > 0} text={importResult.message} />
      )}
    </Card>
  );
}

/* -------------------------------- Spotify ------------------------------ */

function SpotifySection() {
  const toast = useToast();
  const csvRef = useRef<HTMLInputElement>(null);
  const histRef = useRef<HTMLInputElement>(null);
  const [playlistName, setPlaylistName] = useState("");
  const [autoDownload, setAutoDownload] = useState(false);
  const [csvBusy, setCsvBusy] = useState(false);
  const [histBusy, setHistBusy] = useState(false);
  const [csvResult, setCsvResult] = useState<string | null>(null);
  const [histResult, setHistResult] = useState<SpotifyHistoryResult | null>(null);

  const onCsvFile = async (file: File | undefined) => {
    if (!file) return;
    setCsvBusy(true);
    try {
      const text = await readText(file);
      const res = await api.importSpotifyCsv({
        content: text,
        name: playlistName.trim() || undefined,
        autoDownload,
      });
      const starred = typeof res.starredSeeded === "number" ? res.starredSeeded : 0;
      setCsvResult(
        `Imported ${res.totalTracks ?? res.trackCount ?? 0} tracks → playlist “${res.name}” ` +
          `(${res.inLibraryCount ?? 0} in library, ${starred} starred & seeded into taste).`,
      );
      toast("Spotify export imported", "success");
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setCsvBusy(false);
      if (csvRef.current) csvRef.current.value = "";
    }
  };

  const onHistFile = async (file: File | undefined) => {
    if (!file) return;
    setHistBusy(true);
    try {
      const b64 = await readBase64(file);
      const res = await api.importSpotifyHistory(b64);
      setHistResult(res);
      toast(
        `History replayed: ${res.completed} completed, ${res.skipped} skipped, ${res.coPlayEdges} co-play edges`,
        "success",
      );
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setHistBusy(false);
      if (histRef.current) histRef.current.value = "";
    }
  };

  return (
    <Card
      icon={<Disc3 size={16} />}
      title="Spotify"
      subtitle="Day-1 CSV/JSON export + Extended Streaming History (.zip)"
    >
      <div className="grid gap-4 lg:grid-cols-2">
        {/* CSV import */}
        <div className="flex flex-col justify-between rounded-[10px] p-4" style={{ background: "var(--fill-2)" }}>
          <div>
            <div className="t-callout mb-1.5" style={{ color: "var(--label)" }}>
              Playlist export (CSV / JSON)
            </div>
            <p className="t-footnote mb-3" style={{ color: "var(--label-2)" }}>
              Soundiiz, TuneMyMusic, or Exportify export. Tracks are reconciled against your library
              and cloud catalog, then a playlist is created and in-library tracks are auto-starred.
            </p>
            <div className="mb-3 flex flex-col gap-2">
              <input
                value={playlistName}
                onChange={(e) => setPlaylistName(e.target.value)}
                placeholder="Playlist name (optional)"
                className="w-full rounded-[8px] px-2.5 py-1.5 text-[13px] outline-none placeholder:text-[var(--label-3)]"
                style={{ background: "var(--bg-surface)", border: "none", color: "var(--label)" }}
              />
              <label
                className="t-footnote flex items-center gap-2"
                style={{ color: "var(--label-2)" }}
              >
                <input
                  type="checkbox"
                  checked={autoDownload}
                  onChange={(e) => setAutoDownload(e.target.checked)}
                />
                Auto-download missing tracks via Soulseek
              </label>
            </div>
          </div>
          <div>
            <input
              ref={csvRef}
              type="file"
              accept=".csv,.json,text/csv,application/json"
              className="hidden"
              onChange={(e) => onCsvFile(e.target.files?.[0])}
            />
            <PrimaryButton onClick={() => csvRef.current?.click()} busy={csvBusy}>
              <span className="flex items-center gap-1.5">
                <Upload size={13} /> Choose CSV / JSON
              </span>
            </PrimaryButton>
            {csvResult && <ResultBanner ok text={csvResult} />}
          </div>
        </div>

        {/* History import */}
        <div className="flex flex-col justify-between rounded-[10px] p-4" style={{ background: "var(--fill-2)" }}>
          <div>
            <div className="t-callout mb-1.5" style={{ color: "var(--label)" }}>
              Extended Streaming History
            </div>
            <p className="t-footnote mb-3" style={{ color: "var(--label-2)" }}>
              Request your data from Spotify (Settings → Privacy → Extended streaming history). The
              ZIP's Streaming_History_Audio_*.json files are replayed with original timestamps, skip
              inference, and co-play edges.
            </p>
          </div>
          <div>
            <input
              ref={histRef}
              type="file"
              accept=".zip,.json,application/zip,application/json"
              className="hidden"
              onChange={(e) => onHistFile(e.target.files?.[0])}
            />
            <PrimaryButton onClick={() => histRef.current?.click()} busy={histBusy}>
              <span className="flex items-center gap-1.5">
                <Upload size={13} /> Choose .zip / .json
              </span>
            </PrimaryButton>
            {histResult && (
              <ResultBanner
                ok
                text={`${histResult.events} events replayed — ${histResult.completed} completed, ${histResult.skipped} skipped, ${histResult.starts} partial, ${histResult.coPlayEdges} co-play edges across ${histResult.artists} artists.`}
              />
            )}
          </div>
        </div>
      </div>
    </Card>
  );
}

/* ------------------------ Universal playlist import --------------------- */

function PlaylistImporterSection() {
  const toast = useToast();
  const [url, setUrl] = useState("");
  const [inspecting, setInspecting] = useState(false);
  const [preview, setPreview] = useState<PlaylistPreviewResult | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const [importName, setImportName] = useState("");
  const [result, setResult] = useState<ConfirmImportResult | null>(null);
  const [playlists, setPlaylists] = useState<Record<string, unknown>[]>([]);
  const [autoDownload, setAutoDownload] = useState(false);

  const loadPlaylists = useCallback(async () => {
    try {
      const res = await api.listPlaylists();
      setPlaylists(res.playlists ?? []);
    } catch {
      /* non-fatal */
    }
  }, []);

  useEffect(() => {
    loadPlaylists();
  }, [loadPlaylists]);

  const onInspect = async () => {
    const trimmed = url.trim();
    if (!trimmed) return;
    setInspecting(true);
    setResult(null);
    try {
      const res = await api.inspectPlaylistUrl(trimmed);
      setPreview(res);
      setImportName(res.name || "");
      setSelected(new Set(res.tracks.filter((t) => t.inLibrary).map((t) => t.trackId)));
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setInspecting(false);
    }
  };

  const toggleTrack = (t: PreviewTrack) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(t.trackId)) next.delete(t.trackId);
      else next.add(t.trackId);
      return next;
    });
  };

  const onConfirm = async () => {
    if (!preview) return;
    setConfirming(true);
    try {
      const res = await api.confirmPlaylistImport({
        previewId: preview.previewId,
        name: importName.trim() || undefined,
        selectedTrackIds: Array.from(selected),
        autoDownload,
      });
      setResult(res);
      toast(`Playlist “${res.name}” created with ${res.trackCount} tracks`, "success");
      setPreview(null);
      loadPlaylists();
    } catch (err) {
      toast(errMessage(err), "error");
    } finally {
      setConfirming(false);
    }
  };

  return (
    <Card
      icon={<ListMusic size={16} />}
      title="Universal Playlist Import"
      subtitle="Deezer, Spotify, Apple Music, Tidal, YouTube, or plain text / M3U"
    >
      <div className="flex flex-wrap items-center gap-2">
        <input
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && onInspect()}
          placeholder="https://open.spotify.com/playlist/… or Deezer / Apple / Tidal URL"
          className="min-w-[280px] flex-1 rounded-[8px] px-2.5 py-1.5 text-[13px] outline-none placeholder:text-[var(--label-3)]"
          style={{ background: "var(--fill-2)", border: "none", color: "var(--label)" }}
        />
        <PrimaryButton onClick={onInspect} busy={inspecting}>
          <span className="flex items-center gap-1.5">
            <ArrowLeftRight size={13} /> Inspect
          </span>
        </PrimaryButton>
      </div>

      {preview && (
        <div className="mt-4 overflow-hidden rounded-[10px]" style={{ background: "var(--fill-2)" }}>
          <div
            className="flex flex-wrap items-center justify-between gap-2 px-3 py-2"
            style={{ borderBottom: "1px solid var(--border)" }}
          >
            <div className="t-callout" style={{ color: "var(--label)" }}>
              {preview.name}{" "}
              <span className="t-footnote" style={{ color: "var(--label-2)" }}>
                — {preview.inLibraryCount}/{preview.totalTracks} in library, {preview.missingCount} missing
              </span>
            </div>
            <div className="flex items-center gap-2">
              <input
                value={importName}
                onChange={(e) => setImportName(e.target.value)}
                placeholder="New playlist name"
                className="w-44 rounded-[8px] px-2 py-1 text-[12px] outline-none placeholder:text-[var(--label-3)]"
                style={{ background: "var(--bg-surface)", border: "none", color: "var(--label)" }}
              />
              <label
                className="t-footnote flex items-center gap-1.5"
                style={{ color: "var(--label-2)" }}
              >
                <input
                  type="checkbox"
                  checked={autoDownload}
                  onChange={(e) => setAutoDownload(e.target.checked)}
                />
                Auto-download
              </label>
              <PrimaryButton
                onClick={onConfirm}
                busy={confirming}
                disabled={selected.size === 0}
              >
                Import {selected.size} tracks
              </PrimaryButton>
            </div>
          </div>
          <div className="max-h-64 overflow-y-auto">
            {preview.tracks.map((t) => (
              <label
                key={t.trackId}
                className="flex cursor-pointer items-center gap-2.5 px-3 py-1.5 text-[12px] transition-colors hover:bg-[color:var(--fill-3)]"
                style={{ borderBottom: "1px solid var(--border)" }}
              >
                <input
                  type="checkbox"
                  checked={selected.has(t.trackId)}
                  onChange={() => toggleTrack(t)}
                />
                <span className="w-40 truncate" style={{ color: "var(--label)" }}>
                  {t.artist}
                </span>
                <span className="flex-1 truncate" style={{ color: "var(--label-2)" }}>
                  {t.title}
                </span>
                <span className="tnum" style={{ color: "var(--label-3)" }}>
                  {formatDuration(t.durationSeconds)}
                </span>
                <span
                  className="rounded px-1.5 py-0.5 text-[10px]"
                  style={{
                    background: t.inLibrary ? "var(--accent-soft)" : "var(--bg-surface)",
                    color: t.inLibrary ? "var(--sys-green)" : "var(--label-3)",
                  }}
                >
                  {t.inLibrary ? "in library" : "cloud"}
                </span>
              </label>
            ))}
          </div>
        </div>
      )}

      {result && (
        <ResultBanner
          ok
          text={`Created “${result.name}” (${result.trackCount} tracks: ${result.inLibraryCount} in library, ${result.missingCount} missing${result.autoDownloadEnqueued ? `, ${result.autoDownloadEnqueued} downloads enqueued` : ""}).`}
        />
      )}

      {playlists.length > 0 && (
        <div className="mt-4">
          <div
            className="t-footnote mb-1.5"
            style={{ color: "var(--label-2)" }}
          >
            Imported playlists
          </div>
          <div className="flex flex-wrap gap-1.5">
            {playlists.map((pl) => (
              <span
                key={String(pl.id)}
                className="t-caption rounded-[8px] px-2 py-1"
                style={{ background: "var(--fill-2)", color: "var(--label)" }}
                title={`${pl.songCount ?? "?"} tracks`}
              >
                {String(pl.name ?? pl.id)}
                <span className="tnum ml-1.5" style={{ color: "var(--label-3)" }}>
                  {String(pl.songCount ?? "?")}
                </span>
              </span>
            ))}
          </div>
        </div>
      )}
    </Card>
  );
}

/* --------------------------------- page -------------------------------- */

export function ConnectPage() {
  return (
    <Page wide>
      <AuroraBackground
        colors={["var(--sys-purple)", "var(--sys-teal)", "var(--sys-blue)", "var(--sys-pink)"]}
        className="min-h-[420px] rounded-none"
      >
        <div className="relative z-10 flex w-full flex-col gap-4">
          <YtmSection />
          <SpotifySection />
          <PlaylistImporterSection />
        </div>
      </AuroraBackground>
    </Page>
  );
}