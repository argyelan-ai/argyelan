"use client";

/**
 * A file the agent made in the chat's own files folder (`/workspace/files`),
 * opened: a page, a drawing, a picture, a PDF, a Markdown or a text file. It
 * fills the box it is given up to its edges — a side panel on a PC, a sheet on
 * a phone — and draws no box around itself; one quiet bar at the bottom holds
 * the file's name, Code and Download (the caller has the tabs and close).
 *
 * The content is untrusted, so the rules of the task previews hold here too:
 *  - A page runs in `SandboxedFrame` (`HtmlPreview`): `sandbox="allow-scripts"`
 *    without `allow-same-origin`, loaded from a signed folder URL of
 *    `routers/chat_result_view.py` that sends the same sandbox as a CSP
 *    header. It cannot read MC's storage or cookies. When the page may ask for
 *    typed words (`pageMayAsk`: a field, or a script that could make one),
 *    MC's own line below it, outside the frame, says not to enter a password. Opening the result is the tap
 *    that starts it (the card's "Open"); a caller that shows the view without
 *    being asked passes `started={false}` and gets the Run button first.
 *  - A drawing (SVG) is shown as its source, never drawn (`SvgPreview`).
 *  - Markdown goes through the chat's own `Prose` (no picture is fetched).
 *  - A picture and a PDF get the type of their NAME before they are shown.
 *  - Text is read only up to a limit; a larger file says so and offers the
 *    download.
 */
import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { IconCode, IconDownload, IconPlayerPlay } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { CodeView } from "@/components/task/FilePreview";
import { SandboxedFrame, buildPreviewDocument } from "@/components/task/HtmlPreview";
import { SvgPreview, SVG_SOURCE_MAX_BYTES, SVG_HIGHLIGHT_MAX_BYTES } from "@/components/task/SvgPreview";
import { computerRefusal, downloadPlaceFile, readPlaceFile, resultViewUrl } from "@/lib/chatCore/computer";
import { openComputer } from "@/lib/chatCore/computerWindow";
import { PICTURE_TYPES, extensionOf, nameOf, pageMayAsk, resultKind, type ResultKind } from "@/lib/chatCore/result";
import { cn } from "@/lib/utils";
import { Prose } from "./Prose";
import { useChatResults } from "./chatResults";
import { PickByName } from "./ResultPick";

const STROKE = 1.75;

/** Most bytes read of a page, a Markdown or a text file. */
export const RESULT_TEXT_MAX_BYTES = 2 * 1024 * 1024;
/** Most bytes read of a picture or a PDF. */
export const RESULT_BINARY_MAX_BYTES = 30 * 1024 * 1024;
/** Only a text up to this size is coloured (each token is an element). */
const HIGHLIGHT_MAX_BYTES = 64 * 1024;

type Trouble = "gone" | "tooLarge" | "noAccess" | "failed";

/** What a refusal means for the person looking. */
export function troubleOf(reason: string): Trouble {
  if (reason === "file_unknown") return "gone";
  if (reason === "too_large") return "tooLarge";
  if (["chat_gone", "not_allowed", "signed_out", "no_computer", "chat_record_disabled"].includes(reason)) return "noAccess";
  return "failed";
}

type Loaded =
  | { status: "loading" }
  | { status: "trouble"; trouble: Trouble }
  | { status: "text"; text: string; size: number }
  | { status: "blob"; url: string };

const TEXT_KINDS: ReadonlySet<ResultKind> = new Set(["html", "svg", "markdown", "text"]);

function useResultFile(chatId: string, path: string, kind: ResultKind | null, nonce: number): Loaded {
  // What was read is kept with the file it belongs to: when another file
  // opens, not even the first drawing shows the last one's content.
  const key = `${chatId}\n${path}\n${nonce}`;
  const [kept, setKept] = useState<{ key: string; loaded: Loaded }>({ key, loaded: { status: "loading" } });
  useEffect(() => {
    if (kind === null) return;
    const abort = new AbortController();
    let url: string | null = null;
    const setLoaded = (loaded: Loaded) => setKept({ key, loaded });
    setLoaded({ status: "loading" });
    const text = TEXT_KINDS.has(kind);
    const limit = text ? RESULT_TEXT_MAX_BYTES : RESULT_BINARY_MAX_BYTES;
    readPlaceFile(chatId, path, limit, abort.signal).then(
      async (blob) => {
        if (abort.signal.aborted) return;
        if (text) {
          // A drawing shows only the start of its source (SvgPreview).
          const body = kind === "svg" ? blob.slice(0, SVG_SOURCE_MAX_BYTES) : blob;
          const words = await body.text();
          if (!abort.signal.aborted) setLoaded({ status: "text", text: words, size: blob.size });
          return;
        }
        const type = kind === "pdf" ? "application/pdf" : PICTURE_TYPES[extensionOf(path)];
        url = URL.createObjectURL(blob.slice(0, blob.size, type));
        setLoaded({ status: "blob", url });
      },
      (error) => {
        if (!abort.signal.aborted) setLoaded({ status: "trouble", trouble: troubleOf(computerRefusal(error)) });
      },
    );
    return () => {
      abort.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [chatId, path, kind, nonce, key]);
  if (kind === null) return { status: "trouble", trouble: "failed" };
  return kept.key === key ? kept.loaded : { status: "loading" };
}

function Centered({ children }: { children: React.ReactNode }) {
  return <div className="flex h-full min-h-40 flex-col items-center justify-center gap-3 p-6 text-center text-sm text-ui-muted-foreground">{children}</div>;
}

/** MC's own line under a page that may ask for typed words: outside the frame, the page cannot cover it. */
function PasswordLine() {
  const t = useTranslations("conversation.result");
  return (
    <p data-testid="result-password" className="hairline-t px-4 pt-2 text-xs text-ui-muted-foreground">
      {t("passwordHint")}
    </p>
  );
}

function DownloadButton({ chatId, path }: { chatId: string; path: string }) {
  const t = useTranslations("conversation.result");
  const [state, setState] = useState<"idle" | "busy" | "failed">("idle");
  const save = () => {
    if (state === "busy") return;
    setState("busy");
    downloadPlaceFile(chatId, path).then(
      () => setState("idle"),
      () => setState("failed"),
    );
  };
  return (
    <Button
      variant="ghost"
      size={state === "failed" ? "sm" : "icon-sm"}
      onClick={save}
      aria-busy={state === "busy"}
      aria-label={state === "failed" ? undefined : t("downloadName", { name: nameOf(path) })}
      title={t("downloadName", { name: nameOf(path) })}
      data-testid="result-download"
      className="shrink-0 text-ui-muted-foreground hover:text-ui-foreground"
    >
      {state === "busy" ? <Spinner className="size-4" /> : <IconDownload aria-hidden stroke={STROKE} />}
      {state === "failed" ? <span className="text-ui-destructive">{t("downloadFailed")}</span> : null}
    </Button>
  );
}

interface ResultViewProps {
  chatId: string;
  /** Below the chat's files folder (`/workspace/files`). */
  path: string;
  /** Whether a page may run at once: the person asked for it (default). */
  started?: boolean;
}

export function ResultView({ chatId, path, started = true }: ResultViewProps) {
  const t = useTranslations("conversation.result");
  const tp = useTranslations("filePreview.html");
  const kind = resultKind(path);
  const [nonce, setNonce] = useState(0);
  const loaded = useResultFile(chatId, path, kind, nonce);
  const hasCode = kind === "html" || kind === "markdown";
  const [view, setView] = useState<"preview" | "code">("preview");
  const [running, setRunning] = useState(started);
  // Another file starts on its preview again, and waits for a tap if it must.
  const [shownPath, setShownPath] = useState(path);
  if (shownPath !== path) {
    setShownPath(path);
    setView("preview");
    setRunning(started);
  }
  const name = nameOf(path);
  // Another result in this chat: a way to it (only the open one: as before).
  const results = useChatResults();
  const all = results?.all ?? [];
  const truncated = results?.truncated ?? false;
  const many = all.some((r) => r.path !== path);
  const doc = useMemo(() => (kind === "html" && loaded.status === "text" ? buildPreviewDocument(loaded.text) : ""), [kind, loaded]);

  let body: React.ReactNode;
  if (kind === null) body = <Centered><p>{t("noPreview")}</p></Centered>;
  else if (loaded.status === "loading")
    body = (
      <Centered>
        <Spinner className="size-5" />
        <span role="status">{t("loading")}</span>
      </Centered>
    );
  else if (loaded.status === "trouble")
    body = (
      <Centered>
        <p className="max-w-80">{t(`trouble.${loaded.trouble}`)}</p>
        {/* Named once: where the bar below stands, it holds the name. */}
        {loaded.trouble === "tooLarge" || loaded.trouble === "failed" || many ? null : (
          <p data-testid="result-trouble-name" title={path} className="max-w-full truncate font-mono text-xs">
            {name}
          </p>
        )}
        {/* A way on where one helps: the file list shows what is there now. No
            access to the chat means no access to its files either. */}
        {loaded.trouble === "gone" || loaded.trouble === "failed" ? (
          <div className="flex flex-wrap items-center justify-center gap-2">
            {loaded.trouble === "failed" ? <Button onClick={() => setNonce((n) => n + 1)}>{t("retry")}</Button> : null}
            <Button variant="ghost" size="sm" onClick={() => openComputer(chatId, "files")}>
              {t("toFiles")}
            </Button>
          </div>
        ) : null}
      </Centered>
    );
  else if (loaded.status === "blob")
    body =
      kind === "pdf" ? (
        <iframe src={loaded.url} title={t("pdfTitle", { name })} className="absolute inset-0 block size-full border-0" />
      ) : (
        // eslint-disable-next-line @next/next/no-img-element -- a blob of the person's own file
        <img src={loaded.url} alt={name} className="absolute inset-0 size-full object-contain p-2" />
      );
  else if (kind === "svg") {
    const shortened = loaded.size > SVG_SOURCE_MAX_BYTES;
    body = (
      <div className="absolute inset-0 overflow-auto p-3">
        <SvgPreview code={<CodeView text={loaded.text} path={path} highlight={!shortened && loaded.size <= SVG_HIGHLIGHT_MAX_BYTES} />} downloadOffered shortened={shortened} />
      </div>
    );
  } else if (view === "code" || kind === "text")
    body = (
      <div className="absolute inset-0">
        <CodeView text={loaded.text} path={path} highlight={loaded.size <= HIGHLIGHT_MAX_BYTES} fill />
      </div>
    );
  else if (kind === "markdown")
    body = (
      <div className="absolute inset-0 overflow-auto px-4 py-3">
        <Prose text={loaded.text} />
      </div>
    );
  else
    body = running ? (
      <SandboxedFrame key={`${path}:${nonce}`} doc={doc} title={tp("frameTitle", { name })} folderUrl={() => resultViewUrl(chatId, path)} />
    ) : (
      <Centered>
        <Button variant="primary" onClick={() => setRunning(true)}>
          <IconPlayerPlay aria-hidden stroke={STROKE} />
          {tp("run")}
        </Button>
        <p className="max-w-80 text-xs">{tp("runHint")}</p>
      </Centered>
    );

  const shown = loaded.status === "text" || loaded.status === "blob" || kind === null;
  const page = kind === "html" && view === "preview" && loaded.status === "text" && running;
  const asks = useMemo(() => page && loaded.status === "text" && pageMayAsk(loaded.text), [page, loaded]);
  // Nothing to save when the file cannot be read: only the sentence that says why, and the way to the chat's other results.
  const savable = shown || (loaded.status === "trouble" && loaded.trouble !== "gone" && loaded.trouble !== "noAccess");
  const bar = savable || (many && loaded.status === "trouble");
  return (
    <div data-region="result-view" className="flex h-full min-h-0 flex-col">
      <div className="relative min-h-0 flex-1 overflow-hidden">{body}</div>
      {asks ? <PasswordLine /> : null}
      {bar ? (
        <div data-testid="result-bar" className={cn("flex min-h-12 shrink-0 items-center gap-1 py-1 pr-2 pl-4", !asks && "hairline-t")}>
          {many ? (
            <div className="flex min-w-0 flex-1"><PickByName chatId={chatId} path={path} all={all} truncated={truncated} /></div>
          ) : (
            <span data-testid="result-name" title={path} className="min-w-0 flex-1 truncate font-mono text-xs text-ui-muted-foreground">
              {name}
            </span>
          )}
          {hasCode && shown ? (
            <Button
              variant="ghost"
              size="sm"
              aria-pressed={view === "code"}
              onClick={() => setView(view === "code" ? "preview" : "code")}
              data-testid="result-code"
              className={cn("shrink-0 text-ui-muted-foreground hover:text-ui-foreground aria-pressed:bg-ui-muted aria-pressed:text-ui-foreground")}
            >
              <IconCode aria-hidden stroke={STROKE} />
              {tp("code")}
            </Button>
          ) : null}
          {savable ? <DownloadButton chatId={chatId} path={path} /> : null}
        </div>
      ) : null}
    </div>
  );
}
