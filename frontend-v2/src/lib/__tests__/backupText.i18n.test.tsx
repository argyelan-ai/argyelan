import { afterEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";
import { useServerText } from "../serverText";

vi.mock("next-intl", async () => vi.importActual("next-intl"));

type Locale = "en" | "de";
const CATALOG = { en, de } as const;

function Probe({ blob, fallback }: { blob: unknown; fallback: string }) {
  const st = useServerText();
  return <span data-testid="out">{st(blob, fallback)}</span>;
}

function renderText(locale: Locale, blob: unknown, fallback = "RAW BACKEND"): string {
  const { container } = render(
    <NextIntlClientProvider locale={locale} messages={CATALOG[locale]} timeZone="UTC">
      <Probe blob={blob} fallback={fallback} />
    </NextIntlClientProvider>,
  );
  return container.querySelector('[data-testid="out"]')?.textContent ?? "";
}

afterEach(() => vi.useRealTimers());

describe("backup failure notice time in the viewer's locale", () => {
  it("shows today's time in English and German", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 19, 21, 0, 0));
    const at = new Date(2026, 9, 19, 17, 20, 0).toISOString();
    const blob = { i18n: { code: "backup_failed_no_space", params: { last_success: at } } };

    expect(renderText("en", blob)).toBe(
      "The last backup failed: not enough free disk space. Last complete backup: 17:20. Make room on the disk, then run it again.",
    );
  });

  it("shows today's time in German", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 19, 21, 0, 0));
    const at = new Date(2026, 9, 19, 17, 20, 0).toISOString();
    const blob = { i18n: { code: "backup_failed_no_space", params: { last_success: at } } };

    expect(renderText("de", blob)).toBe(
      "Die letzte Sicherung ist gescheitert: zu wenig freier Speicherplatz. Letzte vollständige Sicherung: 17:20. Schaffe Platz auf der Platte und starte sie dann erneut.", // lang-de-ok
    );
  });

  it("shows another day's time in English and German", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 19, 21, 0, 0));
    const at = new Date(2026, 9, 18, 17, 20, 0).toISOString();
    const blob = { i18n: { code: "backup_failed_no_space", params: { last_success: at } } };

    const textEn = renderText("en", blob);
    expect(textEn).toBe(
      "The last backup failed: not enough free disk space. Last complete backup: 18 Oct, 17:20. Make room on the disk, then run it again.",
    );
    expect(textEn).not.toContain(at);
  });

  it("shows another day's time in German", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 19, 21, 0, 0));
    const at = new Date(2026, 9, 18, 17, 20, 0).toISOString();
    const blob = { i18n: { code: "backup_failed_no_space", params: { last_success: at } } };

    expect(renderText("de", blob)).toBe(
      "Die letzte Sicherung ist gescheitert: zu wenig freier Speicherplatz. Letzte vollständige Sicherung: 18. Okt., 17:20. Schaffe Platz auf der Platte und starte sie dann erneut.", // lang-de-ok
    );
  });
});

describe("backup failure notice without a readable time", () => {
  it("uses the no-backup-yet words when there is no earlier success", () => {
    const enText = renderText("en", { i18n: { code: "backup_failed_no_space_first", params: {} } });
    expect(enText).toBe(
      "The last backup failed: not enough free disk space. There is no complete backup yet. Make room on the disk, then run it again.",
    );
  });

  it("uses the German no-backup-yet words when there is no earlier success", () => {
    const deText = renderText("de", { i18n: { code: "backup_failed_no_space_first", params: {} } });
    expect(deText).toBe(
      "Die letzte Sicherung ist gescheitert: zu wenig freier Speicherplatz. Es gibt noch keine vollständige Sicherung. Schaffe Platz auf der Platte und starte sie dann erneut.", // lang-de-ok
    );
  });

  it("uses neutral words for an unreadable time, never the raw value", () => {
    const blob = { i18n: { code: "backup_failed_db_dump", params: { last_success: "not-a-time" } } };
    const enText = renderText("en", blob);
    expect(enText).toBe(
      "The last backup failed: the database could not be saved. There is no complete backup yet. The reason is in the backup log.",
    );
    expect(enText).not.toContain("not-a-time");

    const deText = renderText("de", blob);
    expect(deText).toBe(
      "Die letzte Sicherung ist gescheitert: Die Datenbank liess sich nicht sichern. Es gibt noch keine vollständige Sicherung. Der Grund steht im Sicherungsprotokoll.", // lang-de-ok
    );
    expect(deText).not.toContain("not-a-time");
  });
});
