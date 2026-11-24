"use client";

import { useCallback, useEffect, useId, useRef, useState, type DragEvent, type ReactNode } from "react";
import {
  INTERVALS,
  LOOKBACK,
  SUPPORTED_INTERVALS,
  SYMBOL_EXAMPLES,
  type Exchange,
  type Interval,
  type ScreenshotUpload,
  type UnifiedReport,
  type WorkflowRun,
} from "@/lib/contracts";
import {
  ApiError,
  cancelWorkflowRun,
  confirmWorkflowRun,
  createWorkflowRun,
  getWorkflowReport,
  getWorkflowRun,
  uploadScreenshot,
} from "@/lib/api/client";
import { defaultSleep, isTransientError } from "@/lib/job-run";
import {
  chartExchange,
  confirmErrors,
  draftFromCandidate,
  isTerminalRun,
  isUnifiedReport,
  isWorkflowRun,
  needsAcknowledgement,
  newRunKey,
  RUN_POLL,
  RUN_STATUS_TEXT,
  RUN_STEPS,
  runBackoffMs,
  runPollDelay,
  stepStates,
  toConfirmRequest,
  waitsForRobot,
  type ConfirmDraft,
  type ConfirmErrors,
} from "@/lib/workflow-run";
import { isWorkflowRunId } from "@/lib/validation";
import { formatEnum, formatExchange, formatUtcDateTime } from "@/lib/format";
import type { ExchangeMismatch } from "@/lib/screenshot-provenance";
import {
  chartShowsUnsupportedMarketType,
  isRestrictedExchange,
  MARKET_RESTRICTION_NOTICE,
  SELECTABLE_EXCHANGES,
} from "@/lib/market-restriction";
import { cn } from "@/lib/cn";
import { UnifiedRunReport } from "@/components/analysis/unified-report";
import { Button } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { describedBy, Field, Select, TextInput } from "./form-controls";
import { ACCEPT_ATTRIBUTE, checkFile, formatBytes } from "./screenshot-intake";

/*
 * The primary screenshot flow: upload -> create a workflow run -> the UiPath
 * robot reads the chart -> the user confirms the market here -> the robot
 * submits and follows the analysis job -> the unified report.
 *
 * The browser only uses the website's endpoints (through this dashboard's
 * server, which adds the service token): upload, create, read, confirm, cancel,
 * report. It never calls vision extraction and never creates an analysis job.
 * The run id is kept in the address (?run=…), so a reload returns to it.
 */

const RUN_PARAM = "run";

type Problem = {
  code: string;
  message: string;
  requestId: string | null;
  retryable: boolean;
  issues: { location: string; message: string }[];
};

const MESSAGES: Record<string, string> = {
  frontend_not_configured: "The dashboard is not configured to reach the Analysin API. Ask an operator to set it up.",
  backend_unreachable: "The Analysin API could not be reached. Check that it is running, then try again.",
  backend_timeout: "The Analysin API did not answer in time. Trying again is safe.",
  network_error: "The dashboard server could not be reached. Trying again is safe.",
  unauthorized: "The dashboard's service token was rejected by the API. Ask an operator to check it.",
  workflow_storage_unavailable:
    "Workflow runs are not enabled on the API yet (its storage directory is missing). Ask an operator (MA-11).",
  screenshot_not_found: "The uploaded screenshot is no longer stored. Upload it again.",
  workflow_run_not_found: "This workflow run does not exist on the API this dashboard is connected to.",
  invalid_workflow_run_id: "The run id in the address is not valid.",
  idempotency_conflict: "This request key was already used for another screenshot. Start again.",
  workflow_run_already_confirmed: "This run was already confirmed. Showing its current state.",
  invalid_workflow_transition: "The run moved on before this action arrived. Showing its current state.",
  workflow_report_not_ready: "The report is not stored yet.",
  invalid_response: "The API returned an answer this page does not recognise.",
};

function problemOf(error: unknown): Problem {
  if (!(error instanceof ApiError)) {
    return { code: "unexpected_error", message: "Something went wrong.", requestId: null, retryable: true, issues: [] };
  }
  const issues = (error.details ?? []).flatMap((entry) =>
    typeof entry.location === "string" && typeof entry.message === "string"
      ? [{ location: entry.location.replace(/^body\./, ""), message: entry.message }]
      : [],
  );
  return {
    code: error.code,
    message: MESSAGES[error.code] ?? error.message,
    requestId: error.requestId,
    retryable: isTransientError(error),
    issues,
  };
}

const invalidAnswer = (requestId: string | null): Problem => ({
  code: "invalid_response",
  message: MESSAGES.invalid_response,
  requestId,
  retryable: true,
  issues: [],
});

function rememberRun(runId: string | null) {
  try {
    const url = new URL(window.location.href);
    if (runId) url.searchParams.set(RUN_PARAM, runId);
    else url.searchParams.delete(RUN_PARAM);
    window.history.replaceState(window.history.state, "", url);
  } catch {
    // The address is a convenience only.
  }
}

/* ------------------------------------------------------------------------- */
/* State                                                                      */
/* ------------------------------------------------------------------------- */

type Intake = {
  file: File | null;
  previewUrl: string | null;
  upload: ScreenshotUpload | null;
  /** Idempotency-Key of this intake's create request; reused by every retry. */
  runKey: string;
};

type Follow =
  | { phase: "idle" }
  | { phase: "uploading" }
  | { phase: "creating" }
  | { phase: "start_error"; stage: "upload" | "create"; problem: Problem }
  | { phase: "loading" }
  | { phase: "following"; connection: { message: string; retryInMs: number } | null }
  | { phase: "waiting_for_user" }
  | { phase: "paused"; reason: "timeout" | "stopped" }
  | { phase: "follow_error"; problem: Problem }
  | { phase: "ended" };

type ReportState =
  | { phase: "none" }
  | { phase: "loading" }
  | { phase: "ready"; report: UnifiedReport }
  | { phase: "error"; problem: Problem };

type Action = { kind: "confirm" | "cancel"; sending: boolean; problem: Problem | null };

const EMPTY_INTAKE: Intake = { file: null, previewUrl: null, upload: null, runKey: "" };

export function WorkflowRunFlow() {
  const [intake, setIntake] = useState<Intake>(EMPTY_INTAKE);
  const [fileError, setFileError] = useState<string | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [run, setRun] = useState<WorkflowRun | null>(null);
  const [follow, setFollow] = useState<Follow>({ phase: "idle" });
  const [report, setReport] = useState<ReportState>({ phase: "none" });
  const [action, setAction] = useState<Action | null>(null);
  const [cancelArmed, setCancelArmed] = useState(false);
  const [pendingSince, setPendingSince] = useState<number | null>(null);
  const [robotSlow, setRobotSlow] = useState(false);
  /** Browser-only: an exchange difference the user acknowledged when confirming. */
  const [sourceNote, setSourceNote] = useState<{ runId: string; note: ExchangeMismatch } | null>(null);
  const loop = useRef<AbortController | null>(null);
  const previewUrl = useRef<string | null>(null);

  const stopLoop = useCallback(() => {
    loop.current?.abort();
    loop.current = null;
  }, []);

  useEffect(
    () => () => {
      loop.current?.abort();
      if (previewUrl.current) URL.revokeObjectURL(previewUrl.current);
    },
    [],
  );

  const loadReport = useCallback(async (id: string, signal?: AbortSignal) => {
    setReport({ phase: "loading" });
    try {
      const { data, requestId } = await getWorkflowReport(id, { signal });
      if (signal?.aborted) return;
      setReport(isUnifiedReport(data, id) ? { phase: "ready", report: data } : { phase: "error", problem: invalidAnswer(requestId) });
    } catch (error) {
      if (signal?.aborted) return;
      setReport({ phase: "error", problem: problemOf(error) });
    }
  }, []);

  /** Show a run and decide what follows: keep polling, wait for the user, or stop. */
  const apply = useCallback(
    (next: WorkflowRun, signal?: AbortSignal) => {
      setRun(next);
      setPendingSince((since) => (next.status === "PENDING" ? (since ?? Date.now()) : null));
      if (next.status !== "PENDING") setRobotSlow(false);
      if (next.status === "AWAITING_CONFIRMATION") {
        setFollow({ phase: "waiting_for_user" });
        return false;
      }
      if (isTerminalRun(next.status)) {
        setFollow({ phase: "ended" });
        setCancelArmed(false);
        if (next.status === "COMPLETED") void loadReport(next.run_id, signal);
        return false;
      }
      return true;
    },
    [loadReport],
  );

  /** Poll the run until the user is needed, it ends, the budget runs out, or polling is stopped. */
  const watch = useCallback(
    (id: string) => {
      stopLoop();
      const controller = new AbortController();
      loop.current = controller;
      const { signal } = controller;
      setFollow({ phase: "following", connection: null });
      void (async () => {
        const started = Date.now();
        let failures = 0;
        while (!signal.aborted) {
          try {
            const { data, requestId } = await getWorkflowRun(id, { signal });
            if (signal.aborted) return;
            if (!isWorkflowRun(data) || data.run_id !== id) {
              setFollow({ phase: "follow_error", problem: invalidAnswer(requestId) });
              return;
            }
            failures = 0;
            if (!apply(data, signal)) return;
            setFollow({ phase: "following", connection: null });
          } catch (error) {
            if (signal.aborted) return;
            const problem = problemOf(error);
            failures += 1;
            if (!problem.retryable || failures >= RUN_POLL.maxFailures) {
              setFollow({ phase: "follow_error", problem });
              return;
            }
            const retryInMs = runBackoffMs(failures, error instanceof ApiError ? error.retryAfter : null);
            setFollow({ phase: "following", connection: { message: problem.message, retryInMs } });
            await defaultSleep(retryInMs, signal);
            continue;
          }
          const elapsed = Date.now() - started;
          if (elapsed >= RUN_POLL.budgetMs) {
            setFollow({ phase: "paused", reason: "timeout" });
            return;
          }
          await defaultSleep(runPollDelay(elapsed), signal);
        }
      })().finally(() => {
        if (loop.current === controller) loop.current = null;
      });
    },
    [apply, stopLoop],
  );

  // A run waiting for a robot for a while: say so (polling continues).
  useEffect(() => {
    if (pendingSince === null) return;
    const timer = setTimeout(() => setRobotSlow(true), Math.max(0, pendingSince + RUN_POLL.robotWaitWarnMs - Date.now()));
    return () => clearTimeout(timer);
  }, [pendingSince]);

  // Return to the run named in the address after a reload.
  useEffect(() => {
    const id = new URL(window.location.href).searchParams.get(RUN_PARAM);
    if (!id || !isWorkflowRunId(id)) return;
    const timer = setTimeout(() => {
      setRunId(id);
      setFollow({ phase: "loading" });
      watch(id);
    }, 0);
    return () => clearTimeout(timer);
  }, [watch]);

  /* ---- intake -------------------------------------------------------------- */

  const starting = follow.phase === "uploading" || follow.phase === "creating";
  const active = run !== null && !isTerminalRun(run.status);
  const locked = starting || active || (runId !== null && run === null && follow.phase !== "follow_error");

  async function chooseFile(file: File | undefined) {
    if (!file || locked) return;
    const problem = await checkFile(file);
    if (problem) {
      setFileError(problem);
      return;
    }
    if (previewUrl.current) URL.revokeObjectURL(previewUrl.current);
    const url = URL.createObjectURL(file);
    previewUrl.current = url;
    setFileError(null);
    resetRun();
    setIntake({ file, previewUrl: url, upload: null, runKey: newRunKey() });
  }

  function resetRun() {
    stopLoop();
    rememberRun(null);
    setRunId(null);
    setRun(null);
    setReport({ phase: "none" });
    setAction(null);
    setCancelArmed(false);
    setPendingSince(null);
    setRobotSlow(false);
    setFollow({ phase: "idle" });
  }

  function startOver() {
    if (locked) return;
    if (previewUrl.current) URL.revokeObjectURL(previewUrl.current);
    previewUrl.current = null;
    resetRun();
    setIntake(EMPTY_INTAKE);
  }

  /** Upload (once) and create the run with this intake's key: a retry never creates a second run. */
  async function start() {
    if (!intake.file || starting || runId !== null) return;
    let upload = intake.upload;
    if (!upload) {
      setFollow({ phase: "uploading" });
      try {
        upload = (await uploadScreenshot(intake.file)).data;
      } catch (error) {
        setFollow({ phase: "start_error", stage: "upload", problem: problemOf(error) });
        return;
      }
      const stored = upload;
      setIntake((current) => ({ ...current, upload: stored }));
    }
    setFollow({ phase: "creating" });
    try {
      const { data, requestId } = await createWorkflowRun(upload.screenshot_id, intake.runKey);
      if (!isWorkflowRun(data) || data.screenshot_id !== upload.screenshot_id) {
        setFollow({ phase: "start_error", stage: "create", problem: invalidAnswer(requestId) });
        return;
      }
      setRunId(data.run_id);
      rememberRun(data.run_id);
      if (apply(data)) watch(data.run_id);
    } catch (error) {
      setFollow({ phase: "start_error", stage: "create", problem: problemOf(error) });
    }
  }

  /* ---- website actions -------------------------------------------------------- */

  async function confirm(draft: ConfirmDraft, note: ExchangeMismatch | null) {
    if (!run || run.status !== "AWAITING_CONFIRMATION" || action?.sending) return;
    const body = toConfirmRequest(draft, formatExchange);
    if (!body) return;
    setAction({ kind: "confirm", sending: true, problem: null });
    try {
      const { data, requestId } = await confirmWorkflowRun(run.run_id, body);
      if (!isWorkflowRun(data)) {
        setAction({ kind: "confirm", sending: false, problem: invalidAnswer(requestId) });
        return;
      }
      setAction(null);
      setSourceNote(note ? { runId: run.run_id, note } : null);
      if (apply(data)) watch(data.run_id);
    } catch (error) {
      const problem = problemOf(error);
      setAction({ kind: "confirm", sending: false, problem });
      // Already confirmed (e.g. an earlier answer was lost) or the run moved on: show its real state.
      if (problem.code === "workflow_run_already_confirmed" || problem.code === "invalid_workflow_transition") {
        watch(run.run_id);
      }
    }
  }

  async function cancel() {
    if (!run || isTerminalRun(run.status) || action?.sending) return;
    if (!cancelArmed) {
      setCancelArmed(true);
      return;
    }
    setAction({ kind: "cancel", sending: true, problem: null });
    try {
      const { data, requestId } = await cancelWorkflowRun(run.run_id);
      if (!isWorkflowRun(data)) {
        setAction({ kind: "cancel", sending: false, problem: invalidAnswer(requestId) });
        return;
      }
      stopLoop();
      setAction(null);
      apply(data);
    } catch (error) {
      const problem = problemOf(error);
      setAction({ kind: "cancel", sending: false, problem });
      setCancelArmed(false);
      if (problem.code === "invalid_workflow_transition") watch(run.run_id);
    }
  }

  function stopWatching() {
    stopLoop();
    setFollow({ phase: "paused", reason: "stopped" });
  }

  /* ---- render ----------------------------------------------------------------- */

  const id = useId();
  const showIntake = runId === null || intake.file !== null;

  return (
    <div className="space-y-8">
      {showIntake ? (
        <IntakePanel
          id={id}
          intake={intake}
          follow={follow}
          locked={locked}
          created={runId !== null}
          fileError={fileError}
          onChoose={chooseFile}
          onFileError={setFileError}
          onStart={start}
          onStartOver={startOver}
        />
      ) : null}

      {runId !== null ? (
        <RunPanel
          id={id}
          runId={runId}
          run={run}
          follow={follow}
          action={action}
          cancelArmed={cancelArmed}
          robotSlow={robotSlow}
          onConfirm={confirm}
          onCancel={cancel}
          onDisarmCancel={() => setCancelArmed(false)}
          onWatch={() => watch(runId)}
          onStopWatching={stopWatching}
          onStartOver={startOver}
        />
      ) : null}

      {report.phase === "loading" ? (
        <p role="status" className="flex items-center gap-2 text-body text-ink-secondary">
          <Icon name="progress" className="size-4 shrink-0 animate-spin text-ink-muted" />
          Loading the unified report…
        </p>
      ) : null}
      {report.phase === "error" && runId ? (
        <ProblemBox problem={report.problem} title="The report could not be loaded.">
          <Button icon="retry" onClick={() => void loadReport(runId)}>
            Load the report again
          </Button>
        </ProblemBox>
      ) : null}
      {report.phase === "ready" ? (
        <UnifiedRunReport report={report.report} sourceNote={sourceNote?.runId === runId ? sourceNote.note : null} />
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------------------- */
/* Intake                                                                     */
/* ------------------------------------------------------------------------- */

function IntakePanel({
  id,
  intake,
  follow,
  locked,
  created,
  fileError,
  onChoose,
  onFileError,
  onStart,
  onStartOver,
}: {
  id: string;
  intake: Intake;
  follow: Follow;
  locked: boolean;
  created: boolean;
  fileError: string | null;
  onChoose: (file: File | undefined) => void;
  onFileError: (message: string) => void;
  onStart: () => void;
  onStartOver: () => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const busy = follow.phase === "uploading" || follow.phase === "creating";

  const dropHandlers = {
    onDragOver: (event: DragEvent) => {
      event.preventDefault();
      if (!locked) setDragging(true);
    },
    onDragLeave: () => setDragging(false),
    onDrop: (event: DragEvent) => {
      event.preventDefault();
      setDragging(false);
      if (locked) return;
      if (event.dataTransfer.files.length !== 1) {
        onFileError("Drop one screenshot at a time.");
        return;
      }
      onChoose(event.dataTransfer.files[0]);
    },
  };

  const input = (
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
        event.target.value = "";
        onChoose(file);
      }}
    />
  );
  const errorLine = fileError ? (
    <p role="alert" className="mt-2 flex items-start gap-1.5 text-label text-negative">
      <Icon name="alert" className="mt-px size-3.5 shrink-0" />
      {fileError}
    </p>
  ) : null;

  if (!intake.file || !intake.previewUrl) {
    return (
      <div>
        {input}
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
            <p className="text-label text-ink-muted">
              PNG or JPEG, up to 16 MB. The UiPath robot reads it; you confirm the market before anything is analysed.
            </p>
          </div>
          <Button icon="upload" onClick={() => inputRef.current?.click()} disabled={locked}>
            Choose screenshot
          </Button>
        </div>
        {errorLine}
      </div>
    );
  }

  return (
    <div>
      {input}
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
            <img src={intake.previewUrl} alt="Preview of the chosen chart screenshot" className="max-h-full max-w-full object-contain" />
          </div>
          <figcaption className="mt-2 min-w-0 text-label text-ink-muted">
            <span className="block truncate text-ink-secondary" title={intake.file.name}>
              {intake.file.name}
            </span>
            {formatBytes(intake.file.size)}
            {intake.upload ? ` · ${intake.upload.width} × ${intake.upload.height} px` : null}
          </figcaption>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button onClick={() => inputRef.current?.click()} disabled={locked}>
              Replace
            </Button>
            <Button variant="quiet" icon="close" onClick={onStartOver} disabled={locked}>
              Remove
            </Button>
          </div>
          {locked && created ? (
            <p className="mt-2 text-label text-ink-muted">Cancel the run, or wait for it to end, to use another screenshot.</p>
          ) : null}
        </figure>

        <div className="min-w-0 space-y-3">
          {intake.upload ? (
            <p className="flex items-center gap-2 text-label text-ink-secondary">
              <Icon name="checkCircle" className="size-3.5 shrink-0 text-positive" />
              {intake.upload.created ? "Uploaded and stored." : "Already stored: this exact image is reused."}{" "}
              <span className="font-mono text-micro text-ink-muted" title={intake.upload.screenshot_id}>
                {intake.upload.screenshot_id.slice(0, 12)}…
              </span>
            </p>
          ) : (
            <p className="flex items-center gap-2 text-label text-ink-secondary">
              <Icon name="info" className="size-3.5 shrink-0 text-ink-muted" />
              Selected, not uploaded yet.
            </p>
          )}
          {!created ? (
            <div className="space-y-2">
              <p className="text-body text-ink-secondary">
                Starting stores the image and creates a workflow run. The UiPath robot picks it up, asks for a chart
                read-out and waits for you to confirm the market. This page never submits an analysis job itself.
              </p>
              <Button variant="primary" icon={busy ? "progress" : "arrowRight"} onClick={onStart} disabled={busy} aria-busy={busy}>
                {follow.phase === "uploading"
                  ? "Uploading…"
                  : follow.phase === "creating"
                    ? "Creating the workflow run…"
                    : "Upload and start workflow run"}
              </Button>
            </div>
          ) : null}
          {follow.phase === "start_error" ? (
            <ProblemBox
              problem={follow.problem}
              title={follow.stage === "upload" ? "Upload failed." : "The workflow run could not be created."}
            >
              {follow.problem.retryable ? (
                <Button icon="retry" onClick={onStart}>
                  Try again
                </Button>
              ) : null}
              {follow.stage === "create" && follow.problem.retryable ? (
                <p className="text-label text-ink-muted">Uses the same request key, so at most one run is created.</p>
              ) : null}
            </ProblemBox>
          ) : null}
        </div>
      </div>
      {errorLine}
    </div>
  );
}

/* ------------------------------------------------------------------------- */
/* Run                                                                        */
/* ------------------------------------------------------------------------- */

function RunPanel({
  id,
  runId,
  run,
  follow,
  action,
  cancelArmed,
  robotSlow,
  onConfirm,
  onCancel,
  onDisarmCancel,
  onWatch,
  onStopWatching,
  onStartOver,
}: {
  id: string;
  runId: string;
  run: WorkflowRun | null;
  follow: Follow;
  action: Action | null;
  cancelArmed: boolean;
  robotSlow: boolean;
  onConfirm: (draft: ConfirmDraft, note: ExchangeMismatch | null) => void;
  onCancel: () => void;
  onDisarmCancel: () => void;
  onWatch: () => void;
  onStopWatching: () => void;
  onStartOver: () => void;
}) {
  const terminal = run !== null && isTerminalRun(run.status);
  const sending = action?.sending ?? false;
  return (
    <section aria-labelledby={`${id}-run-heading`} className="rounded-sm border border-line bg-surface">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-line-subtle px-5 py-3 sm:px-6">
        <h2 id={`${id}-run-heading`} className="text-body font-semibold text-ink">
          Workflow run
        </h2>
        <span className="font-mono text-label text-ink-muted" title={runId}>
          {runId}
        </span>
        {run ? <Provenance kind="live">{formatEnum(run.status)}</Provenance> : null}
        {run && !terminal ? (
          <span className="ml-auto flex items-center gap-2">
            {cancelArmed ? (
              <>
                <span className="text-label text-ink-secondary">Cancel this run?</span>
                <Button icon="ban" onClick={onCancel} disabled={sending} aria-busy={sending && action?.kind === "cancel"}>
                  {sending && action?.kind === "cancel" ? "Cancelling…" : "Yes, cancel"}
                </Button>
                <Button variant="quiet" onClick={onDisarmCancel} disabled={sending}>
                  Keep it
                </Button>
              </>
            ) : (
              <Button variant="quiet" icon="ban" onClick={onCancel} disabled={sending}>
                Cancel run
              </Button>
            )}
          </span>
        ) : null}
        {terminal ? (
          <span className="ml-auto">
            <Button variant="quiet" icon="retry" onClick={onStartOver}>
              New screenshot
            </Button>
          </span>
        ) : null}
      </header>

      <div className="grid gap-x-8 gap-y-6 px-5 py-5 sm:px-6 lg:grid-cols-[16rem_minmax(0,1fr)]">
        <ol className="space-y-2" aria-label="Workflow progress">
          {RUN_STEPS.map((step, i) => {
            const state = run ? stepStates(run)[i] : "pending";
            return (
              <li key={step.id} className="flex items-start gap-2 text-label">
                <StepGlyph state={state} />
                <span className={cn(state === "pending" ? "text-ink-muted" : "text-ink", state === "current" && "font-medium")}>
                  {step.label}
                  <span className="block text-micro text-ink-muted">
                    {step.actor === "robot" ? "UiPath robot" : step.actor === "you" ? "You, on this page" : "Analysin API"}
                  </span>
                </span>
              </li>
            );
          })}
        </ol>

        <div className="min-w-0 space-y-4" aria-live="polite">
          {run === null ? (
            follow.phase === "follow_error" ? null : (
              <p className="flex items-center gap-2 text-body text-ink-secondary">
                <Icon name="progress" className="size-4 shrink-0 animate-spin text-ink-muted" />
                Reading the workflow run…
              </p>
            )
          ) : (
            <RunStatus run={run} follow={follow} robotSlow={robotSlow} onStopWatching={onStopWatching} />
          )}

          {run?.status === "AWAITING_CONFIRMATION" ? (
            <ConfirmForm key={`${run.run_id}:${run.revision}`} id={id} run={run} action={action} onConfirm={onConfirm} />
          ) : null}

          {action?.kind === "cancel" && action.problem ? (
            <ProblemBox problem={action.problem} title="The run could not be cancelled." />
          ) : null}

          {follow.phase === "paused" ? (
            <div className="space-y-2">
              <p className="flex items-start gap-2 text-body text-ink">
                <Icon name="clock" className="mt-0.5 size-4 shrink-0 text-warning" />
                {follow.reason === "timeout"
                  ? "This page stopped checking after 30 minutes. The run keeps going on the server."
                  : "Stopped checking. The run keeps going on the server."}
              </p>
              <div className="pl-6">
                <Button icon="retry" onClick={onWatch}>
                  Check again
                </Button>
              </div>
            </div>
          ) : null}

          {follow.phase === "follow_error" ? (
            <ProblemBox problem={follow.problem} title="The workflow run could not be read.">
              {follow.problem.code !== "workflow_run_not_found" && follow.problem.code !== "invalid_workflow_run_id" ? (
                <Button icon="retry" onClick={onWatch}>
                  Check again
                </Button>
              ) : (
                <Button icon="retry" onClick={onStartOver}>
                  Start with a new screenshot
                </Button>
              )}
            </ProblemBox>
          ) : null}
        </div>
      </div>
    </section>
  );
}

function StepGlyph({ state }: { state: "done" | "current" | "pending" | "stopped" }) {
  if (state === "done") return <Icon name="checkCircle" className="mt-px size-3.5 shrink-0 text-positive" />;
  if (state === "current") return <Icon name="progress" className="mt-px size-3.5 shrink-0 text-accent" />;
  if (state === "stopped") return <Icon name="xCircle" className="mt-px size-3.5 shrink-0 text-negative" />;
  return <span aria-hidden="true" className="mt-1 ml-0.5 size-2.5 shrink-0 rounded-full border border-line-strong" />;
}

function RunStatus({
  run,
  follow,
  robotSlow,
  onStopWatching,
}: {
  run: WorkflowRun;
  follow: Follow;
  robotSlow: boolean;
  onStopWatching: () => void;
}) {
  const following = follow.phase === "following";
  const failed = run.status === "FAILED";
  const cancelled = run.status === "CANCELLED";
  return (
    <div className="space-y-2">
      <p className={cn("flex items-start gap-2 text-body text-ink", (failed || cancelled) && "font-medium")} role={failed ? "alert" : undefined}>
        {following && waitsForRobot(run.status) ? (
          <Icon name="progress" className="mt-0.5 size-4 shrink-0 animate-spin text-ink-muted" />
        ) : failed ? (
          <Icon name="xCircle" className="mt-0.5 size-4 shrink-0 text-negative" />
        ) : cancelled ? (
          <Icon name="ban" className="mt-0.5 size-4 shrink-0 text-ink-muted" />
        ) : run.status === "COMPLETED" ? (
          <Icon name="checkCircle" className="mt-0.5 size-4 shrink-0 text-positive" />
        ) : (
          <Icon name="info" className="mt-0.5 size-4 shrink-0 text-accent" />
        )}
        {RUN_STATUS_TEXT[run.status]}
      </p>

      {run.status === "PENDING" && robotSlow ? (
        <p className="pl-6 text-label text-warning">
          No UiPath robot has picked up this run yet. It needs WorkflowRun.xaml running (claim-next, or started with this
          run id). The market cannot be confirmed before the robot has read the chart; you can cancel the run.
        </p>
      ) : null}
      {failed ? (
        <p className="pl-6 text-label text-ink-secondary">
          {run.error_code ? <span className="font-mono text-ink">{run.error_code}</span> : null}
          {run.error_message ? `${run.error_code ? ": " : ""}${run.error_message}` : null}
          {!run.error_code && !run.error_message ? "No reason was recorded." : null}
        </p>
      ) : null}
      {cancelled && run.analysis_job_id ? (
        <p className="pl-6 text-label text-ink-secondary">
          The analysis job the robot had already submitted was not cancelled; it may still finish on the server. No
          report is produced for this run.
        </p>
      ) : null}
      {follow.phase === "following" && follow.connection ? (
        <p className="pl-6 text-label text-warning">
          Could not read the run ({follow.connection.message}). Trying again in {Math.ceil(follow.connection.retryInMs / 1000)} s.
        </p>
      ) : null}

      <dl className="grid gap-x-6 gap-y-1 pl-6 text-label sm:grid-cols-2">
        <Detail term="Screenshot">
          <span className="font-mono" title={run.screenshot_id}>
            {run.screenshot_id.slice(0, 12)}…
          </span>
        </Detail>
        <Detail term="Robot">{run.robot_id ? <span className="font-mono">{run.robot_id}</span> : "not claimed yet"}</Detail>
        <Detail term="Created">{formatUtcDateTime(run.created_at)}</Detail>
        <Detail term="Updated">{formatUtcDateTime(run.updated_at)}</Detail>
        {run.confirmed_metadata ? (
          <Detail term="Confirmed market">
            <span className="font-mono">
              {formatExchange(run.confirmed_metadata.exchange)} {run.confirmed_metadata.symbol} · {run.confirmed_metadata.interval} ·{" "}
              {run.confirmed_metadata.lookback} candles
            </span>
          </Detail>
        ) : null}
        {run.analysis_job_id ? (
          <Detail term="Analysis job">
            <span className="font-mono" title={run.analysis_job_id}>
              {run.analysis_job_id}
            </span>{" "}
            <span className="text-ink-muted">({formatEnum(run.analysis_status)}, submitted by the robot)</span>
          </Detail>
        ) : null}
      </dl>

      {following && waitsForRobot(run.status) ? (
        <div className="pl-6">
          <Button variant="quiet" onClick={onStopWatching}>
            Stop checking
          </Button>
        </div>
      ) : null}
    </div>
  );
}

/* ------------------------------------------------------------------------- */
/* Confirmation                                                               */
/* ------------------------------------------------------------------------- */

const percent = (confidence: number | undefined) =>
  confidence === undefined ? null : `${Math.round(confidence * 100)}% confidence`;

/** Words for the robot's extraction failure code (manual entry follows). */
function failureText(code: string | null): string {
  switch (code) {
    case "vision_provider_unavailable":
      return "Chart reading is not enabled on the server.";
    case "vision_request_limit_reached":
      return "Today's chart-reading limit is used up.";
    case "vision_rate_limited":
    case "vision_quota_exhausted":
      return "The chart-reading provider is limiting requests.";
    case "vision_timeout":
    case "vision_request_failed":
      return "The chart-reading request did not complete.";
    case "vision_upstream_unavailable":
    case "vision_unavailable":
      return "The chart-reading provider could not be reached.";
    default:
      return "Chart reading returned no usable values.";
  }
}

function ConfirmForm({
  id,
  run,
  action,
  onConfirm,
}: {
  id: string;
  run: WorkflowRun;
  action: Action | null;
  onConfirm: (draft: ConfirmDraft, note: ExchangeMismatch | null) => void;
}) {
  const extraction = run.extraction;
  const candidate = extraction?.status === "SUCCEEDED" ? extraction.candidate : null;
  const proposed = draftFromCandidate(candidate);
  const [draft, setDraft] = useState<ConfirmDraft>(proposed);
  const [attempted, setAttempted] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const chart = chartExchange(candidate);
  const ackNeeded = needsAcknowledgement(chart, draft.exchange, candidate);
  const futuresChart = chartShowsUnsupportedMarketType(candidate?.issues);
  /** What the chart showed, as recorded for the report note (never replaced by the selection). */
  const chartLabel = chart?.supported
    ? `${formatExchange(chart.supported)}${futuresChart ? " (a Futures, perpetual or margin market)" : ""}`
    : futuresChart && !chart
      ? "a Futures, perpetual or margin market"
      : "an exchange that is not supported";
  const errors: ConfirmErrors = confirmErrors(draft, formatExchange);
  const sending = action?.kind === "confirm" && action.sending;
  const problem = action?.kind === "confirm" ? action.problem : null;
  const show = (field: keyof ConfirmErrors) =>
    attempted || (field === "symbol" && draft.symbol !== "") || field === "lookback" ? errors[field] : undefined;

  function update(patch: Partial<ConfirmDraft>) {
    if (patch.exchange !== undefined && patch.exchange !== draft.exchange) setAcknowledged(false);
    setDraft((current) => ({ ...current, ...patch }));
  }

  function origin(field: "exchange" | "symbol" | "interval", key: "exchange" | "symbol" | "timeframe"): string {
    if (!candidate) return "Entered by you.";
    const read = proposed[field];
    if (read === "" && field === "exchange" && chart && isRestrictedExchange(chart.supported)) {
      return `The chart shows ${formatExchange(chart.supported)}, which is temporarily unavailable. Choose Binance to analyse Binance Spot data.`;
    }
    if (read === "") return field === "exchange" && chart?.supported === null
      ? "The chart shows an exchange that is not supported. Choose Binance to analyse Binance Spot data."
      : "Not read from the chart; enter it.";
    if (draft[field] === read) {
      const level = percent(candidate.confidence[key]);
      return `Read from the chart${level ? ` · ${level}` : ""}. Check it.`;
    }
    return `Changed by you (the chart read “${read}”).`;
  }

  function submit() {
    if (sending) return;
    setAttempted(true);
    if (Object.keys(errors).length > 0 || (ackNeeded && !acknowledged)) return;
    const note: ExchangeMismatch | null =
      ackNeeded && draft.exchange
        ? { detectedExchange: chartLabel, dataExchange: draft.exchange }
        : null;
    onConfirm(draft, note);
  }

  return (
    <div className="space-y-4 border-t border-line-subtle pt-4">
      {candidate ? (
        <div className="space-y-1.5">
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-body text-ink">
            <span className="font-medium">Read from the chart by the robot, not confirmed</span>
            {extraction?.provider ? (
              <span className="text-label text-ink-muted">
                {extraction.provider}
                {extraction.model ? ` · ${extraction.model}` : null}
              </span>
            ) : null}
          </p>
          {candidate.issues.length > 0 ? (
            <ul className="space-y-0.5 text-label text-ink-muted">
              {candidate.issues.slice(0, 6).map((issue) => (
                <li key={issue}>· {/^[a-z_]+$/.test(issue) ? formatEnum(issue) : issue}</li>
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
            {extraction?.status === "FAILED" ? (
              <>
                {failureText(extraction.failure_code)}{" "}
                {extraction.failure_code ? <span className="font-mono">({extraction.failure_code})</span> : null}{" "}
              </>
            ) : null}
            Nothing was read from the image. Enter the exchange, symbol and timeframe shown on your screenshot.
          </p>
        </div>
      )}

      <p role="note" className="flex items-start gap-2 rounded-xs border border-line bg-elevated px-4 py-3 text-label text-ink-secondary">
        <Icon name="alert" className="mt-px size-3.5 shrink-0 text-warning" />
        {MARKET_RESTRICTION_NOTICE}
      </p>

      <fieldset disabled={sending} className="min-w-0">
        <legend className="sr-only">Confirm the market</legend>
        <div className="grid gap-x-6 gap-y-5 md:grid-cols-2">
          <Field id={`${id}-exchange`} label="Exchange" hint={origin("exchange", "exchange")} error={show("exchange")}>
            <Select
              id={`${id}-exchange`}
              value={draft.exchange}
              onChange={(event) => update({ exchange: event.target.value as Exchange | "" })}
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
                {futuresChart ? "The chart shows a Futures, perpetual or margin market; only Spot is analysed." : "Only spot markets are analysed."}
              </span>
            </p>
          </div>
          <Field
            id={`${id}-symbol`}
            label="Symbol"
            hint={draft.exchange ? `${origin("symbol", "symbol")} Format: ${SYMBOL_EXAMPLES[draft.exchange]}.` : origin("symbol", "symbol")}
            error={show("symbol")}
          >
            <TextInput
              id={`${id}-symbol`}
              value={draft.symbol}
              onChange={(event) => update({ symbol: event.target.value.toUpperCase().trim() })}
              placeholder={draft.exchange ? SYMBOL_EXAMPLES[draft.exchange] : "BTCUSDT"}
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
              value={draft.interval}
              onChange={(event) => update({ interval: event.target.value as Interval | "" })}
              aria-invalid={show("interval") ? true : undefined}
              aria-describedby={describedBy(`${id}-interval`, show("interval"), true)}
              className="font-mono"
            >
              <option value="">Choose…</option>
              {INTERVALS.map((interval) => (
                <option
                  key={interval}
                  value={interval}
                  disabled={draft.exchange !== "" && !SUPPORTED_INTERVALS[draft.exchange].includes(interval)}
                >
                  {interval}
                </option>
              ))}
            </Select>
          </Field>
          <Field
            id={`${id}-lookback`}
            label="Candles to analyse"
            hint={`${LOOKBACK.min}–${LOOKBACK.max}. The latest closed candles are analysed.`}
            error={show("lookback")}
          >
            <TextInput
              id={`${id}-lookback`}
              inputMode="numeric"
              value={draft.lookback}
              onChange={(event) => update({ lookback: event.target.value.trim() })}
              aria-invalid={show("lookback") ? true : undefined}
              aria-describedby={describedBy(`${id}-lookback`, show("lookback"), true)}
              className="font-mono tabular"
            />
          </Field>
        </div>
      </fieldset>

      {ackNeeded && draft.exchange ? (
        <label htmlFor={`${id}-ack`} className="flex items-start gap-2.5 rounded-xs border border-line bg-elevated px-4 py-3">
          <input
            id={`${id}-ack`}
            type="checkbox"
            checked={acknowledged}
            disabled={sending}
            onChange={(event) => setAcknowledged(event.target.checked)}
            className="mt-0.5 size-4 shrink-0 accent-[var(--color-accent)]"
          />
          <span className="text-body text-ink">
            The analysis will use {formatExchange(draft.exchange)} Spot market data, not the market the chart shows
            ({chartLabel}). Prices and candles may differ from your screenshot.
            <span className="block text-label text-ink-muted">
              Tick to continue. The screenshot itself is never used as market data.
            </span>
          </span>
        </label>
      ) : null}

      {problem ? (
        <ProblemBox problem={problem} title="The confirmation was not accepted.">
          {problem.retryable ? <p className="text-label text-ink-muted">Confirming again is safe: a run is confirmed once.</p> : null}
        </ProblemBox>
      ) : null}

      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-line-subtle pt-3">
        <Button
          variant="primary"
          icon={sending ? "progress" : "check"}
          onClick={submit}
          disabled={sending || (ackNeeded && !acknowledged)}
          aria-busy={sending}
        >
          {sending ? "Confirming…" : "Confirm market"}
        </Button>
        <p className="text-label text-ink-muted">
          {ackNeeded && !acknowledged
            ? "Acknowledge the market difference above to confirm."
            : "Confirming once hands the market to the UiPath robot, which submits the analysis job. It cannot be changed afterwards."}
        </p>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------- */
/* Shared                                                                     */
/* ------------------------------------------------------------------------- */

function ProblemBox({ problem, title, children }: { problem: Problem; title: string; children?: ReactNode }) {
  return (
    <div role="alert" className="rounded-xs border border-line bg-elevated px-4 py-3">
      <p className="flex items-start gap-2 text-body text-ink">
        <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-negative" />
        <span>
          {title} {problem.issues.length > 0 ? null : problem.message}
        </span>
      </p>
      {problem.issues.length > 0 ? (
        <ul className="mt-1 space-y-0.5 pl-6 text-label text-ink-secondary">
          {problem.issues.map((issue) => (
            <li key={`${issue.location}:${issue.message}`}>
              <span className="font-mono text-ink">{issue.location}</span>: {issue.message}
            </li>
          ))}
        </ul>
      ) : null}
      {problem.requestId ? <p className="mt-1 pl-6 font-mono text-micro text-ink-muted">request {problem.requestId}</p> : null}
      {children ? <div className="mt-3 flex flex-wrap items-center gap-2 pl-6">{children}</div> : null}
    </div>
  );
}

function Detail({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="inline text-ink-muted">{term}: </dt>
      <dd className="inline text-ink-secondary">{children}</dd>
    </div>
  );
}
