import { cn } from "@/lib/utils";

export type BadgeStatus = "online" | "busy" | "away" | "offline" | "info" | "new";

const STYLES: Record<BadgeStatus, { dot: string; chip: string; pulse: boolean }> = {
  online: { dot: "bg-emerald-500", chip: "bg-emerald-500/10 text-emerald-700 ring-emerald-500/25 dark:text-emerald-400", pulse: true },
  busy: { dot: "bg-red-500", chip: "bg-red-500/10 text-red-700 ring-red-500/25 dark:text-red-400", pulse: true },
  away: { dot: "bg-amber-500", chip: "bg-amber-500/10 text-amber-700 ring-amber-500/25 dark:text-amber-400", pulse: false },
  offline: { dot: "bg-zinc-400", chip: "bg-zinc-500/10 text-zinc-600 ring-zinc-500/25 dark:text-zinc-400", pulse: false },
  info: { dot: "bg-sky-500", chip: "bg-sky-500/10 text-sky-700 ring-sky-500/25 dark:text-sky-400", pulse: false },
  new: { dot: "bg-violet-500", chip: "bg-violet-500/10 text-violet-700 ring-violet-500/25 dark:text-violet-400", pulse: true },
};

export function StatusBadge({
  status,
  children,
  size = "md",
  className,
}: {
  status: BadgeStatus;
  children?: React.ReactNode;
  size?: "sm" | "md";
  className?: string;
}) {
  const s = STYLES[status];
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full font-medium ring-1 ring-inset",
        size === "sm" ? "h-5 px-2 text-[11px]" : "h-6 px-2.5 text-xs",
        s.chip,
        className,
      )}
    >
      <span className="relative flex size-2">
        {s.pulse && <span className={cn("absolute inset-0 animate-ping rounded-full opacity-60 motion-reduce:animate-none", s.dot)} />}
        <span className={cn("relative size-2 rounded-full", s.dot)} />
      </span>
      {children ?? status[0].toUpperCase() + status.slice(1)}
    </span>
  );
}

export default StatusBadge;
