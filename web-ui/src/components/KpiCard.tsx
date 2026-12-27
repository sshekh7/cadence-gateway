import type { ReactNode } from "react";

interface KpiCardProps {
  label: string;
  value: string;
  sub?: string;
  icon?: ReactNode;
  tone?: "default" | "success" | "warn" | "danger";
}

const TONE_COLOR: Record<NonNullable<KpiCardProps["tone"]>, string> = {
  default: "var(--text-primary)",
  success: "var(--status-success)",
  warn: "var(--status-warn)",
  danger: "var(--status-danger)",
};

export function KpiCard({ label, value, sub, icon, tone = "default" }: KpiCardProps) {
  return (
    <div
      className="rounded-xl border p-4"
      style={{ background: "var(--bg-surface)", borderColor: "var(--border)" }}
    >
      <div className="mb-2 flex items-center justify-between">
        <span className="text-[11px] font-medium uppercase tracking-wider text-[var(--text-muted)]">
          {label}
        </span>
        {icon && <span style={{ color: "var(--text-muted)" }}>{icon}</span>}
      </div>
      <div className="tnum text-2xl font-semibold" style={{ color: TONE_COLOR[tone] }}>
        {value}
      </div>
      {sub && <div className="mt-1 text-[11px] text-[var(--text-muted)]">{sub}</div>}
    </div>
  );
}