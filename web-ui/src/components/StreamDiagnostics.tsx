import { useState } from "react";
import { api, type TestStreamResult } from "../api/client";
import { formatBytes } from "../lib/format";
import { Card, CardBody, CardHeader } from "./ui";

const CACHE_LABEL: Record<string, string> = {
  full_audio_cache: "Full audio cache",
  head_cache_512kb: "Head cache (512 KB)",
  cold_upstream: "Cold upstream",
};

export function StreamDiagnostics() {
  const [query, setQuery] = useState("");
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<TestStreamResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    if (!query.trim() || running) return;
    setRunning(true);
    setError(null);
    setResult(null);
    try {
      setResult(await api.testStream(query.trim()));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Test failed");
    } finally {
      setRunning(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title="Stream Diagnostics"
        description="Resolve a track through the full streaming pipeline."
      />
      <CardBody>
        <div className="flex gap-2">
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && run()}
            placeholder="Song name, ext_* ID, or YouTube URL…"
            className="h-9 min-w-0 flex-1 rounded-[8px] px-3 text-[13px] outline-none placeholder:text-[var(--label-3)]"
            style={{
              background: "var(--fill-2)",
              border: "none",
              color: "var(--label)",
            }}
          />
          <button
            onClick={run}
            disabled={running || !query.trim()}
            className="btn btn-primary h-9 shrink-0"
          >
            {running ? "Testing…" : "Test Stream"}
          </button>
        </div>

        {error && (
          <div className="t-footnote mt-2" style={{ color: "var(--sys-red)" }}>
            {error}
          </div>
        )}

        {result && (
          <div className="mt-3">
            <div
              className="t-footnote tnum flex flex-wrap gap-x-4 gap-y-1"
              style={{ color: "var(--label-2)" }}
            >
              <span
                className="flex items-center gap-1.5"
                style={{ color: result.ok ? "var(--sys-green)" : "var(--sys-red)" }}
              >
                <span
                  className="inline-block h-1.5 w-1.5 rounded-full"
                  style={{
                    background: result.ok ? "var(--sys-green)" : "var(--sys-red)",
                  }}
                />
                {result.ok ? "OK" : "Failed"}
              </span>
              {result.cacheState && CACHE_LABEL[result.cacheState] && (
                <span>{CACHE_LABEL[result.cacheState]}</span>
              )}
              {result.tier && <span>tier {result.tier}</span>}
              {result.totalMs !== undefined && <span>{result.totalMs} ms total</span>}
              {result.firstByteMs != null && <span>{result.firstByteMs} ms first byte</span>}
              {result.chunkSpeedKbps ? <span>{result.chunkSpeedKbps} kbps</span> : null}
              {result.totalSizeBytes ? <span>{formatBytes(result.totalSizeBytes)}</span> : null}
            </div>

            {result.title && (
              <div className="t-body mt-2" style={{ color: "var(--label)" }}>
                {result.artist ? `${result.artist} — ` : ""}
                {result.title}
              </div>
            )}
            {result.error && (
              <div className="t-footnote mt-1" style={{ color: "var(--sys-red)" }}>
                {result.error}
              </div>
            )}

            <table className="mt-2 w-full text-left">
              <thead>
                <tr className="t-caption" style={{ color: "var(--label-3)" }}>
                  <th className="pb-1 font-normal">Stage</th>
                  <th className="pb-1 text-right font-normal">ms</th>
                  <th className="pb-1 pl-3 font-normal">Detail</th>
                </tr>
              </thead>
              <tbody>
                {(result.steps ?? []).map((s, i) => (
                  <tr
                    key={i}
                    style={{ borderTop: "1px solid var(--border)" }}
                  >
                    <td className="t-callout py-1.5 pr-2" style={{ color: "var(--label)" }}>
                      {s.stage}
                    </td>
                    <td
                      className="t-callout tnum py-1.5 text-right"
                      style={{ color: "var(--label-2)" }}
                    >
                      {s.ms}
                    </td>
                    <td
                      className="t-callout max-w-0 truncate py-1.5 pl-3"
                      style={{ width: "100%", color: "var(--label-2)" }}
                    >
                      {s.detail}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </CardBody>
    </Card>
  );
}