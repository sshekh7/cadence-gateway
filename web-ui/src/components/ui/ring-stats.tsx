"use client";

import { useEffect, useRef } from "react";
import { animate, motion, useInView, useMotionValue, useTransform } from "motion/react";
import { cn } from "@/lib/utils";

export interface RingStat {
  label: string;
  /** 0 to 100: how full the ring gets. */
  percent: number;
  /** Number shown in the middle; defaults to the percent. */
  value?: number;
  suffix?: string;
  caption?: string;
  color?: string;
}

const DEFAULTS: RingStat[] = [
  { label: "Leads answered", percent: 94, suffix: "%", caption: "within 60 seconds", color: "#22c55e" },
  { label: "Bookings automated", percent: 78, value: 1240, caption: "this month", color: "#3b82f6" },
  { label: "Invoices paid on time", percent: 87, suffix: "%", caption: "up from 61%", color: "#f59e0b" },
  { label: "Customer rating", percent: 96, value: 4.8, suffix: "/5", caption: "312 reviews", color: "#ec4899" },
];

const R = 52;
const C = 2 * Math.PI * R;

function Ring({ stat, delay }: { stat: RingStat; delay: number }) {
  const ref = useRef<HTMLDivElement>(null);
  const run = useInView(ref, { once: true, amount: 0.5 });
  const p = useMotionValue(0);
  const target = stat.value ?? stat.percent;
  const decimals = Number.isInteger(target) ? 0 : 1;
  const dash = useTransform(p, (v) => `${(v / 100) * C} ${C}`);
  const shown = useTransform(p, (v) => ((v / stat.percent) * target).toFixed(decimals));

  useEffect(() => {
    if (!run) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const controls = animate(p, stat.percent, { duration: reduce ? 0 : 1.6, delay: reduce ? 0 : delay, ease: [0.22, 1, 0.36, 1] });
    return () => controls.stop();
  }, [run, stat.percent, delay, p]);

  const color = stat.color ?? "currentColor";
  return (
    <div ref={ref} className="flex flex-col items-center rounded-[14px] border bg-card p-6 text-center shadow-sm">
      <div className="relative size-36">
        <svg viewBox="0 0 120 120" className="size-full -rotate-90" aria-hidden="true">
          <circle cx="60" cy="60" r={R} fill="none" stroke="currentColor" strokeWidth="10" className="text-muted" />
          <motion.circle
            cx="60"
            cy="60"
            r={R}
            fill="none"
            stroke={color}
            strokeWidth="10"
            strokeLinecap="round"
            style={{ strokeDasharray: dash, filter: `drop-shadow(0 0 6px ${color}55)` }}
          />
        </svg>
        <div className="absolute inset-0 grid place-items-center">
          <span className="font-display text-3xl font-bold tracking-tight tabular-nums">
            <motion.span>{shown}</motion.span>
            <span className="text-lg text-muted-foreground">{stat.suffix}</span>
          </span>
        </div>
      </div>
      <div className="mt-4 font-semibold">{stat.label}</div>
      {stat.caption && <div className="mt-0.5 text-sm text-muted-foreground">{stat.caption}</div>}
    </div>
  );
}

/** Stat cards with rings that fill and numbers that count up the first time each card scrolls into view. */
export function RingStats({ stats = DEFAULTS, className }: { stats?: RingStat[]; className?: string }) {
  return (
    <div className={cn("grid w-full max-w-5xl gap-4 sm:grid-cols-2 lg:grid-cols-4", className)}>
      {stats.map((s, i) => (
        <Ring key={s.label} stat={s} delay={(i % 4) * 0.12} />
      ))}
    </div>
  );
}

export default RingStats;
