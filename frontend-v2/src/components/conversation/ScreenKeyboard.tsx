"use client";

import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { textMessages, type ScreenInputMessage, type ScreenKeyName } from "@/lib/chatCore/screenInput";

type ScreenKeyboardProps = {
  /** Kept outside: closing the panel or opening full screen must not lose it. */
  text: string;
  setText: (text: string) => void;
  input: (message: ScreenInputMessage) => void;
  /** False while nothing would arrive: the text stays until it can be sent. */
  active?: boolean;
};

export function ScreenKeyboard({ text, setText, input, active = true }: ScreenKeyboardProps) {
  const t = useTranslations("conversation.screen");

  const insert = () => {
    for (const message of textMessages(text)) input(message);
    setText("");
  };

  const press = (key: ScreenKeyName) => input({ type: "key", key, mods: [] });

  const keys: { key: ScreenKeyName; symbol: string; label: string }[] = [
    { key: "Enter", symbol: "⏎", label: t("keyEnter") },
    { key: "Tab", symbol: "⇥", label: t("keyTab") },
    { key: "Backspace", symbol: "⌫", label: t("keyBackspace") },
    { key: "Escape", symbol: "Esc", label: t("keyEscape") },
    { key: "ArrowLeft", symbol: "←", label: t("keyLeft") },
    { key: "ArrowUp", symbol: "↑", label: t("keyUp") },
    { key: "ArrowDown", symbol: "↓", label: t("keyDown") },
    { key: "ArrowRight", symbol: "→", label: t("keyRight") },
  ];

  return (
    <div data-testid="screen-keyboard" className="flex flex-col gap-2 rounded-md bg-ui-card p-2 hairline">
      <div className="flex items-end gap-2">
        <textarea
          id="screen-keyboard-text"
          name="screen-keyboard-text"
          aria-label={t("keyboardText")}
          autoComplete="off"
          autoCorrect="off"
          autoCapitalize="off"
          spellCheck={false}
          rows={2}
          value={text}
          onChange={(event) => setText(event.target.value)}
          className="min-h-16 min-w-0 flex-1 resize-none rounded-md bg-ui-background p-2 text-base text-ui-foreground hairline"
        />
        <Button variant="primary" size="sm" disabled={!active} onClick={insert}>
          {t("insert")}
        </Button>
      </div>
      <div className="grid grid-cols-4 gap-1 sm:grid-cols-8">
        {keys.map(({ key, symbol, label }) => (
          <Button key={key} variant="outline" size="sm" className="px-0" disabled={!active} aria-label={label} title={label} onClick={() => press(key)}>
            <span aria-hidden>{symbol}</span>
          </Button>
        ))}
      </div>
    </div>
  );
}
