import { Accordion, Alert, Button, Checkbox, Group, List, Modal, NumberInput, Progress, SegmentedControl, Select, SimpleGrid, Stack, Table, Text,
  Tooltip } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useEffect, useState, type ReactNode } from "react";
import type { Api, LoadTestBody, LoadTestCapacity, LoadTestMode, LoadTestRequest, LoadTestRun, LoadTestRunner, LoadTests, LoadTestStep, Me } from "../api";
import { pct } from "../api";
import { compact, HBars, niceMax, ticks } from "../components/charts";
import { Kpi, Loading, PageTitle, Panel, Status, StatusBadge, type StatusKind } from "../components/common";
import { Icon } from "../components/icons";
import { useData } from "../hooks";
import { Person } from "../people";

// Load tests (admin only): traffic through this deployment's real path (every replica, auth, Redis, Postgres, routing,
// the ledger) to a built-in fake provider, so no provider is called and nothing is charged. The worker runs one at a time.

const STATUS_KIND: Record<string, StatusKind> = { queued: "clock", running: "clock", cancelling: "clock", done: "good", failed: "bad", cancelled: "off" };
const STATUS_LABEL: Record<string, string> = { cancelling: "stopping", cancelled: "stopped" };
const active = (r: LoadTestRun) => r.status === "queued" || r.status === "running" || r.status === "cancelling";
const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e));
const when = (iso: string | null | undefined) => (iso ? new Date(iso).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "–");
/** "42 s", "3 min 20 s". */
const secs = (s: number | null | undefined) => (s == null ? "–" : s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min${s % 60 >= 1 ? ` ${Math.round(s % 60)} s` : ""}`);
/** "38 ms", "2.4 s". */
const ms = (v: number | null | undefined) => (v == null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(v >= 10000 ? 0 : 1)} s` : `${Math.round(v)} ms`);
/** Requests a second: "212", "40.6", "3.1". */
const rate = (v: number | null | undefined) => (v == null ? "–" : v >= 100 ? Math.round(v).toLocaleString() : v.toFixed(1));
const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
const errorsOf = (s: LoadTestStep) => s.errors.rate_limited + s.errors.server + s.errors.timeout + s.errors.connection;
/** A step's errors as a share of its requests: "0.1%", "<0.1%". */
const errorShare = (s: LoadTestStep) => {
  const f = errorsOf(s) / Math.max(1, s.requests);
  return f > 0 && f < 0.001 ? "<0.1%" : pct(f);
};
/** Counts on an axis: whole numbers. */
const count = (v: number) => (Number.isInteger(v) ? v.toLocaleString() : v.toFixed(1));

const SLOWEST = "The slowest 1% (p99): 99 of every 100 requests took less than this.";
const TYPICAL = "The middle request (median, p50): half took less, half took more.";
const ADDED = "Time the gateway itself added to a request: authentication, routing, rate limits, compression and the ledger write, "
  + "but not the fake provider's own time.";

const MODES = [{ value: "ramp", label: "Find capacity" }, { value: "steady", label: "Hold a load" }];
const BODIES: { value: LoadTestBody; label: string; about: string }[] = [
  { value: "chat", label: "Chat", about: "a short chat turn, about 1,000 tokens in" },
  { value: "agent", label: "Agent", about: "a coding agent's turn with tool results, about 28,000 tokens in" },
  { value: "mixed", label: "Mixed", about: "8 chat turns for every 2 agent turns" },
];

/** The contract's defaults (DESIGN: POST /v1/admin/load-tests). A ramp gets more time than a steady hold: at 20 s a step,
 * 120 s reaches only 21 at once from 4. */
export const LOAD_TEST_DEFAULTS: Omit<LoadTestRequest, "team"> = {
  mode: "ramp", body: "chat", stream: true, apply_rate_limits: false,
  fake: { ttft_ms: 400, tokens_per_second: 80, output_tokens: 200 },
  start_concurrency: 4, max_concurrency: 256, step_seconds: 20, concurrency: 32, duration_seconds: 300,
  stop_at: { p99_added_ms: 250, error_rate: 0.01 },
};
const DURATION = { ramp: { min: 60, max: 900, initial: 300 }, steady: { min: 30, max: 900, initial: 120 } };

/** A ramp's steps: concurrency x1.5 a step (rounded up, at least +1) up to the most allowed, as many as fit in the time. */
export function rampSteps(r: Pick<LoadTestRequest, "start_concurrency" | "max_concurrency" | "step_seconds" | "duration_seconds">): number[] {
  const fit = Math.max(1, Math.floor(r.duration_seconds / Math.max(1, r.step_seconds)));
  const out: number[] = [];
  let c = Math.max(1, Math.min(r.start_concurrency, r.max_concurrency));
  while (out.length < fit) {
    out.push(c);
    if (c >= r.max_concurrency) break;
    c = Math.min(r.max_concurrency, Math.max(c + 1, Math.ceil(c * 1.5)));
  }
  return out;
}

const modeLabel = (r: LoadTestRequest) => (r.mode === "ramp" ? "Find capacity" : `Hold ${r.concurrency.toLocaleString()} at once`);
const bodyLabel = (b: LoadTestBody) => BODIES.find((x) => x.value === b)?.label.toLowerCase() ?? b;

/** What stopped the ramp, in a few words and in a sentence. */
function limited(c: LoadTestCapacity, r: LoadTestRequest): [string, string] {
  switch (c.limited_by) {
    case "latency": return ["Time added",
      `The next step pushed the time the gateway adds past ${ms(r.stop_at.p99_added_ms)} for the slowest 1% of requests.`];
    case "errors": return ["Errors", `The next step's errors passed ${pct(r.stop_at.error_rate)} of requests.`];
    case "rate_limits": return ["Rate limits", `The team's rate limits turned requests away before the deployment ran out of room.`];
    case "max_concurrency": return ["Test's ceiling",
      `Nothing broke up to ${r.max_concurrency.toLocaleString()} at once, the most this test allowed: the deployment can take at least this much.`];
    case "time": return ["Time limit", `The test ran out of time before anything broke: the deployment can take at least this much.`];
    default: return [c.limited_by, ""];
  }
}

function runnerStale(runner: LoadTestRunner) {
  return Date.now() - new Date(runner.seen_at).getTime() > 15 * 60e3;
}

function RunnerBadge({ runner }: { runner: LoadTestRunner | null | undefined }) {
  if (runner === undefined) return null;
  if (!runner) return <Status kind="warn" title="The worker runs load tests in the background (MERITORDER_LOAD_TESTS); none has checked in.">No worker yet</Status>;
  if (runnerStale(runner)) return <Status kind="warn" title={`Last checked in ${when(runner.seen_at)}, sending to ${runner.gateway}`}>Worker last seen {when(runner.seen_at)}</Status>;
  return <Status kind="good" title={`Checked in ${when(runner.seen_at)}; sends its traffic to ${runner.gateway}`}>Worker ready</Status>;
}

// ------------------------------------------------------------------ charts

type Line = { label: string; color: string; values: (number | null)[]; dash?: boolean };

/** Steps along the bottom (labelled by how many requests were in flight at once), a value up the side. */
function frame(n: number, max: number) {
  const W = 660, H = 236, L = 58, R = 14, T = 14, B = 38;
  const plotW = W - L - R, plotH = H - T - B;
  const step = n ? plotW / n : plotW;
  return { W, H, L, R, T, B, plotH, step, x: (i: number) => L + i * step + step / 2, y: (v: number) => T + plotH - (v / max) * plotH };
}

function Axes({ f, max, format, steps, every }: { f: ReturnType<typeof frame>; max: number; format: (v: number) => string; steps: LoadTestStep[]; every: number }) {
  return (
    <>
      {ticks(max).map((t) => (
        <g key={t}><line className={t ? "grid" : "axis"} x1={f.L} x2={f.W - f.R} y1={f.y(t * max)} y2={f.y(t * max)} />
          <text x={f.L - 8} y={f.y(t * max) + 3.5} textAnchor="end">{format(t * max)}</text></g>
      ))}
      {steps.map((s, i) => (i % every === 0 || i === steps.length - 1) && <text key={i} x={f.x(i)} y={f.H - 20} textAnchor="middle">{s.concurrency.toLocaleString()}</text>)}
      <text x={(f.L + f.W - f.R) / 2} y={f.H - 4} textAnchor="middle">requests at once</text>
    </>
  );
}

/** Lines across the steps, with an optional limit drawn dashed in the text color. */
function StepLines({ steps, lines, limit, format, label, tip }: { steps: LoadTestStep[]; lines: Line[]; limit?: { value: number; label: string };
  format: (v: number) => string; label: string; tip: (s: LoadTestStep) => string }) {
  const max = niceMax(Math.max(...lines.flatMap((l) => l.values.map((v) => v ?? 0)), (limit?.value ?? 0) * 1.15, 1));
  const f = frame(steps.length, max);
  const every = Math.ceil(steps.length / 10);
  return (
    <>
      <div className="legend" style={{ marginBottom: 8 }}>
        {lines.map((l) => <span key={l.label}><i style={{ background: l.color }} />{l.label}</span>)}
        {limit && <span><i style={{ background: "repeating-linear-gradient(90deg, var(--mantine-color-text) 0 3px, transparent 3px 5px)", height: 2, verticalAlign: 3 }} />{limit.label}</span>}
      </div>
      <div className="chart-scroll">
        <svg className="chart" viewBox={`0 0 ${f.W} ${f.H}`} role="img" aria-label={label}>
          <Axes f={f} max={max} format={format} steps={steps} every={every} />
          {limit && <line x1={f.L} x2={f.W - f.R} y1={f.y(limit.value)} y2={f.y(limit.value)} stroke="var(--mantine-color-text)" strokeDasharray="4 4" strokeWidth={1} />}
          {steps.map((s, i) => <rect key={i} className="hit" x={f.L + i * f.step} width={f.step} y={f.T} height={f.plotH} fill="transparent" data-tip={tip(s)} />)}
          {lines.map((l) => {
            const pts = l.values.map((v, i) => (v == null ? null : [f.x(i), f.y(v)] as const)).filter((p): p is readonly [number, number] => !!p);
            return (
              <g key={l.label} pointerEvents="none">
                <polyline points={pts.map((p) => p.join(",")).join(" ")} fill="none" stroke={l.color} strokeWidth={2} strokeLinejoin="round" />
                {pts.map(([x, y], i) => <circle key={i} cx={x} cy={y} r={3} fill={l.color} stroke="var(--mo-surface)" strokeWidth={1.5} />)}
              </g>
            );
          })}
        </svg>
      </div>
    </>
  );
}

type BarSeries = { key: string; label: string; color: string; value: (s: LoadTestStep) => number };

/** Bars per step, stacked when there's more than one series. `highlight`: the step drawn in the accent (capacity). */
function StepBars({ steps, series, format, label, tip, highlight, totals }: { steps: LoadTestStep[]; series: BarSeries[]; format: (v: number) => string;
  label: string; tip: (s: LoadTestStep) => string; highlight?: number; totals?: boolean }) {
  const max = niceMax(Math.max(...steps.map((s) => series.reduce((t, x) => t + x.value(s), 0)), 0) || 1);
  const f = frame(steps.length, max);
  const bw = Math.max(4, Math.min(40, f.step * 0.6));
  const every = Math.ceil(steps.length / 10);
  return (
    <>
      {totals && (
        <div className="legend" style={{ marginBottom: 8 }}>
          {series.map((s) => <span key={s.key}><i style={{ background: s.color }} />{s.label}<b>{steps.reduce((t, x) => t + s.value(x), 0).toLocaleString()}</b></span>)}
        </div>
      )}
      <div className="chart-scroll">
        <svg className="chart" viewBox={`0 0 ${f.W} ${f.H}`} role="img" aria-label={label}>
          <Axes f={f} max={max} format={format} steps={steps} every={every} />
          {steps.map((s, i) => {
            let acc = 0;
            return (
              <g key={i} data-tip={tip(s)}>
                <rect className="hit" x={f.L + i * f.step} width={f.step} y={f.T} height={f.plotH} fill="transparent" />
                {series.map((x) => {
                  const v = x.value(s);
                  if (!v) return null;
                  const y0 = f.y(acc), y1 = f.y(acc + v);
                  acc += v;
                  return <rect key={x.key} x={f.x(i) - bw / 2} width={bw} y={y1} height={Math.max(1, y0 - y1 - (acc > v ? 1.5 : 0))} rx={2}
                    fill={series.length === 1 && i === highlight ? "var(--mo-accent)" : x.color} />;
                })}
              </g>
            );
          })}
        </svg>
      </div>
    </>
  );
}

function stepTip(s: LoadTestStep, r: LoadTestRequest) {
  const errors = errorsOf(s);
  return [`${s.concurrency.toLocaleString()} at once for ${secs(s.seconds)}`,
    `${rate(s.rps)} requests a second (${s.requests.toLocaleString()} requests)`,
    `Time added: typical ${ms(s.added_ms.p50)}, slowest 1% ${ms(s.added_ms.p99)} (stop at ${ms(r.stop_at.p99_added_ms)})`,
    `Whole request: typical ${ms(s.latency_ms.p50)}, slowest 1% ${ms(s.latency_ms.p99)}`,
    ...(s.ttft_ms ? [`First token: typical ${ms(s.ttft_ms.p50)}, slowest 1% ${ms(s.ttft_ms.p99)}`] : []),
    errors ? `Errors ${errors.toLocaleString()} (${errorShare(s)}): ${Object.entries(s.errors).filter(([, n]) => n).map(([k, n]) => `${k.replace("_", " ")} ${n}`).join(", ")}`
      : "No errors"].join("\n");
}

const ERROR_SERIES: BarSeries[] = [
  { key: "rate_limited", label: "Rate limited", color: "var(--mo-s1)", value: (s) => s.errors.rate_limited },
  { key: "server", label: "Server errors", color: "var(--mo-s4)", value: (s) => s.errors.server },
  { key: "timeout", label: "Timed out", color: "var(--mo-s2)", value: (s) => s.errors.timeout },
  { key: "connection", label: "Couldn't connect", color: "var(--mo-s3)", value: (s) => s.errors.connection },
];

/** Requests each gateway replica answered across the whole test: whether the load balancer spreads the load. */
function Replicas({ steps }: { steps: LoadTestStep[] }) {
  const totals = new Map<string, number>();
  for (const s of steps) for (const [k, n] of Object.entries(s.replicas ?? {})) totals.set(k, (totals.get(k) ?? 0) + n);
  const items = [...totals].sort((a, b) => b[1] - a[1]);
  if (!items.length) return <Text size="sm" c="dimmed">No replica names recorded yet.</Text>;
  const sum = items.reduce((t, [, n]) => t + n, 0) || 1;
  // Pod names share a long prefix (the deployment's): show what tells them apart; the tooltip has the whole name.
  let common = items.length > 1 ? items[0][0] : "";
  for (const [k] of items) while (!k.startsWith(common)) common = common.slice(0, -1);
  const cut = common.length > 8 ? common.length : 0;
  const short = (k: string) => (cut ? `…${k.slice(cut)}` : k);
  const hi = items[0][1], lo = items[items.length - 1][1];
  const verdict = items.length === 1
    ? `One replica (${items[0][0]}) answered everything. To scale out, run more replicas (and check the load balancer sees them all).`
    : lo > 0 && hi / lo <= 1.2
      ? `The load balancer spread requests evenly across ${items.length} replicas.`
      : `Uneven: the busiest replica answered ${lo ? `${pct(hi / lo - 1)} more than` : "requests while"} the quietest${lo ? "" : " answered none"}. Check the load balancer's algorithm and any session affinity.`;
  return (
    <Stack gap="sm">
      <HBars items={items.map(([label, value]) => ({ label: short(label), value, note: pct(value / sum) }))} format={(v) => v.toLocaleString()} />
      <Text size="xs" c="dimmed">{cut ? <>Every name starts <span className="mono">{common}</span>. </> : null}{verdict}</Text>
    </Stack>
  );
}

// ------------------------------------------------------------------ the run

function Result({ run }: { run: LoadTestRun }) {
  const c = run.results?.capacity;
  const rec = run.results?.recommendation;
  const r = run.request;
  if (!c) {
    if (run.status !== "done") return null;
    const broke = `${ms(r.stop_at.p99_added_ms)} added for the slowest 1%, or ${pct(r.stop_at.error_rate)} errors`;
    return (
      <Alert color="yellow" icon={<Icon name="warn" size={16} />} title={r.mode === "ramp" ? "No capacity found" : "The load wasn't held"}>
        {r.mode === "ramp"
          ? `Even the first step broke a stop threshold (${broke}). Start with fewer requests at once, or look at the errors below.`
          : `${r.concurrency.toLocaleString()} at once broke a stop threshold (${broke}). Try fewer, or look at the errors below.`}
      </Alert>
    );
  }
  const [short, sentence] = limited(c, r);
  const share = rec && c.rps ? rec.peak_rps / c.rps : null;
  const more = rec ? rec.replicas_needed - rec.replicas_now : 0;
  return (
    <Stack gap="sm">
      <SimpleGrid cols={{ base: 2, md: 4 }}>
        <Kpi label={r.mode === "ramp" ? "Capacity" : "Held"} accent value={`${rate(c.rps)} req/s`}
          sub={`with ${c.concurrency.toLocaleString()} requests at once`} />
        <Kpi label="Per replica" value={`${rate(c.per_replica_rps)} req/s`} sub={`${plural(c.replicas, "replica")} served it`} />
        {r.mode === "ramp" ? <Kpi label="What limited it" value={short} />
          : <Kpi label="Result" value="Held to the end" sub="within both stop thresholds" />}
        <Kpi label="Replicas needed" value={rec ? rec.replicas_needed.toLocaleString() : "–"}
          sub={rec ? `you run ${rec.replicas_now} · ${rec.headroom}× headroom` : "no real traffic to compare"} />
      </SimpleGrid>
      {r.mode === "ramp" && <Text size="sm">{sentence}</Text>}
      {rec && (
        <Alert variant="light" color={more > 0 ? "yellow" : "mo"} icon={<Icon name={more > 0 ? "warn" : "ok"} size={16} />}
          title={more > 0 ? `Add ${plural(more, "gateway replica")} for your peak` : "Enough gateway replicas for your peak"}>
          <Stack gap={6}>
            <Text size="sm">
              Your busiest minute in the last {plural(rec.peak_window_days, "day")}{rec.peak_at ? ` (${when(rec.peak_at)})` : ""} averaged {rate(rec.peak_rps)} requests
              a second{share != null ? `: ${pct(share)} of this capacity` : ""}. With {rec.headroom}× headroom for spikes, that needs {plural(rec.replicas_needed, "replica")};
              you run {rec.replicas_now}.
            </Text>
            {rec.notes.length > 0 && <List size="sm" spacing={2}>{rec.notes.map((n, i) => <List.Item key={i}>{n}</List.Item>)}</List>}
          </Stack>
        </Alert>
      )}
    </Stack>
  );
}

function Progressing({ run }: { run: LoadTestRun }) {
  const p = run.progress ?? {};
  const r = run.request;
  if (run.status === "queued") return <Text size="sm" c="dimmed">Queued: the worker starts it within a few seconds.</Text>;
  const plan = r.mode === "ramp" ? rampSteps(r) : [r.concurrency];
  const elapsed = p.elapsed_s ?? 0;
  return (
    <Stack gap={6}>
      <Text size="sm">
        {run.status === "cancelling" ? "Stopping… " : ""}
        {r.mode === "ramp" && p.step != null ? `Step ${p.step} of up to ${plan.length} · ` : ""}
        {p.concurrency != null ? `${p.concurrency.toLocaleString()} at once · ` : ""}
        {secs(elapsed)} of at most {secs(r.duration_seconds)} · {(p.requests ?? 0).toLocaleString()} requests
      </Text>
      <Progress value={Math.min(100, (100 * elapsed) / Math.max(1, r.duration_seconds))} animated size="sm" />
    </Stack>
  );
}

function StepsTable({ steps, capacityAt }: { steps: LoadTestStep[]; capacityAt: number }) {
  const th = (label: string, tip: string) => <Table.Th ta="right"><Tooltip label={tip} multiline w={280}><span>{label}</span></Tooltip></Table.Th>;
  return (
    <Table.ScrollContainer minWidth={560}>
      <Table fz="sm" verticalSpacing={4} className="dense-first">
        <Table.Thead><Table.Tr>
          {th("At once", "Requests in flight at the same time")}{th("Req/s", "Requests answered a second")}
          {th("Requests", "Requests sent in this step")}{th("Errors", "Requests that failed, any reason")}
          {th("Time added", `${ADDED} Typical, then the slowest 1%. ${TYPICAL} ${SLOWEST}`)}
          {th("Whole request", `The whole request, the fake provider's time included. Typical, then the slowest 1%.`)}
        </Table.Tr></Table.Thead>
        <Table.Tbody>{steps.map((s, i) => {
          const errors = errorsOf(s);
          return (
            <Table.Tr key={i} fw={i === capacityAt ? 600 : undefined}>
              <Table.Td className="num">{s.concurrency.toLocaleString()}{i === capacityAt && <Text span size="xs" c="var(--mo-accent-text)"> capacity</Text>}</Table.Td>
              <Table.Td className="num">{rate(s.rps)}</Table.Td>
              <Table.Td className="num">{s.requests.toLocaleString()}</Table.Td>
              <Table.Td className="num">{errors ? `${errors.toLocaleString()} (${errorShare(s)})` : "0"}</Table.Td>
              <Table.Td className="num">{ms(s.added_ms.p50)} / {ms(s.added_ms.p99)}</Table.Td>
              <Table.Td className="num">{ms(s.latency_ms.p50)} / {ms(s.latency_ms.p99)}</Table.Td>
            </Table.Tr>
          );
        })}</Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

function Charts({ run }: { run: LoadTestRun }) {
  const steps = run.results?.steps ?? [];
  const r = run.request;
  const c = run.results?.capacity;
  const capacityAt = c ? steps.map((s) => s.concurrency).lastIndexOf(c.concurrency) : -1;
  if (!steps.length) {
    return active(run) ? <Panel title="Steps"><Text size="sm" c="dimmed">The first step's numbers appear here when it finishes.</Text></Panel> : null;
  }
  const tip = (s: LoadTestStep) => stepTip(s, r);
  const below = (
    <SimpleGrid cols={{ base: 1, lg: 2 }}>
      <Panel title="Requests per replica" hint="the whole test"><Replicas steps={steps} /></Panel>
      <Panel title="Each step" flush><StepsTable steps={steps} capacityAt={capacityAt} /></Panel>
    </SimpleGrid>
  );
  if (steps.length === 1) {
    const s = steps[0];
    return (
      <Stack gap="md">
        <SimpleGrid cols={{ base: 2, md: 4 }}>
          <Kpi label="Time added, slowest 1%" value={ms(s.added_ms.p99)} sub={`typical ${ms(s.added_ms.p50)} · stop at ${ms(r.stop_at.p99_added_ms)}`} />
          <Kpi label="Whole request, slowest 1%" value={ms(s.latency_ms.p99)} sub={`typical ${ms(s.latency_ms.p50)}`} />
          <Kpi label="First token, slowest 1%" value={ms(s.ttft_ms?.p99)} sub={s.ttft_ms ? `typical ${ms(s.ttft_ms.p50)}` : "not streamed"} />
          <Kpi label="Errors" value={errorsOf(s) ? errorShare(s) : "None"}
            sub={`${errorsOf(s).toLocaleString()} of ${s.requests.toLocaleString()} · stop at ${pct(r.stop_at.error_rate)}`} />
        </SimpleGrid>
        {below}
      </Stack>
    );
  }
  const anyErrors = steps.some((s) => errorsOf(s) > 0);
  const streamed = steps.some((s) => s.ttft_ms);
  return (
    <Stack gap="md">
      <SimpleGrid cols={{ base: 1, lg: 2 }}>
        <Panel title="Requests a second" hint="by how many were in flight at once">
          <StepBars steps={steps} series={[{ key: "rps", label: "Requests a second", color: "var(--mo-bar)", value: (s) => s.rps }]} format={(v) => compact(v)}
            label="Requests answered a second at each step" tip={tip} highlight={capacityAt} />
          <Text size="xs" c="dimmed" mt={6}>{capacityAt >= 0 ? "The capacity step is in the accent. " : ""}While throughput still rises with each step, the deployment has room.</Text>
        </Panel>
        <Panel title={<Tooltip label={ADDED} multiline w={300}><span>Time the gateway added</span></Tooltip>} hint="per step">
          <StepLines steps={steps} label="Time the gateway added at each step: typical and slowest 1%, with the stop threshold" tip={tip} format={ms}
            lines={[{ label: "typical (median)", color: "var(--mo-bar)", values: steps.map((s) => s.added_ms.p50) },
              { label: "slowest 1%", color: "var(--mo-accent)", values: steps.map((s) => s.added_ms.p99) }]}
            limit={{ value: r.stop_at.p99_added_ms, label: `stop at ${ms(r.stop_at.p99_added_ms)}` }} />
        </Panel>
        <Panel title="How long requests took" hint="whole request, the fake provider's time included">
          <StepLines steps={steps} label="Whole request time at each step: typical and slowest 1%" tip={tip} format={ms}
            lines={[{ label: "typical (median)", color: "var(--mo-bar)", values: steps.map((s) => s.latency_ms.p50) },
              { label: "slowest 1%", color: "var(--mo-accent)", values: steps.map((s) => s.latency_ms.p99) },
              ...(streamed ? [{ label: "first token, slowest 1%", color: "var(--mo-s2)", values: steps.map((s) => s.ttft_ms?.p99 ?? null) }] : [])]} />
        </Panel>
        <Panel title="Errors" hint="per step, by kind">
          {anyErrors
            ? <StepBars steps={steps} series={ERROR_SERIES} format={count} label="Failed requests at each step, by kind" tip={tip} totals />
            : <Text size="sm" c="dimmed">No errors at any step.</Text>}
          <Text size="xs" c="dimmed" mt={6}>
            Stop threshold: {pct(r.stop_at.error_rate)} of a step's requests. {r.apply_rate_limits ? "The team's rate limits applied: what they turned away counts as rate limited." : "Rate limits were off for this test."}
          </Text>
        </Panel>
      </SimpleGrid>
      {below}
    </Stack>
  );
}

function RunView({ api, run, onChanged }: { api: Api; run: LoadTestRun; onChanged: () => void }) {
  const [stopping, setStopping] = useState(false);
  const r = run.request;
  const stop = async () => {
    setStopping(true);
    try { await api.cancelLoadTest(run.id); onChanged(); }
    catch (e) { notifications.show({ color: "red", title: "Couldn't stop the test", message: errorText(e) }); }
    finally { setStopping(false); }
  };
  const about = [r.mode === "ramp" ? `${r.start_concurrency}→${r.max_concurrency} at once, ${secs(r.step_seconds)} a step` : `${secs(r.duration_seconds)}`,
    `team ${r.team}`, `${bodyLabel(r.body)} turns`, r.stream ? "streamed" : "not streamed", r.apply_rate_limits ? "rate limits on" : "rate limits off"].join(" · ");
  return (
    <Stack gap="md">
      <Panel title={modeLabel(r)} hint={about}
        right={<Group gap="xs">
          <StatusBadge kind={STATUS_KIND[run.status] ?? "off"}>{STATUS_LABEL[run.status] ?? run.status}</StatusBadge>
          {(run.status === "queued" || run.status === "running") &&
            <Button size="xs" color="red" variant="outline" leftSection={<Icon name="stop" size={12} />} loading={stopping} onClick={stop}>Stop</Button>}
        </Group>}
        footer={<span>Started by <Person id={run.created_by} /> {when(run.created_at)}{run.finished_at ? ` · finished ${when(run.finished_at)}` : ""}</span>}>
        <Stack gap="sm">
          {active(run) && <Progressing run={run} />}
          {run.error && <Alert color={run.status === "failed" ? "red" : "yellow"} icon={<Icon name={run.status === "failed" ? "bad" : "warn"} size={16} />}>{run.error}</Alert>}
          <Result run={run} />
          {!active(run) && !run.results?.steps.length && !run.error && <Text size="sm" c="dimmed">No steps recorded.</Text>}
        </Stack>
      </Panel>
      <Charts run={run} />
    </Stack>
  );
}

// ------------------------------------------------------------------ starting one

function Field({ children }: { children: ReactNode }) {
  return <div>{children}</div>;
}

function StartModal({ api, me, opened, peak, onClose, onStarted }: { api: Api; me: Me; opened: boolean; peak: LoadTests["peak"] | undefined;
  onClose: () => void; onStarted: (r: LoadTestRun) => void }) {
  const teams = useData(() => (opened ? api.teams() : Promise.resolve(null)), [api, opened]);
  const names = (teams.data?.teams ?? []).map((t) => t.name);
  const [req, setReq] = useState<LoadTestRequest>({ ...LOAD_TEST_DEFAULTS, team: me.team });
  const [busy, setBusy] = useState(false);
  const [refused, setRefused] = useState<string | null>(null);
  useEffect(() => {
    if (names.length && !names.includes(req.team)) setReq((x) => ({ ...x, team: names.includes(me.team) ? me.team : names.includes("default") ? "default" : names[0] }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [names.join(",")]);
  useEffect(() => { if (opened) setRefused(null); }, [opened]);
  const set = (patch: Partial<LoadTestRequest>) => setReq((x) => ({ ...x, ...patch }));
  const num = (v: string | number, fallback: number) => (typeof v === "number" && Number.isFinite(v) ? v : fallback);
  const setMode = (mode: LoadTestMode) => set({ mode, duration_seconds: DURATION[mode].initial });
  const plan = rampSteps(req);
  const dur = DURATION[req.mode];
  const start = async () => {
    setBusy(true);
    setRefused(null);
    try {
      const r = await api.startLoadTest(req);
      notifications.show({ color: "green", title: "Load test queued", message: "The worker starts it within a few seconds." });
      onStarted(r);
      onClose();
    } catch (e) { setRefused(errorText(e)); }
    finally { setBusy(false); }
  };
  const team = teams.data?.teams.find((t) => t.name === req.team);
  const limits = Object.entries(team?.rate_limits ?? {}).filter(([, v]) => v != null);
  return (
    <Modal opened={opened} onClose={onClose} title="Start a load test" size="lg">
      <Stack gap="sm">
        <Field>
          <SegmentedControl fullWidth value={req.mode} onChange={(v) => setMode(v as LoadTestMode)} data={MODES} aria-label="Mode" />
          <Text size="xs" c="dimmed" mt={4}>{req.mode === "ramp"
            ? "Adds requests in steps until the time the gateway adds or the errors pass the stop thresholds: the last good step is the capacity."
            : "Keeps the same number of requests in flight for the whole test: to check a load you expect, or to watch a change hold up."}</Text>
        </Field>
        <SimpleGrid cols={2}>
          <Select label="Team" description="Its routing, compression and rate limits apply" data={names} value={req.team} allowDeselect={false} searchable
            onChange={(v) => v && set({ team: v })} disabled={!names.length} />
          <Field>
            <Text size="sm" fw={500}>Requests</Text>
            <Text size="xs" c="dimmed" mb={4}>{BODIES.find((b) => b.value === req.body)?.about}</Text>
            <SegmentedControl fullWidth size="sm" value={req.body} onChange={(v) => set({ body: v as LoadTestBody })} aria-label="Requests"
              data={BODIES.map((b) => ({ value: b.value, label: b.label }))} />
          </Field>
        </SimpleGrid>
        {req.mode === "steady" && (
          <SimpleGrid cols={2}>
            <NumberInput label="Requests at once" min={1} max={2000} clampBehavior="strict" value={req.concurrency} onChange={(v) => set({ concurrency: num(v, 1) })}
              description={peak ? `Your busiest minute: ${rate(peak.rps)} a second` : "Each simulated client sends its next request when one finishes"} />
            <NumberInput label="For" suffix=" s" min={dur.min} max={dur.max} clampBehavior="strict" value={req.duration_seconds}
              onChange={(v) => set({ duration_seconds: num(v, dur.initial) })} description={`${dur.min}–${dur.max} seconds`} />
          </SimpleGrid>
        )}
        <Checkbox checked={req.stream} onChange={(e) => set({ stream: e.currentTarget.checked })} label="Stream the answers"
          description="As agents and chat apps do; off sends every request without streaming." />
        <Checkbox checked={req.apply_rate_limits} onChange={(e) => set({ apply_rate_limits: e.currentTarget.checked })} label="Apply the team's rate limits"
          description={`Off measures what the deployment can take. On shows what the limits do under load: requests they turn away count as rate limited.${
            req.apply_rate_limits && limits.length ? ` ${req.team}: ${limits.map(([k, v]) => `${k} ${v?.toLocaleString()}`).join(", ")}.` : ""}`} />
        <Accordion variant="contained">
          <Accordion.Item value="advanced">
            <Accordion.Control>Advanced</Accordion.Control>
            <Accordion.Panel>
              <Stack gap="sm">
                <Text size="xs" fw={600}>The fake provider</Text>
                <SimpleGrid cols={3}>
                  <NumberInput label="First token after" suffix=" ms" min={0} max={10000} clampBehavior="strict" value={req.fake.ttft_ms}
                    onChange={(v) => set({ fake: { ...req.fake, ttft_ms: num(v, 0) } })} />
                  <NumberInput label="Writes" suffix=" tokens/s" min={1} max={2000} clampBehavior="strict" value={req.fake.tokens_per_second}
                    onChange={(v) => set({ fake: { ...req.fake, tokens_per_second: num(v, 1) } })} />
                  <NumberInput label="Answers with" suffix=" tokens" min={1} max={4000} clampBehavior="strict" value={req.fake.output_tokens}
                    onChange={(v) => set({ fake: { ...req.fake, output_tokens: num(v, 1) } })} />
                </SimpleGrid>
                <Text size="xs" c="dimmed">Each answer takes about {ms(req.fake.ttft_ms + (1000 * req.fake.output_tokens) / req.fake.tokens_per_second)} at the fake
                  provider. Slower answers keep more requests open at once, as a real provider does.</Text>
                {req.mode === "ramp" && (
                  <>
                    <Text size="xs" fw={600}>Steps</Text>
                    <SimpleGrid cols={4}>
                      <NumberInput label="Start at" min={1} max={req.max_concurrency} clampBehavior="strict" value={req.start_concurrency}
                        onChange={(v) => set({ start_concurrency: num(v, 1) })} description="at once" />
                      <NumberInput label="Up to" min={1} max={2000} clampBehavior="strict" value={req.max_concurrency}
                        onChange={(v) => { const m = num(v, 1); set({ max_concurrency: m, start_concurrency: Math.min(req.start_concurrency, m) }); }} description="at once" />
                      <NumberInput label="Each step" suffix=" s" min={10} max={120} clampBehavior="strict" value={req.step_seconds}
                        onChange={(v) => set({ step_seconds: num(v, 20) })} description="10–120 s" />
                      <NumberInput label="At most" suffix=" s" min={dur.min} max={dur.max} clampBehavior="strict" value={req.duration_seconds}
                        onChange={(v) => set({ duration_seconds: num(v, dur.initial) })} description={`${dur.min}–${dur.max} s in all`} />
                    </SimpleGrid>
                  </>
                )}
                <Text size="xs" fw={600}>{req.mode === "ramp" ? "Stop at the first step where" : "Counts as held unless"}</Text>
                <SimpleGrid cols={2}>
                  <NumberInput label="Time added, slowest 1%, passes" suffix=" ms" min={1} max={60000} clampBehavior="strict" value={req.stop_at.p99_added_ms}
                    onChange={(v) => set({ stop_at: { ...req.stop_at, p99_added_ms: num(v, 250) } })} description={SLOWEST} />
                  <NumberInput label="Errors pass" suffix="%" min={0} max={100} decimalScale={2} clampBehavior="strict" value={+(req.stop_at.error_rate * 100).toFixed(2)}
                    onChange={(v) => set({ stop_at: { ...req.stop_at, error_rate: num(v, 1) / 100 } })} description="of a step's requests" />
                </SimpleGrid>
              </Stack>
            </Accordion.Panel>
          </Accordion.Item>
        </Accordion>
        <Text size="sm">
          {req.mode === "ramp"
            ? `Up to ${plural(plan.length, "step")} of ${secs(req.step_seconds)}: ${plan.length > 8 ? `${plan.slice(0, 6).join(", ")} … ${plan[plan.length - 1]}` : plan.join(", ")} at once; at most ${secs(Math.min(req.duration_seconds, plan.length * req.step_seconds))}.`
            : `${req.concurrency.toLocaleString()} at once for ${secs(req.duration_seconds)}.`}
          {" "}No provider is called and nothing is charged.
        </Text>
        <Alert variant="light" color="yellow" icon={<Icon name="warn" size={16} />} p="xs">
          <Text size="xs">Real users share the gateway while the test runs: near capacity, their requests slow down too. Run it when traffic is low.</Text>
        </Alert>
        {refused && <Alert color="yellow" icon={<Icon name="warn" size={16} />} title="Not started">{refused}</Alert>}
        <Group justify="flex-end">
          <Button variant="default" onClick={onClose}>Cancel</Button>
          <Button onClick={start} loading={busy} disabled={!req.team}>Start the test</Button>
        </Group>
      </Stack>
    </Modal>
  );
}

// ------------------------------------------------------------------ the page

function History({ runs, selected, onOpen }: { runs: LoadTestRun[]; selected: string | null; onOpen: (id: string) => void }) {
  return (
    <Table.ScrollContainer minWidth={760}>
      <Table fz="sm" verticalSpacing={5} highlightOnHover>
        <Table.Thead><Table.Tr><Table.Th>When</Table.Th><Table.Th>Test</Table.Th><Table.Th ta="right">Capacity</Table.Th>
          <Table.Th ta="right">Replicas</Table.Th><Table.Th>Status</Table.Th></Table.Tr></Table.Thead>
        <Table.Tbody>{runs.map((r) => {
          const c = r.results?.capacity;
          const rec = r.results?.recommendation;
          return (
            <Table.Tr key={r.id} style={{ cursor: "pointer" }} bg={r.id === selected ? "var(--mo-bg-2)" : undefined} tabIndex={0}
              onClick={() => onOpen(r.id)} onKeyDown={(e) => { if (e.key === "Enter") onOpen(r.id); }} aria-label={`${modeLabel(r.request)}, ${when(r.created_at)}: open`}
              aria-current={r.id === selected ? "true" : undefined}>
              <Table.Td><Text size="xs">{when(r.created_at)}</Text><Text size="xs" c="dimmed"><Person id={r.created_by} /></Text></Table.Td>
              <Table.Td><Text size="xs">{modeLabel(r.request)}</Text><Text size="xs" c="dimmed">team {r.team} · {bodyLabel(r.request.body)}</Text></Table.Td>
              <Table.Td className="num"><Text size="xs">{c ? `${rate(c.rps)} req/s` : "–"}</Text>
                {c && <Text size="xs" c="dimmed">at {c.concurrency.toLocaleString()} at once</Text>}</Table.Td>
              <Table.Td className="num"><Text size="xs">{c ? `${c.replicas} ran` : "–"}</Text>
                {rec && <Text size="xs" c="dimmed">{rec.replicas_needed} needed</Text>}</Table.Td>
              <Table.Td><StatusBadge size="sm" kind={STATUS_KIND[r.status] ?? "off"}>{STATUS_LABEL[r.status] ?? r.status}</StatusBadge></Table.Td>
            </Table.Tr>
          );
        })}</Table.Tbody>
      </Table>
    </Table.ScrollContainer>
  );
}

/** The latest value that wasn't null. */
function useLast<T>(v: T | null): T | null {
  const [last, setLast] = useState<T | null>(v);
  useEffect(() => { if (v != null) setLast(v); }, [v]);
  return v ?? last;
}

export function LoadTest({ api, me }: { api: Api; me: Me }) {
  const [poll, setPoll] = useState(false);
  const list = useData(() => api.loadTests(), [api, poll], poll ? 2000 : 15000);
  // Polling faster or slower reloads from scratch (useData clears on new deps): keep showing the last answer meanwhile.
  const data = useLast(list.data);
  const runs = data?.runs ?? [];
  const anyActive = runs.some(active);
  useEffect(() => { setPoll(anyActive); }, [anyActive]);
  const [picked, setPicked] = useState<string | null>(null);
  const selected = picked ?? runs[0]?.id ?? null;
  const listed = runs.find((r) => r.id === selected) ?? null;
  const following = !!listed && active(listed);
  const detail = useData(() => (selected ? api.loadTest(selected) : Promise.resolve(null)), [api, selected, following], following ? 2000 : undefined);
  const last = useLast(detail.data);
  const run = detail.data?.id === selected ? detail.data : last?.id === selected ? last : listed;
  const [starting, setStarting] = useState(false);
  const runner = data?.runner;
  const why = !data ? "Loading…" : anyActive ? "A test is already queued or running: one at a time." : !runner
    ? "The worker hasn't checked in yet: it runs load tests in the background, so start it first." : null;
  return (
    <>
      <PageTitle title="Load test" sub="How much traffic this deployment can take, and how many gateway replicas you need">
        <Group gap="sm">
          <RunnerBadge runner={runner} />
          <Tooltip label={why} disabled={!why} multiline w={280}>
            <Button size="sm" disabled={!!why} onClick={() => setStarting(true)}>Start a load test…</Button>
          </Tooltip>
        </Group>
      </PageTitle>
      <Stack gap="md">
        <Alert variant="light" color="gray" icon={<Icon name="info" size={16} />}>
          <Text size="sm">Sends traffic through this deployment, every replica, the database and Redis, to a built-in fake provider. No provider is called
            and nothing is charged.</Text>
          <Text size="sm" mt={4} c="var(--mo-warn)"><Icon name="warn" size={12} /> Real users share the gateway during the test: near capacity, their requests
            slow down too.</Text>
        </Alert>
        {runner && runnerStale(runner) && (
          <Status kind="warn" style={{ whiteSpace: "normal" }}>The worker last checked in {when(runner.seen_at)}. If it has stopped, a test waits in the queue
            until it's back.</Status>
        )}
        <Loading loading={list.loading && !data} error={list.error} />
        {data && !runs.length && (
          <Panel title="No load tests yet">
            <Text size="sm" c="dimmed">Start one to find this deployment's capacity: it ramps up requests until the gateway slows down or errors, then says how many
              replicas your busiest minute needs.</Text>
          </Panel>
        )}
        {run && <RunView api={api} run={run} onChanged={() => { setPoll(true); void list.reload(); void detail.reload(); }} />}
        {runs.length > 0 && (
          <Panel title="Past tests" hint="newest first" flush>
            <History runs={runs} selected={selected} onOpen={setPicked} />
          </Panel>
        )}
      </Stack>
      <StartModal api={api} me={me} opened={starting} peak={data?.peak} onClose={() => setStarting(false)}
        onStarted={(r) => { setPicked(r.id); setPoll(true); void list.reload(); }} />
    </>
  );
}
