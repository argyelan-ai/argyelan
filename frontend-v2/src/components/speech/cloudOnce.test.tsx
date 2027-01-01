/**
 * The dictation at home is off and a recording is in hand: "this time via the
 * cloud". Nothing goes to the cloud without that tap, and the chosen
 * recogniser stays. The browser and the speech service are a fake platform.
 */
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";
import { FakeServer } from "@/lib/chatCore/__tests__/fakeServer";
import { Unreachable } from "@/lib/chatCore/transport";
import { SPEECH_PREFS_KEY } from "@/lib/speechPrefs";
import type { Platform, Status } from "@/components/conversation/useDictation";

vi.unmock("next-intl");
const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
type Stub = import("vitest").Mock<(...a: unknown[]) => Promise<void>>;
const rig = vi.hoisted(() => ({ platform: null as unknown as Platform, create: null as unknown as Stub, update: null as unknown as Stub }));
vi.mock("@/components/conversation/dictationPlatform", () => ({ browserPlatform: new Proxy({}, { get: (_t, k) => (rig.platform as never)[k] }) }));
vi.mock("@/lib/api", async (real) => {
  const mod = await real<typeof import("@/lib/api")>();
  return { ...mod, api: { ...mod.api, secrets: { ...mod.api.secrets, create: (...a: unknown[]) => rig.create(...a), update: (...a: unknown[]) => rig.update(...a) } } };
});
const { ConversationView } = await import("@/components/conversation/ConversationView");

const s = en.speechSetup;
const d = en.conversation.dictation;

/** The recogniser of every call that took a recording (`null`: the default). */
const asked: (string | null)[] = [];
let keyStored = true;
const off = (reason: string) => new Unreachable("", {}, { reason });
const base: Platform = {
  secure: () => true,
  canRecord: () => true,
  status: async (_signal, provider): Promise<Status> =>
    provider === "elevenlabs"
      ? { available: keyStored, maxSeconds: 600, where: "cloud", provider, ...(keyStored ? {} : { reason: "key_missing" }) }
      : { available: true, maxSeconds: 600, where: "home", provider: "local" },
  open: async () => ({ start() {}, stop: async () => new Blob([new Uint8Array(4)]), level: () => 0.4, release() {}, onEnded() {} }),
  transcribe: async (_r, { provider }) => {
    asked.push(provider);
    if (provider !== "elevenlabs") throw off("service_off");
    return { text: "hello world" };
  },
  cleanup: async (text) => ({ text, status: "unchanged", reason: null }),
  onHidden: () => () => {},
  now: () => Date.now(),
};
const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async (locale: "en" | "de" = "en") => {
  const server = new FakeServer();
  server.tellsState = true;
  render(<NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC"><ConversationView chatId="c" draft={{ transport: () => server.transport() }} /></NextIntlClientProvider>);
  await tick();
};
const press = async (name: string, inside: HTMLElement = document.body) => {
  fireEvent.click(within(inside).getByRole("button", { name }));
  await tick(400);
};
const field = () => document.querySelector("textarea") as HTMLTextAreaElement;
const record = async (words: typeof d = d) => {
  await press(words.mic);
  await press(words.done);
};
const cloudButton = () => screen.queryByRole("button", { name: d.viaCloud });

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  localStorage.clear();
  asked.length = 0;
  keyStored = true;
  rig.platform = base;
  rig.create = vi.fn(async () => {
    keyStored = true;
  });
  rig.update = vi.fn(async () => {
    keyStored = true;
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("dictation at home is off with a recording in hand", () => {
  it("keeps it, asks the cloud only on the tap, and leaves the choice at home", async () => {
    const chosen = JSON.stringify({ language: "auto", smooth: true, recogniser: "local" });
    localStorage.setItem(SPEECH_PREFS_KEY, chosen);
    await show();
    fireEvent.change(field(), { target: { value: "half a thought" } });
    await record();
    expect(screen.getByText(d.homeOff)).toBeInTheDocument();
    await tick(60_000);
    expect(asked).toEqual(["local"]);
    await press(d.retry);
    expect(asked).toEqual(["local", "local"]);
    expect(screen.getByText(d.homeOff)).toBeInTheDocument();
    await press(d.viaCloud);
    expect(asked).toEqual(["local", "local", "elevenlabs"]);
    expect(field().value).toBe("half a thought hello world");
    expect(localStorage.getItem(SPEECH_PREFS_KEY)).toBe(chosen);
    await record();
    expect(asked.at(-1)).toBe("local");
  });

  it("asks for the key first; going back keeps the recording and calls nothing", async () => {
    keyStored = false;
    await show();
    await record();
    await press(d.viaCloud);
    const sheet = screen.getByRole("dialog", { name: s.once.title });
    expect(within(sheet).getByLabelText(s.key)).toHaveAttribute("type", "password");
    expect(within(sheet).getByRole("button", { name: s.once.write })).toBeDisabled();
    await press(s.once.back, sheet);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByText(d.homeOff)).toBeInTheDocument();
    expect(rig.create).not.toHaveBeenCalled();
    expect(asked).toEqual([null]);
  });

  it("stores the key and then writes the recording", async () => {
    keyStored = false;
    await show();
    await record();
    await press(d.viaCloud);
    const sheet = screen.getByRole("dialog", { name: s.once.title });
    fireEvent.change(within(sheet).getByLabelText(s.key), { target: { value: "  k-123  " } });
    await press(s.once.write, sheet);
    expect(rig.create).toHaveBeenCalledWith({ key: "elevenlabs_api_key", value: "k-123", provider: "elevenlabs" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(asked).toEqual([null, "elevenlabs"]);
    expect(field().value).toBe("hello world");
  });

  it("overwrites a key entry that is there already, and says so when neither works", async () => {
    keyStored = false;
    rig.create = vi.fn(async () => {
      throw new Error("409");
    });
    rig.update = vi.fn(async () => {
      throw new Error("500");
    });
    await show();
    await record();
    await press(d.viaCloud);
    const sheet = screen.getByRole("dialog", { name: s.once.title });
    fireEvent.change(within(sheet).getByLabelText(s.key), { target: { value: "k-123" } });
    await press(s.once.write, sheet);
    expect(rig.update).toHaveBeenCalledWith("elevenlabs_api_key", { value: "k-123" });
    expect(within(sheet).getByRole("alert")).toHaveTextContent(s.once.notSaved);
    expect(asked).toEqual([null]);
    rig.update = vi.fn(async () => {});
    await press(s.once.write, sheet);
    expect(asked).toEqual([null, "elevenlabs"]);
  });

  it("says why when the cloud refuses too, and still has the recording", async () => {
    rig.platform = { ...base, transcribe: async (_r, { provider }) => { throw off(provider ? "quota_used_up" : "service_off"); } };
    await show();
    await record();
    await press(d.viaCloud);
    expect(screen.getByText(d.quota.replace("{name}", "ElevenLabs"))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: d.retry })).toBeInTheDocument();
    expect(cloudButton()).toBeNull();
  });

  it("does not call for a recording that was thrown away while the key was looked up", async () => {
    let answer: (v: Status) => void = () => {};
    rig.platform = { ...base, status: (signal, provider) => (provider === "elevenlabs" ? new Promise<Status>((r) => (answer = r)) : base.status(signal, provider)) };
    await show();
    await record();
    await press(d.viaCloud);
    await press(d.discard);
    await act(async () => answer({ available: true, maxSeconds: 600 }));
    await tick(400);
    expect(asked).toEqual([null]);
    expect(field().value).toBe("");
  });

  it("speaks German too", async () => {
    await show("de");
    await record(de.conversation.dictation);
    expect(screen.getByText(de.conversation.dictation.homeOff)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: de.conversation.dictation.viaCloud })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: de.speechSetup.info.open })).toBeInTheDocument();
  });
});

describe("dictation at home is off before anything is said", () => {
  /** The home recogniser answers "not available"; the cloud as `keyStored` says. */
  const calls: string[] = [];
  const offBefore: Platform = {
    ...base,
    prime: () => void calls.push("prime"),
    status: async (signal, provider) => {
      calls.push(`status:${provider}`);
      return provider === "elevenlabs" ? { ...(await base.status(signal, provider)), live: true } : { available: false, maxSeconds: 600, where: "home", provider: "local" };
    },
    open: async () => (calls.push("open"), base.open()),
    liveToken: async () => {
      calls.push("token");
      return { token: "t", url: "wss://example.invalid", modelId: "m" };
    },
    connect: () => {
      throw new Error("no socket for one recording");
    },
  };
  beforeEach(() => {
    calls.length = 0;
    rig.platform = offBefore;
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "auto", smooth: true, recogniser: "local" }));
  });

  it("offers the cloud for one recording, says so while it records, and asks at home again next time", async () => {
    const chosen = localStorage.getItem(SPEECH_PREFS_KEY);
    await show();
    fireEvent.change(field(), { target: { value: "half a thought" } });
    await press(d.mic);
    expect(screen.getByText(d.homeOffNow)).toBeInTheDocument();
    await tick(60_000);
    expect(calls).toEqual(["prime", "status:local"]);
    calls.length = 0;
    await press(d.viaCloud);
    // The sound is unlocked inside the tap, before anything is waited for.
    expect(calls).toEqual(["prime", "status:elevenlabs", "open"]);
    expect(screen.getByTestId("dictation-recogniser")).toHaveTextContent("ElevenLabs");
    expect(asked).toEqual([]);
    await press(d.done);
    expect(asked).toEqual(["elevenlabs"]);
    expect(field().value).toBe("half a thought hello world");
    expect(localStorage.getItem(SPEECH_PREFS_KEY)).toBe(chosen);
    calls.length = 0;
    await press(d.mic);
    expect(calls).toEqual(["prime", "status:local"]);
    expect(asked).toEqual(["elevenlabs"]);
  });

  it("asks for the key first, and unlocks the sound inside the tap that saves it", async () => {
    keyStored = false;
    let saved: () => void = () => {};
    rig.create = vi.fn(() => new Promise<void>((resolve) => (saved = () => ((keyStored = true), resolve()))));
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    const sheet = screen.getByRole("dialog", { name: s.once.title });
    expect(calls).not.toContain("open");
    fireEvent.change(within(sheet).getByLabelText(s.key), { target: { value: "k-123" } });
    calls.length = 0;
    fireEvent.click(within(sheet).getByRole("button", { name: s.once.record }));
    expect(calls).toEqual(["prime"]);
    await act(async () => saved());
    await tick(400);
    expect(calls).toContain("open");
    expect(screen.queryByRole("dialog")).toBeNull();
    await press(d.done);
    expect(asked).toEqual(["elevenlabs"]);
  });

  it("going back from the key sheet records nothing", async () => {
    keyStored = false;
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await press(s.once.back, screen.getByRole("dialog"));
    expect(calls).not.toContain("open");
    expect(asked).toEqual([]);
  });

  it("keeps a recording the cloud refused; trying again is the cloud again, the next one is at home", async () => {
    rig.platform = { ...offBefore, transcribe: async (_r, { provider }) => { asked.push(provider); throw off(provider === "elevenlabs" ? "quota_used_up" : "service_off"); } };
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await press(d.done);
    expect(screen.getByText(d.quota.replace("{name}", "ElevenLabs"))).toBeInTheDocument();
    await press(d.retry);
    expect(asked).toEqual(["elevenlabs", "elevenlabs"]);
    await press(d.discard);
    calls.length = 0;
    await press(d.mic);
    expect(calls).toEqual(["prime", "status:local"]);
  });

  it("offers nothing when the chosen recogniser is the cloud", async () => {
    rig.platform = { ...base, status: async () => ({ available: false, maxSeconds: 600, where: "cloud", provider: "elevenlabs" }) };
    await show();
    await press(d.mic);
    expect(screen.getByText(d.off)).toBeInTheDocument();
    expect(cloudButton()).toBeNull();
  });
});

describe("the service at home is too slow", () => {
  it("keeps the recording and offers the cloud", async () => {
    rig.platform = { ...base, transcribe: async (_r, { provider }) => { asked.push(provider); if (provider !== "elevenlabs") throw off("service_slow"); return { text: "hello world" }; } };
    await show();
    await record();
    expect(screen.getByText(d.homeSlow)).toBeInTheDocument();
    await press(d.viaCloud);
    expect(asked).toEqual([null, "elevenlabs"]);
  });
});

describe("no offer of the cloud", () => {
  it.each([
    ["the service at home could not write it", new Unreachable("", {}, { reason: "transcription_failed" })],
    ["nothing answered at all", new Unreachable("")],
  ])("%s", async (_name, error) => {
    rig.platform = { ...base, transcribe: async () => { throw error; } };
    await show();
    await record();
    expect(screen.getByRole("button", { name: d.retry })).toBeInTheDocument();
    expect(cloudButton()).toBeNull();
  });

  it("the cloud is the chosen recogniser already", async () => {
    localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ recogniser: "elevenlabs" }));
    rig.platform = { ...base, transcribe: async () => { throw off("service_off"); } };
    await show();
    await record();
    expect(screen.getByRole("button", { name: d.retry })).toBeInTheDocument();
    expect(cloudButton()).toBeNull();
  });
});

/** Every microphone that was opened and not given back. */
let live = 0;
const countingOpen = async () => {
  live += 1;
  let open = true;
  return { ...(await base.open()), release: () => void (open && ((open = false), (live -= 1))) };
};
const recordingRow = () => document.querySelector('[data-region="dictation"]');
/** The rule: no microphone runs without the recording line in sight. */
const noUnseenMicrophone = () => expect(live > 0 && !recordingRow(), `microphones open without a line: ${live}`).toBe(false);
const homeOffPlatform = (): Platform => ({
  ...base,
  status: async (signal, provider) => (provider === "elevenlabs" ? base.status(signal, provider) : { available: false, maxSeconds: 600, where: "home", provider: "local" }),
  open: countingOpen,
});
const view = (chat: string) => {
  const server = new FakeServer();
  server.tellsState = true;
  return <NextIntlClientProvider locale="en" messages={en} timeZone="UTC"><ConversationView chatId={chat} draft={{ transport: () => server.transport() }} /></NextIntlClientProvider>;
};
const showChat = async () => {
  const r = render(view("c"));
  await tick();
  return r;
};
/** A promise that is resolved from outside. */
const held = <T,>() => {
  let go: (v: T) => void = () => {};
  const promise = new Promise<T>((resolve) => (go = resolve));
  return {
    promise,
    go: async (v: T) => {
      await act(async () => go(v));
      await tick(400);
    },
  };
};
const submitKey = (button: string) => {
  const sheet = screen.getByRole("dialog", { name: s.once.title });
  fireEvent.change(within(sheet).getByLabelText(s.key), { target: { value: "k-123" } });
  fireEvent.click(within(sheet).getByRole("button", { name: button }));
  return sheet;
};
type Leave = (r: ReturnType<typeof render>) => Promise<void>;
const ways: [string, Leave][] = [
  ["the page is left", async (r) => void r.unmount()],
  ["another chat is opened", async (r) => (r.rerender(view("other")), void (await tick()))],
];

describe.each(ways)("no microphone runs unseen: %s", (_name, leave) => {
  beforeEach(() => void (live = 0));

  it("while the key is stored", async () => {
    keyStored = false;
    const save = held<void>();
    rig.create = vi.fn(() => save.promise);
    rig.platform = homeOffPlatform();
    const r = await showChat();
    await press(d.mic);
    await press(d.viaCloud);
    submitKey(s.once.record);
    await leave(r);
    keyStored = true;
    await save.go();
    await tick(601_000);
    expect(live).toBe(0);
    expect(asked).toEqual([]);
    noUnseenMicrophone();
  });

  it("while the cloud is looked up", async () => {
    const look = held<Status>();
    const p = homeOffPlatform();
    rig.platform = { ...p, status: (signal, provider) => (provider === "elevenlabs" ? look.promise : p.status(signal, provider)) };
    const r = await showChat();
    await press(d.mic);
    await press(d.viaCloud);
    await leave(r);
    await look.go({ available: true, maxSeconds: 600, where: "cloud" });
    expect(live).toBe(0);
    noUnseenMicrophone();
  });

  it("while the microphone is asked for", async () => {
    const mic = held<void>();
    rig.platform = { ...homeOffPlatform(), open: () => mic.promise.then(countingOpen) };
    const r = await showChat();
    await press(d.mic);
    await press(d.viaCloud);
    await leave(r);
    await mic.go();
    expect(live).toBe(0);
    noUnseenMicrophone();
  });

  it("while it records", async () => {
    rig.platform = homeOffPlatform();
    const r = await showChat();
    await press(d.mic);
    await press(d.viaCloud);
    expect(live).toBe(1);
    noUnseenMicrophone();
    await leave(r);
    await tick(601_000);
    expect(live).toBe(0);
    expect(asked).toEqual([]);
  });

  it("and the key sheet goes with it", async () => {
    keyStored = false;
    rig.platform = homeOffPlatform();
    const r = await showChat();
    await press(d.mic);
    await press(d.viaCloud);
    await leave(r);
    await tick(400);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("no microphone runs unseen: the app is in the background", () => {
  beforeEach(() => void (live = 0));

  it("when the key is stored by then: nothing opens to stay", async () => {
    keyStored = false;
    let hidden = false;
    const save = held<void>();
    rig.create = vi.fn(() => save.promise);
    rig.platform = { ...homeOffPlatform(), hidden: () => hidden };
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    submitKey(s.once.record);
    hidden = true;
    keyStored = true;
    await save.go();
    expect(live).toBe(0);
  });

  it("while recording for the cloud: kept, nothing sent without a tap, and writing it goes where the row says", async () => {
    let hide = () => {};
    rig.platform = { ...homeOffPlatform(), onHidden: (cb) => ((hide = cb), () => {}) };
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await act(async () => hide());
    await tick(601_000);
    expect(live).toBe(0);
    expect(asked).toEqual([]);
    expect(screen.getByText(d.interrupted)).toBeInTheDocument();
    expect(screen.getByTestId("dictation-recogniser")).toHaveTextContent("ElevenLabs");
    await press(d.writeIt);
    expect(asked).toEqual(["elevenlabs"]);
  });
});

describe("late answers", () => {
  it("a save that ends after Back sends nothing, also with the sheet open again", async () => {
    keyStored = false;
    const save = held<void>();
    rig.create = vi.fn(() => save.promise);
    await show();
    await record();
    await press(d.viaCloud);
    await press(s.once.back, submitKey(s.once.write));
    await press(d.viaCloud);
    keyStored = true;
    await save.go();
    expect(screen.getByRole("dialog", { name: s.once.title })).toBeInTheDocument();
    expect(asked).toEqual([null]);
  });

  it("a save that ends after Back opens no microphone", async () => {
    keyStored = false;
    live = 0;
    const save = held<void>();
    rig.create = vi.fn(() => save.promise);
    rig.platform = homeOffPlatform();
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await press(s.once.back, submitKey(s.once.record));
    keyStored = true;
    await save.go();
    expect(live).toBe(0);
  });

  it("a lookup that ends after Try again is not followed by the cloud; the next tap on the cloud works", async () => {
    const looks: ReturnType<typeof held<Status>>[] = [];
    rig.platform = { ...base, status: (signal, provider) => (provider === "elevenlabs" ? (looks.push(held<Status>()), looks.at(-1)!.promise) : base.status(signal, provider)) };
    await show();
    await record();
    await press(d.viaCloud);
    await press(d.retry);
    await press(d.viaCloud);
    expect(looks).toHaveLength(2);
    await looks[0].go({ available: true, maxSeconds: 600 });
    expect(asked).toEqual([null, null]);
    await looks[1].go({ available: true, maxSeconds: 600 });
    expect(asked).toEqual([null, null, "elevenlabs"]);
  });

  it("the cloud gets the very recording that was tapped", async () => {
    let n = 0;
    const sent: unknown[] = [];
    rig.platform = {
      ...base,
      open: async () => ({ ...(await base.open()), stop: async () => new Blob(["x".repeat(++n)]) }),
      transcribe: async (rec, o) => (sent.push(rec.blob), base.transcribe(rec, o)),
    };
    const look = held<Status>();
    const status = rig.platform.status;
    rig.platform.status = (signal, provider) => (provider === "elevenlabs" ? look.promise : status(signal, provider));
    await show();
    await record();
    await press(d.viaCloud);
    await press(d.discard);
    await record();
    await look.go({ available: true, maxSeconds: 600 });
    expect(sent).toHaveLength(2);
    expect(asked).toEqual([null, null]);
  });
});

describe("the cloud way after a failure, and what is said", () => {
  it("home is back after one recording over the cloud: the next one is written at home", async () => {
    keyStored = true;
    let back = false;
    rig.platform = {
      ...homeOffPlatform(),
      status: async (signal, provider) =>
        provider === "elevenlabs" || back ? base.status(signal, provider) : { available: false, maxSeconds: 600, where: "home", provider: "local" },
      transcribe: async (_r, { provider }) => (asked.push(provider), { text: "hello world" }),
    };
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await press(d.done);
    expect(asked).toEqual(["elevenlabs"]);
    back = true;
    await record();
    expect(asked).toEqual(["elevenlabs", null]);
  });

  it("network gone while the cloud writes: recording kept, the cloud still offered", async () => {
    rig.platform = { ...base, transcribe: async (_r, { provider }) => { asked.push(provider); throw provider === "elevenlabs" ? new Unreachable("") : off("service_off"); } };
    await show();
    await record();
    await press(d.viaCloud);
    expect(screen.getByText(d.offline)).toBeInTheDocument();
    expect(cloudButton()).toBeNull();
    expect(screen.getByRole("button", { name: d.viaHome })).toBeInTheDocument();
    await press(d.retry);
    expect(asked).toEqual([null, "elevenlabs", "elevenlabs"]);
  });

  it("names the cloud while it writes", async () => {
    const text = held<{ text: string }>();
    rig.platform = { ...base, transcribe: (_r, { provider }) => (provider === "elevenlabs" ? text.promise : Promise.reject(off("service_off"))) };
    await show();
    await record();
    await press(d.viaCloud);
    expect(screen.getByTestId("dictation-recogniser")).toHaveTextContent("ElevenLabs");
    await text.go({ text: "x" });
  });

  it("the grey microphone says that dictation is off", async () => {
    rig.platform = homeOffPlatform();
    await show();
    await press(d.mic);
    expect(screen.getByRole("button", { name: d.micOff })).toBeInTheDocument();
  });

  it("the typed key is gone after Back and never in the browser's storage", async () => {
    keyStored = false;
    await show();
    await record();
    await press(d.viaCloud);
    const sheet = screen.getByRole("dialog", { name: s.once.title });
    fireEvent.change(within(sheet).getByLabelText(s.key), { target: { value: "k-secret" } });
    await press(s.once.back, sheet);
    await press(d.viaCloud);
    expect(screen.getByLabelText(s.key)).toHaveValue("");
    await press(s.once.write, submitKey(s.once.write));
    expect(JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.cookie])).not.toContain("k-123");
    expect(JSON.stringify([{ ...localStorage }, { ...sessionStorage }, document.cookie])).not.toContain("k-secret");
  });
});

describe("one button for each way", () => {
  const homeButton = () => screen.queryByRole("button", { name: d.viaHome });
  const refusing = (): Platform => ({ ...base, transcribe: async (_r, { provider }) => { asked.push(provider); throw off(provider === "elevenlabs" ? "service_busy" : "service_off"); } });

  it("after a refusal at home the other way is the cloud", async () => {
    rig.platform = refusing();
    await show();
    await record();
    expect(cloudButton()).toBeInTheDocument();
    expect(homeButton()).toBeNull();
    await press(d.retry);
    expect(asked).toEqual([null, null]);
  });

  it("after a refusal of the cloud, trying again is the cloud and the other button is at home", async () => {
    rig.platform = refusing();
    await show();
    await record();
    await press(d.viaCloud);
    expect(cloudButton()).toBeNull();
    await press(d.retry);
    expect(asked).toEqual([null, "elevenlabs", "elevenlabs"]);
    await press(d.viaHome);
    expect(asked).toEqual([null, "elevenlabs", "elevenlabs", null]);
    expect(cloudButton()).toBeInTheDocument();
    expect(homeButton()).toBeNull();
  });

  it("trying the cloud again without a stored key asks for it", async () => {
    rig.platform = { ...base, transcribe: async (_r, { provider }) => { asked.push(provider); throw off(provider ? "key_missing" : "service_off"); } };
    await show();
    await record();
    await press(d.viaCloud);
    keyStored = false;
    await press(d.retry);
    expect(screen.getByRole("dialog", { name: s.once.title })).toBeInTheDocument();
    expect(asked).toEqual([null, "elevenlabs"]);
  });

  it.each([["no reason", undefined], ["not set up", "not_set_up"]])("is offered before a recording when the one at home says: %s", async (_name, reason) => {
    rig.platform = { ...offBefore, status: async (signal, provider) => (provider === "elevenlabs" ? base.status(signal, provider) : { available: false, maxSeconds: 600, where: "home", provider: "local", ...(reason ? { reason } : {}) }) };
    await show();
    await press(d.mic);
    expect(screen.getByRole("button", { name: d.viaCloud })).toBeInTheDocument();
  });

  it("is offered with a recording in hand when the one at home is not set up", async () => {
    rig.platform = { ...base, transcribe: async () => { throw off("not_set_up"); } };
    await show();
    await record();
    expect(screen.getByRole("button", { name: d.viaCloud })).toBeInTheDocument();
  });
});
