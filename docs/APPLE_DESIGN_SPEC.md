# Cadence Console — Apple Design Spec (phase 1: "made by Apple", then our own touch)

Single source of truth for the visual rebuild. Distilled from Apple's Human Interface
Guidelines and the vendored agent skills in `docs/design-skills/` (read their
`references/` before touching any piece). Sources:

- https://developer.apple.com/design/human-interface-guidelines/ (Design principles, Typography, Color, Materials, Layout, Motion)
- https://superdesign.dev/blog/apple-design-system (token teardown, 2026)
- github.com/sanuponnulli/skills → `skills/apple-design-hig` (foundations.md, web.md, review-checklist.md)
- github.com/SudewaJay/apple-design-skill (code-implementation.md, Liquid Glass recipes)
- github.com/valentinllpz/apple-design-skill (web/tailwind/shadcn guidance)

## Principles (gate every decision)

1. **Clarity** — legible text, precise controls, one idea per view.
2. **Deference** — chrome recedes; the music data leads. No decoration that competes.
3. **Depth** — translucency, layering and motion convey hierarchy (glass only on the
   control layer: sidebar, toolbar, palette, sheets, toasts. Never glass-on-glass).
4. **Consistency** — one type family, one interactive accent, standard macOS controls.

Anti-slop rules: no uppercase wide-tracked micro-labels; no per-row bordered boxes in
lists (use inset grouped lists + hairlines); no more than one tinted primary per view;
press states dim/scale; every interactive target ≥ 32px in dense UI, ≥ 44px for primary
touch-style actions; nothing below 11px; no font-weight < 400 for UI text.

## Typography

Font stack (never self-host SF Pro on web; the system stack renders SF on Apple devices):

```css
--font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display",
             "Helvetica Neue", "Segoe UI", Roboto, Inter, system-ui, sans-serif;
--font-mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;
```

macOS-oriented app scale (px ≈ pt at 1x), with SF tracking (`letter-spacing` ≈ pts ÷ size):

| Token | Size / line-height | Weight | Tracking |
|---|---|---|---|
| `t-large-title` | 26 / 32 | 700 | +0.012em |
| `t-title1` | 22 / 27 | 700 | −0.010em |
| `t-title2` (window/toolbar titles) | 17 / 22 | 600 | −0.025em |
| `t-title3` (sidebar brand, section heads) | 15 / 20 | 600 | −0.015em |
| `t-headline` (row emphasis) | 13 / 16 | 600 | −0.008em |
| `t-body` (default) | 14 / 20 | 400 | −0.010em |
| `t-callout` | 13 / 18 | 400 | −0.008em |
| `t-footnote` | 12 / 16 | 400 | 0 |
| `t-caption` | 11 / 14 | 400 | +0.006em |

Numbers that align or update use `font-variant-numeric: tabular-nums`. Body never < 13px.

## Color (semantic, adaptive — never raw hex in components)

Light / dark pairs (Apple system palette):

| Token | Light | Dark |
|---|---|---|
| `--label` | #000 | #FFF |
| `--label-2` | rgba(60,60,67,.60) | rgba(235,235,245,.60) |
| `--label-3` | rgba(60,60,67,.30) | rgba(235,235,245,.30) |
| `--separator` | rgba(60,60,67,.29) | rgba(84,84,88,.60) |
| `--bg-canvas` (grouped window bg) | #F2F2F7 | #1C1C1E |
| `--bg-surface` (cells/cards) | #FFFFFF | #2C2C2E |
| `--bg-elevated` | #FFFFFF | #38383A |
| `--fill` / `--fill-2` / `--fill-3` | rgba(120,120,128,.16/.12/.08) | rgba(120,120,128,.28/.22/.16) |
| `--glass-bg` | rgba(255,255,255,.62) | rgba(30,30,32,.60) |
| system green / red / orange | #34C759 / #FF3B30 / #FF9500 | #30D158 / #FF453A / #FF9F0A |
| status text green / red / orange | #248A3D / #D70015 / #C93400 | #30D158 / #FF453A / #FF9F0A |
| `--tint` (phase 1 default) | #007AFF | #0A84FF |

One interactive accent (`--accent`) per app; phase 1 = System Blue. Existing presets stay
available as "our own touch" phase (phase 2) and must be re-tuned to Apple luminance rules
(≥ 4.5:1 body text contrast, never color-only meaning).

## Materials, shape, depth

- Vibrancy/glass: `backdrop-filter: blur(28px) saturate(180%)` + translucent `--glass-bg`,
  1px hairline border, specular inset top edge `inset 0 1px 0 rgba(255,255,255,.5)` (dark: .12).
- Radii (concentric: inner = outer − padding): buttons 8, cards 10–12, sheets 14, panels 14,
  pills/switches 999.
- Shadows: `0 1px 2px rgba(0,0,0,.06)`, `0 4px 12px rgba(0,0,0,.10)`, `0 12px 32px rgba(0,0,0,.16)`;
  dark mode doubles opacity. Cards prefer shadow + elevation over heavy borders.
- Focus ring (HIG): `0 0 0 3.5px color-mix(in srgb, var(--accent) 32%, transparent)`.

## Motion

Curves/durations (interruptible, purposeful; all disabled under `prefers-reduced-motion`):
fast 160ms, base 260ms, slow 400ms; sheets/popovers `cubic-bezier(0.32,0.72,0,1)`;
utility `cubic-bezier(0.28,0.11,0.32,1)`. Content scrolls beneath floating glass bars
(scroll-edge fade), bars never jump.

## macOS control inventory (replace current ad-hoc widgets)

- **Sidebar**: translucent vibrancy, 32px rows, 7px radius, hover `--fill-2`, selected =
  solid `--accent` fill with white label+icon (macOS sidebar selection), icons 16px @1.8 stroke.
- **Unified toolbar**: 52px glass strip; leading window title `t-title2`; trailing search
  field (fill-2, 8px radius, ⌘K) + borderless icon buttons; drag region in Tauri.
- **Buttons**: bordered neutral (`.btn`), tinted filled (`.btn-primary`, one per view),
  borderless ghost (`.btn-ghost`); destructive = red fill or red text, separated.
- **Segmented control** for 2–5 mutually exclusive modes; **switches** (green tint) for booleans.
- **Lists/tables**: inset grouped lists — full-width rows, hairline `--separator` separators,
  selection = full-row tint fill; no boxed rows, no zebra stripes.
- **Sheets/palette/toasts**: glass panels, 14px radius, slide/scale with base duration;
  toasts as macOS-notification-style glass cards bottom-right.
- **Empty states**: explain what will appear and how to start; icon `--label-3`, 13px `--label-2`.

## Writing

Title Case for titles, buttons, menu items, section headers; sentence case for descriptions.
Buttons are verbs ("Purge & Re-resolve", "Pair iOS Device"). Errors say what happened and
how to fix it, without blame. No "OK" when a verb fits.

## Accessibility gates

Contrast ≥ 4.5:1 body / 3:1 large; keyboard-reachable everything with visible focus ring;
`prefers-reduced-motion` honored; 200% zoom reflows; icons-only controls carry labels;
status never color-only (dot + text).

## Layout discipline (management-page pattern — the part that was missing)

Apple's management surfaces (Apple ID settings, icloud.com, System Settings, App Store
Connect) are NOT dense dashboards. They are calm documents:

- **Two page widths**: console/data pages use a ≤1280px column with two-column card
  grids at `xl` (density is the point of a console); document-style pages (Settings,
  Connect) use a ≤880px single column. Page padding ≥ 28px horizontal; content never
  touches window edges.
- **Stat cards** (console summary strip): surface card, radius 14, `--shadow-0`, no
  border; footnote-gray title-case label; 22px semibold tabular value in `--label`
  (status color only for failures); caption line in `--label-3`; optional 3px accent
  progress bar. No corner icons, no uppercase labels, no colored value fills.
- **Page header**: one large title (22px semibold) + one muted sentence. Nothing else.
- **Sections are cards**: radius 14, surface fill, `--shadow-0`, no border, inner padding
  24px. 24px vertical rhythm between cards.
- **Card header**: title case 15px semibold + optional muted footnote line; at most one
  tertiary text action ("See All"), right aligned.
- **Rows**: 44px min height, hairline `--border` separators inset to the text, primary line
  14px `--label`, secondary line 12px `--label-2`, value right-aligned 13px `--label-2`
  tabular. Chevron/`See All` only when the row navigates.
- **Metrics** (document pages): one summary card with 2–4 large figures (22px semibold
  tabular) split by hairlines — never four equal KPI boxes with icons and uppercase labels.
- **Progressive disclosure**: top 6–8 rows + "See All"; details live on their own page.
  A view answers one question at a time.
- **One prominent (tinted filled) action per view**; everything else bordered/ghost/text.
- **Loading** = skeletons or muted lines matching the final layout; **empty** = explain +
  how to start. No blank panels.
- Uppercase wide-tracked micro-labels, icon-in-corner KPI cards, boxed rows, zebra stripes
  and pill soup are banned.

Primitives live in `web-ui/src/components/ui.tsx` (Page, PageHeader, Card, CardHeader,
CardBody, SectionCaption, Row, MetricsCard, TextLink, EmptyState). Every page composes
from them; adding a new ad-hoc box to a page is a spec violation.

## Build order (piece by piece, review after each)

1. **Foundation** — tokens, type scale, materials, motion, focus, control CSS (done in `index.css`).
2. **Shell** — Sidebar, TopBar/toolbar, CommandPalette (Spotlight), toasts.
3. **Controls library + data pages** — History & Taste rebuilt as inset grouped lists;
   buttons/segmented/switches applied.
4. **Overview / Connect / Settings** — metric cards, forms as grouped inset lists,
   dependency pills as macOS badges.
5. **Our own touch** — re-tuned accent presets (phase-2 identity), micro-delight
   (vinyl-spin accents, haptic-like press motion), custom empty-state art.

Acceptance check per piece: run `docs/design-skills/apple-design-hig/references/review-checklist.md`
against the result before moving on.