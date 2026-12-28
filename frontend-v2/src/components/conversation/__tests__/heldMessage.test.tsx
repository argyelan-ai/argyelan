/**
 * A message held for the work that runs: until the agent's next step it can be
 * taken back (into the field, where changing it is typing). Once the program
 * has it, no button is left that could do nothing.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import type { MessageItem, SentStatus } from "@/lib/chatCore/timeline";

vi.unmock("next-intl");
const { NextIntlClientProvider } = await import("next-intl");
const { SentMessage } = await import("../OperatorMessage");

afterEach(cleanup);

const item = (status: SentStatus): MessageItem => ({ id: null, nativeRef: null, type: "message", key: "msg:m", at: { ts: null, seq: 2 }, messageId: "m", text: "Use blue instead.", cut: false, attachments: [], status }) as MessageItem;

function show(status: SentStatus, locale: "en" | "de" = "en", onTakeBack = vi.fn(async () => undefined)) {
  render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
      <SentMessage item={item(status)} kept={false} resent={false} retrying={false} onRetry={() => {}} onTakeBack={onTakeBack} onPlanOff={async () => true} />
    </NextIntlClientProvider>,
  );
  return onTakeBack;
}

describe("a held message", () => {
  for (const locale of ["en", "de"] as const) {
    const words = (locale === "de" ? de : en).conversation.message;
    it(`says when the agent reads it, and can be taken back into the field (${locale})`, () => {
      const onTakeBack = show({ kind: "held" }, locale);
      expect(screen.getByText(words.heldStep)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: words.takeBack }));
      expect(onTakeBack).toHaveBeenCalledWith("m", "field");
      expect(screen.getByRole("button", { name: words.takeBack })).toBeDisabled();
    });
  }

  it("has no button once the program has it, or while a command reads it at once", () => {
    for (const status of [{ kind: "steering" }, { kind: "steered", read: false }, { kind: "steered", read: true }] as SentStatus[]) {
      show(status);
      expect(screen.queryByRole("button", { name: en.conversation.message.takeBack })).toBeNull();
      expect(screen.queryByText(en.conversation.message.heldStep)).toBeNull();
      cleanup();
    }
  });
});
