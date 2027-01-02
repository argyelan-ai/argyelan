import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../messages/en.json";
import { ChatDevices } from "./ChatDevices";
import { DeviceAskCard } from "./DeviceAskCard";
import { DeviceLines } from "./DeviceLine";
import { AddDevice } from "./AddDevice";
import { DeviceList } from "./DeviceList";
import { DeviceNow } from "./DeviceNow";
import { DeviceSetup } from "./DeviceSetup";
import { DeviceSheet } from "./DeviceSheet";
import { VisitLine } from "./DeviceHistory";
import { AddressRefusal, DevicesContext, type Device, type Devices } from "./devices";

const pc = (over: Partial<Device> = {}): Device => ({ id: "d", name: "Windows PC", address: "192.0.2.20", account: "worker", setup: "ready", reach: "ok", locked: false, grants: [], visits: [], ...over });
const open = (min: number) => [{ chatId: "c", chat: "Game server", from: Date.now(), until: Date.now() + min * 60_000 }];
const calls = { allow: vi.fn(), end: vi.fn(), settle: vi.fn(), retry: vi.fn(), remove: vi.fn(), forget: vi.fn(), setLocked: vi.fn(), connect: vi.fn(), add: vi.fn(), begin: vi.fn(), renew: vi.fn() };
const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/clipboard", () => ({ copyText: async () => true }));
const show = (ui: React.ReactNode, device: Device | null, over: Partial<Devices> = {}) =>
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <DevicesContext.Provider value={device && ({ devices: [device], loadVisits: () => {}, command: "the command", secureSite: "https://a.example", link: { kind: "idle" }, cleanup: "the cleanup command", ...calls, ...over } as unknown as Devices)}>{ui}</DevicesContext.Provider>
    </NextIntlClientProvider>,
  );

const browser = (name: string) => vi.spyOn(window.navigator, "userAgent", "get").mockReturnValue(name);
beforeEach(() => void browser("Mozilla/5.0 (Windows NT 10.0)"));
beforeEach(() => vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] }));
afterEach(() => {
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("the strip above the message field", () => {
  it("is not there without access, nor for another chat, and goes when the time is over", () => {
    const { container, unmount } = show(<DeviceLines chatId="c" />, pc());
    expect(container.innerHTML).toBe("");
    unmount();
    const other = show(<DeviceLines chatId="x" />, pc({ grants: open(5) }));
    expect(other.container.innerHTML).toBe("");
    other.unmount();
    const own = show(<DeviceLines chatId="c" />, pc({ grants: open(5) }));
    expect(screen.getByRole("status").textContent).toBe("5 min left");
    act(() => void vi.advanceTimersByTime(6 * 60_000));
    expect(own.getByRole("status").textContent).toBe("less than 1 min left");
  });
  it.each(["unreachable", "trying"] as const)("says that the access is open and can be ended while the device is %s", (reach) => {
    show(<DeviceLines chatId="c" />, pc({ grants: open(5), reach }));
    expect(screen.getByRole("group").textContent).toMatch(/ · 5 min left/);
    fireEvent.click(screen.getByRole("button", { name: "End" }));
    expect(calls.end).toHaveBeenCalledWith("d", "c");
  });
});

describe("devices in the options of the chat", () => {
  it("asks for how long before it allows, and offers nothing while all are locked out", () => {
    const { unmount } = show(<ChatDevices chatId="c" />, pc());
    fireEvent.click(screen.getByRole("button", { name: "Allow Windows PC" }));
    expect(calls.allow).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /^Until / }));
    expect(calls.allow).toHaveBeenCalledWith("d", "c", "today");
    unmount();
    show(<ChatDevices chatId="c" />, pc({ locked: true }));
    expect(screen.queryByRole("button")).toBeNull();
  });
});

const press = (name: string | RegExp) => fireEvent.click(screen.getByRole("button", { name }));

describe("the page of a device", () => {
  it("says the time as a number and in lines, and both get smaller", () => {
    show(<DeviceNow device={pc({ grants: open(42) })} onPage={() => {}} />, pc());
    expect(screen.getByText("42 min left")).toBeTruthy();
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("42");
    act(() => void vi.advanceTimersByTime(10 * 60_000));
    expect(screen.getByText("32 min left")).toBeTruthy();
    expect(screen.getByRole("meter").getAttribute("aria-valuenow")).toBe("32");
  });
  it("keeps a way to copy the command again after it was copied", async () => {
    show(<DeviceSetup device={pc({ setup: "waiting" })} onDone={() => {}} />, pc());
    await act(async () => press("Copy command"));
    expect(screen.getAllByText("Command copied")[0]).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy again" })).toBeTruthy();
    press("Connect");
    expect(calls.connect).toHaveBeenCalledWith("d", undefined);
  });
});

describe("the window of a chat", () => {
  it("leaves setting up and removing to the settings", () => {
    const other = pc({ reach: "changed" });
    show(<DeviceSheet device={other} open onOpenChange={() => {}} />, other);
    expect(screen.queryByRole("button", { name: "Remove PC" })).toBeNull();
    press("Yes, this is my PC");
    expect(push).toHaveBeenCalledWith("/settings?section=devices&device=d&page=setup");
  });
});

describe("one next step at a time", () => {
  const waiting = pc({ setup: "waiting" });
  it("gives the command out only at a Windows PC, and lets the device wait in the list meanwhile", () => {
    browser("Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X)");
    const fresh = pc({ setup: "none" });
    show(<DeviceSetup device={fresh} onDone={() => {}} />, fresh);
    expect(calls.begin).toHaveBeenCalledWith("d", "192.0.2.20");
    expect(screen.getByText("https://a.example")).toBeTruthy();
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Got it"]);
  });
  it("offers to check the address when the PC does not respond", async () => {
    show(<DeviceSetup device={waiting} onDone={() => {}} />, waiting, { link: { kind: "failed", why: "off" } });
    await act(async () => press("Copy command"));
    expect(screen.getByRole("button", { name: "Check address" })).toBeTruthy();
  });
  it("shows Connect only once the command was copied", async () => {
    show(<DeviceSetup device={waiting} onDone={() => {}} />, waiting);
    expect(screen.queryByText(/Connect/)).toBeNull();
    await act(async () => press("Copy command"));
    expect(screen.getByText("Click “Connect” here")).toBeTruthy();
  });
  it("leads back to copying when the PC refuses, and the reason goes with it", async () => {
    show(<DeviceSetup device={waiting} onDone={() => {}} />, waiting, { link: { kind: "failed", why: "refused" } });
    expect(screen.getByRole("alert").textContent).toContain("still refuses access");
    expect(screen.queryByRole("button", { name: "Connect" })).toBeNull();
    calls.renew.mockResolvedValueOnce("the command");
    await act(async () => press("Copy again"));
    expect(calls.renew).toHaveBeenCalledWith("d");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Connect" })).toBeTruthy();
  });
});

describe("a stop that was not confirmed", () => {
  const unsure = (again: boolean) => pc({ grants: [{ ...open(5)[0], ending: "unsure", again }] });
  it("offers a way out only after the second try", () => {
    const { unmount } = show(<DeviceNow device={unsure(false)} onPage={() => {}} />, pc());
    expect(screen.queryByRole("button", { name: "I restarted the PC" })).toBeNull();
    unmount();
    show(<DeviceNow device={unsure(true)} onPage={() => {}} />, pc());
    press("I restarted the PC");
    expect(calls.settle).toHaveBeenCalledWith("d", "c");
  });
});

describe("taking access away", () => {
  it("asks first", () => {
    show(<DeviceNow device={pc()} onPage={() => {}} />, pc());
    press("Remove PC");
    expect(calls.remove).not.toHaveBeenCalled();
    press("Remove");
    expect(calls.remove).toHaveBeenCalledWith("d");
  });
});

describe("what stays on the PC", () => {
  const open = () => {
    show(<DeviceNow device={pc()} onPage={() => {}} />, pc());
    press("Remove PC");
    press("What stays on the PC?");
  };
  it("names the account, and gives the command out at the PC", () => {
    open();
    expect(screen.getByText(/The empty “argyelan” account stays/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Copy cleanup command" })).toBeTruthy();
    expect(calls.remove).not.toHaveBeenCalled();
  });
  it("only says where the command is on any other device", () => {
    browser("Mozilla/5.0 (iPhone)");
    open();
    expect(screen.getByText(/in Argyelan on the PC itself/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy cleanup command" })).toBeNull();
  });
});

describe("a different PC at the address", () => {
  const other = pc({ reach: "changed", grants: open(5) });
  it("offers to keep it closed first, and never trusts from this page", () => {
    const onPage = vi.fn();
    show(<DeviceNow device={other} onPage={onPage} />, other);
    press("Keep it locked");
    expect(calls.setLocked).toHaveBeenCalledWith("d", true);
    press("Yes, this is my PC");
    expect(onPage).toHaveBeenCalledWith("setup");
    expect(calls.connect).not.toHaveBeenCalled();
  });
  it("is set up again like a new one: nothing to compare", async () => {
    show(<DeviceSetup device={other} onDone={() => {}} />, other);
    await act(async () => press("Copy command"));
    expect(screen.queryByRole("textbox")).toBeNull();
    press("Connect");
    expect(calls.connect).toHaveBeenCalledWith("d", undefined);
  });
  it("asks for the PC's answer only when it did not arrive, and can start over", () => {
    show(<DeviceSetup device={other} onDone={() => {}} />, other, { link: { kind: "failed", why: "silent" } });
    expect(screen.queryByRole("list")).toBeNull();
    expect(screen.getByRole("button", { name: "Connect" })).toHaveProperty("disabled", true);
    fireEvent.change(screen.getByLabelText("Paste the PC's answer"), { target: { value: " ssh-ed25519 KEY " } });
    press("Connect");
    expect(calls.connect).toHaveBeenCalledWith("d", "ssh-ed25519 KEY");
    press("Start over");
    expect(calls.renew).toHaveBeenCalledWith("d");
    expect(screen.getByRole("button", { name: "Copy command" })).toBeTruthy();
  });
  it("gives out no command on a page without HTTPS, but the way to one", () => {
    show(<DeviceSetup device={other} onDone={() => {}} />, other, { command: "insecure" });
    const way = screen.getByRole("button", { name: "Open the secure address" });
    expect(way.getAttribute("href")).toBe("https://a.example/settings?section=devices&device=d&page=setup");
    expect(screen.queryByText("Copy command")).toBeNull();
  });
  it("cannot be allowed from the options of a chat", () => {
    show(<ChatDevices chatId="x" />, other);
    expect(screen.getByText("a different PC is responding")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("a PC that does not answer while a chat has access", () => {
  it("still lets the person end the access", async () => {
    const end = vi.fn(async () => {});
    const d = pc({ grants: open(5), reach: "unreachable" });
    show(<DeviceNow device={d} onPage={() => {}} />, d, { end });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /^End access/ })));
    expect(end).toHaveBeenCalledWith("d", "c");
  });
});

describe("a PC that is already in the list", () => {
  it("is opened instead of added a second time", () => {
    const onAdded = vi.fn();
    show(<AddDevice open onOpenChange={() => {}} onAdded={onAdded} />, pc());
    fireEvent.change(screen.getByLabelText("Address on your home network"), { target: { value: " 192.0.2.20 " } });
    press("Open");
    expect(onAdded).toHaveBeenCalledWith("d");
    expect(calls.add).not.toHaveBeenCalled();
  });

  it("keeps the dialog and its fields when the server refuses the name", async () => {
    const add = vi.fn(async () => { throw new Error('API 409: {"detail":{"reason":"name_taken"}}'); });
    show(<AddDevice open onOpenChange={() => {}} onAdded={() => {}} />, pc(), { add });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Study" } });
    fireEvent.change(screen.getByLabelText("Address on your home network"), { target: { value: "192.0.2.30" } });
    await act(async () => press("Continue"));
    expect(add).toHaveBeenCalledWith("Study", "192.0.2.30");
    expect(screen.getByLabelText("Name")).toHaveValue("Study");
    expect(screen.getByRole("button", { name: "Continue" })).not.toBeDisabled();
  });
});

describe("the strip from the chat's state document", () => {
  const doc = (over: Record<string, unknown> = {}) => ({
    id: "d", name: "pc", visit: "v",
    from: new Date(Date.now()).toISOString(),
    until: new Date(Date.now() + 5 * 60_000).toISOString(),
    ending: null, ask: null, ...over,
  });
  it("keeps the window the server says is open when the clock here is ahead, and says less than a minute", () => {
    const { container } = show(<DeviceLines chatId="c" devices={[doc()] as never} />, pc());
    expect(screen.getByRole("status").textContent).toBe("5 min left");
    press("End");
    expect(calls.end).toHaveBeenCalledWith("d", "c");
    act(() => void vi.advanceTimersByTime(6 * 60_000));
    expect(screen.getByRole("status").textContent).toBe("less than 1 min left");
    expect(container.querySelector("[data-device-line]")).toBeTruthy();
  });
  it("shows a stop that is not confirmed from the document", () => {
    const { container } = show(<DeviceLines chatId="c" devices={[doc({ ending: "unsure" })] as never} />, pc());
    expect(screen.getByRole("status").textContent).toBe("something may still be running");
    press("View");
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(container.querySelector("[data-device-line]")?.getAttribute("data-device-line")).toBe("unsure");
  });
});

describe("two chats at one device", () => {
  it("shows both and ends only the one that was tapped", () => {
    const second = { chatId: "x", chat: "Photos", from: Date.now(), until: Date.now() + 5 * 60_000 };
    const both = pc({ grants: [...open(5), second] });
    show(<DeviceNow device={both} onPage={() => {}} />, both);
    expect(screen.getByText("Game server")).toBeTruthy();
    expect(screen.getByText("Photos")).toBeTruthy();
    press("End access: Photos");
    expect(calls.end).toHaveBeenCalledWith("d", "x");
  });
});

describe("cleanup is only there when the server sends a text", () => {
  it("leaves the remove dialog without the cleanup part when there is no command", () => {
    show(<DeviceNow device={pc()} onPage={() => {}} />, pc(), { cleanup: null });
    press("Remove PC");
    expect(screen.getByText(/Chats can no longer reach/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "What stays on the PC?" })).toBeNull();
  });
});

describe("no failure is silent", () => {
  const fail = () => Promise.reject(new Error('API 409: {"detail":{"reason":"busy"}}'));
  const alert = () => screen.getByRole("alert").textContent;

  it("allow failure says so and the allow control works again", async () => {
    const allow = vi.fn(fail);
    show(<ChatDevices chatId="c" />, pc(), { allow });
    press("Allow Windows PC");
    await act(async () => press(/^Until /));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(allow).toHaveBeenCalledTimes(1);
    press("Allow Windows PC");
    await act(async () => press(/^Until /));
    expect(allow).toHaveBeenCalledTimes(2);
  });

  it("End failure says the access is still open, in the options and on the page", async () => {
    const end = vi.fn(fail);
    const { unmount } = show(<ChatDevices chatId="c" />, pc({ grants: open(5) }), { end });
    await act(async () => press("End access: Windows PC"));
    expect(alert()).toBe("The access is still open. Please try again.");
    expect(screen.getByRole("button", { name: "End access: Windows PC" })).not.toBeDisabled();
    unmount();
    show(<DeviceNow device={pc({ grants: open(5) })} onPage={() => {}} />, pc({ grants: open(5) }), { end });
    await act(async () => press("End access"));
    expect(alert()).toBe("The access is still open. Please try again.");
    expect(screen.getByRole("button", { name: "End access" })).not.toBeDisabled();
  });

  it("Stop it again that fails does not say the access is open: it is shut", async () => {
    const d = pc({ grants: [{ ...open(5)[0], ending: "unsure" }] });
    show(<DeviceNow device={d} onPage={() => {}} />, d, { end: vi.fn(async () => { throw new Error("lost"); }) });
    await act(async () => press("Stop it again"));
    expect(alert()).toBe("That didn't work. Please try again.");
  });

  it("the strip's End sends the DELETE without the list and says when it fails", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ detail: { reason: "busy" } }), { status: 409 }));
    const doc = { id: "d", name: "pc", visit: "v", from: new Date(Date.now()).toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString(), ending: null, ask: null };
    show(<DeviceLines chatId="c" devices={[doc] as never} />, null);
    expect(screen.getByRole("status").textContent).toBe("5 min left");
    await act(async () => press("End"));
    expect(fetchSpy).toHaveBeenCalledWith("/api/v1/chat-record/chats/c/devices/d", expect.objectContaining({ method: "DELETE" }));
    expect(alert()).toBe("The access is still open. Please try again.");
    expect(screen.getByRole("button", { name: "End" })).not.toBeDisabled();
    fetchSpy.mockRestore();
  });

  it("settle, lock and connection failures say so and leave their control usable", async () => {
    const settle = vi.fn(fail);
    const unsure = pc({ grants: [{ ...open(5)[0], ending: "unsure", again: true }] });
    const { unmount } = show(<DeviceNow device={unsure} onPage={() => {}} />, unsure, { settle });
    await act(async () => press("I restarted the PC"));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(screen.getByRole("button", { name: "I restarted the PC" })).not.toBeDisabled();
    unmount();

    const setLocked = vi.fn(fail);
    const { unmount: unmount2 } = show(<DeviceNow device={pc()} onPage={() => {}} />, pc(), { setLocked });
    await act(async () => fireEvent.click(screen.getByRole("switch", { name: "Chats can ask for access" })));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(screen.getByRole("switch", { name: "Chats can ask for access" })).not.toBeDisabled();
    unmount2();

    const setAddress = vi.fn(fail);
    show(<DeviceNow device={pc()} onPage={() => {}} />, pc(), { setAddress });
    press("Connection");
    const dialog = screen.getByRole("dialog");
    const inputs = dialog.querySelectorAll("input");
    fireEvent.change(inputs[0], { target: { value: "192.0.2.21" } });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Save" })));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled();
  });

  it("remove and forget failures keep the dialog and say so", async () => {
    const remove = vi.fn(fail);
    const { unmount } = show(<DeviceNow device={pc()} onPage={() => {}} />, pc(), { remove });
    press("Remove PC");
    const dialog = screen.getByRole("dialog");
    await act(async () => fireEvent.click(within(dialog).getByRole("button", { name: "Remove" })));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Remove" })).not.toBeDisabled();
    unmount();

    const forget = vi.fn(fail);
    const late = pc({ setup: "removing" });
    show(<DeviceNow device={late} onPage={() => {}} />, late, { forget });
    press("Remove from the list now");
    const dialog2 = screen.getByRole("dialog");
    await act(async () => fireEvent.click(within(dialog2).getByRole("button", { name: "Remove from the list" })));
    expect(alert()).toBe("That didn't work. Please try again.");
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Remove from the list" })).not.toBeDisabled();
  });

  it("add names taken and known devices in words a person can use", async () => {
    const add = vi.fn(async () => { throw new Error('API 409: {"detail":{"reason":"name_taken"}}'); });
    show(<AddDevice open onOpenChange={() => {}} onAdded={() => {}} />, pc(), { add });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Study" } });
    fireEvent.change(screen.getByLabelText("Address on your home network"), { target: { value: "192.0.2.30" } });
    await act(async () => press("Continue"));
    expect((screen.getByRole("alert")).textContent).toBe("That name is already taken. Choose another one.");

    add.mockImplementationOnce(async () => { throw new Error('API 409: {"detail":{"reason":"device_known"}}'); });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Study 2" } });
    await act(async () => press("Continue"));
    expect((screen.getByRole("alert")).textContent).toBe("That address belongs to another device. Check it or open that PC.");
    expect(screen.getByLabelText("Name")).toHaveValue("Study 2");
    expect(screen.getByRole("button", { name: "Continue" })).not.toBeDisabled();
  });

  it("a failed setup command has its own state with Try again, and a missing register address is asked first", async () => {
    const { unmount } = show(<DeviceSetup device={pc({ setup: "waiting" })} onDone={() => {}} />, pc({ setup: "waiting" }), { command: "failed" });
    expect(screen.getByRole("alert").textContent).toBe("Couldn't make the setup command. Please try again.");
    await act(async () => press("Try again"));
    expect(calls.renew).toHaveBeenCalledWith("d");
    unmount();

    const begin = vi.fn(async () => {});
    const none = pc({ setup: "none", address: "" });
    show(<DeviceSetup device={none} onDone={() => {}} />, none, { begin });
    expect(screen.getByLabelText("Address on your home network")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy command" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Address on your home network"), { target: { value: " 192.0.2.31 " } });
    await act(async () => press("Continue"));
    expect(begin).toHaveBeenCalledWith("d", "192.0.2.31");
  });
});

describe("the card", () => {
  const ask = { id: "d", name: "pc", visit: "v", from: null, until: null, ending: null, ask: { visit: "v", wants: "access", why: "I want to look.", command: "Get-Service", at: null } } as const;
  it("does not take a tap in its first moment", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response("{}", { status: 200 }));
    show(<DeviceAskCard chatId="c" item={ask} />, pc());
    fireEvent.click(screen.getByRole("button", { name: "Yes, 1 hour" }));
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["", "Yes, 1 hour", expect.stringMatching(/^Yes, until \d\d:\d\d$/), "No"]);
    fetchSpy.mockRestore();
  });
});


describe("access and its end come before reach", () => {
  it("on the device page an open window while unreachable shows access, the quiet line, End first and Check connection second", () => {
    const d = pc({ grants: open(12), reach: "unreachable" });
    show(<DeviceNow device={d} onPage={() => {}} />, d);
    expect(screen.getByText("Chat “Game server” has access")).toBeTruthy();
    expect(screen.getByText("12 min left")).toBeTruthy();
    expect(screen.getByText("The PC isn't responding.")).toBeTruthy();
    const buttons = screen.getAllByRole("button").filter((b) => ["End access", "Check connection"].includes(b.textContent ?? ""));
    expect(buttons.map((b) => b.textContent)).toEqual(["End access", "Check connection"]);
  });

  it("in the list the open window still shows with the quiet line", () => {
    const d = pc({ grants: open(12), reach: "unreachable" });
    show(<DeviceList onOpen={() => {}} />, d);
    expect(screen.getByText("Chat “Game server” has access")).toBeTruthy();
    expect(screen.getByText("The PC isn't responding.")).toBeTruthy();
  });

  it("in the sheet an ending window shows first, with Check connection only where no more urgent button", () => {
    const d = pc({ grants: [{ ...open(5)[0], ending: "unsure", again: false }], reach: "unreachable" });
    show(<DeviceSheet device={d} open onOpenChange={() => {}} />, d);
    expect(screen.getByText("Something may still be running")).toBeTruthy();
    expect(screen.getByText("The PC isn't responding.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Stop it again" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Check connection" })).toBeTruthy();
  });

  it("changed stays first: nobody has access", () => {
    const d = pc({ grants: open(5), reach: "changed" });
    show(<DeviceNow device={d} onPage={() => {}} />, d);
    expect(screen.getByText("Is this still your PC?")).toBeTruthy();
    expect(screen.queryByText("Chat “Game server” has access")).toBeNull();
  });

  it("changed with an open window in the chat options keeps End", () => {
    const d = pc({ grants: open(5), reach: "changed" });
    show(<ChatDevices chatId="c" />, d);
    expect(screen.getByRole("button", { name: "End access: Windows PC" })).toBeTruthy();
  });
});

describe("counting, deleted chats and unknown setup", () => {
  it("counts only open windows, each chat once", () => {
    const dup = { ...open(5)[0], chatId: "c", chat: "Game server" };
    const ending = { chatId: "x", chat: "Ended", from: Date.now(), until: Date.now() - 60_000, ending: "unsure" as const };
    const third = { chatId: "y", chat: "Photos", from: Date.now(), until: Date.now() + 5 * 60_000 };
    const d = pc({ grants: [dup, { ...dup }, ending, third] });
    show(<DeviceList onOpen={() => {}} />, d);
    expect(screen.getByText("2 chats have access")).toBeTruthy();
  });

  it("shows a deleted chat as a deleted chat, without End, and with only settle for an unsure stop", () => {
    const d = pc({ grants: [{ chatId: null, chat: "", from: Date.now(), until: Date.now(), ending: "unsure", again: true }] });
    show(<DeviceNow device={d} onPage={() => {}} />, d);
    expect(screen.getAllByText(/a deleted chat/).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: /^End/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "Stop it again" })).toBeNull();
    expect(screen.getByRole("button", { name: "I restarted the PC" })).toBeTruthy();
  });

  it("an unknown setup word does not hide an open window", async () => {
    const { mapDevice } = await import("./map");
    const raw = {
      id: "d", slug: "pc", name: "Windows PC", address: "192.0.2.20", account: "worker",
      setup: "something-new", reach: "ok", locked: false, hostKey: null, checkedAt: null,
      openVisits: [{ id: "v", hostId: "d", chatId: "c", chatTitle: "Game server", state: "open", openedAt: new Date().toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString(), ending: null }],
    };
    const d = mapDevice(raw)!;
    show(<DeviceNow device={d} onPage={() => {}} />, d);
    expect(screen.getByText("Chat “Game server” has access")).toBeTruthy();
    expect(screen.queryByText("One step left on the PC")).toBeNull();
  });
});

describe("a new address that did not take", () => {
  it("says no PC answers or another PC answers, and stays in the dialog", async () => {
    const setAddress = vi.fn(async () => { throw new AddressRefusal("off"); });
    show(<DeviceNow device={pc()} onPage={() => {}} />, pc(), { setAddress });
    press("Connection");
    const dialog = screen.getByRole("dialog");
    fireEvent.change(dialog.querySelectorAll("input")[0], { target: { value: "192.0.2.21" } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save" })); });
    expect(screen.getByRole("alert").textContent).toBe("No PC answers at this address. Nothing was changed.");
    expect(screen.getByRole("dialog")).toBeTruthy();

    setAddress.mockImplementationOnce(async () => { throw new AddressRefusal("changed"); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save" })); });
    expect(screen.getByRole("alert").textContent).toBe("Another PC answers there. Nothing was changed.");
  });
});

describe("a lost answer is not a refusal", () => {
  it("after End a lost answer says the access may still be open; a refusal keeps today's sentence", async () => {
    const lost = vi.fn(async () => { throw new DOMException("Aborted", "AbortError"); });
    const d = pc({ grants: open(5) });
    const first = show(<DeviceNow device={d} onPage={() => {}} />, d, { end: lost });
    await act(async () => press("End access"));
    expect(screen.getByRole("alert").textContent).toBe("No answer. The access may still be open.");
    expect(screen.getByRole("button", { name: "End access" })).not.toBeDisabled();
    first.unmount();

    const refused = vi.fn(async () => { throw new Error('API 409: {"detail":{"reason":"busy"}}'); });
    show(<DeviceNow device={d} onPage={() => {}} />, d, { end: refused });
    await act(async () => press("End access"));
    expect(screen.getByRole("alert").textContent).toBe("The access is still open. Please try again.");
  });

  it("the strip says the same when its direct End loses its answer", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockRejectedValue(new DOMException("Aborted", "AbortError"));
    const doc = { id: "d", name: "pc", visit: "v", from: new Date().toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString(), ending: null, ask: null };
    show(<DeviceLines chatId="c" devices={[doc] as never} />, null);
    await act(async () => press("End"));
    expect(screen.getByRole("alert").textContent).toBe("No answer. The access may still be open.");
    expect(screen.getByRole("button", { name: "End" })).not.toBeDisabled();
    fetchSpy.mockRestore();
  });
});

describe("small rules", () => {
  it("a strip finds its device by id only, never by name", () => {
    const doc = { id: "d", name: "Windows PC", visit: "v", from: new Date().toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString(), ending: null, ask: null };
    const other = pc({ id: "other", name: "Windows PC" });
    show(<DeviceLines chatId="c" devices={[doc] as never} />, other);
    fireEvent.click(screen.getByRole("button", { name: /Windows PC/ }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("the clock ahead does not hide an open window, it reads less than 1 min left", () => {
    const d = pc({ grants: [{ ...open(5)[0], from: Date.now() - 10 * 60_000, until: Date.now() - 60_000 }] });
    show(<DeviceNow device={d} onPage={() => {}} />, d);
    expect(screen.getByText("Chat “Game server” has access")).toBeTruthy();
    expect(screen.getByText("less than 1 min left")).toBeTruthy();
  });

  it("the history masks secrets in output and command", () => {
    const visit = { id: "v", chat: "Game server", from: Date.now(), until: Date.now() + 60_000, runs: [
      { id: "r", at: new Date().toISOString(), command: "echo password=topsecret", state: "failed" as const, exitCode: 1, output: "password=topsecret" },
    ] };
    show(<VisitLine visit={visit} />, pc());
    fireEvent.click(screen.getByRole("button", { name: /Game server/ }));
    fireEvent.click(screen.getByRole("button", { name: /echo password/ }));
    expect(screen.queryByText(/topsecret/)).toBeNull();
    expect(screen.getAllByText(/password=••••/).length).toBeGreaterThan(0);
  });

  it("the list problem shows only inside sheet and options, never card or strip", () => {
    const listError = { kind: "stale" as const, at: Date.now() };
    const reloadList = vi.fn();
    const doc = { id: "d", name: "pc", visit: "v", from: new Date().toISOString(), until: new Date(Date.now() + 5 * 60_000).toISOString(), ending: null, ask: null };
    const d = pc({ grants: open(5) });
    const first = show(<DeviceLines chatId="c" devices={[doc] as never} />, d, { listError, reloadList });
    expect(screen.queryByText(/As of .*Argyelan isn't responding\./)).toBeNull();
    first.unmount();
    const ask = { id: "d", name: "pc", visit: "v", from: null, until: null, ending: null, ask: { visit: "v", wants: "access", why: "w", command: "c", at: null } } as const;
    const card = show(<DeviceAskCard chatId="c" item={ask} />, d, { listError, reloadList });
    expect(screen.queryByText(/As of .*Argyelan isn't responding\./)).toBeNull();
    card.unmount();
    const sheet = show(<DeviceSheet device={d} open onOpenChange={() => {}} />, d, { listError, reloadList });
    expect(screen.getByText(/As of .*Argyelan isn't responding\./)).toBeTruthy();
    sheet.unmount();
    const options = show(<ChatDevices chatId="c" />, d, { listError, reloadList });
    expect(screen.getByText(/As of .*Argyelan isn't responding\./)).toBeTruthy();
    options.unmount();
  });

  it("without an old list the options show one sentence and Try again", async () => {
    const reloadList = vi.fn();
    show(<ChatDevices chatId="c" />, pc({ grants: [] }), { devices: [], listError: { kind: "failed" }, reloadList });
    expect(screen.getByText("Argyelan isn't responding.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(reloadList).toHaveBeenCalled();
  });
});
