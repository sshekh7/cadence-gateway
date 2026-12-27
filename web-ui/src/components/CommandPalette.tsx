import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  ArrowLeftRight,
  Clock,
  ListMusic,
  Palette,
  Radar,
  Search,
  SlidersHorizontal,
  CornerDownLeft,
} from "lucide-react";
import type { RouteName } from "../hooks/useHashRoute";

export interface PaletteAction {
  id: string;
  label: string;
  hint?: string;
  icon: typeof Activity;
  /** Receives the current palette query text (may be empty). */
  run: (query: string) => void;
}

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  navigate: (r: RouteName) => void;
  actions: PaletteAction[];
}

export function CommandPalette({ open, onClose, navigate, actions }: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);

  const navItems: PaletteAction[] = useMemo(
    () => [
      { id: "nav-overview", label: "Go to Home", icon: Activity, run: () => navigate("overview") },
      { id: "nav-history", label: "Go to Listening History", icon: Clock, run: () => navigate("history") },
      { id: "nav-search", label: "Go to Search & Download", icon: Search, run: () => navigate("search") },
      { id: "nav-library", label: "Go to Library", icon: ListMusic, run: () => navigate("library") },
      { id: "nav-taste", label: "Go to Your Taste", icon: Radar, run: () => navigate("taste") },
      { id: "nav-connect", label: "Go to Import Music", icon: ArrowLeftRight, run: () => navigate("connect") },
      { id: "nav-settings", label: "Go to Settings", icon: SlidersHorizontal, run: () => navigate("settings") },
      { id: "nav-theme", label: "Go to Appearance", icon: Palette, run: () => navigate("theme") },
    ],
    [navigate],
  );

  const items = useMemo(() => {
    const q = query.trim().toLowerCase();
    const all = [...navItems, ...actions];
    const filtered = q
      ? all.filter(
          (a) => a.label.toLowerCase().includes(q) || (a.hint ?? "").toLowerCase().includes(q),
        )
      : all;
    // Always offer a taste-DB search for the current query text.
    if (query.trim()) {
      const qVal = query.trim();
      filtered.push({
        id: "taste-search",
        label: `Search your taste for “${qVal}”`,
        hint: "Your Taste",
        icon: Search,
        run: () => {
          try {
            sessionStorage.setItem("cadence_pending_taste_search", qVal);
          } catch {
            /* ignore */
          }
          navigate("taste");
          window.dispatchEvent(new CustomEvent("cadence:taste-search", { detail: qVal }));
        },
      });
    }
    return filtered;
  }, [query, navItems, actions, navigate]);

  const runItem = useCallback(
    (item: PaletteAction) => {
      item.run(query.trim());
      onClose();
    },
    [query, onClose],
  );

  useEffect(() => {
    if (open) {
      setQuery("");
      setSelected(0);
      setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        setSelected((s) => Math.min(items.length - 1, s + 1));
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setSelected((s) => Math.max(0, s - 1));
      } else if (e.key === "Enter") {
        e.preventDefault();
        const item = items[selected];
        if (item) runItem(item);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, items, selected, onClose, runItem]);

  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Command Palette"
      className="fixed inset-0 z-50 flex items-start justify-center pt-[18vh]"
      style={{ background: "rgba(0,0,0,0.34)", backdropFilter: "blur(4px)" }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="glass-panel anim-pop w-[560px] max-w-[92vw] overflow-hidden"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div
          className="flex h-12 items-center gap-2.5 px-4"
          style={{ borderBottom: "1px solid var(--border)" }}
        >
          <Search size={16} strokeWidth={1.8} style={{ color: "var(--label-3)" }} />
          <input
            ref={inputRef}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelected(0);
            }}
            placeholder="Search pages and actions…"
            className="min-w-0 flex-1 bg-transparent text-[15px] outline-none placeholder:text-[var(--label-3)]"
            style={{ color: "var(--label)", boxShadow: "none" }}
          />
        </div>
        <div className="max-h-[320px] overflow-y-auto p-1.5">
          {items.length === 0 && (
            <div
              className="t-footnote px-3 py-6 text-center"
              style={{ color: "var(--label-2)" }}
            >
              No matches
            </div>
          )}
          {items.map((item, idx) => {
            const Icon = item.icon;
            const active = idx === selected;
            return (
              <button
                key={item.id}
                onClick={() => runItem(item)}
                onMouseEnter={() => setSelected(idx)}
                className="flex h-9 w-full items-center gap-2.5 rounded-[8px] px-2.5 text-left text-[13px] transition-colors"
                style={{
                  background: active ? "var(--accent)" : "transparent",
                  color: active ? "var(--accent-contrast)" : "var(--label)",
                }}
              >
                <Icon
                  size={15}
                  strokeWidth={1.8}
                  style={{
                    color: active ? "var(--accent-contrast)" : "var(--label-2)",
                  }}
                />
                <span className="flex-1 truncate">{item.label}</span>
                {item.hint && (
                  <span
                    className="t-caption"
                    style={{ color: active ? "rgba(255,255,255,0.75)" : "var(--label-3)" }}
                  >
                    {item.hint}
                  </span>
                )}
                {active && (
                  <CornerDownLeft size={13} style={{ color: "var(--accent-contrast)" }} />
                )}
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}