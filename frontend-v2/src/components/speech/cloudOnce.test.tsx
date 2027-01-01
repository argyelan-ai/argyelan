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
    expect(cloudButton()).toBeInTheDocument();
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

  it("keeps a recording the cloud refused; trying again is at home", async () => {
    rig.platform = { ...offBefore, transcribe: async (_r, { provider }) => { asked.push(provider); throw off(provider === "elevenlabs" ? "quota_used_up" : "service_off"); } };
    await show();
    await press(d.mic);
    await press(d.viaCloud);
    await press(d.done);
    expect(screen.getByText(d.quota.replace("{name}", "ElevenLabs"))).toBeInTheDocument();
    await press(d.retry);
    expect(asked).toEqual(["elevenlabs", "local"]);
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
