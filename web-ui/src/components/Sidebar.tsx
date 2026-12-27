import {
  Activity,
  ArrowLeftRight,
  Clock,
  ListMusic,
  Palette,
  Radar,
  Search,
  SlidersHorizontal,
  Smartphone,
} from "lucide-react";
import type { RouteName } from "../hooks/useHashRoute";
import CollapsibleSidebar from "./ui/collapsible-sidebar";

interface SidebarProps {
  route: RouteName;
  navigate: (r: RouteName) => void;
  gatewayOnline: boolean;
  onOpenPairing: () => void;
}

const NAV_ITEMS: { id: RouteName; label: string; icon: typeof Activity }[] = [
  { id: "overview", label: "Home", icon: Activity },
  { id: "history", label: "Listening History", icon: Clock },
  { id: "search", label: "Search & Download", icon: Search },
  { id: "library", label: "Library", icon: ListMusic },
  { id: "taste", label: "Your Taste", icon: Radar },
  { id: "connect", label: "Import Music", icon: ArrowLeftRight },
  { id: "settings", label: "Settings", icon: SlidersHorizontal },
];

/* Tauri overlay titlebar puts traffic lights over the sidebar top. */
const IS_TAURI =
  typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;

/* Collapsible sidebar (MC2 UI) carrying the Cadence brand, nav and footer.
   The `glass` class keeps the frosted-material look; the collapse toggle
   ships with the component. */
export function Sidebar({ route, navigate, gatewayOnline, onOpenPairing }: SidebarProps) {
  const current = NAV_ITEMS.find((i) => i.id === route);

  const brand = (
    <div
      className="flex items-center gap-2"
      style={IS_TAURI ? { paddingLeft: 76 } : undefined}
    >
      <img
        src="/cadence-icon.png"
        alt="Cadence"
        className="h-[18px] w-[18px] rounded-[5px]"
        style={{ boxShadow: "var(--shadow-0)" }}
      />
      <span className="t-title3" style={{ color: "var(--label)" }}>
        Cadence
      </span>
    </div>
  );

  const footer = (
    <div className="flex flex-col gap-2.5">
      <div className="flex items-center gap-1.5">
        <button onClick={onOpenPairing} className="btn min-w-0 flex-1">
          <Smartphone size={14} strokeWidth={1.8} />
          Pair iOS Device
        </button>
        <button
          onClick={() => navigate("theme")}
          title="Appearance & Theme"
          aria-label="Appearance & Theme"
          aria-current={route === "theme" ? "page" : undefined}
          className="btn shrink-0 px-2.5"
          style={
            route === "theme"
              ? {
                  background: "var(--accent)",
                  color: "var(--accent-contrast)",
                  borderColor: "transparent",
                }
              : undefined
          }
        >
          <Palette size={14} strokeWidth={1.8} />
        </button>
      </div>

      <div
        className="t-footnote flex items-center gap-2"
        style={{ color: "var(--label-2)" }}
      >
        <span
          className="inline-block h-2 w-2 shrink-0 rounded-full"
          style={{
            background: gatewayOnline ? "var(--sys-green)" : "var(--sys-red)",
          }}
        />
        Music Server {gatewayOnline ? "online" : "offline"}
      </div>
    </div>
  );

  return (
    <CollapsibleSidebar
      className="glass no-select"
      brand={brand}
      sections={[
        {
          links: NAV_ITEMS.map(({ label, icon }) => ({ label, icon })),
        },
      ]}
      footer={footer}
      active={current?.label}
      onSelect={(label) => {
        const item = NAV_ITEMS.find((i) => i.label === label);
        if (item) navigate(item.id);
      }}
    />
  );
}