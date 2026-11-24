"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { AnalysisJobRequest, AnalysisJobResult, AnalysisJobStatus } from "@/lib/contracts";
import { ApiError, getAnalysisJob, getAnalysisJobResult, submitAnalysisJob } from "@/lib/api/client";
import {
  monitorJob,
  isTransientError,
  submissionFor,
  SubmissionTracker,
  type MonitorProblem,
  type Submission,
} from "@/lib/job-run";
import { ERROR_CODE_DESCRIPTIONS, JOB_STATUS_META, RETRYABLE_CODES } from "@/lib/job-status";
import { isJobId } from "@/lib/validation";
import { formatUtcDateTime } from "@/lib/format";
import { mismatchSentence, type ExchangeMismatch } from "@/lib/screenshot-provenance";
import { AnalysisReport } from "@/components/analysis/analysis-report";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { JobStatusLabel } from "@/components/ui/job-status";

/*
 * One analysis run on the New Analysis page: submit the request once
 * (idempotently), follow the job until it ends, then show its report.
 * The job id is kept in the address (?job=…), so a reload returns to it.
 */

type SubmitProblem = MonitorProblem & {
  retryable: boolean;
  issues: { location: string; message: string }[];
};

export type Run =
  | { phase: "idle" }
  | { phase: "submitting"; submission: Submission }
  | { phase: "submit_error"; submission: Submission; problem: SubmitProblem }
  | {
      phase: "monitoring";
      jobId: string;
      replayed: boolean;
      status: AnalysisJobStatus | null;
      connection: { message: string; failures: number; retryInMs: number } | null;
    }
  | { phase: "paused"; jobId: string; status: AnalysisJobStatus | null; reason: "timeout" | "stopped" }
  | { phase: "monitor_error"; jobId: string; status: AnalysisJobStatus | null; problem: MonitorProblem }
  | { phase: "ended"; jobId: string; status: AnalysisJobStatus }
  | { phase: "succeeded"; jobId: string; job: AnalysisJobResult };

const JOB_PARAM = "job";

/** A run's screenshot provenance: bound to its submission, then to the job it created. Browser state only. */
export type SourceNote = { key: string; jobId: string | null; note: ExchangeMismatch };

/** The note that belongs to this run, or null (a different run, or a job restored after a reload). */
export function noteForRun(run: Run, source: SourceNote | null): ExchangeMismatch | null {
  if (!source) return null;
  if ("submission" in run) return run.submission.key === source.key ? source.note : null;
  if ("jobId" in run) return source.jobId !== null && run.jobId === source.jobId ? source.note : null;
  return null;
}

function rememberJob(jobId: string | null) {
  try {
    const url = new URL(window.location.href);
    if (jobId) url.searchParams.set(JOB_PARAM, jobId);
    else url.searchParams.delete(JOB_PARAM);
    window.history.replaceState(window.history.state, "", url);
  } catch {
    // The address is a convenience only.
  }
}

function submitProblem(error: unknown): SubmitProblem {
  if (!(error instanceof ApiError)) {
    return { code: "unexpected_error", message: "Something went wrong.", requestId: null, retryable: true, issues: [] };
  }
  const issues = (error.details ?? []).flatMap((entry) =>
    typeof entry.location === "string" && typeof entry.message === "string"
      ? [{ location: entry.location.replace(/^body\./, ""), message: entry.message }]
      : [],
  );
  const messages: Record<string, string> = {
    screenshot_not_found: "The attached screenshot is no longer stored. Remove it and upload it again.",
    idempotency_conflict: "This submission key was already used for a different request. Submit again.",
    frontend_not_configured: "The dashboard is not configured to reach the Analysin API.",
    backend_unreachable: "The Analysin API could not be reached. The job may not exist yet; try again.",
    backend_timeout: "The Analysin API did not answer in time. Trying again is safe: it cannot create a second job.",
    network_error: "The dashboard server could not be reached. Trying again is safe: it cannot create a second job.",
  };
  return {
    code: error.code,
    message: messages[error.code] ?? error.message,
    requestId: error.requestId,
    retryable: isTransientError(error),
    issues,
  };
}

export function useAnalysisRun() {
  const [run, setRun] = useState<Run>({ phase: "idle" });
  /** One submission in flight; the last unaccepted one is retried with the same Idempotency-Key. */
  const [tracker] = useState(() => new SubmissionTracker());
  const [source, setSource] = useState<SourceNote | null>(null);
  /** The one active polling loop. */
  const loop = useRef<AbortController | null>(null);

  const stopLoop = useCallback(() => {
    loop.current?.abort();
    loop.current = null;
  }, []);

  useEffect(() => stopLoop, [stopLoop]);

  const watch = useCallback(
    (jobId: string, replayed = false) => {
      stopLoop();
      const controller = new AbortController();
      loop.current = controller;
      setRun({ phase: "monitoring", jobId, replayed, status: null, connection: null });
      void monitorJob(
        jobId,
        { getStatus: getAnalysisJob, getResult: getAnalysisJobResult },
        (event) => {
          if (controller.signal.aborted) return;
          switch (event.type) {
            case "status":
              setRun((current) =>
                current.phase === "monitoring" && current.jobId === jobId
                  ? { ...current, status: event.status, connection: null }
                  : current,
              );
              break;
            case "connection":
              setRun((current) =>
                current.phase === "monitoring" && current.jobId === jobId
                  ? {
                      ...current,
                      connection: {
                        message: event.problem.message,
                        failures: event.failures,
                        retryInMs: event.retryInMs,
                      },
                    }
                  : current,
              );
              break;
            case "result":
              setRun({ phase: "succeeded", jobId, job: event.result });
              break;
            case "ended":
              setRun({ phase: "ended", jobId, status: event.status });
              break;
            case "error":
              setRun({ phase: "monitor_error", jobId, status: event.status, problem: event.problem });
              break;
            case "timeout":
              setRun({ phase: "paused", jobId, status: event.status, reason: "timeout" });
              break;
          }
        },
        controller.signal,
      ).finally(() => {
        if (loop.current === controller) loop.current = null;
      });
    },
    [stopLoop],
  );

  // Return to the job named in the address after a reload.
  useEffect(() => {
    const jobId = new URL(window.location.href).searchParams.get(JOB_PARAM);
    if (!jobId || !isJobId(jobId)) return;
    const timer = setTimeout(() => watch(jobId.toLowerCase()), 0);
    return () => clearTimeout(timer);
  }, [watch]);

  const send = useCallback(
    async (submission: Submission) => {
      if (tracker.busy) return;
      stopLoop();
      setRun({ phase: "submitting", submission });
      const outcome = await tracker.send(submission, (s) => submitAnalysisJob(s.request, s.key));
      if (outcome === null) return;
      if (outcome.ok) {
        const jobId = outcome.value.data.job_id;
        setSource((current) => (current && current.key === submission.key ? { ...current, jobId } : current));
        rememberJob(jobId);
        watch(outcome.value.data.job_id, outcome.value.replayed);
      } else {
        setRun({ phase: "submit_error", submission, problem: submitProblem(outcome.error) });
      }
    },
    [stopLoop, tracker, watch],
  );

  /**
   * Submit a request: a retry of the unfinished submission when unchanged, else a new one.
   * `note` (browser only, never sent) records an acknowledged exchange difference for display.
   */
  const submit = useCallback(
    async (request: AnalysisJobRequest, note: ExchangeMismatch | null = null) => {
      if (tracker.busy) return;
      const submission = submissionFor(request, tracker.unfinished);
      setSource(note ? { key: submission.key, jobId: null, note } : null);
      await send(submission);
    },
    [send, tracker],
  );

  /** Send the failed submission again, unchanged and with the same key. */
  const retrySubmit = useCallback(() => {
    if (tracker.unfinished) void send(tracker.unfinished);
  }, [send, tracker]);

  const stopWatching = useCallback(() => {
    stopLoop();
    setRun((current) =>
      current.phase === "monitoring"
        ? { phase: "paused", jobId: current.jobId, status: current.status, reason: "stopped" }
        : current,
    );
  }, [stopLoop]);

  const busy = run.phase === "submitting" || run.phase === "monitoring";
  const sourceNote = noteForRun(run, source);
  return { run, busy, submit, retrySubmit, watch, stopWatching, sourceNote };
}

type PanelProps = {
  run: Run;
  /** An acknowledged difference between the chart's exchange and the analysed one. */
  sourceNote?: ExchangeMismatch | null;
  onRetrySubmit: () => void;
  onWatch: (jobId: string) => void;
  onStopWatching: () => void;
};

/** Status of the current run and, once it has succeeded, its report. */
export function AnalysisRunPanel({ run, sourceNote = null, onRetrySubmit, onWatch, onStopWatching }: PanelProps) {
  if (run.phase === "idle") return null;
  if (run.phase === "succeeded") {
    return (
      <div className="space-y-3">
        <p role="status" className="flex items-center gap-2 text-body text-ink">
          <Icon name="checkCircle" className="size-4 shrink-0 text-positive" />
          Analysis finished. The report below is the job&apos;s stored result.
        </p>
        <AnalysisReport job={run.job} sourceNote={sourceNote} />
      </div>
    );
  }

  return (
    <div className="rounded-sm border border-line bg-surface px-5 py-4 sm:px-6" aria-live="polite">
      {sourceNote ? <p className="mb-2 text-label text-ink-secondary">{mismatchSentence(sourceNote)}</p> : null}
      {run.phase === "submitting" ? (
        <p className="flex items-center gap-2 text-body text-ink">
          <Icon name="progress" className="size-4 shrink-0 animate-spin text-ink-muted" />
          Submitting the analysis request…
        </p>
      ) : null}

      {run.phase === "submit_error" ? (
        <div role="alert" className="space-y-2">
          <p className="flex items-start gap-2 text-body text-ink">
            <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-negative" />
            {run.problem.issues.length > 0 ? "The API rejected the request." : run.problem.message}
          </p>
          {run.problem.issues.length > 0 ? (
            <ul className="space-y-0.5 pl-6 text-label text-ink-secondary">
              {run.problem.issues.map((issue) => (
                <li key={`${issue.location}:${issue.message}`}>
                  <span className="font-mono text-ink">{issue.location}</span>: {issue.message}
                </li>
              ))}
            </ul>
          ) : null}
          <RequestId id={run.problem.requestId} />
          {run.problem.retryable ? (
            <div className="pl-6">
              <Button icon="retry" onClick={onRetrySubmit}>
                Try again
              </Button>
              <p className="mt-1.5 text-label text-ink-muted">
                Sends the same request with the same Idempotency-Key, so at most one job is created.
              </p>
            </div>
          ) : (
            <p className="pl-6 text-label text-ink-muted">Correct the request above, then submit again.</p>
          )}
        </div>
      ) : null}

      {run.phase === "monitoring" ? <Monitoring run={run} onStopWatching={onStopWatching} /> : null}

      {run.phase === "paused" ? (
        <div className="space-y-2">
          <JobLine jobId={run.jobId} status={run.status} />
          <p className="flex items-start gap-2 text-body text-ink">
            <Icon name="clock" className="mt-0.5 size-4 shrink-0 text-warning" />
            {run.reason === "timeout"
              ? "The job has not finished after 10 minutes, so this page stopped checking. It keeps running on the server."
              : "Stopped checking. The job keeps running on the server."}
          </p>
          <div className="pl-6">
            <Button icon="retry" onClick={() => onWatch(run.jobId)}>
              Check again
            </Button>
          </div>
        </div>
      ) : null}

      {run.phase === "monitor_error" ? (
        <div role="alert" className="space-y-2">
          <JobLine jobId={run.jobId} status={run.status} />
          <p className="flex items-start gap-2 text-body text-ink">
            <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-negative" />
            {run.problem.code === "job_not_found"
              ? "This job does not exist on the API this dashboard is connected to."
              : run.problem.message}
          </p>
          <RequestId id={run.problem.requestId} />
          {run.problem.code !== "job_not_found" && run.problem.code !== "invalid_job_id" ? (
            <div className="pl-6">
              <Button icon="retry" onClick={() => onWatch(run.jobId)}>
                Check again
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}

      {run.phase === "ended" ? <Ended status={run.status} /> : null}
    </div>
  );
}

function Monitoring({
  run,
  onStopWatching,
}: {
  run: Extract<Run, { phase: "monitoring" }>;
  onStopWatching: () => void;
}) {
  const { status, connection } = run;
  const retrying = status?.error_code ? status.error_code : null;
  return (
    <div className="space-y-2">
      <JobLine jobId={run.jobId} status={status} />
      {run.replayed ? (
        <p className="text-label text-ink-secondary">
          This exact request was already accepted; following the existing job instead of creating another.
        </p>
      ) : null}
      <p className="flex items-start gap-2 text-body text-ink">
        <Icon name="progress" className="mt-0.5 size-4 shrink-0 animate-spin text-ink-muted" />
        <span>
          {status ? JOB_STATUS_META[status.status].description : "Reading the job status…"}
          {status?.started_at ? (
            <span className="text-ink-muted"> Started {formatUtcDateTime(status.started_at)}.</span>
          ) : null}
        </span>
      </p>
      {retrying ? (
        <p className="pl-6 text-label text-warning">
          The previous attempt failed ({retrying}
          {ERROR_CODE_DESCRIPTIONS[retrying] ? `: ${ERROR_CODE_DESCRIPTIONS[retrying]}` : ""}). The worker retries
          it after a delay.
        </p>
      ) : null}
      {connection ? (
        <p className="pl-6 text-label text-warning">
          Could not read the status ({connection.message}). Trying again in {Math.ceil(connection.retryInMs / 1000)} s.
        </p>
      ) : null}
      <div className="pl-6">
        <Button variant="quiet" onClick={onStopWatching}>
          Stop checking
        </Button>
      </div>
    </div>
  );
}

function Ended({ status }: { status: AnalysisJobStatus }) {
  const code = status.error_code;
  return (
    <div role="alert" className="space-y-2">
      <JobLine jobId={status.job_id} status={status} />
      <p className="flex items-start gap-2 text-body text-ink">
        <Icon name="xCircle" className="mt-0.5 size-4 shrink-0 text-negative" />
        {status.status === "CANCELLED"
          ? "The job was cancelled before it finished. No report was produced."
          : "The analysis failed. No report was produced."}
      </p>
      {code ? (
        <p className="pl-6 text-label text-ink-secondary">
          <span className="font-mono text-ink">{code}</span>
          {ERROR_CODE_DESCRIPTIONS[code] ? `: ${ERROR_CODE_DESCRIPTIONS[code]}` : null}
          {RETRYABLE_CODES.has(code) ? " The worker's retries were used up." : null}
        </p>
      ) : null}
      <p className="pl-6 text-label text-ink-muted">Adjust the request if needed and submit again.</p>
    </div>
  );
}

function JobLine({ jobId, status }: { jobId: string; status: AnalysisJobStatus | null }) {
  return (
    <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-label text-ink-muted">
      <span>
        Job <span className="font-mono text-ink-secondary">{jobId}</span>
      </span>
      {status ? <JobStatusLabel status={status.status} /> : null}
      {status ? <span>Created {formatUtcDateTime(status.created_at)}</span> : null}
    </p>
  );
}

function RequestId({ id }: { id: string | null }) {
  return id ? <p className="pl-6 font-mono text-micro text-ink-muted">request {id}</p> : null;
}
