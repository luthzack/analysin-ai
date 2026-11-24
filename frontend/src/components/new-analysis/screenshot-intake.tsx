"use client";

import { useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from "react";
import {
  INTERVALS,
  SUPPORTED_INTERVALS,
  SYMBOL_EXAMPLES,
  SYMBOL_PATTERNS,
  type ChartType,
  type Exchange,
  type Interval,
  type MarketType,
  type ScreenshotExtraction,
  type ScreenshotUpload,
} from "@/lib/contracts";
import { ApiError, extractScreenshot, uploadScreenshot } from "@/lib/api/client";
import { MAX_SCREENSHOT_BYTES, sniffImageType } from "@/lib/validation";
import { formatEnum, formatExchange } from "@/lib/format";
import {
  detectedExchange,
  needsExchangeAcknowledgement,
} from "@/lib/screenshot-provenance";
import { cn } from "@/lib/cn";
import {
  chartShowsUnsupportedMarketType,
  isRestrictedExchange,
  isSelectableExchange,
  MARKET_RESTRICTION_NOTICE,
  SELECTABLE_EXCHANGES,
} from "@/lib/market-restriction";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { describedBy, Field, Select, TextInput } from "./form-controls";

/*
 * Screenshot intake: pick a chart image, upload it through the dashboard's own
 * route (POST /api/screenshots), ask for a vision read-out
 * (POST /api/screenshots/{id}/extraction) and let the user confirm or correct
 * the market. Vision values are candidates only; when extraction is
 * unavailable the user enters the market by hand, and the form says so.
 *
 * Nothing here submits an analysis job. A confirmation is handed to the parent
 * through `onConfirmedChange` for the next step.
 */

/** PNG and JPEG only here; the route also accepts WebP. */
const ACCEPTED_TYPES = ["image/png", "image/jpeg"] as const;
export const ACCEPT_ATTRIBUTE = ACCEPTED_TYPES.join(",");

const CHART_TYPES: readonly ChartType[] = ["candlestick", "heikin_ashi", "bar", "line", "area", "other"];

/** Vision failures where asking again later can succeed. */
const RETRYABLE_VISION_CODES = new Set(["vision_rate_limited", "vision_upstream_unavailable", "vision_timeout"]);

export type Phase =
  | "idle"
  | "file_selected"
  | "uploading"
  | "uploaded"
  | "extracting"
  | "awaiting_confirmation"
  | "confirmed"
  | "error";

/** The confirmed market of an uploaded screenshot, for the analysis request. */
export type ConfirmedScreenshot = {
  screenshotId: string;
  exchange: Exchange;
  marketType: MarketType;
  symbol: string;
  interval: Interval;
  /** Context only: the analysis request has no chart type field. */
  chartType: ChartType | null;
  /** Where the values came from before the user confirmed them. */
  source: "vision" | "manual";
  /** The exchange the chart showed (e.g. "Bitstamp"), or null when none was read. Never replaced by `exchange`. */
  detectedExchange: string | null;
  /** True when `exchange` differs from `detectedExchange` and the user acknowledged it. */
  exchangeMismatchAcknowledged: boolean;
};

export type Metadata = {
  exchange: Exchange | "";
  symbol: string;
  interval: Interval | "";
  chartType: ChartType | "";
};

const EMPTY_METADATA: Metadata = { exchange: "", symbol: "", interval: "", chartType: "" };

type Problem = {
  code: string;
  message: string;
  requestId: string | null;
  retryAfter: number | null;
  retryable: boolean;
};

type State = {
  phase: Phase;
  file: File | null;
  previewUrl: string | null;
  upload: ScreenshotUpload | null;
  /** A successful extraction; null while entering the market manually. */
  extraction: ScreenshotExtraction | null;
  /** Why the market is entered manually (extraction unavailable or skipped). */
  fallback: Problem | null;
  metadata: Metadata;
  /** The values the vision read-out proposed, to label edited fields. */
  proposed: Metadata | null;
  /** A failed upload or extraction request (phase "error"). */
  error: (Problem & { stage: "upload" | "extraction" }) | null;
  /** The chosen file was rejected before anything was sent. */
  fileError: string | null;
  attempted: boolean;
  /** The user accepted analysing the selected exchange instead of the one the chart shows. */
  exchangeAcknowledged: boolean;
};

const INITIAL: State = {
  phase: "idle",
  file: null,
  previewUrl: null,
  upload: null,
  extraction: null,
  fallback: null,
  metadata: EMPTY_METADATA,
  proposed: null,
  error: null,
  fileError: null,
  attempted: false,
  exchangeAcknowledged: false,
};

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Why a file cannot be uploaded, or null. Checks the declared type, the size and the first bytes. */
export async function checkFile(file: File): Promise<string | null> {
  if (!(ACCEPTED_TYPES as readonly string[]).includes(file.type)) {
    return "Choose a PNG or JPEG image. Other file types are not accepted.";
  }
  if (file.size === 0) return "This file is empty. Choose another screenshot.";
  if (file.size > MAX_SCREENSHOT_BYTES) {
    return `This file is ${formatBytes(file.size)}; the limit is 16 MB. Crop the chart or save it as JPEG.`;
  }
  let sniffed: string | null = null;
  try {
    sniffed = sniffImageType(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
  } catch {
    return "This file could not be read. Choose it again.";
  }
  if (sniffed !== "image/png" && sniffed !== "image/jpeg") {
    return "This file is not a valid PNG or JPEG image, although its name says so.";
  }
  return null;
}

function problemFrom(error: unknown, retryable: (error: ApiError) => boolean): Problem {
  if (error instanceof ApiError) {
    return {
      code: error.code,
      message: error.message,
      requestId: error.requestId,
      retryAfter: error.retryAfter,
      retryable: retryable(error),
    };
  }
  return { code: "unexpected_error", message: "Something went wrong.", requestId: null, retryAfter: null, retryable: true };
}

/** Network failures, an unreachable or slow backend and a busy store: worth trying again. */
function isTransient(error: ApiError): boolean {
  return (
    error.status === 0 ||
    error.status === 502 ||
    error.status === 504 ||
    error.code === "screenshot_storage_unavailable"
  );
}

const UPLOAD_MESSAGES: Record<string, string> = {
  screenshot_too_large: "The screenshot is larger than 16 MB. Crop the chart or save it as JPEG.",
  unsupported_media_type: "Only PNG and JPEG screenshots are accepted.",
  invalid_image: "The image could not be read. Choose another screenshot.",
  frontend_not_configured: "The dashboard is not configured to reach the Analysin API. Ask an operator to set it up.",
  backend_unreachable: "The Analysin API could not be reached. Check that it is running, then try again.",
  backend_timeout: "The Analysin API did not answer in time. Try again.",
  network_error: "The dashboard server could not be reached. Check your connection, then try again.",
  unauthorized: "The dashboard's service token was rejected by the API. Ask an operator to check it.",
};

const EXTRACTION_MESSAGES: Record<string, string> = {
  screenshot_not_found: "The stored screenshot was not found. Remove it and upload it again.",
  frontend_not_configured: UPLOAD_MESSAGES.frontend_not_configured,
  backend_unreachable: UPLOAD_MESSAGES.backend_unreachable,
  backend_timeout: "The Analysin API did not answer in time. Try again, or enter the market manually.",
  network_error: UPLOAD_MESSAGES.network_error,
  unauthorized: UPLOAD_MESSAGES.unauthorized,
};

/** Why vision extraction gave no values, in words for the manual-entry notice. */
function fallbackMessage(problem: Problem): string {
  switch (problem.code) {
    case "manual_choice":
      return "You chose to enter the market yourself. Nothing was read from the chart.";
    case "vision_provider_unavailable":
      return "Chart reading is not enabled on this server, so nothing was read from the image.";
    case "vision_request_limit_reached":
      return "Today's chart-reading limit is used up, so nothing was read from the image.";
    case "vision_rate_limited":
    case "vision_quota_exhausted":
      return "The chart-reading provider is limiting requests, so nothing was read from the image.";
    case "vision_timeout":
      return "The chart-reading provider did not answer in time, so nothing was read from the image.";
    case "vision_upstream_unavailable":
      return "The chart-reading provider could not be reached, so nothing was read from the image.";
    case "invalid_vision_input":
      return "This image cannot be sent for chart reading, so nothing was read from it.";
    default:
      return "Chart reading did not return usable values, so nothing was read from the image.";
  }
}

export function proposalFrom(extraction: ScreenshotExtraction): Metadata {
  const { candidate } = extraction;
  // Pre-filled only when selectable (Binance); a Bybit/OKX chart leaves it for the user to choose.
  const exchange = isSelectableExchange(candidate.exchange) ? (candidate.exchange as Exchange) : "";
  const interval = (INTERVALS as readonly string[]).includes(candidate.interval ?? "")
    ? (candidate.interval as Interval)
    : "";
  return {
    exchange,
    symbol: candidate.symbol ?? "",
    interval,
    chartType: extraction.extraction.chart_type.value ?? "",
  };
}

type MetadataErrors = Partial<Record<"exchange" | "symbol" | "interval", string>>;

/** The job API's own rules (see validation.ts), for the confirmed values. */
export function metadataErrors(metadata: Metadata): MetadataErrors {
  const errors: MetadataErrors = {};
  if (!metadata.exchange) errors.exchange = "Choose the exchange to analyse.";
  else if (!isSelectableExchange(metadata.exchange)) errors.exchange = MARKET_RESTRICTION_NOTICE; // stale state
  if (!metadata.symbol) errors.symbol = "Enter the symbol.";
  else if (metadata.exchange && !SYMBOL_PATTERNS[metadata.exchange].test(metadata.symbol)) {
    errors.symbol = `Not a valid ${formatExchange(metadata.exchange)} spot symbol, e.g. ${SYMBOL_EXAMPLES[metadata.exchange]}.`;
  }
  if (!metadata.interval) errors.interval = "Choose the chart's timeframe.";
  else if (metadata.exchange && !SUPPORTED_INTERVALS[metadata.exchange].includes(metadata.interval)) {
    errors.interval = `${formatExchange(metadata.exchange)} has no ${metadata.interval} candles.`;
  }
  return errors;
}

/** Apply a field edit; choosing another exchange withdraws an earlier acknowledgement. */
export function withMetadataPatch(
  current: { metadata: Metadata; exchangeAcknowledged: boolean },
  patch: Partial<Metadata>,
): { metadata: Metadata; exchangeAcknowledged: boolean } {
  const exchangeChanged = patch.exchange !== undefined && patch.exchange !== current.metadata.exchange;
  return {
    metadata: { ...current.metadata, ...patch },
    exchangeAcknowledged: exchangeChanged ? false : current.exchangeAcknowledged,
  };
}

/**
 * What the chart showed, as read (the exchange label, plus a Futures/perpetual/margin note),
 * or null when vision read neither. Never replaced by the user's selection.
 */
export function chartMarketLabel(extraction: ScreenshotExtraction | null): string | null {
  const detected = detectedExchange(extraction);
  if (!chartShowsUnsupportedMarketType(extraction?.candidate.issues)) return detected?.label ?? null;
  return `${detected ? `${detected.label} ` : ""}(a Futures, perpetual or margin market)`;
}

/** The confirmation for these values, or null while a field is invalid or an exchange difference is unacknowledged. */
export function confirmationFrom(
  screenshotId: string,
  metadata: Metadata,
  extraction: ScreenshotExtraction | null,
  exchangeAcknowledged: boolean,
): ConfirmedScreenshot | null {
  if (Object.keys(metadataErrors(metadata)).length > 0) return null;
  const detected = detectedExchange(extraction);
  const futures = chartShowsUnsupportedMarketType(extraction?.candidate.issues);
  const mismatch = needsExchangeAcknowledgement(detected, metadata.exchange, futures);
  if (mismatch && !exchangeAcknowledged) return null;
  return {
    screenshotId,
    exchange: metadata.exchange as Exchange,
    marketType: "SPOT",
    symbol: metadata.symbol,
    interval: metadata.interval as Interval,
    chartType: metadata.chartType || null,
    source: extraction ? "vision" : "manual",
    detectedExchange: chartMarketLabel(extraction),
    exchangeMismatchAcknowledged: mismatch,
  };
}

/** The exchange field's hint: what the chart showed, and whether the selection differs. */
export function exchangeOrigin(
  extraction: ScreenshotExtraction | null,
  selected: Exchange | "",
): string {
  if (!extraction) return "Entered by you.";
  const detected = detectedExchange(extraction);
  if (!detected) return "Not read from the chart; enter it.";
  if (!detected.supported || isRestrictedExchange(detected.supported)) {
    const why = detected.supported ? "which is temporarily unavailable" : "which isn't currently supported";
    return `The chart shows ${detected.label}, ${why}. ${
      selected ? `You chose ${formatExchange(selected)} Spot instead.` : "Choose Binance to analyse Binance Spot data."
    }`;
  }
  if (selected === detected.supported) {
    const level = percent(extraction.candidate.confidence.exchange);
    return `Read from the chart${level ? ` · ${level}` : ""}. Check it.`;
  }
  return `Changed by you (the chart shows ${detected.label}).`;
}

const percent = (confidence: number | undefined) =>
  confidence === undefined ? null : `${Math.round(confidence * 100)}% confidence`;

type Props = {
  /** Called with the confirmation, and with null when it is withdrawn. */
  onConfirmedChange: (confirmed: ConfirmedScreenshot | null) => void;
  /** The parent's market fields no longer match the confirmation. */
  stale?: boolean;
  /** Called whenever the intake's phase changes (e.g. to block submission until confirmed). */
  onPhaseChange?: (phase: Phase) => void;
};

export function ScreenshotIntake({ onConfirmedChange, stale = false, onPhaseChange }: Props) {
  const [state, setState] = useState<State>(INITIAL);
  const id = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  /** Bumped whenever the current request chain must be ignored (remove, replace, skip). */
  const generation = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const previewUrl = useRef<string | null>(null);
  const [dragging, setDragging] = useState(false);

  // Release the object URL and cancel requests when the page is left.
  useEffect(
    () => () => {
      controller.current?.abort();
      if (previewUrl.current) URL.revokeObjectURL(previewUrl.current);
    },
    [],
  );

  const busy = state.phase === "uploading" || state.phase === "uploaded" || state.phase === "extracting";

  useEffect(() => {
    onPhaseChange?.(state.phase);
  }, [state.phase, onPhaseChange]);

  /** Stop listening to in-flight requests; returns the new generation. */
  function cancelRequests(): number {
    controller.current?.abort();
    controller.current = null;
    generation.current += 1;
    return generation.current;
  }

  function releasePreview() {
    if (previewUrl.current) URL.revokeObjectURL(previewUrl.current);
    previewUrl.current = null;
  }

  function withdrawConfirmation() {
    if (state.phase === "confirmed") onConfirmedChange(null);
  }

  async function chooseFile(file: File | undefined) {
    if (!file || busy) return;
    const problem = await checkFile(file);
    if (problem) {
      setState((current) => ({ ...current, fileError: problem }));
      return;
    }
    cancelRequests();
    releasePreview();
    withdrawConfirmation();
    const url = URL.createObjectURL(file);
    previewUrl.current = url;
    setState({ ...INITIAL, phase: "file_selected", file, previewUrl: url });
  }

  function remove() {
    cancelRequests();
    releasePreview();
    withdrawConfirmation();
    setState(INITIAL);
  }

  function openPicker() {
    if (!busy) inputRef.current?.click();
  }

  async function extract(screenshotId: string, gen: number, signal: AbortSignal) {
    setState((current) => ({ ...current, phase: "extracting", error: null }));
    try {
      const { data } = await extractScreenshot(screenshotId, { signal });
      if (gen !== generation.current) return;
      const proposed = proposalFrom(data);
      setState((current) => ({
        ...current,
        phase: "awaiting_confirmation",
        extraction: data,
        fallback: null,
        proposed,
        metadata: proposed,
        attempted: false,
        exchangeAcknowledged: false,
      }));
    } catch (error) {
      if (gen !== generation.current) return;
      if (error instanceof ApiError && error.isManualFallback) {
        const fallback = problemFrom(error, (e) => RETRYABLE_VISION_CODES.has(e.code));
        setState((current) => ({
          ...current,
          phase: "awaiting_confirmation",
          extraction: null,
          proposed: null,
          fallback,
          attempted: false,
        }));
        return;
      }
      const problem = problemFrom(error, isTransient);
      setState((current) => ({
        ...current,
        phase: "error",
        error: { ...problem, stage: "extraction", message: EXTRACTION_MESSAGES[problem.code] ?? problem.message },
      }));
    }
  }

  async function startUpload() {
    const file = state.file;
    if (!file || busy) return;
    const gen = cancelRequests();
    const abort = new AbortController();
    controller.current = abort;
    setState((current) => ({ ...current, phase: "uploading", error: null, fileError: null }));
    let upload: ScreenshotUpload;
    try {
      upload = (await uploadScreenshot(file, { signal: abort.signal })).data;
    } catch (error) {
      if (gen !== generation.current) return;
      const problem = problemFrom(error, isTransient);
      setState((current) => ({
        ...current,
        phase: "error",
        error: { ...problem, stage: "upload", message: UPLOAD_MESSAGES[problem.code] ?? problem.message },
      }));
      return;
    }
    if (gen !== generation.current) return;
    setState((current) => ({ ...current, phase: "uploaded", upload }));
    await extract(upload.screenshot_id, gen, abort.signal);
  }

  async function retryExtraction() {
    const upload = state.upload;
    if (!upload || busy) return;
    const gen = cancelRequests();
    const abort = new AbortController();
    controller.current = abort;
    await extract(upload.screenshot_id, gen, abort.signal);
  }

  function enterManually() {
    if (!state.upload) return;
    cancelRequests();
    setState((current) => ({
      ...current,
      phase: "awaiting_confirmation",
      extraction: null,
      proposed: null,
      error: null,
      attempted: false,
      exchangeAcknowledged: false,
      fallback: current.fallback ?? {
        code: "manual_choice",
        message: "",
        requestId: null,
        retryAfter: null,
        retryable: true,
      },
    }));
  }

  function updateMetadata(patch: Partial<Metadata>) {
    setState((current) => ({ ...current, ...withMetadataPatch(current, patch) }));
  }

  function acknowledgeExchange(acknowledged: boolean) {
    setState((current) => (current.phase === "awaiting_confirmation" ? { ...current, exchangeAcknowledged: acknowledged } : current));
  }

  function confirm() {
    const { upload, metadata } = state;
    if (!upload || state.phase !== "awaiting_confirmation") return;
    const confirmation = confirmationFrom(upload.screenshot_id, metadata, state.extraction, state.exchangeAcknowledged);
    if (!confirmation) {
      setState((current) => ({ ...current, attempted: true }));
      return;
    }
    setState((current) => ({ ...current, phase: "confirmed" }));
    onConfirmedChange(confirmation);
  }

  function editConfirmation() {
    if (state.phase !== "confirmed") return;
    onConfirmedChange(null);
    setState((current) => ({ ...current, phase: "awaiting_confirmation" }));
  }

  function onDrop(event: DragEvent) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    const files = event.dataTransfer.files;
    if (files.length !== 1) {
      setState((current) => ({ ...current, fileError: "Drop one screenshot at a time." }));
      return;
    }
    void chooseFile(files[0]);
  }

  const dropHandlers = {
    onDragOver: (event: DragEvent) => {
      event.preventDefault();
      if (!busy) setDragging(true);
    },
    onDragLeave: () => setDragging(false),
    onDrop,
  };

  const fileInput = (
    <input
      ref={inputRef}
      id={`${id}-file`}
      type="file"
      accept={ACCEPT_ATTRIBUTE}
      className="sr-only"
      tabIndex={-1}
      aria-hidden="true"
      onChange={(event) => {
        const file = event.target.files?.[0];
        event.target.value = ""; // choosing the same file again still fires a change
        void chooseFile(file);
      }}
    />
  );

  const fileError = state.fileError ? (
    <p role="alert" className="mt-2 flex items-start gap-1.5 text-label text-negative">
      <Icon name="alert" className="mt-px size-3.5 shrink-0" />
      {state.fileError}
    </p>
  ) : null;

  if (state.phase === "idle" || !state.file || !state.previewUrl) {
    return (
      <div>
        {fileInput}
        <div
          {...dropHandlers}
          className={cn(
            "flex flex-wrap items-center gap-4 rounded-xs border border-dashed px-4 py-5",
            dragging ? "border-accent bg-elevated" : "border-line",
          )}
        >
          <Icon name="upload" className="size-5 shrink-0 text-ink-muted" />
          <div className="min-w-0 flex-1">
            <p className="text-body text-ink">Drop a chart screenshot here, or choose a file.</p>
            <p className="text-label text-ink-muted">PNG or JPEG, up to 16 MB. One image per analysis.</p>
          </div>
          <Button icon="upload" onClick={openPicker}>
            Choose screenshot
          </Button>
        </div>
        {fileError}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {fileInput}
      <div className="grid gap-5 lg:grid-cols-[minmax(0,14rem)_minmax(0,1fr)]">
        <figure {...dropHandlers} className="min-w-0">
          <div
            className={cn(
              "flex h-40 items-center justify-center overflow-hidden rounded-xs border bg-sunken",
              dragging ? "border-accent" : "border-line",
            )}
          >
            {/* A local object URL of the chosen file: next/image cannot optimise it. */}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img src={state.previewUrl} alt="Preview of the chosen chart screenshot" className="max-h-full max-w-full object-contain" />
          </div>
          <figcaption className="mt-2 min-w-0 text-label text-ink-muted">
            <span className="block truncate text-ink-secondary" title={state.file.name}>
              {state.file.name}
            </span>
            {formatBytes(state.file.size)}
            {state.upload ? ` · ${state.upload.width} × ${state.upload.height} px` : null}
          </figcaption>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button onClick={openPicker} disabled={busy}>
              Replace
            </Button>
            <Button variant="quiet" icon="close" onClick={remove}>
              Remove
            </Button>
          </div>
        </figure>

        <div className="min-w-0 space-y-4">
          <StatusLine state={state} />
          <PhasePanel
            state={state}
            id={id}
            stale={stale}
            onUpload={startUpload}
            onRetryExtraction={retryExtraction}
            onEnterManually={enterManually}
            onUpdate={updateMetadata}
            onAcknowledge={acknowledgeExchange}
            onConfirm={confirm}
            onEdit={editConfirmation}
          />
        </div>
      </div>
      {fileError}
    </div>
  );
}

/** One line on what has happened so far, announced to assistive technology. */
function StatusLine({ state }: { state: State }) {
  let content: ReactNode;
  switch (state.phase) {
    case "file_selected":
      content = (
        <>
          <Icon name="info" className="size-3.5 shrink-0 text-ink-muted" />
          Selected, not uploaded yet.
        </>
      );
      break;
    case "uploading":
      content = (
        <>
          <Icon name="progress" className="size-3.5 shrink-0 animate-spin text-ink-muted" />
          Uploading the screenshot…
        </>
      );
      break;
    case "error":
      content =
        state.error?.stage === "upload" ? (
          <>
            <Icon name="xCircle" className="size-3.5 shrink-0 text-negative" />
            Upload failed.
          </>
        ) : (
          <UploadedNote upload={state.upload} />
        );
      break;
    default:
      content = <UploadedNote upload={state.upload} />;
  }
  return (
    <p aria-live="polite" className="flex items-center gap-2 text-label text-ink-secondary">
      {content}
    </p>
  );
}

function UploadedNote({ upload }: { upload: ScreenshotUpload | null }) {
  if (!upload) return null;
  return (
    <>
      <Icon name="checkCircle" className="size-3.5 shrink-0 text-positive" />
      <span>
        {upload.created ? "Uploaded and stored." : "Already stored: this exact image was uploaded before and is reused."}{" "}
        <span className="font-mono text-micro text-ink-muted" title={upload.screenshot_id}>
          {upload.screenshot_id.slice(0, 12)}…
        </span>
      </span>
    </>
  );
}

type PanelProps = {
  state: State;
  id: string;
  stale: boolean;
  onUpload: () => void;
  onRetryExtraction: () => void;
  onEnterManually: () => void;
  onUpdate: (patch: Partial<Metadata>) => void;
  onAcknowledge: (acknowledged: boolean) => void;
  onConfirm: () => void;
  onEdit: () => void;
};

function PhasePanel(props: PanelProps) {
  const { state } = props;
  switch (state.phase) {
    case "file_selected":
    case "uploading":
      return (
        <div className="space-y-2">
          <p className="text-body text-ink-secondary">
            Uploading stores the image and then tries to read the market off the chart. You review every value
            before it is used.
          </p>
          <Button
            variant="primary"
            icon={state.phase === "uploading" ? "progress" : "upload"}
            onClick={props.onUpload}
            disabled={state.phase === "uploading"}
            aria-busy={state.phase === "uploading"}
          >
            {state.phase === "uploading" ? "Uploading…" : "Upload and read chart"}
          </Button>
        </div>
      );
    case "uploaded":
    case "extracting":
      return (
        <div className="space-y-2">
          <p className="flex items-center gap-2 text-body text-ink-secondary">
            <Icon name="progress" className="size-4 shrink-0 animate-spin text-ink-muted" />
            Reading the chart… this can take up to two minutes.
          </p>
          <Button variant="quiet" onClick={props.onEnterManually} disabled={!state.upload}>
            Enter the market manually instead
          </Button>
        </div>
      );
    case "error":
      return <ErrorPanel {...props} />;
    case "awaiting_confirmation":
    case "confirmed":
      return <MetadataPanel {...props} />;
    default:
      return null;
  }
}

function ErrorPanel({ state, onUpload, onRetryExtraction, onEnterManually }: PanelProps) {
  const error = state.error;
  if (!error) return null;
  const isUpload = error.stage === "upload";
  return (
    <div role="alert" className="rounded-xs border border-line bg-elevated px-4 py-3">
      <p className="flex items-start gap-2 text-body text-ink">
        <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-negative" />
        {error.message}
      </p>
      {error.requestId ? (
        <p className="mt-1 pl-6 font-mono text-micro text-ink-muted">request {error.requestId}</p>
      ) : null}
      <div className="mt-3 flex flex-wrap gap-2 pl-6">
        {error.retryable ? (
          <Button icon="retry" onClick={isUpload ? onUpload : onRetryExtraction}>
            Try again
          </Button>
        ) : null}
        {!isUpload && state.upload ? (
          <Button variant={error.retryable ? "quiet" : "secondary"} onClick={onEnterManually}>
            Enter the market manually
          </Button>
        ) : null}
        {isUpload && !error.retryable ? (
          <p className="self-center text-label text-ink-muted">Replace the file to try another screenshot.</p>
        ) : null}
      </div>
    </div>
  );
}

function MetadataPanel({ state, id, stale, onRetryExtraction, onUpdate, onAcknowledge, onConfirm, onEdit }: PanelProps) {
  const { metadata, proposed, extraction, fallback } = state;
  const detected = detectedExchange(extraction);
  const acknowledgementNeeded = needsExchangeAcknowledgement(
    detected,
    metadata.exchange,
    chartShowsUnsupportedMarketType(extraction?.candidate.issues),
  );
  const awaitingAcknowledgement = acknowledgementNeeded && !state.exchangeAcknowledged;
  const shownMarket = chartMarketLabel(extraction);
  const confirmed = state.phase === "confirmed";
  const errors = metadataErrors(metadata);
  const show = (field: keyof MetadataErrors) =>
    state.attempted || (field === "symbol" ? metadata.symbol !== "" : false) ? errors[field] : undefined;
  const confidence = extraction?.candidate.confidence ?? {};

  /** Where a field's value came from, for its hint. */
  function origin(field: keyof Metadata, confidenceKey: string, chartConfidence?: number): ReactNode {
    if (!proposed) return "Entered by you.";
    const read = proposed[field];
    if (read === "") {
      const shown = field === "symbol" ? extraction?.extraction.symbol.displayed : null;
      return shown ? `The chart shows “${shown}”; enter it in the chosen exchange's format.` : "Not read from the chart; enter it.";
    }
    if (metadata[field] === read) {
      const level = percent(chartConfidence ?? confidence[confidenceKey]);
      return `Read from the chart${level ? ` · ${level}` : ""}. Check it.`;
    }
    return `Changed by you (the chart read “${read}”).`;
  }

  const visionIssues = extraction
    ? [...extraction.candidate.issues, ...extraction.extraction.uncertainties].slice(0, 6)
    : [];

  return (
    <div className="space-y-4">
      {extraction ? (
        <div className="space-y-1.5">
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-body text-ink">
            <span className="font-medium">Read from the chart, not confirmed</span>
            <span className="text-label text-ink-muted">
              {extraction.provider} · {extraction.model}
              {extraction.cached ? " · stored read-out" : null}
            </span>
          </p>
          {extraction.extraction.status !== "chart_detected" ? (
            <p className="text-label text-warning">
              {extraction.extraction.status === "not_chart"
                ? "The image does not look like a price chart. Enter the market yourself or replace the image."
                : "The chart could not be read. Enter the market yourself or replace the image."}
            </p>
          ) : null}
          {visionIssues.length > 0 ? (
            <ul className="space-y-0.5 text-label text-ink-muted">
              {visionIssues.map((issue) => (
                <li key={issue}>
                  · {/^[a-z_]+$/.test(issue) ? formatEnum(issue) : issue}
                  {issue === "unsupported_exchange" && detected ? `: ${detected.label}` : null}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : (
        <div className="rounded-xs border border-line bg-elevated px-4 py-3">
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-body font-medium text-ink">
            Manual input
            <Provenance kind="unavailable">Not read from the chart</Provenance>
          </p>
          <p className="mt-1 text-label text-ink-secondary">
            {fallback ? fallbackMessage(fallback) : null} Enter the exchange, symbol and timeframe shown on your
            screenshot.
            {fallback?.retryAfter ? ` Chart reading can be tried again in about ${fallback.retryAfter} s.` : null}
          </p>
          {fallback?.retryable && !confirmed ? (
            <Button variant="quiet" icon="retry" className="mt-2 -ml-1.5" onClick={onRetryExtraction}>
              Try reading the chart again
            </Button>
          ) : null}
        </div>
      )}

      <p role="note" className="flex items-start gap-2 text-label text-ink-secondary">
        <Icon name="alert" className="mt-px size-3.5 shrink-0 text-warning" />
        {MARKET_RESTRICTION_NOTICE}
      </p>

      <fieldset disabled={confirmed} className="min-w-0">
        <legend className="sr-only">Chart metadata</legend>
        <div className="grid gap-x-6 gap-y-5 md:grid-cols-2">
          <Field id={`${id}-exchange`} label="Exchange" hint={exchangeOrigin(extraction, metadata.exchange)} error={show("exchange")}>
            <Select
              id={`${id}-exchange`}
              value={metadata.exchange}
              onChange={(event) => onUpdate({ exchange: event.target.value as Exchange | "" })}
              aria-invalid={show("exchange") ? true : undefined}
              aria-describedby={describedBy(`${id}-exchange`, show("exchange"), true)}
            >
              <option value="">Choose…</option>
              {SELECTABLE_EXCHANGES.map((exchange) => (
                <option key={exchange} value={exchange}>
                  {formatExchange(exchange)}
                </option>
              ))}
            </Select>
          </Field>
          <div>
            <p className="text-label font-medium text-ink-secondary">Market type</p>
            <p className="mt-1.5 flex h-9 items-center gap-2 text-body text-ink">
              Spot
              <span className="text-label text-ink-muted">
                {extraction?.candidate.market_type === "SPOT" ? "Read from the chart." : "Only spot markets are analysed."}
              </span>
            </p>
          </div>
          <Field
            id={`${id}-symbol`}
            label="Symbol"
            hint={metadata.exchange ? <>{origin("symbol", "symbol")} Format: {SYMBOL_EXAMPLES[metadata.exchange]}.</> : origin("symbol", "symbol")}
            error={show("symbol")}
          >
            <TextInput
              id={`${id}-symbol`}
              value={metadata.symbol}
              onChange={(event) => onUpdate({ symbol: event.target.value.toUpperCase().trim() })}
              placeholder={metadata.exchange ? SYMBOL_EXAMPLES[metadata.exchange] : "BTCUSDT"}
              autoComplete="off"
              spellCheck={false}
              aria-invalid={show("symbol") ? true : undefined}
              aria-describedby={describedBy(`${id}-symbol`, show("symbol"), true)}
              className="font-mono"
            />
          </Field>
          <Field id={`${id}-interval`} label="Timeframe" hint={origin("interval", "timeframe")} error={show("interval")}>
            <Select
              id={`${id}-interval`}
              value={metadata.interval}
              onChange={(event) => onUpdate({ interval: event.target.value as Interval | "" })}
              aria-invalid={show("interval") ? true : undefined}
              aria-describedby={describedBy(`${id}-interval`, show("interval"), true)}
              className="font-mono"
            >
              <option value="">Choose…</option>
              {INTERVALS.map((interval) => (
                <option
                  key={interval}
                  value={interval}
                  disabled={metadata.exchange !== "" && !SUPPORTED_INTERVALS[metadata.exchange].includes(interval)}
                >
                  {interval}
                </option>
              ))}
            </Select>
          </Field>
          <Field
            id={`${id}-chart-type`}
            label="Chart type (optional)"
            hint={
              <>
                {proposed?.chartType ? origin("chartType", "", extraction?.extraction.chart_type.confidence) : null}{" "}
                Context only; not part of the analysis request.
              </>
            }
          >
            <Select
              id={`${id}-chart-type`}
              value={metadata.chartType}
              onChange={(event) => onUpdate({ chartType: event.target.value as ChartType | "" })}
              aria-describedby={`${id}-chart-type-hint`}
            >
              <option value="">Not specified</option>
              {CHART_TYPES.map((type) => (
                <option key={type} value={type}>
                  {formatEnum(type)}
                </option>
              ))}
            </Select>
          </Field>
        </div>
      </fieldset>

      {acknowledgementNeeded && shownMarket && metadata.exchange ? (
        <ExchangeAcknowledgement
          id={`${id}-exchange-ack`}
          shown={shownMarket}
          selected={metadata.exchange}
          checked={state.exchangeAcknowledged}
          disabled={confirmed}
          onChange={onAcknowledge}
        />
      ) : null}

      {confirmed ? (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line-subtle pt-3">
          <p className="flex items-center gap-2 text-body text-ink">
            <Icon name="checkCircle" className="size-4 shrink-0 text-positive" />
            Confirmed by you{extraction ? "" : " (manual input)"}. The market fields below use these values.
          </p>
          {acknowledgementNeeded && shownMarket && metadata.exchange ? (
            <p className="w-full text-label text-ink-secondary">
              Data source: {formatExchange(metadata.exchange)} Spot, selected by you. The uploaded chart showed{" "}
              {shownMarket}.
            </p>
          ) : null}
          <Button variant="quiet" onClick={onEdit}>
            Edit
          </Button>
          {stale ? (
            <p role="status" className="flex w-full items-start gap-1.5 text-label text-warning">
              <Icon name="alert" className="mt-px size-3.5 shrink-0" />
              The market fields below were changed after confirmation, so the screenshot is not attached to the
              request and the analysis cannot be submitted. Set them back, edit and confirm again, or remove the
              screenshot.
            </p>
          ) : null}
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line-subtle pt-3">
          <Button variant="primary" icon="check" onClick={onConfirm} disabled={awaitingAcknowledgement}>
            Confirm metadata
          </Button>
          <p className="text-label text-ink-muted">
            {awaitingAcknowledgement
              ? "Acknowledge the exchange difference above to confirm."
              : extraction
                ? "Check each value against your chart. Nothing is used until you confirm."
                : "Nothing is used until you confirm."}
          </p>
        </div>
      )}
    </div>
  );
}

/**
 * The chart shows one exchange and the analysis will use another: the user has
 * to say so explicitly. Unchecked until ticked; reset when the exchange changes.
 */
export function ExchangeAcknowledgement({
  id,
  shown,
  selected,
  checked,
  disabled = false,
  onChange,
}: {
  id: string;
  /** What the chart showed (chartMarketLabel). */
  shown: string;
  selected: Exchange;
  checked: boolean;
  disabled?: boolean;
  onChange: (checked: boolean) => void;
}) {
  const data = formatExchange(selected);
  return (
    <label
      htmlFor={id}
      className="flex items-start gap-2.5 rounded-xs border border-line bg-elevated px-4 py-3"
    >
      <input
        id={id}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(event) => onChange(event.target.checked)}
        className="mt-0.5 size-4 shrink-0 accent-[var(--color-accent)]"
      />
      <span className="text-body text-ink">
        The analysis will use {data} Spot market data, not the market the chart shows ({shown}). Prices and candles may
        differ from your screenshot.
        <span className="block text-label text-ink-muted">
          Tick to continue with {data}. The screenshot itself is never used as market data.
        </span>
      </span>
    </label>
  );
}
