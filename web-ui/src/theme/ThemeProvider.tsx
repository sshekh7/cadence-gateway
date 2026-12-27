import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";

export type ThemeMode = "dark" | "light" | "system";

export interface AccentPreset {
  id: string;
  label: string;
}

/* Matches CadenceAccentPreset in cadence-ios CadenceTheme.swift.
   Phase 1 default is System Blue (Apple HIG tint); the studio presets
   remain available as the phase-2 "our own touch" identity. */
export const ACCENT_PRESETS: AccentPreset[] = [
  { id: "system-blue", label: "System Blue" },
  { id: "obsidian-gold", label: "Obsidian & Gold" },
  { id: "warm-brass", label: "Warm Brass" },
  { id: "studio-slate", label: "Studio Slate" },
  { id: "vinyl-ruby", label: "Vinyl Ruby" },
  { id: "evergreen", label: "Evergreen" },
];

const THEME_KEY = "cadence.theme";
const ACCENT_KEY = "cadence.accent";

interface ThemeContextValue {
  theme: ThemeMode;
  resolvedTheme: "dark" | "light";
  accent: string;
  setTheme: (mode: ThemeMode) => void;
  setAccent: (accentId: string) => void;
}

const ThemeContext = createContext<ThemeContextValue | null>(null);

function systemPrefersDark(): boolean {
  return window.matchMedia("(prefers-color-scheme: dark)").matches;
}

function readStored<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    if (raw && (allowed as readonly string[]).includes(raw)) return raw as T;
  } catch {
    /* ignore */
  }
  return fallback;
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setThemeState] = useState<ThemeMode>(() =>
    readStored(THEME_KEY, ["dark", "light", "system"] as const, "dark"),
  );
  const [accent, setAccentState] = useState<string>(() =>
    readStored(
      ACCENT_KEY,
      ACCENT_PRESETS.map((p) => p.id),
      "system-blue",
    ),
  );
  const [systemDark, setSystemDark] = useState<boolean>(systemPrefersDark);

  useEffect(() => {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const onChange = (e: MediaQueryListEvent) => setSystemDark(e.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);

  const resolvedTheme: "dark" | "light" =
    theme === "system" ? (systemDark ? "dark" : "light") : theme;

  useEffect(() => {
    const root = document.documentElement;
    root.setAttribute("data-theme", resolvedTheme);
    root.setAttribute("data-accent", accent);
    try {
      localStorage.setItem(THEME_KEY, theme);
      localStorage.setItem(ACCENT_KEY, accent);
    } catch {
      /* ignore */
    }
  }, [theme, accent, resolvedTheme]);

  const setTheme = useCallback((mode: ThemeMode) => setThemeState(mode), []);
  const setAccent = useCallback((id: string) => setAccentState(id), []);

  const value = useMemo(
    () => ({ theme, resolvedTheme, accent, setTheme, setAccent }),
    [theme, resolvedTheme, accent, setTheme, setAccent],
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) throw new Error("useTheme must be used inside ThemeProvider");
  return ctx;
}