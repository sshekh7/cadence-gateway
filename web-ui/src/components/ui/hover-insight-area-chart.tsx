"use client";

import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { TrendingDown, TrendingUp } from "lucide-react";
import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent,
} from "react";
import { cn } from "@/lib/utils";

export interface ChartSeries {
  key: string;
  label: string;
  /** Any CSS colour. Theme tokens like "var(--chart-2)" follow light and dark mode. */
  color: string;
}

export interface ChartDatum {
  label: string;
  values: Record<string, number>;
}

export interface ChartRange {
  label: string;
  /** How many of the most recent points to show. */
  points: number;
}

export interface HoverInsightAreaChartProps {
  title?: string;
  description?: string;
  data?: ChartDatum[];
  series?: ChartSeries[];
  ranges?: ChartRange[];
  /** Format numbers on the axis and in the tooltip. */
  formatValue?: (v: number) => string;
  height?: number;
  className?: string;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];
const DAYS_IN = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];

function buildDefaultData(): ChartDatum[] {
  const out: ChartDatum[] = [];
  let month = 3;
  let day = 1;
  for (let i = 0; i < 90; i++) {
    const wave = Math.sin(i / 6.5) * 0.18 + Math.sin(i / 2.1) * 0.08;
    const weekend = i % 7 === 5 || i % 7 === 6 ? -0.16 : 0;
    const trend = i / 90;
    out.push({
      label: `${MONTHS[month]} ${day}`,
      values: {
        desktop: Math.round(2400 * (1 + wave + weekend + trend * 0.45)),
        mobile: Math.round(
          1650 *
            (1 +
              wave * 1.3 -
              weekend * 0.6 +
              trend * 0.7 +
              Math.cos(i / 3.3) * 0.07),
        ),
      },
    });
    day += 1;
    if (day > DAYS_IN[month]) {
      day = 1;
      month = (month + 1) % 12;
    }
  }
  return out;
}

const DEFAULT_DATA = buildDefaultData();
const DEFAULT_SERIES: ChartSeries[] = [
  { key: "desktop", label: "Desktop", color: "var(--chart-2)" },
  { key: "mobile", label: "Mobile", color: "var(--chart-3)" },
];
const DEFAULT_RANGES: ChartRange[] = [
  { label: "90 days", points: 90 },
  { label: "30 days", points: 30 },
  { label: "7 days", points: 7 },
];

const compact = (v: number) =>
  v >= 1_000_000
    ? `${(v / 1_000_000).toFixed(1)}M`
    : v >= 1000
      ? `${(v / 1000).toFixed(v >= 10_000 ? 0 : 1)}k`
      : `${Math.round(v)}`;

function niceMax(v: number) {
  if (v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / p;
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10;
  return step * p;
}

function smoothPath(pts: [number, number][]) {
  if (!pts.length) return "";
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length; i++) {
    const [x0, y0] = pts[i - 1];
    const [x1, y1] = pts[i];
    const mx = (x0 + x1) / 2;
    d += ` C${mx},${y0} ${mx},${y1} ${x1},${y1}`;
  }
  return d;
}

const PAD = { top: 16, right: 12, bottom: 28, left: 44 };

/** A theme-aware SVG area chart card with range tabs, toggleable series and a tooltip that follows the pointer or arrow keys. */
export default function HoverInsightAreaChart({
  title = "Website visitors",
  description = "Unique visitors by device, last 90 days",
  data = DEFAULT_DATA,
  series = DEFAULT_SERIES,
  ranges = DEFAULT_RANGES,
  formatValue = (v) => v.toLocaleString("en-US"),
  height = 280,
  className,
}: HoverInsightAreaChartProps) {
  const reduce = useReducedMotion();
  const uid = useId().replace(/:/g, "");
  const boxRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(640);
  const [range, setRange] = useState(0);
  const [hidden, setHidden] = useState<string[]>([]);
  const [active, setActive] = useState<number | null>(null);

  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const ro = new ResizeObserver(([entry]) =>
      setWidth(Math.max(240, Math.round(entry.contentRect.width))),
    );
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const shown = useMemo(
    () =>
      data.slice(-Math.min(ranges[range]?.points ?? data.length, data.length)),
    [data, ranges, range],
  );
  const visible = series.filter((s) => !hidden.includes(s.key));
  const innerW = width - PAD.left - PAD.right;
  const innerH = height - PAD.top - PAD.bottom;
  const maxV = niceMax(
    Math.max(
      1,
      ...shown.flatMap((d) => visible.map((s) => d.values[s.key] ?? 0)),
    ),
  );
  const x = (i: number) =>
    PAD.left +
    (shown.length < 2 ? innerW / 2 : (i / (shown.length - 1)) * innerW);
  const y = (v: number) => PAD.top + innerH - (v / maxV) * innerH;
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((t) => t * maxV);
  const labelEvery = Math.max(
    1,
    Math.ceil(shown.length / Math.max(2, Math.floor(innerW / 80))),
  );
  const xTicks: number[] = [];
  for (let i = 0; i < shown.length; i += labelEvery) xTicks.push(i);
  if (shown.length > 1 && xTicks[xTicks.length - 1] !== shown.length - 1) {
    if (shown.length - 1 - xTicks[xTicks.length - 1] < labelEvery * 0.7)
      xTicks.pop();
    xTicks.push(shown.length - 1);
  }

  const totals = series.map((s) => {
    const sum = shown.reduce((a, d) => a + (d.values[s.key] ?? 0), 0);
    const half = Math.floor(shown.length / 2);
    const first = shown
      .slice(0, half)
      .reduce((a, d) => a + (d.values[s.key] ?? 0), 0);
    const second = shown
      .slice(shown.length - half)
      .reduce((a, d) => a + (d.values[s.key] ?? 0), 0);
    return { ...s, sum, change: first ? ((second - first) / first) * 100 : 0 };
  });

  const pickIndex = (clientX: number) => {
    const rect = boxRef.current?.getBoundingClientRect();
    if (!rect || shown.length === 0) return;
    const rel = (clientX - rect.left - PAD.left) / innerW;
    setActive(
      Math.min(
        shown.length - 1,
        Math.max(0, Math.round(rel * (shown.length - 1))),
      ),
    );
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const last = shown.length - 1;
    if (e.key === "ArrowRight") setActive((a) => Math.min(last, (a ?? -1) + 1));
    else if (e.key === "ArrowLeft")
      setActive((a) => Math.max(0, (a ?? last + 1) - 1));
    else if (e.key === "Home") setActive(0);
    else if (e.key === "End") setActive(last);
    else if (e.key === "Escape") setActive(null);
    else return;
    e.preventDefault();
  };

  const toggleSeries = (key: string) =>
    setHidden((h) =>
      h.includes(key)
        ? h.filter((k) => k !== key)
        : h.length + 1 >= series.length
          ? h
          : [...h, key],
    );

  const activeDatum = active !== null ? shown[active] : null;
  const tipLeft = active !== null ? x(active) : 0;
  const flip = tipLeft > width * 0.62;
  const drawKey = `${range}-${hidden.join(",")}`;

  return (
    <section
      className={cn(
        "w-full max-w-3xl rounded-3xl border bg-card text-card-foreground",
        className,
      )}
      aria-labelledby={`${uid}-t`}
    >
      <header className="flex flex-col gap-4 border-b p-5 sm:flex-row sm:items-start sm:justify-between sm:p-6">
        <div>
          <h3 id={`${uid}-t`} className="text-base font-semibold">
            {title}
          </h3>
          <p className="mt-0.5 text-sm text-muted-foreground">{description}</p>
        </div>
        <div
          role="tablist"
          aria-label="Time range"
          className="inline-flex shrink-0 self-start rounded-full border bg-muted p-1"
        >
          {ranges.map((r, i) => (
            <button
              key={r.label}
              type="button"
              role="tab"
              aria-selected={range === i}
              onClick={() => {
                setRange(i);
                setActive(null);
              }}
              className={cn(
                "relative rounded-full px-3 py-1 text-xs font-medium outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring",
                range === i
                  ? "text-foreground"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {range === i && (
                <motion.span
                  layoutId={`${uid}-range`}
                  className="absolute inset-0 rounded-full bg-background shadow-sm"
                  transition={
                    reduce
                      ? { duration: 0 }
                      : { type: "spring", stiffness: 500, damping: 36 }
                  }
                />
              )}
              <span className="relative">{r.label}</span>
            </button>
          ))}
        </div>
      </header>

      <div
        className="grid border-b"
        style={{
          gridTemplateColumns: `repeat(${Math.max(1, totals.length)}, minmax(0, 1fr))`,
        }}
      >
        {totals.map((t, i) => {
          const off = hidden.includes(t.key);
          const up = t.change >= 0;
          return (
            <button
              key={t.key}
              type="button"
              aria-pressed={!off}
              onClick={() => toggleSeries(t.key)}
              className={cn(
                "flex flex-col items-start gap-1 px-5 py-4 text-left outline-none transition-colors hover:bg-muted/60 focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset sm:px-6",
                i > 0 && "border-l",
                off && "opacity-45",
              )}
            >
              <span className="flex items-center gap-2 text-xs text-muted-foreground">
                <span
                  className="size-2.5 rounded-[3px]"
                  style={{ background: t.color }}
                  aria-hidden
                />
                {t.label}
              </span>
              <span className="text-xl font-semibold tracking-tight tabular-nums sm:text-2xl">
                {formatValue(t.sum)}
              </span>
              <span
                className={cn(
                  "inline-flex items-center gap-1 text-xs font-medium",
                  up
                    ? "text-emerald-600 dark:text-emerald-400"
                    : "text-destructive",
                )}
              >
                {up ? (
                  <TrendingUp className="size-3.5" aria-hidden />
                ) : (
                  <TrendingDown className="size-3.5" aria-hidden />
                )}
                {up ? "+" : ""}
                {t.change.toFixed(1)}% vs first half
              </span>
            </button>
          );
        })}
      </div>

      <div className="p-3 sm:p-5">
        <div
          ref={boxRef}
          tabIndex={0}
          role="group"
          aria-label={`${title} chart. Use left and right arrow keys to read each point.`}
          aria-describedby={`${uid}-live`}
          onKeyDown={onKeyDown}
          onPointerMove={(e: PointerEvent<HTMLDivElement>) =>
            pickIndex(e.clientX)
          }
          onPointerDown={(e: PointerEvent<HTMLDivElement>) =>
            pickIndex(e.clientX)
          }
          onPointerLeave={() => setActive(null)}
          onBlur={() => setActive(null)}
          className="relative w-full touch-pan-y rounded-2xl outline-none focus-visible:ring-2 focus-visible:ring-ring"
          style={{ height }}
        >
          <svg
            width={width}
            height={height}
            viewBox={`0 0 ${width} ${height}`}
            className="block max-w-full overflow-visible"
            aria-hidden
          >
            <defs>
              {series.map((s) => (
                <linearGradient
                  key={s.key}
                  id={`${uid}-g-${s.key}`}
                  x1="0"
                  y1="0"
                  x2="0"
                  y2="1"
                >
                  <stop offset="0%" stopColor={s.color} stopOpacity={0.32} />
                  <stop offset="100%" stopColor={s.color} stopOpacity={0.02} />
                </linearGradient>
              ))}
            </defs>

            {ticks.map((t) => (
              <g key={t}>
                <line
                  x1={PAD.left}
                  x2={width - PAD.right}
                  y1={y(t)}
                  y2={y(t)}
                  stroke="var(--border)"
                  strokeDasharray={t === 0 ? undefined : "3 4"}
                />
                <text
                  x={PAD.left - 10}
                  y={y(t)}
                  dy="0.32em"
                  textAnchor="end"
                  className="fill-muted-foreground text-[11px] tabular-nums"
                >
                  {compact(t)}
                </text>
              </g>
            ))}

            {xTicks.map((i) => (
              <text
                key={shown[i].label + i}
                x={x(i)}
                y={height - 8}
                textAnchor={
                  i === 0 ? "start" : i === shown.length - 1 ? "end" : "middle"
                }
                className="fill-muted-foreground text-[11px]"
              >
                {shown[i].label}
              </text>
            ))}

            <AnimatePresence initial={false}>
              {visible.map((s) => {
                const pts = shown.map(
                  (d, i) => [x(i), y(d.values[s.key] ?? 0)] as [number, number],
                );
                const line = smoothPath(pts);
                const area = `${line} L${x(shown.length - 1)},${y(0)} L${x(0)},${y(0)} Z`;
                return (
                  <motion.g
                    key={`${s.key}-${drawKey}`}
                    initial={{ opacity: 0 }}
                    animate={{ opacity: 1 }}
                    exit={{ opacity: 0 }}
                    transition={{ duration: reduce ? 0 : 0.3 }}
                  >
                    <motion.path
                      d={area}
                      fill={`url(#${uid}-g-${s.key})`}
                      initial={reduce ? false : { opacity: 0 }}
                      animate={{ opacity: 1 }}
                      transition={{ duration: 0.6, delay: 0.25 }}
                    />
                    <motion.path
                      d={line}
                      fill="none"
                      stroke={s.color}
                      strokeWidth={2}
                      strokeLinecap="round"
                      initial={reduce ? false : { pathLength: 0 }}
                      animate={{ pathLength: 1 }}
                      transition={{ duration: 0.9, ease: [0.22, 1, 0.36, 1] }}
                    />
                  </motion.g>
                );
              })}
            </AnimatePresence>

            {activeDatum && active !== null && (
              <g>
                <line
                  x1={x(active)}
                  x2={x(active)}
                  y1={PAD.top}
                  y2={PAD.top + innerH}
                  stroke="var(--foreground)"
                  strokeOpacity={0.25}
                />
                {visible.map((s) => (
                  <circle
                    key={s.key}
                    cx={x(active)}
                    cy={y(activeDatum.values[s.key] ?? 0)}
                    r={4.5}
                    fill="var(--card)"
                    stroke={s.color}
                    strokeWidth={2.5}
                  />
                ))}
              </g>
            )}
          </svg>

          <AnimatePresence>
            {activeDatum && (
              <motion.div
                key="tip"
                initial={reduce ? { opacity: 0 } : { opacity: 0, scale: 0.96 }}
                animate={{ opacity: 1, scale: 1, left: tipLeft }}
                exit={{ opacity: 0 }}
                transition={
                  reduce
                    ? { duration: 0 }
                    : {
                        left: { type: "spring", stiffness: 600, damping: 45 },
                        default: { duration: 0.12 },
                      }
                }
                className="pointer-events-none absolute top-2 z-10"
              >
                <div
                  className={cn(
                    "min-w-40 rounded-xl",
                    flip ? "-translate-x-[calc(100%+14px)]" : "translate-x-3.5",
                  )}
                >
                  <div className="rounded-xl border bg-popover px-3 py-2.5 text-popover-foreground shadow-lg">
                    <p className="text-xs font-semibold">{activeDatum.label}</p>
                    <ul className="mt-1.5 space-y-1">
                      {visible.map((s) => (
                        <li
                          key={s.key}
                          className="flex items-center justify-between gap-4 text-xs"
                        >
                          <span className="flex items-center gap-1.5 text-muted-foreground">
                            <span
                              className="size-2 rounded-full"
                              style={{ background: s.color }}
                              aria-hidden
                            />
                            {s.label}
                          </span>
                          <span className="font-semibold tabular-nums">
                            {formatValue(activeDatum.values[s.key] ?? 0)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              </motion.div>
            )}
          </AnimatePresence>
        </div>
        <p id={`${uid}-live`} className="sr-only" aria-live="polite">
          {activeDatum
            ? `${activeDatum.label}: ${visible.map((s) => `${s.label} ${formatValue(activeDatum.values[s.key] ?? 0)}`).join(", ")}`
            : ""}
        </p>
      </div>
    </section>
  );
}
