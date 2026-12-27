"use client";

import { useMemo, useState } from "react";
import { ArrowDown, ArrowUp, ArrowUpDown, Search } from "lucide-react";
import { cn } from "@/lib/utils";

export interface Column<T> {
  key: keyof T & string;
  header: string;
  align?: "left" | "right";
  sortable?: boolean;
  render?: (row: T) => React.ReactNode;
}

export function SortableDataTable<T extends { id: string | number }>({
  rows,
  columns,
  searchKeys,
  pageSize = 5,
  selectable = true,
  onSelectionChange,
  className,
}: {
  rows: T[];
  columns: Column<T>[];
  /** Fields the search box looks in. */
  searchKeys?: (keyof T & string)[];
  pageSize?: number;
  selectable?: boolean;
  onSelectionChange?: (ids: T["id"][]) => void;
  className?: string;
}) {
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<{ key: keyof T & string; dir: "asc" | "desc" } | null>(null);
  const [page, setPage] = useState(0);
  const [selected, setSelected] = useState<Set<T["id"]>>(new Set());

  const filtered = useMemo(() => {
    const s = q.trim().toLowerCase();
    let out = s && searchKeys ? rows.filter((r) => searchKeys.some((k) => String(r[k]).toLowerCase().includes(s))) : rows;
    if (sort) {
      out = [...out].sort((a, b) => {
        const x = a[sort.key];
        const y = b[sort.key];
        const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y));
        return sort.dir === "asc" ? c : -c;
      });
    }
    return out;
  }, [rows, q, sort, searchKeys]);

  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  const current = Math.min(page, pages - 1);
  const visible = filtered.slice(current * pageSize, current * pageSize + pageSize);
  const allOnPage = visible.length > 0 && visible.every((r) => selected.has(r.id));

  function updateSelection(next: Set<T["id"]>) {
    setSelected(next);
    onSelectionChange?.([...next]);
  }

  function toggleSort(key: keyof T & string) {
    setSort((s) => (s?.key !== key ? { key, dir: "asc" } : s.dir === "asc" ? { key, dir: "desc" } : null));
  }

  return (
    <div className={cn("w-full max-w-3xl overflow-hidden rounded-2xl border bg-card", className)}>
      <div className="flex flex-wrap items-center justify-between gap-3 border-b p-3">
        {searchKeys && (
          <div className="relative w-full max-w-60">
            <Search className="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
            <input
              value={q}
              onChange={(e) => {
                setQ(e.target.value);
                setPage(0);
              }}
              placeholder="Search…"
              aria-label="Search table"
              className="h-9 w-full rounded-lg border bg-background pr-3 pl-9 text-sm outline-none focus:ring-4 focus:ring-ring/15"
            />
          </div>
        )}
        <p className="text-sm text-muted-foreground">
          {selected.size > 0 ? `${selected.size} selected` : `${filtered.length} rows`}
        </p>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="bg-muted/50 text-left text-xs text-muted-foreground">
            <tr>
              {selectable && (
                <th className="w-10 px-4 py-2.5">
                  <input
                    type="checkbox"
                    aria-label="Select all rows on this page"
                    checked={allOnPage}
                    onChange={() => {
                      const next = new Set(selected);
                      visible.forEach((r) => (allOnPage ? next.delete(r.id) : next.add(r.id)));
                      updateSelection(next);
                    }}
                    className="size-4 accent-foreground"
                  />
                </th>
              )}
              {columns.map((c) => {
                const active = sort?.key === c.key;
                const Icon = !active ? ArrowUpDown : sort.dir === "asc" ? ArrowUp : ArrowDown;
                return (
                  <th
                    key={c.key}
                    aria-sort={active ? (sort.dir === "asc" ? "ascending" : "descending") : undefined}
                    className={cn("px-4 py-2.5 font-medium", c.align === "right" && "text-right")}
                  >
                    {c.sortable === false ? (
                      c.header
                    ) : (
                      <button
                        type="button"
                        onClick={() => toggleSort(c.key)}
                        className={cn("inline-flex items-center gap-1 hover:text-foreground", active && "text-foreground")}
                      >
                        {c.header}
                        <Icon className="size-3.5" />
                      </button>
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody className="divide-y">
            {visible.map((r) => (
              <tr key={r.id} className={cn("transition-colors hover:bg-muted/40", selected.has(r.id) && "bg-muted/60")}>
                {selectable && (
                  <td className="px-4 py-3">
                    <input
                      type="checkbox"
                      aria-label={`Select row ${r.id}`}
                      checked={selected.has(r.id)}
                      onChange={() => {
                        const next = new Set(selected);
                        if (next.has(r.id)) next.delete(r.id);
                        else next.add(r.id);
                        updateSelection(next);
                      }}
                      className="size-4 accent-foreground"
                    />
                  </td>
                )}
                {columns.map((c) => (
                  <td key={c.key} className={cn("px-4 py-3 whitespace-nowrap", c.align === "right" && "text-right tabular-nums")}>
                    {c.render ? c.render(r) : String(r[c.key])}
                  </td>
                ))}
              </tr>
            ))}
            {visible.length === 0 && (
              <tr>
                <td colSpan={columns.length + 1} className="px-4 py-10 text-center text-muted-foreground">
                  No rows match “{q}”.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="flex items-center justify-between border-t px-4 py-2.5 text-sm text-muted-foreground">
        <span>
          Page {current + 1} of {pages}
        </span>
        <div className="flex gap-1.5">
          <button
            type="button"
            disabled={current === 0}
            onClick={() => setPage(current - 1)}
            className="h-8 rounded-lg border px-3 hover:bg-muted disabled:opacity-40"
          >
            Previous
          </button>
          <button
            type="button"
            disabled={current >= pages - 1}
            onClick={() => setPage(current + 1)}
            className="h-8 rounded-lg border px-3 hover:bg-muted disabled:opacity-40"
          >
            Next
          </button>
        </div>
      </div>
    </div>
  );
}

export default SortableDataTable;
