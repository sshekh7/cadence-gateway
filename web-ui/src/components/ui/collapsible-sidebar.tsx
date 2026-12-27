"use client";

import { useState } from "react";
import { PanelLeftClose, PanelLeftOpen } from "lucide-react";
import { cn } from "@/lib/utils";

export interface SidebarLink {
  label: string;
  icon: React.ComponentType<{ className?: string }>;
  badge?: string;
}

export function CollapsibleSidebar({
  brand,
  sections,
  footer,
  defaultCollapsed = false,
  active,
  onSelect,
  className,
}: {
  brand: React.ReactNode;
  sections: { title?: string; links: SidebarLink[] }[];
  footer?: React.ReactNode;
  defaultCollapsed?: boolean;
  active?: string;
  onSelect?: (label: string) => void;
  className?: string;
}) {
  const [collapsed, setCollapsed] = useState(defaultCollapsed);
  return (
    <aside
      className={cn(
        "flex h-full flex-col border-r bg-card transition-[width] duration-300 ease-[cubic-bezier(.3,.9,.3,1)] motion-reduce:transition-none",
        collapsed ? "w-[68px]" : "w-64",
        className,
      )}
    >
      <div className="flex h-14 items-center justify-between gap-2 px-3">
        <div className={cn("overflow-hidden transition-opacity", collapsed && "w-0 opacity-0")}>{brand}</div>
        <button
          type="button"
          onClick={() => setCollapsed((c) => !c)}
          aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          aria-expanded={!collapsed}
          className="inline-flex size-9 shrink-0 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          {collapsed ? <PanelLeftOpen className="size-4" /> : <PanelLeftClose className="size-4" />}
        </button>
      </div>
      <nav className="flex-1 space-y-5 overflow-y-auto px-3 py-2">
        {sections.map((s, i) => (
          <div key={i}>
            {s.title && (
              <p className={cn("mb-1.5 px-2.5 text-xs font-medium text-muted-foreground transition-opacity", collapsed && "opacity-0")}>
                {s.title}
              </p>
            )}
            <ul className="space-y-0.5">
              {s.links.map((l) => {
                const on = l.label === active;
                return (
                  <li key={l.label}>
                    <button
                      type="button"
                      title={collapsed ? l.label : undefined}
                      aria-current={on ? "page" : undefined}
                      onClick={() => onSelect?.(l.label)}
                      className={cn(
                        "group relative flex h-9 w-full items-center gap-3 rounded-lg px-2.5 text-sm transition-colors",
                        on ? "bg-foreground text-background" : "text-muted-foreground hover:bg-muted hover:text-foreground",
                      )}
                    >
                      <l.icon className="size-[18px] shrink-0" />
                      <span className={cn("truncate transition-opacity", collapsed && "opacity-0")}>{l.label}</span>
                      {l.badge && (
                        <span
                          className={cn(
                            "ml-auto rounded-full px-1.5 text-[10px] leading-4 font-semibold",
                            on ? "bg-background/20" : "bg-muted text-foreground",
                            collapsed && "absolute top-1 right-1 ml-0 size-2 p-0 text-transparent",
                          )}
                        >
                          {l.badge}
                        </span>
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>
      {footer && <div className="border-t p-3">{footer}</div>}
    </aside>
  );
}

export default CollapsibleSidebar;
