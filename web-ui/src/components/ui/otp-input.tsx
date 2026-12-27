"use client";

import { useRef } from "react";
import { cn } from "@/lib/utils";

export function OtpInput({
  length = 6,
  value,
  onChange,
  onComplete,
  error = false,
  className,
}: {
  length?: number;
  value: string;
  onChange: (value: string) => void;
  onComplete?: (value: string) => void;
  error?: boolean;
  className?: string;
}) {
  const refs = useRef<(HTMLInputElement | null)[]>([]);
  const chars = Array.from({ length }, (_, i) => value[i] ?? "");

  function commit(next: string) {
    const clean = next.replace(/\D/g, "").slice(0, length);
    onChange(clean);
    if (clean.length === length) onComplete?.(clean);
    return clean;
  }

  function onInput(i: number, v: string) {
    const digits = v.replace(/\D/g, "");
    if (!digits) return;
    const arr = [...chars];
    for (let k = 0; k < digits.length && i + k < length; k++) arr[i + k] = digits[k];
    const clean = commit(arr.join(""));
    refs.current[Math.min(clean.length, length - 1)]?.focus();
  }

  function onKeyDown(i: number, e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Backspace") {
      e.preventDefault();
      const arr = [...chars];
      if (arr[i]) arr[i] = "";
      else if (i > 0) {
        arr[i - 1] = "";
        refs.current[i - 1]?.focus();
      }
      commit(arr.join(""));
    }
    if (e.key === "ArrowLeft") refs.current[i - 1]?.focus();
    if (e.key === "ArrowRight") refs.current[i + 1]?.focus();
  }

  return (
    <div className={cn("flex gap-2", error && "otp-shake", className)} role="group" aria-label="One-time code">
      <style>{`
        @keyframes otp-shake { 20%,60% { transform: translateX(-6px) } 40%,80% { transform: translateX(6px) } }
        .otp-shake { animation: otp-shake .35s ease-in-out }
        @media (prefers-reduced-motion: reduce) { .otp-shake { animation: none } }
      `}</style>
      {chars.map((c, i) => (
        <input
          key={i}
          ref={(el) => {
            refs.current[i] = el;
          }}
          value={c}
          inputMode="numeric"
          autoComplete={i === 0 ? "one-time-code" : "off"}
          aria-label={`Digit ${i + 1}`}
          maxLength={length}
          onChange={(e) => onInput(i, e.target.value)}
          onKeyDown={(e) => onKeyDown(i, e)}
          onFocus={(e) => e.target.select()}
          className={cn(
            "size-12 rounded-xl border bg-background text-center text-xl font-semibold tabular-nums outline-none transition-all",
            "focus:-translate-y-0.5 focus:border-foreground/40 focus:ring-4 focus:ring-ring/15",
            c && "border-foreground/30",
            error && "border-red-500 text-red-500",
          )}
        />
      ))}
    </div>
  );
}

export default OtpInput;
