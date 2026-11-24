"use client";

import { useEffect, useId, useRef, useState, type Dispatch, type SetStateAction } from "react";
import type { InterpretationScenario, JobInterpretation } from "@/lib/contracts";
import { ApiError, requestInterpretation } from "@/lib/api/client";
import {
  checkInterpretation,
  DAILY_LIMIT_CODE,
  failureFromApiError,
  formatRetryAfter,
  invalidResponseFailure,
  retryNotBefore,
  visibleItems,
  type InterpretationFailure,
} from "@/lib/interpretation";
import { formatUtcDateTime } from "@/lib/format";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";

/*
 * On-request AI interpretation of one finished analysis (POST
 * /api/analysis-jobs/{id}/interpretation). Nothing is requested until the user
 * presses the button. The answer is shown apart from the report's facts and
 * labelled as model output; the facts themselves stay those of the report.
 *
 * Render with `key={jobId}`: a new job mounts a fresh panel, and leaving
 * (unmount or another job) aborts the request in flight.
 */

type State =
  | { phase: "idle" }
  | { phase: "loading" }
  | { phase: "succeeded"; data: JobInterpretation }
  /** `retryAt`: epoch ms before which no retry is offered; `waiting` mirrors now < retryAt. */
  | { phase: "error"; failure: InterpretationFailure; waiting: boolean; retryAt: number | null };

type Props = {
  jobId: string;
  /** The report's fact ids, in order: the only ids the answer may cite. */
  factIds: readonly string[];
};

/**
 * How often a pending retry time is re-checked against the clock. Timers can run
 * late (background tabs, a sleeping computer), so the wait is re-measured instead
 * of trusted; becoming visible or focused re-checks at once. Only the button's
 * state changes: nothing is ever requested automatically.
 */
const RECHECK_MS = 60_000;

type Timer = { current: ReturnType<typeof setTimeout> | null };

/** Re-check `retryAt` against the clock at most every RECHECK_MS until it has passed. */
function watchRetryTime(retryAt: number, timer: Timer, setState: Dispatch<SetStateAction<State>>) {
  if (timer.current) clearTimeout(timer.current);
  const remaining = retryAt - Date.now();
  if (remaining <= 0) {
    timer.current = null;
    setState((current) =>
      current.phase === "error" && current.retryAt === retryAt ? { ...current, waiting: false } : current,
    );
    return;
  }
  timer.current = setTimeout(() => watchRetryTime(retryAt, timer, setState), Math.min(remaining, RECHECK_MS));
}

export function InterpretationPanel({ jobId, factIds }: Props) {
  const [state, setState] = useState<State>({ phase: "idle" });
  const controller = useRef<AbortController | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const headingId = useId();

  // Abort the request in flight and stop the retry re-check when the panel
  // unmounts or is reused for another job.
  useEffect(
    () => () => {
      controller.current?.abort();
      controller.current = null;
      if (timer.current) clearTimeout(timer.current);
      timer.current = null;
    },
    [jobId],
  );

  // A tab left open past the retry time: re-check as soon as it is shown again.
  useEffect(() => {
    const recheck = () =>
      setState((current) =>
        current.phase === "error" && current.waiting && current.retryAt !== null && Date.now() >= current.retryAt
          ? { ...current, waiting: false }
          : current,
      );
    document.addEventListener("visibilitychange", recheck);
    window.addEventListener("focus", recheck);
    return () => {
      document.removeEventListener("visibilitychange", recheck);
      window.removeEventListener("focus", recheck);
    };
  }, []);

  function failed(failure: InterpretationFailure): State {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    const retryAt = retryNotBefore(failure, Date.now());
    if (retryAt === null || retryAt <= Date.now()) return { phase: "error", failure, waiting: false, retryAt };
    timer.current = setTimeout(() => watchRetryTime(retryAt, timer, setState), Math.min(retryAt - Date.now(), RECHECK_MS));
    return { phase: "error", failure, waiting: true, retryAt };
  }

  async function interpret() {
    if (state.phase === "loading" || state.phase === "succeeded") return;
    if (state.phase === "error") {
      if (!state.failure.retryable || state.waiting) return;
      if (state.retryAt !== null && Date.now() < state.retryAt) return; // never before the retry time
    }
    controller.current?.abort();
    const abort = new AbortController();
    controller.current = abort;
    setState({ phase: "loading" });
    try {
      const response = await requestInterpretation(jobId, { signal: abort.signal });
      if (abort.signal.aborted) return;
      const checked = checkInterpretation(response.data, { jobId, factIds });
      setState(
        checked.ok
          ? { phase: "succeeded", data: checked.value }
          : failed(invalidResponseFailure(checked.problems, response.requestId)),
      );
    } catch (error) {
      if (abort.signal.aborted) return;
      setState(
        failed(
          error instanceof ApiError
            ? failureFromApiError(error)
            : {
                code: "unexpected_error",
                message: "Something went wrong while asking for the interpretation.",
                requestId: null,
                retryAfter: null,
                retryable: false,
                issues: [],
              },
        ),
      );
    } finally {
      if (controller.current === abort) controller.current = null;
    }
  }

  return (
    <section aria-labelledby={headingId} className="border-t border-line-subtle px-5 py-5 sm:px-6">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h3 id={headingId} className="text-body font-semibold text-ink">
          AI interpretation
        </h3>
        <span className="rounded-xs border border-line px-1.5 py-0.5 text-label font-medium text-warning">
          Model interpretation — not a fact
        </span>
      </div>
      <p className="mt-1 max-w-3xl text-label text-ink-muted">
        A language model reads the facts above and may only cite them by id. The server checks the answer against
        those facts before it is shown; the checks are automated and can miss a reworded claim, so read it as an
        opinion about the facts, not as new evidence.
      </p>

      {state.phase === "idle" ? (
        <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2">
          <Button variant="primary" icon="evidence" onClick={interpret}>
            Interpret with AI
          </Button>
          <p className="text-label text-ink-muted">
            Uses one of today&apos;s shared AI requests, unless the server already has an answer for this analysis.
          </p>
        </div>
      ) : null}

      {state.phase === "loading" ? (
        <div className="mt-4 flex flex-wrap items-center gap-x-4 gap-y-2" aria-live="polite">
          <Button variant="primary" icon="progress" disabled aria-busy>
            Interpreting…
          </Button>
          <p className="text-label text-ink-muted">Asking the model. This can take up to two minutes.</p>
        </div>
      ) : null}

      {state.phase === "succeeded" ? <Answer data={state.data} /> : null}

      {state.phase === "error" ? (
        <ErrorBox failure={state.failure} waiting={state.waiting} retryAt={state.retryAt} onRetry={interpret} />
      ) : null}
    </section>
  );
}

function FactChips({ ids }: { ids: readonly string[] }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-1" aria-label={`Based on facts ${ids.join(", ")}`}>
      {ids.map((id) => (
        <span
          key={id}
          title={`Fact ${id} in the evidence above`}
          className="rounded-xs border border-line px-1 font-mono text-micro leading-4 text-ink-secondary"
        >
          {id}
        </span>
      ))}
    </span>
  );
}

function Answer({ data }: { data: JobInterpretation }) {
  const { interpretation, uncertainties, missing_evidence: missing, metadata } = data;
  return (
    <div className="mt-4 space-y-5" aria-live="polite">
      <div>
        <h4 className="text-label font-medium text-ink-secondary">Summary</h4>
        <p className="mt-1 max-w-3xl text-body text-ink">{interpretation.summary}</p>
      </div>

      <div>
        <h4 className="text-label font-medium text-ink-secondary">Interpretations</h4>
        <ol className="mt-2 space-y-3">
          {interpretation.interpretations.map((item, index) => (
            <li key={index} className="max-w-3xl">
              <p className="text-body text-ink">{item.statement}</p>
              <p className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-label text-ink-muted">
                <FactChips ids={item.supporting_fact_ids} />
                <span>
                  Model&apos;s own rating: <span className="text-ink-secondary">{item.confidence}</span>
                </span>
              </p>
            </li>
          ))}
        </ol>
        <p className="mt-2 text-label text-ink-muted">
          The rating is the model&apos;s own judgement of its reading, not a statistical confidence or probability.
        </p>
      </div>

      {interpretation.scenarios.length > 0 ? (
        <div>
          <h4 className="text-label font-medium text-ink-secondary">Scenarios (conditional, not forecasts)</h4>
          <ol className="mt-2 space-y-3">
            {interpretation.scenarios.map((scenario, index) => (
              <ScenarioItem key={index} scenario={scenario} />
            ))}
          </ol>
        </div>
      ) : null}

      <div className="grid gap-5 md:grid-cols-2">
        <TextList title="Uncertainties" items={visibleItems(uncertainties)} />
        <TextList title="Missing evidence" items={visibleItems(missing)} empty="The model named none." />
      </div>

      <dl className="grid gap-x-6 gap-y-1 border-t border-line-subtle pt-3 text-label sm:grid-cols-2">
        <Meta term="Model">
          {metadata.provider} · <span className="font-mono">{metadata.model}</span>
        </Meta>
        <Meta term="Generated">{formatUtcDateTime(metadata.generated_at)}</Meta>
        <Meta term="Answer">
          {metadata.cached ? "Served from the server's cache: no new AI request" : "New AI request"}
        </Meta>
        <Meta term="Prompt">
          <span className="font-mono">{metadata.prompt_version}</span>
        </Meta>
      </dl>
    </div>
  );
}

function ScenarioItem({ scenario }: { scenario: InterpretationScenario }) {
  return (
    <li className="max-w-3xl text-body text-ink">
      <p>
        <span className="text-ink-muted">If </span>
        {scenario.condition}
        <span className="text-ink-muted">, then </span>
        {scenario.implication}.
      </p>
      <p className="mt-0.5 text-label text-ink-secondary">
        <span className="text-ink-muted">Invalidated by: </span>
        {scenario.invalidation}
      </p>
      <p className="mt-1 text-label text-ink-muted">
        <FactChips ids={scenario.supporting_fact_ids} />
      </p>
    </li>
  );
}

function TextList({ title, items, empty }: { title: string; items: readonly string[]; empty?: string }) {
  return (
    <div>
      <h4 className="text-label font-medium text-ink-secondary">{title}</h4>
      {items.length === 0 ? (
        <p className="mt-1 text-label text-ink-muted">{empty}</p>
      ) : (
        <ul className="mt-1 space-y-1">
          {items.map((item, index) => (
            <li key={index} className="flex items-start gap-2 text-body text-ink-secondary">
              <span aria-hidden="true" className="mt-[7px] size-1.5 shrink-0 rounded-full border border-ink-muted" />
              {item}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Meta({ term, children }: { term: string; children: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="inline text-ink-muted">{term}: </dt>
      <dd className="inline text-ink-secondary">{children}</dd>
    </div>
  );
}

function ErrorBox({
  failure,
  waiting,
  retryAt,
  onRetry,
}: {
  failure: InterpretationFailure;
  waiting: boolean;
  retryAt: number | null;
  onRetry: () => void;
}) {
  const until = retryAt !== null ? formatUtcDateTime(new Date(retryAt).toISOString()) : null;
  const daily = failure.code === DAILY_LIMIT_CODE;
  return (
    <div role="alert" className="mt-4 max-w-3xl rounded-xs border border-line bg-elevated px-4 py-3">
      <p className="flex items-start gap-2 text-body text-ink">
        <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-negative" />
        {failure.message}
      </p>
      <p className="mt-1 pl-6 font-mono text-micro text-ink-muted">
        {failure.code}
        {failure.requestId ? ` · request ${failure.requestId}` : ""}
      </p>
      {failure.retryable && (failure.retryAfter !== null || until !== null) ? (
        <p className="mt-1 pl-6 text-label text-ink-secondary">
          {failure.retryAfter !== null ? `The server asks to wait ${formatRetryAfter(failure.retryAfter)}. ` : ""}
          {daily ? "The daily AI request limit resets at 00:00 UTC. " : ""}
          {until !== null ? (waiting ? `Retry possible after ${until}.` : `Retry possible since ${until}.`) : null}
        </p>
      ) : null}
      {failure.issues.length > 0 ? (
        <div className="mt-2 pl-6">
          <p className="text-label text-ink-muted">Why it was not accepted (automated checks):</p>
          <ul className="mt-1 space-y-0.5 text-label text-ink-secondary">
            {failure.issues.map((issue, index) => (
              <li key={index}>· {issue}</li>
            ))}
          </ul>
        </div>
      ) : null}
      <div className="mt-3 pl-6">
        {failure.retryable ? (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <Button icon="retry" onClick={onRetry} disabled={waiting}>
              {waiting ? "Try again later" : "Try again"}
            </Button>
            <p className="text-label text-ink-muted">A new attempt may use one of today&apos;s AI requests.</p>
          </div>
        ) : (
          <p className="text-label text-ink-muted">Trying again would not change this outcome, so no retry is offered.</p>
        )}
      </div>
    </div>
  );
}

/** The interpretation display alone, for an interpretation already checked with checkInterpretation. */
export { Answer as InterpretationAnswer };
