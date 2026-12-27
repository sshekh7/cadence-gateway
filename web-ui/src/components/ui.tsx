/* Apple-grade layout primitives — see docs/APPLE_DESIGN_SPEC.md.
   One centered column, grouped cards, 44px inset rows, hairline separators.
   Every page composes from these so rhythm stays consistent. */
/* Loading placeholders: soft-pulse blocks matching the final layout
   (HIG: show content as soon as possible; skeletons, never blank panels). */
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Check, ChevronDown, Music2 } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";

export function Skeleton({
  className = "",
  style,
}: {
  className?: string;
  style?: CSSProperties;
}) {
  return <span className={`skeleton ${className}`} style={style} />;
}

export function SkeletonLine({
  width = "100%",
  height = 12,
}: {
  width?: string;
  height?: number;
}) {
  return <Skeleton className="block" style={{ width, height }} />;
}

/* Table-shaped skeleton: n rows × m cells of muted bars. */
export function TableSkeleton({ rows, cols }: { rows: number; cols: number }) {
  return (
    <>
      {Array.from({ length: rows }).map((_, r) => (
        <tr key={r} style={{ borderTop: r ? "1px solid var(--border)" : "none" }}>
          {Array.from({ length: cols }).map((_, c) => (
            <td key={c} className="px-4 py-3">
              <SkeletonLine width={`${55 + ((r * 7 + c * 13) % 40)}%`} height={11} />
            </td>
          ))}
        </tr>
      ))}
    </>
  );
}

/* List-shaped skeleton rows. */
export function ListSkeleton({ rows = 6, valueWidth = "28px" }: { rows?: number; valueWidth?: string }) {
  return (
    <div className="flex flex-col gap-2.5 pt-1">
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="flex items-center justify-between gap-6">
          <SkeletonLine width={`${58 - (i % 3) * 9}%`} height={12} />
          <SkeletonLine width={valueWidth} height={10} />
        </div>
      ))}
    </div>
  );
}

/* Page column: `wide` = console pages (≤1280px, two-column grids allowed);
   default = document pages (≤880px single column, Apple settings style). */
export function Page({ children, wide = false }: { children: ReactNode; wide?: boolean }) {
  return (
    <div
      className={`mx-auto w-full ${
        wide
          ? "max-w-[1280px] px-4 pb-10 pt-5 sm:px-7 sm:pt-6"
          : "max-w-[880px] px-4 pb-20 pt-7 sm:px-8 sm:pt-9 md:px-10"
      }`}
    >
      {children}
    </div>
  );
}

export function PageHeader({ title, subtitle }: { title: string; subtitle?: string }) {
  return (
    <header className="mb-7">
      <h1 className="t-title1" style={{ color: "var(--label)" }}>
        {title}
      </h1>
      {subtitle && (
        <p className="t-body mt-1" style={{ color: "var(--label-2)" }}>
          {subtitle}
        </p>
      )}
    </header>
  );
}

/* Grouped card: elevation via shadow, never a heavy border. */
export function Card({
  children,
  className = "",
  overflowVisible = false,
}: {
  children: ReactNode;
  className?: string;
  overflowVisible?: boolean;
}) {
  return (
    <section
      className={`${overflowVisible ? "overflow-visible" : "overflow-hidden"} rounded-[14px] ${className}`}
      style={{ background: "var(--bg-surface)", boxShadow: "var(--shadow-0)" }}
    >
      {children}
    </section>
  );
}

export function CardHeader({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex items-start justify-between gap-4 px-6 pb-3 pt-5">
      <div className="min-w-0">
        <h2 className="t-title3" style={{ color: "var(--label)" }}>
          {title}
        </h2>
        {description && (
          <p className="t-footnote mt-0.5" style={{ color: "var(--label-2)" }}>
            {description}
          </p>
        )}
      </div>
      {action && <div className="shrink-0 pt-0.5">{action}</div>}
    </div>
  );
}

export function CardBody({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`px-6 pb-5 ${className}`}>{children}</div>;
}

/* Caption above a grouped card (macOS Settings style). */
export function SectionCaption({ children }: { children: ReactNode }) {
  return (
    <div className="t-footnote mb-2 ml-1.5" style={{ color: "var(--label-2)" }}>
      {children}
    </div>
  );
}

/* Inset list row: 44px, hairline separator, primary line + secondary line,
   value right-aligned in secondary color. Chevron only when it navigates. */
export function Row({
  label,
  hint,
  value,
  onClick,
  first = false,
}: {
  label: string;
  hint?: string;
  value?: ReactNode;
  onClick?: () => void;
  first?: boolean;
}) {
  const inner = (
    <>
      <div className="min-w-0 flex-1">
        <div className="t-body truncate" style={{ color: "var(--label)" }}>
          {label}
        </div>
        {hint && (
          <div className="t-footnote truncate" style={{ color: "var(--label-2)" }}>
            {hint}
          </div>
        )}
      </div>
      {value !== undefined && value !== null && (
        <div className="t-callout tnum shrink-0" style={{ color: "var(--label-2)" }}>
          {value}
        </div>
      )}
    </>
  );
  const base =
    "flex min-h-[44px] w-full items-center gap-4 px-0.5 py-2 text-left transition-colors";
  if (onClick) {
    return (
      <button
        onClick={onClick}
        className={`${base} hover:bg-[color:var(--fill-2)]`}
        style={{
          borderTop: first ? "none" : "1px solid var(--border)",
          borderRadius: first ? 0 : 0,
        }}
      >
        {inner}
      </button>
    );
  }
  return (
    <div
      className={base}
      style={{ borderTop: first ? "none" : "1px solid var(--border)" }}
    >
      {inner}
    </div>
  );
}

/* Summary strip: one card, large tabular figures separated by hairlines.
   Replaces grids of equal-weight KPI boxes. */
export function MetricsCard({
  items,
}: {
  items: { label: string; value: string; sub?: string; tone?: string }[];
}) {
  return (
    <Card>
      <div className="grid grid-cols-2 xl:grid-cols-4">
        {items.map((m, i) => (
          <div
            key={m.label}
            className="px-6 py-5"
            style={{
              borderLeft: i % 2 === 1 ? "1px solid var(--border)" : "none",
              borderTop: i > 1 ? "1px solid var(--border)" : "none",
            }}
          >
            <div className="t-title1 tnum" style={{ color: m.tone ?? "var(--label)" }}>
              {m.value}
            </div>
            <div className="t-footnote mt-1" style={{ color: "var(--label-2)" }}>
              {m.label}
            </div>
            {m.sub && (
              <div className="t-caption mt-0.5 truncate" style={{ color: "var(--label-3)" }}>
                {m.sub}
              </div>
            )}
          </div>
        ))}
      </div>
    </Card>
  );
}

/* Tertiary action: plain tinted text (links get tint + context cue). */
export function TextLink({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return (
    <button
      onClick={onClick}
      className="t-callout transition-opacity hover:opacity-70"
      style={{ color: "var(--accent)" }}
    >
      {children}
    </button>
  );
}

/* Empty states explain what goes here and how to start. */
export function EmptyState({ title, hint }: { title: string; hint?: string }) {
  return (
    <div className="flex flex-col items-center gap-1 py-10 text-center">
      <div className="t-headline" style={{ color: "var(--label-2)" }}>
        {title}
      </div>
      {hint && (
        <div className="t-footnote" style={{ color: "var(--label-3)" }}>
          {hint}
        </div>
      )}
    </div>
  );
}

export function TrackArtwork({
  coverArt,
  trackId,
  title,
  size = 40,
  radius = 7,
}: {
  coverArt?: string | null;
  trackId?: string | null;
  title?: string;
  size?: number;
  radius?: number;
}) {
  const [failed, setFailed] = useState(false);
  const covId = coverArt || trackId || null;
  const src =
    covId && !failed
      ? `/rest/getCoverArt.view?id=${encodeURIComponent(covId)}&size=${size * 3}`
      : null;

  return (
    <div
      className="relative grid shrink-0 place-items-center overflow-hidden"
      style={{
        width: size,
        height: size,
        borderRadius: radius,
        background: "linear-gradient(135deg, var(--fill-2), var(--fill-3))",
        border: "1px solid var(--border)",
      }}
    >
      {src ? (
        <img
          src={src}
          alt={title ? `${title} cover` : "Album art"}
          loading="lazy"
          decoding="async"
          onError={() => setFailed(true)}
          className="h-full w-full object-cover"
        />
      ) : (
        <Music2 size={Math.max(13, Math.round(size * 0.4))} style={{ color: "var(--label-3)" }} />
      )}
    </div>
  );
}

export function LoadingNote({ children = "Loading…" }: { children?: ReactNode }) {
  return (
    <div className="t-body py-2" style={{ color: "var(--label-3)" }}>
      {children}
    </div>
  );
}

/* Apple-grade sliding segmented control with spring layoutId pill. */
export function SegmentedControl<T extends string>({
  options,
  value,
  onChange,
  layoutId,
  ariaLabel,
}: {
  options: { id: T; label: string }[];
  value: T;
  onChange: (next: T) => void;
  layoutId: string;
  ariaLabel?: string;
}) {
  return (
    <div className="seg no-select" role="group" aria-label={ariaLabel}>
      {options.map((opt) => {
        const active = value === opt.id;
        return (
          <button
            key={opt.id}
            type="button"
            onClick={() => onChange(opt.id)}
            aria-pressed={active}
            className="relative flex h-6 items-center justify-center rounded-[6px] px-2.5 text-[12px] font-medium transition-colors"
            style={{ color: active ? "var(--label)" : "var(--label-2)" }}
          >
            {active && (
              <motion.span
                layoutId={layoutId}
                transition={{ type: "spring", stiffness: 520, damping: 38, mass: 0.7 }}
                className="absolute inset-0 rounded-[6px]"
                style={{ background: "var(--surface-solid)", boxShadow: "var(--shadow-0)" }}
              />
            )}
            <span className="relative z-10">{opt.label}</span>
          </button>
        );
      })}
    </div>
  );
}

/* Custom frosted-glass select popover replacing raw OS <select> dropdowns. */
export function GlassSelect<T extends string>({
  value,
  onChange,
  options,
  ariaLabel,
  className = "",
}: {
  value: T;
  onChange: (next: T) => void;
  options: { value: T; label: string }[];
  ariaLabel?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDocDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onDocDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDocDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const current = options.find((o) => o.value === value) ?? options[0];

  return (
    <div ref={wrapRef} className={`relative inline-block ${className}`}>
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={ariaLabel}
        className="flex h-8 w-full items-center justify-between gap-2 rounded-[8px] px-2.5 text-[13px] transition-colors hover:brightness-105"
        style={{ background: "var(--fill-2)", color: "var(--label)" }}
      >
        <span className="truncate">{current?.label ?? value}</span>
        <ChevronDown
          size={13}
          className="shrink-0 transition-transform duration-150"
          style={{
            color: "var(--label-3)",
            transform: open ? "rotate(180deg)" : "rotate(0deg)",
          }}
        />
      </button>

      <AnimatePresence>
        {open && (
          <motion.div
            role="listbox"
            initial={{ opacity: 0, y: -4, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: -4, scale: 0.97 }}
            transition={{ duration: 0.14, ease: [0.32, 0.72, 0, 1] }}
            className="glass-panel absolute left-0 z-30 mt-1.5 min-w-[180px] overflow-hidden p-1"
          >
            {options.map((opt) => {
              const selected = opt.value === value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onClick={() => {
                    onChange(opt.value);
                    setOpen(false);
                  }}
                  className="flex w-full items-center gap-2 rounded-[7px] px-2.5 py-1.5 text-left text-[13px] transition-colors hover:bg-[color:var(--fill-2)]"
                  style={{ color: selected ? "var(--label)" : "var(--label-2)" }}
                >
                  <Check
                    size={12}
                    className="shrink-0"
                    style={{
                      color: "var(--accent)",
                      opacity: selected ? 1 : 0,
                    }}
                  />
                  <span className="truncate">{opt.label}</span>
                </button>
              );
            })}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}