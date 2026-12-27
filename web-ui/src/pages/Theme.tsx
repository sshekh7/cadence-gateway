import { Check } from "lucide-react";
import { useTheme, ACCENT_PRESETS } from "../theme/ThemeProvider";
import { Card, CardBody, CardHeader, Page, Row, SegmentedControl } from "../components/ui";

const SWATCH_COLORS: Record<string, string> = {
  "system-blue": "#007aff",
  "obsidian-gold": "#9a7640",
  "warm-brass": "#d49b54",
  "studio-slate": "#7fa0bd",
  "vinyl-ruby": "#de1a35",
  evergreen: "#48b868",
};

export function ThemePage() {
  const { theme, resolvedTheme, accent, setTheme, setAccent } = useTheme();

  return (
    <Page wide>
      <div className="grid gap-5 lg:grid-cols-2">
        <Card>
          <CardHeader
            title="Mode"
            description="Choose how Cadence looks on this device."
          />
          <CardBody>
            <SegmentedControl
              layoutId="theme-mode-seg"
              ariaLabel="Appearance mode"
              value={theme}
              onChange={setTheme}
              options={[
                { id: "light", label: "Light" },
                { id: "dark", label: "Dark" },
                { id: "system", label: "System" },
              ]}
            />
            <p className="t-footnote mt-3" style={{ color: "var(--label-2)" }}>
              Currently using {resolvedTheme} appearance.
            </p>
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="Accent Color"
            description="Used for active controls, selection pills, and highlights."
          />
          <CardBody>
            {ACCENT_PRESETS.map((preset, i) => (
              <Row
                key={preset.id}
                first={i === 0}
                label={preset.label}
                onClick={() => setAccent(preset.id)}
                value={
                  <span className="inline-flex items-center gap-2.5">
                    {accent === preset.id && (
                      <Check size={14} strokeWidth={2.2} style={{ color: "var(--accent)" }} />
                    )}
                    <span
                      className="inline-block h-4 w-4 rounded-full"
                      style={{
                        background: SWATCH_COLORS[preset.id] ?? "#888",
                        boxShadow:
                          accent === preset.id
                            ? "0 0 0 2px var(--bg-surface), 0 0 0 3.5px var(--accent)"
                            : undefined,
                      }}
                    />
                  </span>
                }
              />
            ))}
          </CardBody>
        </Card>
      </div>
    </Page>
  );
}
