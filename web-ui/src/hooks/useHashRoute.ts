import { useEffect, useState, useCallback } from "react";

export type RouteName =
  | "overview"
  | "history"
  | "library"
  | "taste"
  | "connect"
  | "settings"
  | "theme"
  | "search";

const VALID: RouteName[] = [
  "overview",
  "history",
  "library",
  "taste",
  "connect",
  "settings",
  "theme",
  "search",
];

function parseHash(): RouteName {
  const raw = window.location.hash.replace(/^#\/?/, "").split("?")[0];
  return (VALID as string[]).includes(raw) ? (raw as RouteName) : "overview";
}

/** Minimal hash-based router (works identically in browser and Tauri webview). */
export function useHashRoute(): { route: RouteName; navigate: (r: RouteName) => void } {
  const [route, setRoute] = useState<RouteName>(parseHash);

  useEffect(() => {
    const onHash = () => setRoute(parseHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  const navigate = useCallback((r: RouteName) => {
    window.location.hash = `/${r}`;
  }, []);

  return { route, navigate };
}