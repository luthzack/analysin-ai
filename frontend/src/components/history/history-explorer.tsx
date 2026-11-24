"use client";

import { Fragment, useId, useMemo, useState, type ReactNode } from "react";
import { MarketCell } from "@/components/jobs/job-cells";
import { TrendLabel } from "@/components/analysis/snapshot-readout";
import { controlClasses, Select } from "@/components/new-analysis/form-controls";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon } from "@/components/ui/icons";
import { JobStatusLabel } from "@/components/ui/job-status";
import { cn } from "@/lib/cn";
import { API_PATHS, EXCHANGES, INTERVALS, JOB_STATUSES, type JobStatus } from "@/lib/contracts";
import { formatDuration, formatExchange, formatShortDateTime, formatUtcDateTime, shortId } from "@/lib/format";
import { queueSeconds, runSeconds, type JobRecord } from "@/lib/job-records";
import { ERROR_CODE_DESCRIPTIONS, JOB_STATUS_META, RETRYABLE_CODES } from "@/lib/job-status";

type Filters = { query: string; status: JobStatus | "ALL"; exchange: string; interval: string };
const NO_FILTERS: Filters = { query: "", status: "ALL", exchange: "ALL", interval: "ALL" };

const th = "py-2 pr-4 text-left text-label font-medium whitespace-nowrap text-ink-muted";
const td = "py-2.5 pr-4 align-top";

/** Filterable job history with an expandable lifecycle, request and result per job. */
export function HistoryExplorer({ jobs }: { jobs: readonly JobRecord[] }) {
  const [filters, setFilters] = useState<Filters>(NO_FILTERS);
  const [expanded, setExpanded] = useState<string | null>(null);
  const id = useId();

  const intervals = useMemo(
    () => INTERVALS.filter((interval) => jobs.some((job) => job.request.interval === interval)),
    [jobs],
  );
  const matchesExceptStatus = (job: JobRecord) =>
    (!filters.query || job.request.symbol.includes(filters.query.toUpperCase().replace(/[^A-Z0-9-]/g, ""))) &&
    (filters.exchange === "ALL" || job.request.exchange === filters.exchange) &&
    (filters.interval === "ALL" || job.request.interval === filters.interval);
  const base = jobs.filter(matchesExceptStatus);
  const visible = base.filter((job) => filters.status === "ALL" || job.status.status === filters.status);
  const filtered = JSON.stringify(filters) !== JSON.stringify(NO_FILTERS);

  const update = (patch: Partial<Filters>) => setFilters((current) => ({ ...current, ...patch }));

  return (
    <div>
      <div role="search" aria-label="Filter jobs" className="flex flex-wrap items-end gap-x-4 gap-y-3 border-b border-line pb-4">
        <div className="w-full sm:w-56">
          <label htmlFor={`${id}-query`} className="block text-label font-medium text-ink-secondary">
            Symbol
          </label>
          <div className="relative mt-1.5">
            <Icon name="search" className="pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2 text-ink-muted" />
            <input
              id={`${id}-query`}
              type="search"
              value={filters.query}
              onChange={(event) => update({ query: event.target.value })}
              placeholder="e.g. BTC"
              autoComplete="off"
              spellCheck={false}
              className={cn(controlClasses, "pl-8 font-mono uppercase placeholder:normal-case")}
            />
          </div>
        </div>
        <div className="w-[calc(50%-0.5rem)] sm:w-36">
          <label htmlFor={`${id}-exchange`} className="block text-label font-medium text-ink-secondary">
            Exchange
          </label>
          <div className="mt-1.5">
            <Select id={`${id}-exchange`} value={filters.exchange} onChange={(event) => update({ exchange: event.target.value })}>
              <option value="ALL">All exchanges</option>
              {EXCHANGES.map((exchange) => (
                <option key={exchange} value={exchange}>
                  {formatExchange(exchange)}
                </option>
              ))}
            </Select>
          </div>
        </div>
        <div className="w-[calc(50%-0.5rem)] sm:w-32">
          <label htmlFor={`${id}-interval`} className="block text-label font-medium text-ink-secondary">
            Interval
          </label>
          <div className="mt-1.5">
            <Select id={`${id}-interval`} value={filters.interval} onChange={(event) => update({ interval: event.target.value })}>
              <option value="ALL">All</option>
              {intervals.map((interval) => (
                <option key={interval} value={interval}>
                  {interval}
                </option>
              ))}
            </Select>
          </div>
        </div>

        <fieldset className="min-w-0">
          <legend className="text-label font-medium text-ink-secondary">Status</legend>
          <div className="mt-1.5 flex flex-wrap gap-1">
            {(["ALL", ...JOB_STATUSES] as const).map((status) => {
              const count = status === "ALL" ? base.length : base.filter((job) => job.status.status === status).length;
              const checked = filters.status === status;
              return (
                <label key={status} className="relative">
                  <input
                    type="radio"
                    name={`${id}-status`}
                    checked={checked}
                    onChange={() => update({ status })}
                    className="peer sr-only"
                  />
                  <span
                    className={cn(
                      "flex h-9 cursor-pointer items-center gap-1.5 rounded-xs border px-2.5 text-body",
                      "peer-focus-visible:outline-2 peer-focus-visible:outline-accent",
                      checked
                        ? "border-line-strong bg-raised text-ink"
                        : "border-transparent text-ink-secondary hover:text-ink",
                    )}
                  >
                    {status === "ALL" ? "All" : JOB_STATUS_META[status].label}
                    <span className="font-mono text-label tabular text-ink-muted">{count}</span>
                  </span>
                </label>
              );
            })}
          </div>
        </fieldset>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-3 py-3">
        <p aria-live="polite" className="text-label text-ink-secondary">
          Showing <span className="font-mono tabular text-ink">{visible.length}</span> of{" "}
          <span className="font-mono tabular text-ink">{jobs.length}</span> jobs, newest first
        </p>
        {filtered ? (
          <Button variant="quiet" onClick={() => setFilters(NO_FILTERS)} className="h-7">
            Clear filters
          </Button>
        ) : null}
      </div>

      {visible.length === 0 ? (
        <EmptyState
          icon="search"
          title="No jobs match these filters"
          actions={
            <Button onClick={() => setFilters(NO_FILTERS)} icon="close">
              Clear filters
            </Button>
          }
        >
          Try another symbol or status, or clear the filters to see every job.
        </EmptyState>
      ) : (
        <div className="relative -mx-4 overflow-x-auto px-4 sm:mx-0 sm:px-0">
          <table className="w-full min-w-[840px] border-collapse">
            <caption className="sr-only">Analysis jobs (sample records). Expand a row for its lifecycle, request and result.</caption>
            <thead>
              <tr className="border-y border-line">
                <th scope="col" className={`${th} w-28 pl-1`}>Job</th>
                <th scope="col" className={th}>Market</th>
                <th scope="col" className={th}>Type</th>
                <th scope="col" className={th}>Interval</th>
                <th scope="col" className={th}>Status</th>
                <th scope="col" className={th}>Created (UTC)</th>
                <th scope="col" className={th}>Result</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((job) => {
                const jobId = job.status.job_id;
                const open = expanded === jobId;
                const detailId = `${id}-${shortId(jobId)}`;
                return (
                  <Fragment key={jobId}>
                    <tr className={cn("border-b border-line-subtle", open && "border-transparent bg-surface")}>
                      <td className={cn(td, "pl-1")}>
                        <button
                          type="button"
                          aria-expanded={open}
                          aria-controls={detailId}
                          onClick={() => setExpanded(open ? null : jobId)}
                          className="group -ml-1 inline-flex items-center gap-1.5 rounded-xs px-1 py-0.5 font-mono text-body text-ink-secondary hover:text-ink focus-visible:outline-2 focus-visible:outline-accent"
                        >
                          <Icon
                            name="chevronRight"
                            className={cn("size-3.5 text-ink-muted transition-transform", open && "rotate-90")}
                          />
                          {shortId(jobId)}
                          <span className="sr-only">, {open ? "hide" : "show"} details</span>
                        </button>
                      </td>
                      <td className={td}>
                        <MarketCell job={job} />
                      </td>
                      <td className={`${td} text-body text-ink-secondary`}>Spot</td>
                      <td className={`${td} font-mono text-body text-ink-secondary`}>{job.request.interval}</td>
                      <td className={td}>
                        <JobStatusLabel status={job.status.status} />
                      </td>
                      <td className={`${td} text-body whitespace-nowrap text-ink-secondary tabular`}>
                        {formatShortDateTime(job.status.created_at)}
                      </td>
                      <td className={td}>
                        <ResultAvailability job={job} />
                      </td>
                    </tr>
                    <tr id={detailId} hidden={!open} className="border-b border-line-subtle bg-surface">
                      <td colSpan={7} className="px-4 pt-1 pb-5 sm:pl-9">
                        {open ? <JobDetail job={job} /> : null}
                      </td>
                    </tr>
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function ResultAvailability({ job }: { job: JobRecord }) {
  const { status, result } = job;
  if (result) {
    return (
      <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-body">
        <span className="inline-flex items-center gap-1.5 text-ink">
          <Icon name="check" className="size-3.5 text-positive" strokeWidth={2} />
          Available
        </span>
        {result.warnings.length ? (
          <span className="inline-flex items-center gap-1 text-label text-ink-secondary">
            <Icon name="alert" className="size-3.5 text-warning" />
            {result.warnings.length}
          </span>
        ) : null}
      </span>
    );
  }
  if (status.status === "QUEUED" || status.status === "RUNNING") {
    return (
      <span className="inline-flex items-center gap-1.5 text-body text-ink-secondary">
        <Icon name="clock" className="size-3.5 text-ink-muted" />
        Pending
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1.5 text-body text-ink-muted">
      <Icon name="minus" className="size-3.5" />
      Not produced
    </span>
  );
}

function JobDetail({ job }: { job: JobRecord }) {
  const { request, status, result } = job;
  const queued = queueSeconds(job);
  const ran = runSeconds(job);
  const retrying = status.error_code && (status.status === "QUEUED" || status.status === "RUNNING");

  return (
    <div className="grid gap-x-10 gap-y-6 pt-3 lg:grid-cols-3">
      <DetailGroup title="Lifecycle">
        <Detail term="Created">{formatUtcDateTime(status.created_at)}</Detail>
        <Detail term="First claimed">{status.started_at ? formatUtcDateTime(status.started_at) : "Not yet"}</Detail>
        <Detail term="Completed">{status.completed_at ? formatUtcDateTime(status.completed_at) : "Not yet"}</Detail>
        <Detail term="Queue wait">{queued === null ? "—" : formatDuration(queued)}</Detail>
        <Detail term="Run time">{ran === null ? "—" : formatDuration(ran)}</Detail>
        {status.error_code ? (
          <Detail term={retrying ? "Previous attempt" : "Error"}>
            <span className="font-mono text-ink">{status.error_code}</span>
            <span className="mt-0.5 block text-label text-ink-secondary">
              {ERROR_CODE_DESCRIPTIONS[status.error_code] ?? "Unrecognised error code."}
              {retrying
                ? " The job is waiting for its next attempt."
                : RETRYABLE_CODES.has(status.error_code)
                  ? " Retries were exhausted."
                  : " Not retryable."}
            </span>
          </Detail>
        ) : null}
      </DetailGroup>

      <DetailGroup title="Request">
        <Detail term="Market">
          <span className="font-mono">{request.symbol}</span> · {formatExchange(request.exchange)} · {request.market_type}
        </Detail>
        <Detail term="Interval">
          <span className="font-mono">{request.interval}</span>
        </Detail>
        <Detail term="Candles">
          <span className="font-mono tabular">{request.lookback}</span>
        </Detail>
        <Detail term="Analysis time">
          {request.until ? `Point in time, ${formatUtcDateTime(request.until)}` : "Latest candles"}
        </Detail>
        <Detail term="Open candle">{request.include_open ? "Included" : "Excluded"}</Detail>
      </DetailGroup>

      <DetailGroup title="Result">
        {result ? (
          <>
            <Detail term="Trend">
              <TrendLabel trend={result.trend} />
            </Detail>
            <Detail term="Candles">
              <span className="font-mono tabular">{result.candleCount}</span>
            </Detail>
            <Detail term="Data as of">{formatUtcDateTime(result.asOf)}</Detail>
            <Detail term="Warnings">
              {result.warnings.length === 0 ? (
                "None"
              ) : (
                <ul className="space-y-1">
                  {result.warnings.map((warning) => (
                    <li key={warning} className="flex items-start gap-1.5 text-label text-ink-secondary">
                      <Icon name="alert" className="mt-px size-3.5 shrink-0 text-warning" />
                      {warning}
                    </li>
                  ))}
                </ul>
              )}
            </Detail>
          </>
        ) : (
          <p className="text-body text-ink-secondary">
            {status.status === "QUEUED" || status.status === "RUNNING"
              ? "The result endpoint answers 409 until the job has finished."
              : `${JOB_STATUS_META[status.status].description}`}
          </p>
        )}
      </DetailGroup>

      <p className="font-mono text-micro text-ink-muted lg:col-span-3">
        job_id {status.job_id} · {API_PATHS.status.replace("{job_id}", shortId(status.job_id) + "…")}
      </p>
    </div>
  );
}

function DetailGroup({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <h3 className="mb-2 text-label font-semibold text-ink">{title}</h3>
      <dl className="space-y-1.5">{children}</dl>
    </div>
  );
}

function Detail({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[7.5rem_1fr] gap-3 text-body">
      <dt className="text-ink-muted">{term}</dt>
      <dd className="min-w-0 text-ink">{children}</dd>
    </div>
  );
}
