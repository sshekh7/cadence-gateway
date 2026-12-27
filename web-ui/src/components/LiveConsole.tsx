import { useEffect, useRef } from "react";
import { useLogStream } from "../api/store";
import { formatTime } from "../lib/format";
import { Card, CardBody, CardHeader } from "./ui";

const LEVEL_COLOR: Record<string, string> = {
  DEBUG: "var(--label-3)",
  INFO: "var(--label)",
  WARNING: "var(--sys-orange)",
  WARN: "var(--sys-orange)",
  ERROR: "var(--sys-red)",
  CRITICAL: "var(--sys-red)",
};

export function LiveConsole() {
  const { entries, connected } = useLogStream();
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);

  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottom.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [entries]);

  return (
    <Card>
      <CardHeader
        title="Live Gateway Console"
        action={
          <span
            className="t-footnote flex items-center gap-1.5"
            style={{ color: "var(--label-2)" }}
          >
            <span
              className="inline-block h-1.5 w-1.5 rounded-full"
              style={{
                background: connected ? "var(--sys-green)" : "var(--sys-red)",
              }}
            />
            {connected ? "Streaming" : "Reconnecting…"}
          </span>
        }
      />
      <CardBody>
        <div
          ref={scrollRef}
          onScroll={(e) => {
            const el = e.currentTarget;
            stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
          }}
          className="h-[240px] select-text overflow-y-auto py-1 font-mono text-[11px] leading-relaxed"
        >
          {entries.length === 0 && (
            <div className="t-footnote py-4 text-center" style={{ color: "var(--label-3)" }}>
              Waiting for log events…
            </div>
          )}
          {entries.map((entry, i) => (
            <div key={`${entry.ts}-${i}`} className="flex gap-2">
              <span className="tnum shrink-0" style={{ color: "var(--label-3)" }}>
                {formatTime(entry.ts)}
              </span>
              <span
                className="tnum w-14 shrink-0 font-semibold"
                style={{ color: LEVEL_COLOR[entry.level?.toUpperCase?.() ?? ""] ?? "var(--label-3)" }}
              >
                {entry.level}
              </span>
              <span className="whitespace-pre-wrap break-all" style={{ color: "var(--label)" }}>
                {entry.message}
              </span>
            </div>
          ))}
        </div>
      </CardBody>
    </Card>
  );
}