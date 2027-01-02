"use client";
/** TEST HELPER ONLY: plays the server and the PC; it asks nobody. */
import { useState } from "react";
import { useLocale } from "next-intl";
import type { Device, Devices, Grant, Link, LinkProblem, Reach, Visit } from "@/components/devices/devices";

export const CHAT = "draft-devices";
export const PC = "pc";
const MIN = 60_000;
const WORDS = {
  de: { name: "Arbeitszimmer", second: "Wohnzimmer", long: "Arbeitszimmer oben links am Fenster", chat: "Spielserver", other: "Fotos sortieren" }, // lang-de-ok
  en: { name: "Study", second: "Living room", long: "Study upstairs next to the window", chat: "Game server", other: "Sort photos" },
};
export const useWords = () => WORDS[useLocale() === "de" ? "de" : "en"];

/** A stand-in for the finished command, with the same four parts. Never run on a PC. */
const COMMAND = [
  "& {",
  "# 1 remote access",
  "Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0",
  "Set-Service sshd -StartupType Automatic; Start-Service sshd",
  "# 2 an account for chats, without administrator rights",
  "New-LocalUser argyelan -Password $random",
  "# 3 Argyelan's public key, in the profile of that account",
  'Set-Content "$profile\\.ssh\\authorized_keys" "restrict ssh-ed25519 EXAMPLE argyelan"',
  "# 4 tells Argyelan which PC this is",
  "Invoke-RestMethod https://argyelan.example:8443/… -Method Post -Body $report",
  ...Array.from({ length: 34 }, (_, i) => `# stand-in line ${i + 1}: the finished command is about this long`),
  "}",
].join("\n");

/** Fixed times of day, so that every picture shows the same history. */
const at = (daysAgo: number, h: number, m: number) => new Date(new Date().setHours(h, m, 0, 0) - daysAgo * 86_400_000).getTime();
const visitsOf = (w: (typeof WORDS)["de"]): Visit[] => {
  const iso = (ms: number) => new Date(ms).toISOString();
  const v = (id: string, chat: string, from: number, minutes: number, runs: Omit<Visit["runs"][number], "id" | "at">[]): Visit => ({ id, chat, from, until: from + minutes * MIN, runs: runs.map((r, i) => ({ ...r, id: `${id}${i}`, at: iso(from + i * MIN) })) });
  return [
    v("a", w.chat, at(0, 10, 12), 48, [
      { command: "Get-Service SunshineService | Format-List", state: "ok", seconds: 1, output: "Name        : SunshineService\nStatus      : Stopped\nStartType   : Automatic" },
      { command: "Restart-Service SunshineService", state: "ok", seconds: 3 },
      { command: "Get-Content C:\\Games\\server\\log.txt -Tail 200", state: "failed", exitCode: 1, output: "Cannot find path 'C:\\Games\\server\\log.txt' because it does not exist." },
    ]),
    v("b", w.other, at(0, 7, 30), 25, [{ command: "Get-PSDrive -PSProvider FileSystem", state: "ok", output: "Name  Used (GB)  Free (GB)\nC        412.6      518.1\nD       1204.9      658.0" }, { command: "Get-ChildItem D:\\Photos -Recurse | Measure-Object", state: "unknown" }]),
    v("c", w.chat, at(1, 20, 5), 60, [{ command: "Get-Service SunshineService", state: "ok" }]),
    v("d", w.other, at(1, 14, 40), 35, [{ command: "Get-PSDrive", state: "ok" }, { command: "Get-ChildItem D:\\Photos", state: "ok" }, { command: "Get-Date", state: "ok" }]),
    v("e", w.chat, at(4, 21, 10), 60, [{ command: "Restart-Service SunshineService", state: "ok" }]),
  ];
};

/** `geraet` leer|none|waiting|ready|removing · `zwei` a second PC · `offen` minutes · `mehr` a second chat · // lang-de-ok
 *  `pc` ok|unreachable|changed · `ende` running|unsure · `gesperrt` · `verlauf` leer|fehler|laedt ·
 *  `fehler` off|closed|refused|changed|silent|expired (first try) · `unsicher` 1 (no HTTPS here) | ohne (nowhere) · `weg` off (the PC is off while access goes) */
export function useFakeDevices(get: (name: string) => string | null): Devices {
  const w = useWords();
  const open = Number(get("offen") ?? 0);
  const kind = get("geraet") ?? "ready";
  const [devices, setDevices] = useState<Device[]>(() => {
    if (kind === "leer") return [];
    const now = Date.now();
    const visits = visitsOf(w);
    if (open) visits.unshift({ id: "now", chat: w.chat, from: now + (open - Math.max(60, open)) * MIN, until: now + open * MIN, runs: [{ id: "n1", at: new Date().toISOString(), command: "Get-Service SunshineService | Format-List", state: "ok", output: "Name        : SunshineService\nStatus      : Stopped\nStartType   : Automatic" }, { id: "n2", at: new Date().toISOString(), command: "Restart-Service SunshineService", state: "running" }] });
    const first: Device = {
      id: PC, name: get("lang") ? w.long : w.name, address: "192.0.2.20", account: "argyelan",
      setup: kind as Device["setup"], reach: (get("pc") as Reach) ?? "ok", locked: !!get("gesperrt"),
      grants: open ? [{ chatId: CHAT, chat: w.chat, from: now - (open > 60 ? 95 : 60 - open) * MIN, until: now + open * MIN, ending: (get("ende") as Grant["ending"]) ?? undefined }, ...(get("mehr") ? [{ chatId: "other", chat: w.other, from: now - 43 * MIN, until: now + 17 * MIN }] : [])] : [],
      visits: get("verlauf") === "leer" || kind === "none" ? [] : get("verlauf") === "fehler" ? "failed" : get("verlauf") === "laedt" ? "loading" : visits,
    };
    const second: Device = { ...first, id: "pc2", name: w.second, address: "192.0.2.21", setup: "ready", reach: "ok", locked: false, grants: [], visits: visitsOf(w).slice(3, 4) };
    return get("zwei") ? [first, second] : [first];
  });
  const [link, setLink] = useState<Link>({ kind: "idle" });
  const [tries, setTries] = useState(0);
  const change = (id: string, part: (d: Device) => Partial<Device>) => setDevices((all) => all.map((d) => (d.id === id ? { ...d, ...part(d) } : d)));
  return {
    devices, command: get("unsicher") ? "insecure" : COMMAND, link,
    cleanup: "# stand-in, never run on a PC\nRemove-LocalUser argyelan",
    secureSite: get("unsicher") === "ohne" ? null : "https://argyelan.example:8443",
    begin: async (id) => { change(id, () => ({ setup: "waiting" })); },
    renew: async () => COMMAND,
    allow: async (id, chatId, span) => { change(id, (d) => ({ grants: [...d.grants, { chatId, chat: w.chat, from: Date.now(), until: span === "hour" ? Date.now() + 60 * MIN : new Date().setHours(24, 0, 0, 0) }] })); },
    end: async (id, chatId) => { change(id, (d) => ({ grants: d.grants.flatMap((g) => (g.chatId !== chatId ? [g] : g.ending ? [{ ...g, again: true }] : [])) })); },
    settle: async (id, chatId) => { change(id, (d) => ({ grants: d.grants.filter((g) => g.chatId !== chatId) })); },
    retry: async (id) => { change(id, () => ({ reach: "trying" })); setTimeout(() => change(id, () => ({ reach: "ok" })), 2500); },
    setLocked: async (id, locked) => { change(id, (d) => ({ locked, grants: locked ? [] : d.grants })); },
    loadVisits: () => {},
    add: async (name, address) => (setDevices((all) => [...all, { id: "new", name, address, account: "argyelan", setup: "none", reach: "ok", locked: false, grants: [], visits: [] }]), "new"),
    setAddress: async (id, address) => { change(id, () => ({ address, reach: "ok" })); },
    connect: (id) => {
      const why = tries === 0 ? (get("fehler") as LinkProblem | null) : null;
      setTries(tries + 1);
      setLink({ kind: "running" });
      setTimeout(() => (why ? setLink({ kind: "failed", why }) : (setLink({ kind: "ok" }), change(id, () => ({ setup: "ready", reach: "ok", locked: false, grants: [] })))), 1200);
    },
    remove: async (id) => { if (get("weg")) change(id, () => ({ setup: "removing", grants: [] })); else setDevices((all) => all.filter((d) => d.id !== id)); },
    forget: async (id) => { setDevices((all) => all.filter((d) => d.id !== id)); },
  };
}
