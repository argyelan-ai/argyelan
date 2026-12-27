"use client";

/**
 * Card B under an answer: what the turn made in the chat's files folder, as
 * one piece (side panel plan, package 2): a still of the main file and one
 * title line; the whole card opens it beside the chat. Several files: the main
 * one leads, the others are rows below it. The line changes stay one quiet
 * tap away beside the title (`changes`, the button of the changes dialog).
 *
 * Cheap while scrolling, and nothing of a page runs here: the still is read
 * only once the card comes near the screen, once per card, at most
 * `STILL_MAX_BYTES` of it. A page is never drawn — its title, first heading
 * and first lines are read with DOMParser (inert) and set in MC's own type
 * (`pageStill`): pure markup can freeze MC when it is drawn, the reason the
 * task previews wait for a tap (`HtmlPreview`). A picture is drawn from its
 * bytes with the type of its name; a drawing (SVG) or a PDF shows its kind.
 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconBrowser, IconFile, IconFileText, IconFileTypePdf, IconPhoto, IconVector, type Icon } from "@tabler/icons-react";
import { Skeleton } from "@/components/foundation/Indicators";
import { usePhone } from "@/components/foundation/Overlay";
import { readPlaceFile } from "@/lib/chatCore/computer";
import { PICTURE_TYPES, extensionOf, markdownStill, nameOf, pageStill, resultKind, type PageStill, type ResultKind } from "@/lib/chatCore/result";
import { LineButton } from "./LineButton";
import { askChoice, useChatResults } from "./chatResults";

/** Other files a card lists itself; the rest are one tap away in the choice. */
const LISTED = 3;
import { openResult, useComputerWindow } from "@/lib/chatCore/computerWindow";

const STROKE = 1.75;
/** Most bytes read for the still of a page or a Markdown text. */
export const STILL_MAX_BYTES = 256 * 1024;
/** Most bytes read for the still of a picture. */
export const STILL_PICTURE_MAX_BYTES = 8 * 1024 * 1024;
/** How far below the screen a card starts reading its still. */
const AHEAD = "300px";

const ICONS: Record<ResultKind, Icon> = {
  html: IconBrowser,
  image: IconPhoto,
  pdf: IconFileTypePdf,
  markdown: IconFileText,
  svg: IconVector,
  text: IconFileText,
};

type Still = { kind: "none" } | { kind: "words"; still: PageStill } | { kind: "picture"; url: string } | { kind: "missing" };

/** Becomes true once the element is near the screen, and stays so. */
function useNear<T extends Element>(): [React.RefObject<T | null>, boolean] {
  const ref = useRef<T>(null);
  const [near, setNear] = useState(false);
  useEffect(() => {
    if (near) return;
    const el = ref.current;
    if (!el || typeof IntersectionObserver === "undefined") {
      setNear(true);
      return;
    }
    const seen = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && setNear(true), { rootMargin: `${AHEAD} 0px ${AHEAD} 0px` });
    seen.observe(el);
    return () => seen.disconnect();
  }, [near]);
  return [ref, near];
}

function useStill(chatId: string, path: string, version: string, near: boolean): Still | null {
  const kind = resultKind(path);
  const wants = kind === "html" || kind === "markdown" || kind === "image";
  const [still, setStill] = useState<Still | null>(wants ? null : { kind: "none" });
  useEffect(() => {
    // Another main file: nothing of the last one stays above its name.
    setStill(wants ? null : { kind: "none" });
    if (!near || !wants) return;
    const abort = new AbortController();
    let url: string | null = null;
    readPlaceFile(chatId, path, kind === "image" ? STILL_PICTURE_MAX_BYTES : STILL_MAX_BYTES, abort.signal).then(
      async (blob) => {
        if (abort.signal.aborted) return;
        if (kind === "image") {
          url = URL.createObjectURL(blob.slice(0, blob.size, PICTURE_TYPES[extensionOf(path)]));
          setStill({ kind: "picture", url });
          return;
        }
        const text = await blob.text();
        if (!abort.signal.aborted) setStill({ kind: "words", still: kind === "html" ? pageStill(text) : markdownStill(text) });
      },
      (error) => {
        if (abort.signal.aborted) return;
        const gone = (error as { reason?: string } | null)?.reason === "file_unknown";
        setStill(gone ? { kind: "missing" } : { kind: "none" });
      },
    );
    return () => {
      abort.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [chatId, path, version, near, wants, kind]);
  return still;
}

export function KindIcon({ path, className }: { path: string; className?: string }) {
  const Glyph = ICONS[resultKind(path) ?? "text"] ?? IconFile;
  return <Glyph aria-hidden className={className} stroke={STROKE} />;
}

/** The still of the main file: a page's words on paper, a picture, or its kind. */
function StillArea({ path, still, title }: { path: string; still: Still | null; title: string }) {
  const t = useTranslations("conversation.result");
  if (still === null)
    return (
      <div className="flex h-32 flex-col justify-center gap-2 p-4">
        <Skeleton className="h-5 w-2/3" />
        <Skeleton className="h-3 w-5/6" />
      </div>
    );
  if (still.kind === "picture")
    // eslint-disable-next-line @next/next/no-img-element -- a blob of the chat's own file
    return <img src={still.url} alt="" className="block h-44 w-full bg-ui-muted object-cover" />;
  // The title line below says the heading already: it stands once.
  const heading = still.kind === "words" && still.still.heading !== title ? still.still.heading : null;
  if (still.kind === "words" && (heading || still.still.text))
    return (
      // The page's own words, set by MC on paper (light in both themes): the page itself is not drawn here.
      <div className="flex h-32 flex-col justify-center gap-1 overflow-hidden bg-ui-foreground px-4 py-3.5 text-ui-background light:bg-ui-secondary light:text-ui-foreground" dir="auto">
        {heading ? <p className="line-clamp-2 text-xl font-semibold tracking-tight">{heading}</p> : null}
        {still.still.text ? <p className="line-clamp-3 text-sm">{still.still.text}</p> : null}
      </div>
    );
  return (
    <div className="flex h-28 items-center justify-center gap-2 bg-ui-muted text-sm text-ui-muted-foreground">
      <KindIcon path={path} className="size-5" />
      <span>{still.kind === "missing" ? t("trouble.gone") : t(`kind.${resultKind(path) ?? "text"}`)}</span>
    </div>
  );
}

interface ResultCardProps {
  chatId: string;
  /** Below the files folder, the main one first. */
  paths: string[];
  /** Changes when the turn is another one: the still is read again. */
  version: string;
  /** The button that opens the line changes of the turn. */
  changes: ReactNode;
}

export function ResultCard({ chatId, paths, version, changes }: ResultCardProps) {
  const t = useTranslations("conversation.result");
  const [main, ...others] = paths;
  const results = useChatResults();
  const names = results?.names;
  // Only what the choice holds can be left to it: of that, three lines and
  // "N more". A file the choice does not hold stays a line of its own, at most
  // three; every one of those the turn wrote itself, so all stay in its
  // changes. A file a later whole list no longer has is gone and is not
  // listed: a line to a file that is not there promises what is not.
  const all = results?.all;
  const gone = results?.gone;
  const known = useMemo(() => new Set(all?.map((r) => r.path) ?? []), [all]);
  const choice = results?.listed === true;
  const rest = choice ? others.filter((p) => !gone?.has(p)) : others;
  const held = rest.filter((p) => known.has(p)).length;
  const more = choice && held > LISTED ? held - LISTED : 0;
  let inChoice = 0;
  let outside = 0;
  const listed = choice ? rest.filter((p) => (known.has(p) ? (more ? inChoice++ < LISTED : true) : outside++ < LISTED)) : rest;
  const nameFor = (p: string) => names?.get(p) ?? nameOf(p);
  const label = nameFor(main);
  const [ref, near] = useNear<HTMLDivElement>();
  const still = useStill(chatId, main, version, near);
  const words = still?.kind === "words" ? still.still : null;
  const title = words?.title ?? words?.heading ?? label;
  const kind = resultKind(main) ?? "text";
  const win = useComputerWindow(chatId);
  const phone = usePhone();
  const shownNow = win?.tab === "result" && win.result?.path === main;
  return (
    <div ref={ref} data-region="result-card" className="@container relative overflow-hidden rounded-lg hairline bg-ui-card transition-colors has-[[data-card-open]:hover]:bg-ui-muted has-[[data-card-open]:focus-visible]:outline-2 has-[[data-card-open]:focus-visible]:outline-offset-2 has-[[data-card-open]:focus-visible]:outline-ui-ring">
      {/* The whole card opens the main file: one button under everything, the
          rest lets the pointer through, only the changes and the other files
          answer for themselves. The card clips its corners, so the button's
          own ring would be cut off: the card wears it instead. */}
      <button
        type="button"
        data-card-open
        onClick={() => openResult(chatId, main)}
        aria-label={t("openName", { name: title === label ? title : `${title}, ${label}` })}
        aria-current={shownNow || undefined}
        className="ui-focus-none absolute inset-0 z-0 cursor-pointer rounded-lg"
      />
      <div aria-hidden className="pointer-events-none relative hairline-b">
        <StillArea path={main} still={still} title={title} />
      </div>
      <div className="pointer-events-none relative flex min-h-12 items-center gap-2 py-1.5 pr-1.5 pl-3.5 @max-[15rem]:flex-wrap">
        <div aria-hidden className="min-w-0 flex-1 @max-[15rem]:basis-full">
          <p className="truncate text-sm font-medium" dir="auto" title={title}>{title}</p>
          <p className="truncate text-xs text-ui-muted-foreground">
            {title === label ? t(`kind.${kind}`) : label}
            {shownNow ? ` · ${t(phone ? "shownOpen" : "shownBeside")}` : ""}
          </p>
        </div>
        <div className="pointer-events-auto shrink-0 text-xs text-ui-muted-foreground [&_button]:text-ui-muted-foreground [&_button:hover]:text-ui-foreground">{changes}</div>
      </div>
      {listed.length ? (
        <ul className="pointer-events-none relative hairline-t py-1">
          {listed.map((path) => (
            <li key={path} className="flex items-center gap-2.5 py-0.5 pr-1.5 pl-3.5">
              <KindIcon path={path} className="size-4 shrink-0 text-ui-muted-foreground" />
              <span className="min-w-0 flex-1 truncate font-mono text-xs" title={path}>{path}</span>
              <LineButton className="pointer-events-auto text-ui-muted-foreground hover:text-ui-foreground" onClick={() => openResult(chatId, path)} aria-label={t("openName", { name: nameFor(path) })}>{t("open")}</LineButton>
            </li>
          ))}
        </ul>
      ) : null}
      {more ? (
        <div className="pointer-events-none relative flex items-center pt-0.5 pb-1.5 pr-1.5 pl-3.5">
          <LineButton
            className="pointer-events-auto text-xs text-ui-muted-foreground hover:text-ui-foreground"
            onClick={() => {
              askChoice(chatId, main);
            }}
          >
            {t("andMore", { count: more })}
          </LineButton>
        </div>
      ) : null}
    </div>
  );
}
