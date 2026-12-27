"use client";

import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

export interface Stat {
  value: number;
  label: string;
  prefix?: string;
  suffix?: string;
  decimals?: number;
}

const DEFAULT_STATS: Stat[] = [
  { value: 12.4, suffix: "k", label: "Teams shipping", decimals: 1 },
  { value: 99.98, suffix: "%", label: "Uptime last year", decimals: 2 },
  { value: 38, suffix: "ms", label: "Median response" },
  { value: 4.9, prefix: "★ ", label: "Average rating", decimals: 1 },
];

function useInView<T extends Element>() {
  const ref = useRef<T>(null);
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const io = new IntersectionObserver(([e]) => {
      if (e.isIntersecting) {
        setSeen(true);
        io.disconnect();
      }
    });
    io.observe(el);
    return () => io.disconnect();
  }, []);
  return [ref, seen] as const;
}

function Counter({ stat, start, duration }: { stat: Stat; start: boolean; duration: number }) {
  const [n, setN] = useState(0);
  useEffect(() => {
    if (!start) return;
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let raf = 0;
    const t0 = performance.now();
    const tick = (t: number) => {
      const p = reduce ? 1 : Math.min(1, (t - t0) / duration);
      setN(stat.value * (1 - Math.pow(1 - p, 3)));
      if (p < 1) raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [start, stat.value, duration]);
  return (
    <span className="tabular-nums">
      {stat.prefix}
      {n.toFixed(stat.decimals ?? 0)}
      {stat.suffix}
    </span>
  );
}

export function CountUpStats({
  stats = DEFAULT_STATS,
  duration = 1800,
  className,
}: {
  stats?: Stat[];
  /** Milliseconds for each number to reach its value. */
  duration?: number;
  className?: string;
}) {
  const [ref, seen] = useInView<HTMLDListElement>();
  return (
    <dl
      ref={ref}
      className={cn("mx-auto grid w-full max-w-4xl grid-cols-2 gap-px overflow-hidden rounded-2xl border bg-border md:grid-cols-4", className)}
    >
      {stats.map((s) => (
        <div key={s.label} className="flex flex-col gap-0.5 bg-card px-5 py-4">
          <dd className="text-[26px] font-semibold leading-9 tracking-tight">
            <Counter stat={s} start={seen} duration={duration} />
          </dd>
          <dt className="text-[13px] text-muted-foreground">{s.label}</dt>
        </div>
      ))}
    </dl>
  );
}

export default CountUpStats;
