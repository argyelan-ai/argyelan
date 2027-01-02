"use client";

/**
 * Devices a chat may use: what the view needs to know, and what a person can
 * do about it. One interface, so the pictures and the finished feature are made
 * of the same parts. Without a provider nothing of it shows.
 */
import { createContext, useContext, useEffect } from "react";

export type Span = "hour" | "today";
/** `changed`: another PC answers at the address. Nothing is sent to it, and no chat gets in. */
export type Reach = "ok" | "unreachable" | "trying" | "changed";

/** Why the device list is old or could not be read. */
export type ListError = { kind: "stale"; at: number } | { kind: "failed"; retrying?: boolean };

/** The changed address did not take (the server answered with the old one). */
export class AddressRefusal extends Error {
  constructor(readonly why: "off" | "closed" | "refused" | "changed") {
    super(`address_${why}`);
    this.name = "AddressRefusal";
  }
}

/** A chat may use the device from `from` until `until`. `ending`: the person took
 *  it back while a command ran; `unsure` = the device did not confirm that it stopped. */
export interface Grant {
  /** `null`: the chat was deleted for good; the visit stays while its run may go on. */
  chatId: string | null;
  chat: string;
  from: number;
  until: number;
  ending?: "running" | "unsure";
  /** With `unsure`: stopping it once more was not confirmed either. */
  again?: boolean;
}

export type RunState = "running" | "ok" | "failed" | "stopped" | "unknown";
export interface DeviceRun {
  id: string;
  at: string;
  command: string;
  state: RunState;
  exitCode?: number;
  seconds?: number;
  output?: string;
  /** The output was longer than what is kept. */
  cut?: boolean;
}
/** One stay of a chat on the device, with what it did there. */
export interface Visit {
  id: string;
  chat: string;
  from: number;
  until: number;
  runs: DeviceRun[];
}

export interface Device {
  id: string;
  name: string;
  address: string;
  account: string;
  /** `none`: in the register, no chat can use it. `waiting`: one step at the PC is
   *  missing. `removing`: no chat gets in any more, the PC was not there to clean up. */
  setup: "none" | "waiting" | "ready" | "removing";
  reach: Reach;
  /** No chat gets in, and none may ask. */
  locked: boolean;
  /** When the device was last checked (`null` = never / not said). */
  checkedAt?: number | null;
  grants: Grant[];
  visits: Visit[] | "loading" | "failed";
  /** The cursor of the next page of history, when there is one. */
  nextBefore?: string | null;
}

/** Why connecting did not work. `silent`: the PC did not report itself. `expired`: the command was too old. */
export type LinkProblem = "off" | "closed" | "refused" | "changed" | "silent" | "expired";
export type Link = { kind: "idle" } | { kind: "running" } | { kind: "ok" } | { kind: "failed"; why: LinkProblem };

export interface Devices {
  devices: Device[];
  allow: (deviceId: string, chatId: string, span: Span) => Promise<void>;
  end: (deviceId: string, chatId: string) => Promise<void>;
  /** The person made sure at the PC that nothing runs any more (a restart). */
  settle: (deviceId: string, chatId: string | null) => Promise<void>;
  /** Asks the device once more whether it answers. */
  retry: (deviceId: string) => Promise<void>;
  setLocked: (deviceId: string, locked: boolean) => Promise<void>;
  /** Loads the first page, or with `before` the next one. */
  loadVisits: (deviceId: string, before?: string | null) => void;
  /** A PC that is not in the register yet. Gives back its id. */
  add: (name: string, address: string) => Promise<string>;
  setAddress: (deviceId: string, address: string) => Promise<void>;
  /** What has to run once at the PC. `null` while it is being made; `insecure`: this
   *  page was not opened over HTTPS, where somebody could change the command;
   *  `failed`: it could not be made, the page offers another try. */
  command: string | null | "insecure" | "failed";
  /** Where Argyelan is reached over HTTPS, without a path; `null` when there is no such address. */
  secureSite: string | null;
  /** Starts setting up: from now on the device waits in the list, on every screen.
   *  A device still in the register (`none`) gets its access first, which needs its address. */
  begin: (deviceId: string, address?: string) => Promise<void>;
  /** A fresh command; the one before no longer counts. */
  renew: (deviceId: string) => Promise<string>;
  /** The setup page was opened: watch for done without asking for a command. */
  openSetup?: (deviceId: string) => void;
  /** The setup page was left: stop watching the device and forget its command. */
  leaveSetup?: (deviceId: string) => void;
  link: Link;
  /** The command told Argyelan which PC ran it; only exactly that one is connected
   *  to. `line`: the same, pasted by hand, where the PC could not reach Argyelan. */
  connect: (deviceId: string, line?: string) => void;
  /** Shuts every chat out at once, cleans up at the PC and takes it off this list.
   *  It stays in the register of machines; adding its address brings it back. */
  remove: (deviceId: string) => Promise<void>;
  /** Takes the empty account off the PC; only an administrator can, so a person
   *  runs it there. It may run before or after `remove`: an account that is gone
   *  counts as a key that is gone. */
  cleanup: string | null;
  /** Does not wait for the PC any longer. */
  forget: (deviceId: string) => Promise<void>;
  /** The list on screen is old or could not be read; `null` when it is current. */
  listError?: ListError | null;
  /** When the list on screen was read (this browser's clock). */
  listAt?: number;
  /** Reads the list once more now; `cancelRefetch` supersedes a read already on its way. */
  reloadList?: (cancelRefetch?: boolean) => void;
}

export const DevicesContext = createContext<Devices | null>(null);
/** The provider follows whether anything on screen reads devices. */
export const DevicesDemandContext = createContext<(() => () => void) | null>(null);
export const useDevices = () => {
  const devices = useContext(DevicesContext);
  const retain = useContext(DevicesDemandContext);
  useEffect(() => retain?.(), [retain]);
  return devices;
};
/** The settings devices section is on screen: the provider keeps its list fresh. */
export const DevicesScreenContext = createContext<(() => () => void) | null>(null);
/** The server said that there is nothing of this here: switched off, or not for this person. */
export const DevicesOffContext = createContext(false);
export const DevicesReloadContext = createContext<((cancelRefetch?: boolean) => void) | null>(null);
/** One screen active: keeps the list fresh and reads it once when the screen opens. */
export const useDevicesScreen = (active = true) => {
  const keep = useContext(DevicesScreenContext);
  const reload = useContext(DevicesReloadContext);
  useEffect(() => {
    if (!active) return;
    const release = keep?.();
    reload?.();
    return release;
  }, [active, keep, reload]);
};
export const useDevicesReload = () => useContext(DevicesReloadContext);

/** The server says which windows are open, not this browser's clock. One grant per chat. */
export const openGrants = (device: Device, _now?: number): Grant[] => {
  const chats = new Map<string, Grant>();
  const deleted: Grant[] = [];
  for (const grant of device.grants) {
    if (grant.chatId === null) {
      deleted.push(grant);
      continue;
    }
    const previous = chats.get(grant.chatId);
    if (!previous || (previous.ending && !grant.ending)) chats.set(grant.chatId, grant);
  }
  return [...chats.values(), ...deleted];
};
export const openWindowGrants = (device: Device, _now?: number): Grant[] => openGrants(device).filter((g) => !g.ending);
export const grantOf = (device: Device, chatId: string, _now?: number): Grant | null =>
  openGrants(device).find((g) => g.chatId === chatId) ?? null;
