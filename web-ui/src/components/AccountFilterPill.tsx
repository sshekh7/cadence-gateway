import { api } from "../api/client";
import { useCachedQuery } from "../api/store";

export function AccountFilterPill({
  value,
  onChange,
}: {
  value: string;
  onChange: (user: string) => void;
}) {
  const { data } = useCachedQuery("cadence:users", () => api.users(), {
    pollMs: 30_000,
  });
  const users = data?.users ?? [];
  if (users.length <= 1) return null;

  return (
    <div
      className="inline-flex items-center gap-0.5 rounded-full p-0.5"
      style={{ background: "var(--fill-2)", border: "1px solid var(--border)" }}
      role="group"
      aria-label="Account filter"
    >
      {users.map((u) => {
        const active = u === value;
        return (
          <button
            key={u}
            type="button"
            onClick={() => onChange(u)}
            className="t-caption rounded-full px-2.5 py-1 font-medium transition-colors"
            style={{
              background: active ? "var(--bg-card)" : "transparent",
              color: active ? "var(--label)" : "var(--label-2)",
              boxShadow: active ? "0 1px 2px rgba(0,0,0,0.08)" : "none",
            }}
          >
            {u}
          </button>
        );
      })}
    </div>
  );
}
