"use client";

import { useCallback, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  API_PATHS,
  LOOKBACK,
  SUPPORTED_INTERVALS,
  SYMBOL_EXAMPLES,
  SYMBOL_PATTERNS,
  type AnalysisJobRequest,
  type Exchange,
  type Interval,
} from "@/lib/contracts";
import { formatExchange } from "@/lib/format";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { describedBy, Field, Segmented, Select, TextInput } from "./form-controls";
import { ScreenshotIntake, type ConfirmedScreenshot, type Phase as IntakePhase } from "./screenshot-intake";
import { AnalysisRunPanel, useAnalysisRun } from "./analysis-run";
import { checkAnalysisJobRequest } from "@/lib/validation";
import { exchangeMismatch } from "@/lib/screenshot-provenance";
import { MARKET_RESTRICTION_NOTICE, restrictionIssue, SELECTABLE_EXCHANGES } from "@/lib/market-restriction";

type Timing = "latest" | "point-in-time";

export type Draft = {
  exchange: Exchange;
  symbol: string;
  interval: Interval;
  lookback: string;
  timing: Timing;
  /** datetime-local value, read as UTC. */
  until: string;
  includeOpen: boolean;
};

const INITIAL: Draft = {
  exchange: "BINANCE",
  symbol: "BTCUSDT",
  interval: "4h",
  lookback: String(LOOKBACK.default),
  timing: "latest",
  until: "",
  includeOpen: false,
};

type Errors = Partial<Record<"exchange" | "symbol" | "interval" | "lookback" | "until", string>>;

/** The same rules the API applies (backend/jobs/payload.py), checked as the user types. */
export function validate(draft: Draft, untilInFuture: boolean): Errors {
  const errors: Errors = {};
  const restricted = restrictionIssue(draft.exchange);
  if (restricted) errors.exchange = restricted; // stale state or a restricted screenshot exchange
  if (!draft.symbol) errors.symbol = "Enter a symbol.";
  else if (!SYMBOL_PATTERNS[draft.exchange].test(draft.symbol)) {
    errors.symbol = `Not a valid ${formatExchange(draft.exchange)} spot symbol. Use the exchange's format, e.g. ${SYMBOL_EXAMPLES[draft.exchange]}.`;
  }
  if (!SUPPORTED_INTERVALS[draft.exchange].includes(draft.interval)) {
    errors.interval = `${formatExchange(draft.exchange)} has no ${draft.interval} candles.`;
  }
  const lookback = Number(draft.lookback);
  if (!/^\d+$/.test(draft.lookback) || lookback < LOOKBACK.min || lookback > LOOKBACK.max) {
    errors.lookback = `Enter a whole number from ${LOOKBACK.min} to ${LOOKBACK.max}.`;
  }
  if (draft.timing === "point-in-time") {
    if (!draft.until) errors.until = "Choose the cutoff time.";
    else if (draft.until < "2009-01-01T00:00") errors.until = "The cutoff must not be before Jan 1, 2009.";
    else if (untilInFuture) errors.until = "The cutoff must not be in the future.";
  }
  return errors;
}

/** The confirmed screenshot still describes the market in the form. */
export function matchesScreenshot(draft: Draft, screenshot: ConfirmedScreenshot | null): screenshot is ConfirmedScreenshot {
  return (
    screenshot !== null &&
    screenshot.exchange === draft.exchange &&
    screenshot.symbol === draft.symbol &&
    screenshot.interval === draft.interval
  );
}

export function toRequest(draft: Draft, screenshot: ConfirmedScreenshot | null): AnalysisJobRequest {
  const pointInTime = draft.timing === "point-in-time" && draft.until;
  const request: AnalysisJobRequest = {
    exchange: draft.exchange,
    market_type: "SPOT",
    symbol: draft.symbol,
    interval: draft.interval,
    lookback: Number(draft.lookback) || 0,
    until: pointInTime ? `${draft.until}:00Z` : null,
    include_open: draft.timing === "latest" && draft.includeOpen,
  };
  if (matchesScreenshot(draft, screenshot)) request.screenshot_id = screenshot.screenshotId;
  return request;
}

/** Why the request cannot be submitted right now (empty: it can). */
export function submitBlockers(
  issues: string[],
  intakePhase: IntakePhase,
  screenshot: ConfirmedScreenshot | null,
  draft: Draft,
): string[] {
  const blockers: string[] = [];
  if (restrictionIssue(draft.exchange)) blockers.push(MARKET_RESTRICTION_NOTICE);
  if (issues.length > 0) {
    blockers.push(`${issues.length} ${issues.length === 1 ? "field needs" : "fields need"} attention.`);
  }
  if (intakePhase === "confirmed") {
    if (!matchesScreenshot(draft, screenshot)) {
      blockers.push("The market changed after the screenshot was confirmed: confirm it again or remove the screenshot.");
    }
  } else if (intakePhase !== "idle") {
    blockers.push("Confirm the screenshot's market first, or remove the screenshot.");
  }
  return blockers;
}

/**
 * The analysis request form with a live preview of the exact request body.
 * A chart screenshot can be uploaded and its market confirmed (ScreenshotIntake);
 * the confirmed values fill the market fields and attach the screenshot id.
 * Submitting sends the request once (idempotently), follows the job and shows
 * its report (useAnalysisRun).
 */
export function AnalysisComposer({
  footer,
  screenshots = true,
}: {
  footer?: ReactNode;
  /**
   * False: market-only form without the screenshot section. Used for the direct
   * fallback, where screenshots go through workflow runs instead (no vision
   * extraction from the browser).
   */
  screenshots?: boolean;
}) {
  const [draft, setDraft] = useState<Draft>(INITIAL);
  // Whether the chosen cutoff is in the future; checked when it changes, not during render.
  const [untilInFuture, setUntilInFuture] = useState(false);
  // The confirmed screenshot market, kept for job submission (next phase).
  const [screenshot, setScreenshot] = useState<ConfirmedScreenshot | null>(null);
  const [intakePhase, setIntakePhase] = useState<IntakePhase>("idle");
  const id = useId();
  const errors = validate(draft, untilInFuture);
  const issues = Object.values(errors);
  const request = toRequest(draft, screenshot);
  const { run, busy, submit, retrySubmit, watch, stopWatching, sourceNote } = useAnalysisRun();
  const blockers = submitBlockers(issues, intakePhase, screenshot, draft);
  const runRef = useRef<HTMLDivElement>(null);
  const onPhaseChange = useCallback((phase: IntakePhase) => setIntakePhase(phase), []);

  const update = (patch: Partial<Draft>) => setDraft((current) => ({ ...current, ...patch }));
  const onConfirmedChange = (confirmed: ConfirmedScreenshot | null) => {
    setScreenshot(confirmed);
    if (confirmed) {
      update({ exchange: confirmed.exchange, symbol: confirmed.symbol, interval: confirmed.interval });
    }
  };
  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (busy || blockers.length > 0) return;
    // The same checks the route handler applies; the API validates again.
    if (!checkAnalysisJobRequest(request).ok) return;
    // Browser-only provenance for the run panel and report; the request body is unchanged.
    void submit(request, request.screenshot_id ? exchangeMismatch(screenshot) : null);
    runRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  return (
    <div className="space-y-10">
      <div className="grid gap-x-10 gap-y-10 xl:grid-cols-[minmax(0,1fr)_26rem]">
        <div className="min-w-0 space-y-12">
          <form onSubmit={onSubmit} noValidate aria-describedby={`${id}-submit-note`} className="min-w-0">
            {screenshots ? (
            <FormSection
              title="Chart screenshot"
              description="Optional. Upload a chart and confirm its market; the values fill the fields below."
              aside={
                screenshot ? (
                  <Provenance kind="live">{matchesScreenshot(draft, screenshot) ? "Confirmed" : "Confirmation outdated"}</Provenance>
                ) : null
              }
            >
              <ScreenshotIntake
                onConfirmedChange={onConfirmedChange}
                stale={screenshot !== null && !matchesScreenshot(draft, screenshot)}
                onPhaseChange={onPhaseChange}
              />
            </FormSection>
            ) : null}

            <FormSection title="Market" description="One market and candle interval per analysis.">
              <div className="grid gap-x-6 gap-y-5 md:grid-cols-2">
                <Segmented
                  name={`${id}-exchange`}
                  legend="Exchange"
                  value={draft.exchange}
                  options={SELECTABLE_EXCHANGES.map((exchange) => ({ value: exchange, label: formatExchange(exchange) }))}
                  onChange={(exchange) => update({ exchange })}
                  hint={MARKET_RESTRICTION_NOTICE}
                />
                <div>
                  <p className="text-label font-medium text-ink-secondary">Market type</p>
                  <p className="mt-1.5 flex h-9 items-center gap-2 text-body text-ink">
                    Spot
                    <span className="text-label text-ink-muted">The API accepts spot markets only.</span>
                  </p>
                </div>
                <Field
                  id={`${id}-symbol`}
                  label="Symbol"
                  hint={`Exchange format, upper case, e.g. ${SYMBOL_EXAMPLES[draft.exchange]}.`}
                  error={errors.symbol}
                >
                  <TextInput
                    id={`${id}-symbol`}
                    value={draft.symbol}
                    onChange={(event) => update({ symbol: event.target.value.toUpperCase().trim() })}
                    autoComplete="off"
                    spellCheck={false}
                    aria-invalid={errors.symbol ? true : undefined}
                    aria-describedby={describedBy(`${id}-symbol`, errors.symbol, true)}
                    className="font-mono"
                  />
                </Field>
                <Field
                  id={`${id}-interval`}
                  label="Candle interval"
                  hint={draft.exchange === "BINANCE" ? "All 13 intervals." : "No 8h candles on this exchange."}
                  error={errors.interval}
                >
                  <Select
                    id={`${id}-interval`}
                    value={draft.interval}
                    onChange={(event) => update({ interval: event.target.value as Interval })}
                    aria-invalid={errors.interval ? true : undefined}
                    aria-describedby={describedBy(`${id}-interval`, errors.interval, true)}
                    className="font-mono"
                  >
                    {SUPPORTED_INTERVALS.BINANCE.map((interval) => (
                      <option
                        key={interval}
                        value={interval}
                        disabled={!SUPPORTED_INTERVALS[draft.exchange].includes(interval)}
                      >
                        {interval}
                      </option>
                    ))}
                  </Select>
                </Field>
              </div>
            </FormSection>

            <FormSection title="Window" description="Which candles the analysis reads.">
              <div className="grid gap-x-6 gap-y-5 md:grid-cols-2">
                <Field
                  id={`${id}-lookback`}
                  label="Candles to analyse"
                  hint={`${LOOKBACK.min}–${LOOKBACK.max}. Trend needs at least 60.`}
                  error={errors.lookback}
                >
                  <TextInput
                    id={`${id}-lookback`}
                    inputMode="numeric"
                    value={draft.lookback}
                    onChange={(event) => update({ lookback: event.target.value.trim() })}
                    aria-invalid={errors.lookback ? true : undefined}
                    aria-describedby={describedBy(`${id}-lookback`, errors.lookback, true)}
                    className="font-mono tabular"
                  />
                </Field>
                <Segmented
                  name={`${id}-timing`}
                  legend="Analysis time"
                  value={draft.timing}
                  options={[
                    { value: "latest", label: "Latest candles" },
                    { value: "point-in-time", label: "Point in time" },
                  ]}
                  onChange={(timing) => update({ timing })}
                  hint={
                    draft.timing === "latest"
                      ? "Live analysis; the worker may refresh candles first."
                      : "Historical analysis: closed candles up to the cutoff, no refresh."
                  }
                />
                {draft.timing === "point-in-time" ? (
                  <Field id={`${id}-until`} label="Cutoff (UTC)" hint="Candles that closed by this time." error={errors.until}>
                    <TextInput
                      id={`${id}-until`}
                      type="datetime-local"
                      value={draft.until}
                      min="2009-01-01T00:00"
                      onChange={(event) => {
                        const value = event.target.value;
                        update({ until: value });
                        setUntilInFuture(value ? Date.parse(`${value}:00Z`) > Date.now() : false);
                      }}
                      aria-invalid={errors.until ? true : undefined}
                      aria-describedby={describedBy(`${id}-until`, errors.until, true)}
                      className="font-mono tabular [color-scheme:dark]"
                    />
                  </Field>
                ) : (
                  <label className="flex items-start gap-2.5 md:col-span-2">
                    <input
                      type="checkbox"
                      checked={draft.includeOpen}
                      onChange={(event) => update({ includeOpen: event.target.checked })}
                      className="mt-0.5 size-4 shrink-0 accent-[var(--color-accent)]"
                    />
                    <span className="text-body text-ink">
                      Include the candle that is still open
                      <span className="block text-label text-ink-muted">
                        Its values will change; the result says so in a warning.
                      </span>
                    </span>
                  </label>
                )}
              </div>
            </FormSection>

            <div className="flex flex-wrap items-center gap-x-5 gap-y-3 border-t border-line pt-5">
              <Button
                type="submit"
                variant="primary"
                disabled={busy || blockers.length > 0}
                aria-busy={run.phase === "submitting"}
                icon={run.phase === "submitting" || run.phase === "monitoring" ? "progress" : "arrowRight"}
              >
                {run.phase === "submitting"
                  ? "Submitting…"
                  : run.phase === "monitoring"
                    ? "Analysis running…"
                    : "Submit analysis"}
              </Button>
              <div id={`${id}-submit-note`} className="max-w-xl text-label text-ink-secondary">
                {blockers.length > 0 ? (
                  <ul className="space-y-0.5">
                    {blockers.map((blocker) => (
                      <li key={blocker} className="flex items-start gap-1.5">
                        <Icon name="alert" className="mt-px size-3.5 shrink-0 text-warning" />
                        {blocker}
                      </li>
                    ))}
                  </ul>
                ) : busy ? (
                  "One analysis at a time: wait for this one to finish, or stop checking it."
                ) : (
                  <>
                    Sends the request shown on the right{request.screenshot_id ? " with the confirmed screenshot" : ""}.
                    The service token is added on the dashboard&apos;s server.
                  </>
                )}
              </div>
            </div>
          </form>
          {footer}
        </div>

        <RequestPreview request={request} issues={issues} />
      </div>
      <div ref={runRef} className="scroll-mt-20">
        <AnalysisRunPanel
          run={run}
          sourceNote={sourceNote}
          onRetrySubmit={retrySubmit}
          onWatch={watch}
          onStopWatching={stopWatching}
        />
      </div>
    </div>
  );
}

function FormSection({
  title,
  description,
  aside,
  children,
}: {
  title: string;
  description: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <fieldset className="mb-8 min-w-0">
      <legend className="sr-only">{title}</legend>
      <div className="mb-4 flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-line-subtle pb-2">
        <span aria-hidden="true" className="text-heading font-semibold text-ink">
          {title}
        </span>
        <span className="text-label text-ink-muted">{description}</span>
        {aside ? <span className="ml-auto">{aside}</span> : null}
      </div>
      {children}
    </fieldset>
  );
}

function RequestPreview({ request, issues }: { request: AnalysisJobRequest; issues: string[] }) {
  const entries = Object.entries(request) as Array<[keyof AnalysisJobRequest, unknown]>;
  return (
    <aside aria-labelledby="request-preview-heading" className="min-w-0 xl:sticky xl:top-20 xl:self-start">
      <div className="rounded-sm border border-line bg-sunken">
        <div className="flex items-center justify-between gap-3 border-b border-line px-4 py-3">
          <h2 id="request-preview-heading" className="text-body font-semibold text-ink">
            Request preview
          </h2>
          <Provenance kind="unavailable">Sent on submit</Provenance>
        </div>
        <div className="space-y-4 px-4 py-4 font-mono text-label">
          <p className="text-ink">{API_PATHS.submit}</p>
          <dl className="space-y-0.5 text-ink-muted">
            <div>
              <dt className="inline">Authorization: </dt>
              <dd className="inline text-ink-secondary">Bearer ‹service token, added on the server›</dd>
            </div>
            <div>
              <dt className="inline">Idempotency-Key: </dt>
              <dd className="inline text-ink-secondary">‹generated per submission›</dd>
            </div>
            <div>
              <dt className="inline">Content-Type: </dt>
              <dd className="inline text-ink-secondary">application/json</dd>
            </div>
          </dl>
          <p className="sr-only">Request body:</p>
          <pre className="overflow-x-auto leading-5 text-ink-secondary">
            {"{\n"}
            {entries.map(([key, value], i) => (
              <span key={key}>
                {"  "}
                <span className="text-ink-muted">&quot;{key}&quot;</span>: <span className="text-ink">{JSON.stringify(value)}</span>
                {i < entries.length - 1 ? "," : ""}
                {"\n"}
              </span>
            ))}
            {"}"}
          </pre>
        </div>
        <div aria-live="polite" className="border-t border-line px-4 py-3">
          {issues.length === 0 ? (
            <p className="flex items-start gap-2 text-label text-ink-secondary">
              <Icon name="check" className="mt-px size-3.5 shrink-0 text-positive" strokeWidth={2} />
              Passes the API&apos;s format checks. Whether the market exists is only known when the job runs.
            </p>
          ) : (
            <p className="flex items-start gap-2 text-label text-ink-secondary">
              <Icon name="alert" className="mt-px size-3.5 shrink-0 text-negative" />
              {issues.length} {issues.length === 1 ? "field needs" : "fields need"} attention before this request
              would be accepted.
            </p>
          )}
        </div>
      </div>
      <p className="mt-3 text-label text-ink-muted">
        A successful submission returns 202 with the job&apos;s status (QUEUED) and its location. The service token
        stays on the server and is never part of the browser bundle.
      </p>
    </aside>
  );
}
