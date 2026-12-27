import { Menu, Search } from "lucide-react";

/* macOS window-title convention: short title in the unified toolbar. */
const TITLES: Record<string, string> = {
  overview: "Home",
  history: "Listening History",
  library: "Library",
  taste: "Your Taste",
  connect: "Import Music",
  settings: "Settings",
  theme: "Appearance",
  search: "Search & Download",
};

const IS_MAC =
  typeof navigator !== "undefined" &&
  /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);

export function TopBar({
  route,
  onOpenPalette,
  onOpenNav,
}: {
  route: string;
  onOpenPalette: () => void;
  onOpenNav: () => void;
}) {
  return (
    <header
      className="glass no-select sticky top-0 z-20 flex h-[52px] shrink-0 items-center gap-3 px-4"
      style={{ borderBottom: "1px solid var(--border)" }}
    >
      <button
        onClick={onOpenNav}
        className="btn-ghost grid h-8 w-8 shrink-0 place-items-center rounded-[8px] md:hidden"
        title="Open navigation"
        aria-label="Open navigation"
      >
        <Menu size={16} strokeWidth={1.8} />
      </button>

      <h1 className="t-title2" style={{ color: "var(--label)" }}>
        {TITLES[route] ?? "Cadence"}
      </h1>

      {/* draggable strip for the Tauri overlay titlebar */}
      <div className="min-w-0 flex-1" data-tauri-drag-region />

      <button
        onClick={onOpenPalette}
        className="hidden h-8 w-[220px] items-center gap-2 rounded-[8px] px-2.5 text-left text-[13px] transition-[filter] hover:brightness-110 sm:flex"
        style={{ background: "var(--fill-2)", color: "var(--label-2)" }}
        title="Search pages and actions"
      >
        <Search size={14} strokeWidth={1.8} />
        <span className="flex-1 truncate">Search</span>
        <span className="kbd">
          {IS_MAC ? "⌘" : "Ctrl"} K
        </span>
      </button>

      <button
        onClick={onOpenPalette}
        className="btn-ghost grid h-8 w-8 shrink-0 place-items-center rounded-[8px] sm:hidden"
        title="Search"
        aria-label="Search"
      >
        <Search size={15} strokeWidth={1.8} />
      </button>
    </header>
  );
}