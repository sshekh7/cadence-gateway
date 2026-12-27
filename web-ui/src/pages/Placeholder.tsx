import type { RouteName } from "../hooks/useHashRoute";
import { EmptyState, Page } from "../components/ui";

const MESSAGES: Partial<Record<RouteName, string>> = {
  history: "History timeline & session grouping land in Micro-Step 5.",
  taste: "Taste control tables & per-row actions land in Micro-Step 5.",
  connect: "YouTube Music & Spotify importers land in Micro-Step 6.",
  settings: "Storage, dependencies, and add-on settings land in Micro-Step 6.",
};

const TITLES: Partial<Record<RouteName, string>> = {
  history: "History & Sessions",
  taste: "Taste Control",
  connect: "Connect & Migrate",
  settings: "Settings",
};

export function PlaceholderPage({ route }: { route: RouteName }) {
  return (
    <Page>
      <EmptyState
        title={TITLES[route] ?? "Coming soon"}
        hint={MESSAGES[route] ?? "This section is on its way."}
      />
    </Page>
  );
}