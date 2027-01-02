"use client";

/**
 * The interface of `devices.ts` on top of the server routes (ADR-129). It
 * asks only while something on screen reads devices and gives `null` when the
 * switch is off or the caller may not read the list: then nothing of the
 * feature shows. Every action rejects when the server refuses it and reads the
 * list again. Only `devices_off`, 403 and 404 hide the feature; any other read
 * that fails leaves the old list on screen, marked as old, or a Try again.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient, type QueryClient, isCancelledError } from "@tanstack/react-query";
import { BASE_URL } from "@/lib/authToken";
import { api, DEVICE_SETUP_TIMEOUT_MS, refusalOf, type ServerDevice } from "@/lib/api";
import {
  AddressRefusal,
  DevicesContext,
  DevicesDemandContext,
  DevicesOffContext, DevicesReloadContext,
  DevicesScreenContext,
  type Devices,
  type Link,
  type ListError,
  type Span,
  type Visit,
} from "./devices";
import { mapDevice, mapVisitPage, parseTime } from "./map";

export const DEVICES_KEY = ["devices"] as const;

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const isServerDevice = (v: unknown): v is ServerDevice => isObject(v) && typeof v.id === "string" && typeof v.slug === "string" && Array.isArray(v.openVisits);

/** The browser's time zone, what `today` and a yes mean there. */
export function browserTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

/** Where Argyelan is reached over HTTPS, without a path. */
function secureSite(): string | null {
  const raw = BASE_URL || (typeof window !== "undefined" ? window.location.origin : "");
  try {
    const url = new URL(raw);
    return url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}

const grantKey = (deviceId: string, chatId: string | null) => `${deviceId}:${chatId ?? ""}`;

/** The grant's ending as the server's list says it, for the view's `again`. */
function rawGrantEnding(raw: unknown, deviceId: string, chatId: string): "running" | "unsure" | null {
  const list = Array.isArray(raw) ? (raw as ServerDevice[]) : null;
  const device = list?.find((d) => d.id === deviceId);
  const visit = (device?.openVisits ?? []).find((v) => v.chatId === chatId);
  if (!visit) return null;
  const state = typeof visit.state === "string" ? visit.state : "";
  if (state === "asked" || state === "declined") return null;
  const endingRaw = "ending" in visit ? visit.ending : undefined;
  if (state === "open" && endingRaw === null) return null;
  if (endingRaw === "running") return "running";
  return "unsure";
}

function hasHostKey(raw: unknown, deviceId: string): boolean {
  const list = Array.isArray(raw) ? (raw as ServerDevice[]) : null;
  const device = list?.find((d) => d.id === deviceId);
  return typeof device?.hostKey === "string" && device.hostKey.length > 0;
}

const checkedAtOf = (raw: unknown, deviceId: string): number | null =>
  parseTime((Array.isArray(raw) ? (raw as ServerDevice[]) : []).find((d) => d.id === deviceId)?.checkedAt);

function linkFromDevice(raw: unknown, byHand: boolean): Link {
  const r = isObject(raw) ? raw : {};
  const reach = r.reach;
  const setup = r.setup;
  const hostKey = typeof r.hostKey === "string" && r.hostKey.length > 0;
  if (reach === "changed") return { kind: "failed", why: "changed" };
  if (reach === "off" || reach === "closed" || reach === "refused") return { kind: "failed", why: reach };
  if (setup === "ready" && reach === "ok") return { kind: "ok" };
  // Reach alone is not connected: a device still being set up is not ready.
  if (reach === "ok") return { kind: "failed", why: hostKey ? "refused" : "silent" };
  // The PC has not reported itself yet (or its answer did not arrive).
  if (reach === null || reach === undefined) return { kind: "failed", why: byHand ? "refused" : "silent" };
  return { kind: "failed", why: "off" };
}

/** Done: checked again since the page was opened, told by another time than then. Never by this browser's clock, which may be wrong. */
function setupDone(raw: unknown, before: number | null): boolean {
  if (!isObject(raw)) return false;
  const checked = parseTime(raw.checkedAt);
  return raw.setup === "ready" && raw.reach === "ok" && checked !== null && checked !== before;
}

export function DevicesProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const [demand, setDemand] = useState(0);
  const retain = useCallback(() => {
    setDemand((n) => n + 1);
    return () => setDemand((n) => Math.max(0, n - 1));
  }, []);
  const [screen, setScreen] = useState(0);
  const keepScreen = useCallback(() => {
    setScreen((n) => n + 1);
    return () => setScreen((n) => Math.max(0, n - 1));
  }, []);

  const [visitsByDevice, setVisitsByDevice] = useState<Record<string, { items: Visit[]; loading: boolean; failed: boolean; nextBefore: string | null }>>({});
  const visiting = useRef(new Set<string>());
  const [trying, setTrying] = useState<Set<string>>(() => new Set());
  const [again, setAgain] = useState<Set<string>>(() => new Set());
  const inFlight = useRef(new Map<string, Promise<unknown>>());
  const connecting = useRef(false);
  const tryingNow = useRef(new Set<string>());

  const [setupFor, setSetupFor] = useState<{ id: string; command: string | null | "insecure" | "failed"; before: number | null } | null>(null);
  const [link, setLink] = useState<Link>({ kind: "idle" });

  /** The last read failed. Not the query's own count: a read that an answer overtook counts there, too. */
  const failed = useRef(false);
  const listQuery = useQuery<ServerDevice[] | null>({
    queryKey: DEVICES_KEY,
    queryFn: async () => {
      try {
        const list = await api.devices.list();
        failed.current = false;
        return Array.isArray(list) ? list : null;
      } catch (e) {
        const r = refusalOf(e);
        // devices_off, 403 and 404: nothing of the feature, no error.
        if (r && (r.status === 403 || r.status === 404 || r.reason === "devices_off")) return null;
        failed.current = true;
        throw e;
      }
    },
    enabled: demand > 0,
    retry: false,
    staleTime: 10_000,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const state = query.state;
      if (state.status === "success" && state.data === null) return false;
      if (setupFor) {
        const device = Array.isArray(state.data) ? state.data.find((d) => d.id === setupFor.id) : undefined;
        return setupDone(device, setupFor.before) ? false : 3_000;
      }
      return screen > 0 ? 15_000 : false;
    },
  });

  const refreshList = useCallback(async () => {
    const state = qc.getQueryCache().find({ queryKey: DEVICES_KEY, exact: true })?.state;
    if (state?.fetchStatus === "fetching" && state.data === undefined) {
      await qc.cancelQueries({ queryKey: DEVICES_KEY, exact: true }, { revert: false }).catch(() => {});
    }
    await qc.invalidateQueries({ queryKey: DEVICES_KEY }, { cancelRefetch: true }).catch(() => {});
  }, [qc]);

  /** Read the list once more now, unless it is already on its way or answered "off". */
  const reloadList = useCallback((cancelRefetch = false) => {
    const state = qc.getQueryCache().find({ queryKey: DEVICES_KEY, exact: true })?.state;
    if (!cancelRefetch && state?.fetchStatus === "fetching") return;
    if (state?.status === "success" && state.data === null) return;
    const refetch = () => {
      void qc.refetchQueries({ queryKey: DEVICES_KEY, exact: true }, { cancelRefetch: true });
    };
    if (cancelRefetch && state?.fetchStatus === "fetching" && state.data === undefined) {
      void qc.cancelQueries({ queryKey: DEVICES_KEY, exact: true }, { revert: false }).then(refetch);
    } else {
      refetch();
    }
  }, [qc]);

  const setupOpen = !!setupFor;
  useEffect(() => {
    if (typeof document === "undefined") return;
    const onVisible = () => {
      if (document.visibilityState === "visible" && (screen > 0 || setupOpen)) reloadList();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", onVisible);
    return () => {
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", onVisible);
    };
  }, [screen, setupOpen, reloadList]);

  const loadVisits = useCallback((deviceId: string, before?: string | null) => {
    const key = `${deviceId}:${before ?? ""}`;
    if (visiting.current.has(key)) return;
    visiting.current.add(key);
    setVisitsByDevice((prev) => {
      const old = prev[deviceId] ?? { items: [], loading: false, failed: false, nextBefore: null };
      return { ...prev, [deviceId]: before ? { ...old, loading: true } : { ...old, loading: true, failed: false } };
    });
    void (async () => {
      try {
        const raw = await qc.fetchQuery({
          queryKey: ["devices", deviceId, "visits", before ?? "first"] as const,
          queryFn: () => api.devices.visits(deviceId, before ?? undefined),
          staleTime: 0,
        });
        const page = mapVisitPage(raw);
        setVisitsByDevice((prev) => {
          const old = prev[deviceId] ?? { items: [], loading: false, failed: false, nextBefore: null };
          if (!page) return { ...prev, [deviceId]: { ...old, loading: false, failed: !before } };
          const items = before ? [...old.items, ...page.visits.filter((v) => !old.items.some((o) => o.id === v.id))] : page.visits;
          return { ...prev, [deviceId]: { items, loading: false, failed: false, nextBefore: page.nextBefore } };
        });
      } catch (e) {
        setVisitsByDevice((prev) => {
          const old = prev[deviceId] ?? { items: [], loading: false, failed: false, nextBefore: null };
          return { ...prev, [deviceId]: { ...old, loading: false, ...(!before ? { failed: true } : {}) } };
        });
        const r = refusalOf(e);
        if (r?.status === 404 || r?.reason === "device_unknown") void refreshList();
      } finally {
        visiting.current.delete(key);
      }
    })();
  }, [qc, refreshList]);

  const requestCommand = useCallback((deviceId: string): Promise<string> => {
    setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command: null } : { id: deviceId, command: null, before: checkedAtOf(qc.getQueryData(DEVICES_KEY), deviceId) }));
    setLink({ kind: "idle" });
    return (async () => {
      try {
        const res = await api.devices.setup(deviceId);
        const command = typeof res?.command === "string" && res.command ? res.command : "";
        if (!command) {
          setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command: "failed" } : cur));
          throw new Error("setup_failed");
        }
        setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command } : cur));
        await refreshList();
        return command;
      } catch (e) {
        const r = refusalOf(e);
        const command = r?.reason === "https_needed" ? "insecure" : "failed";
        setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command } : cur));
        void refreshList();
        throw e;
      }
    })();
  }, [qc, refreshList]);

  const renew = useCallback((deviceId: string) => requestCommand(deviceId), [requestCommand]);

  const openSetup = useCallback((deviceId: string) => {
    setSetupFor((cur) => (cur?.id === deviceId ? cur : { id: deviceId, command: null, before: checkedAtOf(qc.getQueryData(DEVICES_KEY), deviceId) }));
  }, [qc]);

  const begin = useCallback((deviceId: string, address?: string): Promise<void> => {
    const rawList = qc.getQueryData<ServerDevice[] | null>(DEVICES_KEY);
    const rawDevice = Array.isArray(rawList) ? rawList.find((d) => d.id === deviceId) : undefined;
    if (rawDevice?.setup !== "none") {
      openSetup(deviceId);
      return Promise.resolve();
    }
    const useAddress = (address ?? rawDevice.address ?? "").trim();
    if (!useAddress) return Promise.resolve();
    setSetupFor((cur) => (cur?.id === deviceId ? cur : { id: deviceId, command: null, before: checkedAtOf(qc.getQueryData(DEVICES_KEY), deviceId) }));
    setLink({ kind: "idle" });
    return (async () => {
      try {
        await api.devices.add({ hostId: deviceId, address: useAddress });
        await refreshList();
      } catch (e) {
        const r = refusalOf(e);
        setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command: r?.reason === "https_needed" ? "insecure" : "failed" } : cur));
        void refreshList();
        throw e;
      }
    })();
  }, [qc, openSetup, refreshList]);

  const leaveSetup = useCallback((deviceId: string) => {
    setSetupFor((cur) => (cur?.id === deviceId ? null : cur));
    setLink({ kind: "idle" });
  }, []);

  const connect = useCallback((deviceId: string, line?: string) => {
    if (connecting.current) return;
    connecting.current = true;
    setLink({ kind: "running" });
    const hadKey = hasHostKey(qc.getQueryData(DEVICES_KEY), deviceId);
    void (async () => {
      try {
        const res = line !== undefined
          ? await api.devices.hostKey(deviceId, line, DEVICE_SETUP_TIMEOUT_MS)
          : await api.devices.check(deviceId, undefined, DEVICE_SETUP_TIMEOUT_MS);
        setLink(linkFromDevice(res, line !== undefined));
      } catch (e) {
        const r = refusalOf(e);
        if (r?.reason === "https_needed") {
          setSetupFor((cur) => (cur?.id === deviceId ? { ...cur, command: "insecure" } : cur));
          setLink({ kind: "failed", why: "off" });
        } else if (r?.reason === "no_key") setLink({ kind: "failed", why: hadKey ? "expired" : "silent" });
        else if (r?.reason === "bad_host_key") setLink({ kind: "failed", why: "refused" });
        else setLink({ kind: "failed", why: "off" });
      } finally {
        connecting.current = false;
        await refreshList();
      }
    })();
  }, [qc, refreshList]);

  const withRefresh = useCallback(<T,>(fn: () => Promise<T>): Promise<T> => (async () => {
    try {
      const value = await fn();
      await refreshList();
      return value;
    } catch (e) {
      void refreshList();
      throw e;
    }
  })(), [refreshList]);

  const guarded = useCallback(<T,>(key: string, run: () => Promise<T>): Promise<T> => {
    const old = inFlight.current.get(key);
    if (old) {
      const previous = old as Promise<T>;
      return previous;
    }
    const p = run();
    inFlight.current.set(key, p);
    const done = () => {
      if (inFlight.current.get(key) === p) inFlight.current.delete(key);
    };
    p.then(done, done);
    return p;
  }, []);

  const allow = useCallback((deviceId: string, chatId: string, span: Span): Promise<void> => {
    return guarded(`allow:${grantKey(deviceId, chatId)}`, () => withRefresh(async () => {
      await api.devices.allow(chatId, deviceId, { visit: crypto.randomUUID(), span, tz: browserTimeZone() });
    }));
  }, [guarded, withRefresh]);

  const end = useCallback((deviceId: string, chatId: string): Promise<void> => {
    const pair = grantKey(deviceId, chatId);
    const before = rawGrantEnding(qc.getQueryData(DEVICES_KEY), deviceId, chatId);
    return guarded(`end:${pair}`, () => (async () => {
      try {
        await api.devices.end(chatId, deviceId);
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      const after = rawGrantEnding(qc.getQueryData(DEVICES_KEY), deviceId, chatId);
      setAgain((prev) => {
        const next = new Set(prev);
        if (before === "unsure" && after === "unsure") next.add(pair);
        else next.delete(pair);
        return next;
      });
    })());
  }, [qc, guarded, refreshList]);

  const settle = useCallback((deviceId: string, chatId: string | null): Promise<void> => {
    const pair = grantKey(deviceId, chatId);
    return guarded(`settle:${pair}`, () => (async () => {
      try {
        await api.devices.settle(deviceId);
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      setAgain((prev) => {
        const next = new Set(prev);
        next.delete(pair);
        return next;
      });
    })());
  }, [guarded, refreshList]);

  const retry = useCallback((deviceId: string): Promise<void> => {
    if (tryingNow.current.has(deviceId)) return Promise.resolve();
    tryingNow.current.add(deviceId);
    setTrying((prev) => new Set(prev).add(deviceId));
    return (async () => {
      try {
        await api.devices.check(deviceId);
        await refreshList();
      } catch (e) {
        void refreshList();
        throw e;
      } finally {
        tryingNow.current.delete(deviceId);
        setTrying((prev) => {
          const next = new Set(prev);
          next.delete(deviceId);
          return next;
        });
      }
    })();
  }, [refreshList]);

  const setLocked = useCallback((deviceId: string, locked: boolean): Promise<void> => {
    return withRefresh(async () => { await api.devices.lock(deviceId, locked); });
  }, [withRefresh]);

  const setAddress = useCallback((deviceId: string, address: string): Promise<void> => {
    return (async () => {
      let res: ServerDevice;
      try {
        res = await api.devices.check(deviceId, address);
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      if (!isObject(res)) throw new AddressRefusal("off");
      const got = typeof res.address === "string" ? res.address.trim().toLowerCase() : "";
      if (got !== address.trim().toLowerCase()) {
        const reach = res.reach;
        const why = reach === "changed" ? "changed" : reach === "closed" || reach === "refused" ? reach : "off";
        throw new AddressRefusal(why);
      }
    })();
  }, [refreshList]);

  const remove = useCallback((deviceId: string): Promise<void> => {
    return guarded(`remove:${deviceId}`, () => (async () => {
      try {
        await api.devices.remove(deviceId, false);
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      setAgain((prev) => new Set([...prev].filter((k) => !k.startsWith(`${deviceId}:`))));
    })());
  }, [guarded, refreshList]);

  const forget = useCallback((deviceId: string): Promise<void> => {
    return guarded(`forget:${deviceId}`, () => (async () => {
      try {
        await api.devices.remove(deviceId, true);
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      setAgain((prev) => new Set([...prev].filter((k) => !k.startsWith(`${deviceId}:`))));
    })());
  }, [guarded, refreshList]);

  const add = useCallback((name: string, address: string): Promise<string> => {
    return guarded(`add:${name}:${address}`, () => (async () => {
      let res: ServerDevice | null = null;
      try {
        res = await api.devices.add({ name, address });
      } catch (e) {
        void refreshList();
        throw e;
      }
      await refreshList();
      if (isServerDevice(res)) return res.id;
      const list = qc.getQueryData<ServerDevice[] | null>(DEVICES_KEY);
      const found = Array.isArray(list) ? list.find((d) => d.address === address || d.name === name) : undefined;
      if (!found) throw new Error("device_not_added");
      return found.id;
    })());
  }, [qc, guarded, refreshList]);

  const rawList = listQuery.data;
  const off = listQuery.status === "success" && rawList === null;
  const broke = listQuery.isError && !isCancelledError(listQuery.error);
  const failedNoData = rawList === undefined && failed.current;
  const on = !off && (listQuery.status === "success" || broke || failedNoData);
  const listError: ListError | null = broke
    ? Array.isArray(rawList)
      ? { kind: "stale", at: listQuery.dataUpdatedAt }
      : { kind: "failed", ...(listQuery.isFetching ? { retrying: true } : {}) }
    : failedNoData
      ? { kind: "failed", ...(listQuery.isFetching ? { retrying: true } : {}) }
      : null;
  const devicesView = useMemo(() => {
    if (!Array.isArray(rawList)) return [];
    return rawList.flatMap((raw) => {
      const vs = visitsByDevice[raw.id];
      const visits = !vs ? "loading" as const : vs.failed ? "failed" as const : vs.loading && vs.items.length === 0 ? "loading" as const : vs.items;
      const device = mapDevice(raw, {
        again,
        visits,
        nextBefore: vs && !vs.failed ? vs.nextBefore : null,
        trying: trying.has(raw.id),
      });
      return device ? [device] : [];
    });
  }, [rawList, visitsByDevice, again, trying]);

  const value = useMemo<Devices | null>(() => {
    if (!on) return null;
    return {
      devices: devicesView,
      allow,
      end,
      settle,
      retry,
      setLocked,
      loadVisits,
      add,
      setAddress,
      command: setupFor?.command ?? null,
      secureSite: secureSite(),
      begin,
      renew,
      openSetup,
      leaveSetup,
      link,
      connect,
      remove,
      cleanup: null,
      forget,
      listError,
      listAt: listQuery.dataUpdatedAt,
      reloadList,
    };
  }, [on, devicesView, allow, end, settle, retry, setLocked, loadVisits, add, setAddress, setupFor, begin, renew, openSetup, leaveSetup, link, connect, remove, forget, listError, listQuery.dataUpdatedAt, reloadList]);

  return (
    <DevicesDemandContext.Provider value={retain}>
      <DevicesScreenContext.Provider value={keepScreen}>
        <DevicesReloadContext.Provider value={reloadList}>
          <DevicesOffContext.Provider value={off}>
            <DevicesContext.Provider value={value}>{children}</DevicesContext.Provider>
          </DevicesOffContext.Provider>
        </DevicesReloadContext.Provider>
      </DevicesScreenContext.Provider>
    </DevicesDemandContext.Provider>
  );
}
