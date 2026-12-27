import { AnimatePresence, MotionConfig, motion } from "motion/react";
import { AppShell } from "./components/AppShell";
import { OverviewPage } from "./pages/Overview";
import { HistoryPage } from "./pages/History";
import { TastePage } from "./pages/Taste";
import { ConnectPage } from "./pages/Connect";
import { SettingsPage } from "./pages/Settings";
import { ThemePage } from "./pages/Theme";
import { SearchDownloadPage } from "./pages/SearchDownload";
import { LibraryPage } from "./pages/Library";
import { useHashRoute } from "./hooks/useHashRoute";

export default function App() {
  const { route } = useHashRoute();

  return (
    <MotionConfig reducedMotion="user">
      <AppShell>
        <AnimatePresence mode="wait" initial={false}>
          <motion.div
            key={route}
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -4 }}
            transition={{ duration: 0.16, ease: [0.32, 0.72, 0, 1] }}
          >
            {route === "overview" && <OverviewPage />}
            {route === "history" && <HistoryPage />}
            {route === "taste" && <TastePage />}
            {route === "connect" && <ConnectPage />}
            {route === "settings" && <SettingsPage />}
            {route === "theme" && <ThemePage />}
            {route === "search" && <SearchDownloadPage />}
            {route === "library" && <LibraryPage />}
          </motion.div>
        </AnimatePresence>
      </AppShell>
    </MotionConfig>
  );
}