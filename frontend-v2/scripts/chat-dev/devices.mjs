/**
 * Devices a chat may use (docs/specs/chat-devices.md), played: the routes of a
 * person and the `devices` of a chat's state document. No device is asked and
 * nothing runs anywhere.
 *
 * `POST /__dev/devices` sets the scene: `{off: true}` (the switch is off), or
 * `{devices: [{…}], lang: "de"}` with any field of `GET /api/v1/devices`, and
 * `{chat, ask, open, ending}` for one chat: `ask` is `"access"` or `"more"`,
 * `open` the minutes left, `ending` `"running"` or `"unsure"`. `fail: n` refuses
 * the next n requests that change something.
 */
import { randomUUID } from "node:crypto";

const MIN = 60_000;
const iso = (ms) => new Date(ms).toISOString();
const no = (status, reason) => [status, { detail: { reason } }];
const COMMAND = ["Get-Service SunshineService | Format-List", "$config = 'C:\\Games\\server\\settings.json'", "if (Test-Path $config) { Get-Content $config }", ...Array.from({ length: 9 }, (_, i) => `Write-Output "step ${i + 1}"`)].join("\n");
const WORDS = {
  de: { name: "Arbeitszimmer", chat: "Spielserver", other: "Fotos sortieren", why: "Ich möchte nachsehen, ob der Spieldienst läuft." }, // lang-de-ok
  en: { name: "Study", chat: "Game server", other: "Sort photos", why: "I want to check whether the game service is running." },
};

export function playedDevices(chats) {
  let off = false, fail = 0, list = [], w = WORDS.en;
  const base = () => ({ id: "11111111-1111-4111-8111-111111111111", slug: "study", name: w.name, address: "192.0.2.20", account: "argyelan", setup: "ready", reach: "ok", locked: false, hostKey: "ssh-ed25519 EXAMPLE", checkedAt: iso(Date.now() - 5 * MIN), openVisits: [] });
  const visit = (chatId, title, left, more = {}) => {
    const openedAt = Date.now() - (60 - Math.min(60, left)) * MIN;
    return { id: randomUUID(), hostId: list[0]?.id, chatId, chatTitle: title, state: "open", wants: "access", why: w.why, command: COMMAND, askedAt: iso(openedAt), askUntil: null, span: "hour", openedAt: iso(openedAt), until: iso(openedAt + 60 * MIN), endedAt: null, endedWhy: null, createdAt: iso(openedAt), ending: null, ...more };
  };
  const run = (command, state, output = null, more = {}) => ({ id: randomUUID(), command, startedAt: iso(Date.now() - 3 * 60 * MIN), state, reason: null, exitCode: state === "ok" ? 0 : null, seconds: 1, output, cut: false, masked: 0, ...more });
  const past = (n) => Array.from({ length: 20 }, (_, i) => ({
    ...visit(`past-${i}`, i % 2 ? w.other : w.chat, 0, { state: "ended", endedWhy: "person" }),
    openedAt: iso(Date.now() - (3 + 7 * (i + 20 * n)) * 60 * MIN), until: iso(Date.now() - (2 + 7 * (i + 20 * n)) * 60 * MIN),
    runs: [run("Get-Service SunshineService", "ok", "Status   Name\n------   ----\nStopped  SunshineService"), ...(i % 3 ? [] : [run("Get-Content C:\\Games\\server\\log.txt", "failed", "Cannot find path 'C:\\Games\\server\\log.txt'.", { exitCode: 1 }), run("Get-ChildItem D:\\Photos -Recurse", "unknown")])],
  }));
  /** What a chat's state document says, out of the same visits. */
  const tell = (chatId, ask) => {
    const device = list[0], open = device?.openVisits.find((v) => v.chatId === chatId);
    const entry = open || ask ? [{ id: device.id, name: device.slug, visit: open?.id ?? ask.visit, from: open?.openedAt ?? null, until: open?.until ?? null, ending: open?.ending ?? null, ask: ask ?? null }] : [];
    chats.get(chatId)?.setState({ devices: entry });
  };
  const askOf = (chatId) => chats.get(chatId)?.known.devices?.[0]?.ask ?? null;

  return {
    set({ off: isOff = false, devices, lang = "en", chat, ask, open, ending = null, second = false, fail: failing = 0 }) {
      off = isOff; fail = failing; w = WORDS[lang];
      list = (devices ?? [{}]).map((d, i) => ({ ...base(), ...(i ? { id: randomUUID(), slug: `pc-${i}` } : {}), ...d }));
      if (!chat) return;
      const [first] = list;
      if (open !== undefined) first.openVisits = [visit(chat, w.chat, open, { ending, ...(ending ? { state: "ended" } : {}) }), ...(second ? [visit("other", w.other, 17)] : [])];
      tell(chat, ask ? { visit: randomUUID(), wants: ask, why: w.why, command: COMMAND, at: iso(Date.now()) } : null);
    },
    /** `/api/v1/devices…` → [status, body] */
    person(method, [id, what], raw, query) {
      if (off) return no(409, "devices_off");
      const body = raw.length ? JSON.parse(raw) : {};
      if (method === "GET" && !id) return [200, list];
      if (method !== "GET" && fail > 0) return fail--, no(503, "unreachable");
      if (method === "POST" && !id) {
        if (list.some((d) => d.name === body.name)) return no(409, "name_taken");
        const known = list.find((d) => d.id === body.hostId);
        const made = { ...(known ?? { ...base(), id: randomUUID(), slug: "new", name: body.name }), address: body.address, setup: "waiting", reach: null, hostKey: null, checkedAt: null };
        list = known ? list.map((d) => (d === known ? made : d)) : [...list, made];
        return [200, made];
      }
      const device = list.find((d) => d.id === id);
      if (!device) return no(404, "device_unknown");
      const said = (change) => [200, Object.assign(device, change)];
      if (what === "visits") return [200, { visits: past(query.get("before") ? 1 : 0), hasMore: !query.get("before"), nextBefore: query.get("before") ? null : "page-2" }];
      if (what === "setup") return device.setup === "none" ? no(404, "device_unknown") : [200, { word: "EXAMPLE", command: `& {\n  # played, never run on a PC\n${Array.from({ length: 40 }, (_, i) => `  # line ${i + 1}`).join("\n")}\n}`, setup: device.setup }];
      if (what === "check") return device.setup === "waiting" && !device.hostKey ? no(409, "no_key") : said({ setup: device.setup === "waiting" ? "ready" : device.setup, reach: "ok", checkedAt: iso(Date.now()), ...(body.address ? { address: body.address } : {}) });
      if (what === "host-key") return said({ hostKey: body.line, setup: "ready", reach: "ok", checkedAt: iso(Date.now()) });
      if (what === "lock") return said({ locked: body.locked, ...(body.locked ? { openVisits: [] } : {}) });
      if (what === "settle") return said({ openVisits: device.openVisits.filter((v) => !v.ending) });
      if (method === "DELETE") {
        if (query.get("forget") || device.reach === "ok") list = list.filter((d) => d !== device);
        return said({ setup: "removing", openVisits: [] });
      }
      return [404, {}];
    },
    /** `/api/v1/chat-record/chats/<chat>/devices/<id>…` */
    chat(method, chatId, [, what], raw) {
      if (off) return no(409, "devices_off");
      if (fail > 0) return fail--, no(503, "unreachable");
      const [device] = list, body = raw.length ? JSON.parse(raw) : {}, ask = askOf(chatId);
      if (what === "decline") return ask?.visit === body.visit ? (tell(chatId, null), [200, {}]) : no(409, "visit_over");
      if (method === "DELETE") device.openVisits = device.openVisits.filter((v) => v.chatId !== chatId || v.ending);
      else device.openVisits = [...device.openVisits.filter((v) => v.chatId !== chatId), visit(chatId, w.chat, 60, { id: body.visit })];
      tell(chatId, null);
      return [200, {}];
    },
  };
}
