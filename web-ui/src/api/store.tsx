import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { openLogStream, type LogEntry } from "./client";

/* -------------------------------------------------------------------------- */
/* Stale-while-revalidate in-memory query cache for 0ms tab switching         */
/* -------------------------------------------------------------------------- */

interface CacheEntry<T> {
  data: T;
  ts: number;
}

const MEMORY_CACHE = new Map<string, CacheEntry<unknown>>();
const LISTENERS = new Map<string, Set<() => void>>();
const IN_FLIGHT = new Map<string, Promise<unknown>>();

function notify(key: string) {
  const subs = LISTENERS.get(key);
  if (subs) subs.forEach((fn) => fn());
}

export function invalidateQuery(keyPrefix: string) {
  for (const key of Array.from(MEMORY_CACHE.keys())) {
    if (key.startsWith(keyPrefix)) {
      notify(key);
    }
  }
}

export function useCachedQuery<T>(
  key: string,
  fetcher: () => Promise<T>,
  options?: { pollMs?: number; enabled?: boolean },
): {
  data: T | undefined;
  loading: boolean;
  error: string | null;
  refresh: () => Promise<void>;
} {
  const enabled = options?.enabled ?? true;
  const pollMs = options?.pollMs;

  const [, setTick] = useState(0);
  const [loading, setLoading] = useState<boolean>(() => !MEMORY_CACHE.has(key));
  const [error, setError] = useState<string | null>(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const refresh = useCallback(async () => {
    if (!enabled) return;
    let req = IN_FLIGHT.get(key) as Promise<T> | undefined;
    if (!req) {
      req = fetcherRef.current().finally(() => {
        IN_FLIGHT.delete(key);
      });
      IN_FLIGHT.set(key, req);
    }
    try {
      const result = await req;
      MEMORY_CACHE.set(key, { data: result, ts: Date.now() });
      setError(null);
      notify(key);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load");
    } finally {
      setLoading(false);
    }
  }, [key, enabled]);

  useEffect(() => {
    let subs = LISTENERS.get(key);
    if (!subs) {
      subs = new Set();
      LISTENERS.set(key, subs);
    }
    const onUpdate = () => setTick((n) => n + 1);
    subs.add(onUpdate);
    return () => {
      subs?.delete(onUpdate);
    };
  }, [key]);

  useEffect(() => {
    if (!enabled) return;
    setLoading(!MEMORY_CACHE.has(key));
    void refresh();
    if (!pollMs) return;
    const id = setInterval(() => void refresh(), pollMs);
    return () => clearInterval(id);
  }, [key, enabled, pollMs, refresh]);

  const cached = MEMORY_CACHE.get(key)?.data as T | undefined;
  return { data: cached, loading: loading && cached === undefined, error, refresh };
}

/* -------------------------------------------------------------------------- */
/* Persistent SSE Log Stream kept alive at AppShell level                     */
/* -------------------------------------------------------------------------- */

interface LogStreamValue {
  entries: LogEntry[];
  connected: boolean;
}

const LogStreamContext = createContext<LogStreamValue>({ entries: [], connected: false });
const MAX_ENTRIES = 250;

export function LogStreamProvider({ children }: { children: ReactNode }) {
  const [entries, setEntries] = useState<LogEntry[]>([]);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    const source = openLogStream((entry) => {
      setEntries((prev) => {
        const next = [...prev, entry];
        return next.length > MAX_ENTRIES ? next.slice(next.length - MAX_ENTRIES) : next;
      });
    });
    source.onopen = () => setConnected(true);
    source.onerror = () => setConnected(false);
    return () => source.close();
  }, []);

  return (
    <LogStreamContext.Provider value={{ entries, connected }}>
      {children}
    </LogStreamContext.Provider>
  );
}

export const useLogStream = () => useContext(LogStreamContext);
