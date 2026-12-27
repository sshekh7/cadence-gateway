import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { Sidebar } from "./Sidebar";
import { TopBar } from "./TopBar";
import { CommandPalette, type PaletteAction } from "./CommandPalette";
import { PairingModal } from "./PairingModal";
import { useHashRoute, type RouteName } from "../hooks/useHashRoute";
import { api } from "../api/client";
import { LogStreamProvider } from "../api/store";
import { Trash2, RotateCcw, Gauge, Check, AlertTriangle, Info } from "lucide-react";

/* Lightweight toast channel used by palette quick actions. */
interface Toast {
  id: number;
  message: string;
  tone: "info" | "success" | "error";
}
const ToastContext = createContext<(message: string, tone?: Toast["tone"]) => void>(() => {});
export const useToast = () => useContext(ToastContext);

let toastSeq = 0;

interface AppShellProps {
  children: ReactNode;
}

export function AppShell({ children }: AppShellProps) {
  const { route, navigate } = useHashRoute();
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [pairingOpen, setPairingOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const [gatewayOnline, setGatewayOnline] = useState(false);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const mainRef = useRef<HTMLElement>(null);

  useEffect(() => {
    mainRef.current?.scrollTo({ top: 0 });
  }, [route]);

  useEffect(() => {
    setNavOpen(false);
  }, [route]);

  const toast = useCallback((message: string, tone: Toast["tone"] = "info") => {
    const id = ++toastSeq;
    setToasts((prev) => [...prev.slice(-3), { id, message, tone }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 3200);
  }, []);

  useEffect(() => {
    let cancelled = false;
    const check = () =>
      api
        .cadenceStatus()
        .then(() => !cancelled && setGatewayOnline(true))
        .catch(() => !cancelled && setGatewayOnline(false));
    check();
    const id = setInterval(check, 30_000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((o) => !o);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const closePalette = useCallback(() => setPaletteOpen(false), []);
  const closePairing = useCallback(() => setPairingOpen(false), []);

  const quickActions = useMemo<PaletteAction[]>(
    () => [
      {
        id: "act-purge-track",
        label: "Purge track cache & re-resolve",
        hint: "type a song name first",
        icon: Trash2,
        run: (query) => {
          if (!query) {
            toast("Type a song name, then pick this action", "info");
            return;
          }
          api
            .purgeTrack(query)
            .then((res) =>
              toast(
                res.reResolved
                  ? `Purged & re-resolved from ${res.newSource ?? "upstream"}`
                  : "Purged (no new source resolved)",
                res.reResolved ? "success" : "info",
              ),
            )
            .catch((e) => toast(e instanceof Error ? e.message : "Purge failed", "error"));
        },
      },
      {
        id: "act-clear-precache",
        label: "Clear precache queue",
        hint: "quick action",
        icon: Gauge,
        run: () => {
          api
            .clearPrecache()
            .then(() => toast("Precache queue cleared", "success"))
            .catch((e) => toast(e instanceof Error ? e.message : "Clear failed", "error"));
        },
      },
      {
        id: "act-restart-navidrome",
        label: "Restart Navidrome",
        hint: "quick action",
        icon: RotateCcw,
        run: () => {
          api
            .controlNavidrome("stop")
            .then(() => api.controlNavidrome("start"))
            .then(() => toast("Navidrome restarted", "success"))
            .catch((e) => toast(e instanceof Error ? e.message : "Navidrome restart failed", "error"));
        },
      },
    ],
    [toast],
  );

  const toastTone = (tone: Toast["tone"]) =>
    tone === "success"
      ? "var(--sys-green)"
      : tone === "error"
        ? "var(--sys-red)"
        : "var(--sys-blue)";

  return (
    <ToastContext.Provider value={toast}>
      <LogStreamProvider>
      <div className="flex h-full" style={{ background: "var(--bg-canvas)" }}>
        {/* Desktop sidebar */}
        <div className="hidden h-full md:block">
          <Sidebar
            route={route}
            navigate={navigate}
            gatewayOnline={gatewayOnline}
            onOpenPairing={() => setPairingOpen(true)}
          />
        </div>

        {/* Mobile slide-over navigation */}
        {navOpen && (
          <>
            <div
              className="fixed inset-0 z-40 bg-black/45 md:hidden"
              onClick={() => setNavOpen(false)}
              aria-hidden
            />
            <div className="drawer-in fixed inset-y-0 left-0 z-50 md:hidden">
              <Sidebar
                route={route}
                navigate={(r) => {
                  navigate(r);
                  setNavOpen(false);
                }}
                gatewayOnline={gatewayOnline}
                onOpenPairing={() => {
                  setPairingOpen(true);
                  setNavOpen(false);
                }}
              />
            </div>
          </>
        )}

        <div className="flex min-w-0 flex-1 flex-col">
          <TopBar
            route={route}
            onOpenPalette={() => setPaletteOpen(true)}
            onOpenNav={() => setNavOpen(true)}
          />
          <main ref={mainRef} className="min-h-0 flex-1 overflow-y-auto">
            {children}
          </main>
        </div>
        <CommandPalette
          open={paletteOpen}
          onClose={closePalette}
          navigate={(r: RouteName) => navigate(r)}
          actions={quickActions}
        />
        <PairingModal open={pairingOpen} onClose={closePairing} />

        {/* Toast stack — macOS notification style */}
        <div className="pointer-events-none fixed bottom-4 right-4 z-[60] flex flex-col items-end gap-2">
          {toasts.map((t) => {
            const ToneIcon =
              t.tone === "success" ? Check : t.tone === "error" ? AlertTriangle : Info;
            return (
              <div
                key={t.id}
                role="status"
                className="glass anim-toast flex items-center gap-2.5 rounded-[12px] px-3.5 py-2.5 text-[13px]"
                style={{
                  border: "1px solid var(--border)",
                  boxShadow: "var(--shadow-1)",
                  color: "var(--label)",
                }}
              >
                <ToneIcon size={15} strokeWidth={2} style={{ color: toastTone(t.tone) }} />
                {t.message}
              </div>
            );
          })}
        </div>
      </div>
      </LogStreamProvider>
    </ToastContext.Provider>
  );
}