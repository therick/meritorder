/** The demo's load tests (the Load test page): a ramp that found the capacity of two gateway replicas, and an older steady
 * hold on one. Written here rather than recorded into data.json: the recorder's in-memory gateway has no worker to run one.
 * Starting a test is refused: there is no deployment behind the demo to send traffic through. */
import type { LoadTestRequest, LoadTestRun, LoadTests, LoadTestStep } from "../api";

const ago = (minutes: number) => new Date(Date.now() - minutes * 60e3).toISOString();
const REPLICAS = ["meritorder-gateway-7d9f6c-x2kqp", "meritorder-gateway-7d9f6c-m8wzr"];

/** One step: requests a second from how many were in flight and how long each took, the time added, errors, replicas. */
function step(concurrency: number, fakeMs: number, added: [number, number, number], errors: Partial<LoadTestStep["errors"]>, replicas: number,
  ttft: number | null, split = 0.5): LoadTestStep {
  const rps = +(concurrency / ((fakeMs + added[0] * 1.3) / 1000)).toFixed(1);
  const requests = Math.round(rps * 20);
  const e = { rate_limited: 0, server: 0, timeout: 0, connection: 0, ...errors };
  const first = replicas === 1 ? requests : Math.round(requests * split);
  return {
    concurrency, seconds: 20, requests, rps, ok: requests - e.rate_limited - e.server - e.timeout - e.connection, errors: e,
    latency_ms: { p50: Math.round(fakeMs + added[0]), p95: Math.round(fakeMs * 1.04 + added[1]), p99: Math.round(fakeMs * 1.08 + added[2]) },
    ttft_ms: ttft == null ? null : { p50: Math.round(ttft + added[0]), p95: Math.round(ttft * 1.05 + added[1]), p99: Math.round(ttft * 1.1 + added[2]) },
    added_ms: { p50: added[0], p95: added[1], p99: added[2] },
    replicas: replicas === 1 ? { [REPLICAS[0]]: requests } : { [REPLICAS[0]]: first, [REPLICAS[1]]: requests - first },
  };
}

const ramp: LoadTestRequest = {
  mode: "ramp", team: "platform", body: "chat", stream: true, apply_rate_limits: false,
  fake: { ttft_ms: 150, tokens_per_second: 600, output_tokens: 120 },
  start_concurrency: 8, max_concurrency: 256, step_seconds: 20, concurrency: 32, duration_seconds: 300,
  stop_at: { p99_added_ms: 250, error_rate: 0.01 },
};
const rampSteps = [
  step(8, 350, [8, 14, 21], {}, 2, 150, 0.51),
  step(12, 350, [8, 15, 23], {}, 2, 150, 0.49),
  step(18, 350, [9, 17, 26], {}, 2, 150, 0.5),
  step(27, 350, [11, 22, 34], {}, 2, 150, 0.51),
  step(41, 350, [14, 31, 58], {}, 2, 150, 0.5),
  step(62, 350, [24, 96, 182], { server: 1 }, 2, 150, 0.49),
  step(93, 350, [62, 241, 412], { server: 3, timeout: 2 }, 2, 150, 0.5),
];
const capacity = rampSteps[5];

const steady: LoadTestRequest = {
  mode: "steady", team: "platform", body: "mixed", stream: true, apply_rate_limits: false,
  fake: { ttft_ms: 400, tokens_per_second: 80, output_tokens: 200 },
  start_concurrency: 4, max_concurrency: 256, step_seconds: 20, concurrency: 32, duration_seconds: 120,
  stop_at: { p99_added_ms: 250, error_rate: 0.01 },
};
const held = { ...step(32, 2900, [31, 88, 140], {}, 1, 400), seconds: 120 };
held.requests = Math.round(held.rps * 120);
held.ok = held.requests;
held.replicas = { [REPLICAS[0]]: held.requests };

const PEAK = { rps: 0.6, at: ago(2 * 1440 + 318), window_days: 7 };

const runs: LoadTestRun[] = [
  {
    id: "lt_9c41e07a2b", created_by: "alex.morgan@example.com", team: "platform", status: "done", request: ramp,
    progress: { step: 7, concurrency: 93, elapsed_s: 141, requests: rampSteps.reduce((t, s) => t + s.requests, 0) },
    results: {
      steps: rampSteps,
      capacity: { rps: capacity.rps, concurrency: capacity.concurrency, replicas: 2, per_replica_rps: +(capacity.rps / 2).toFixed(1), limited_by: "latency" },
      recommendation: {
        peak_rps: PEAK.rps, peak_at: PEAK.at, peak_window_days: 7, headroom: 2, replicas_needed: 2, replicas_now: 2,
        notes: [
          "The time added rose before errors did: the replicas' CPU is the likely limit. Add a replica and run again: if capacity doesn't rise, the database or Redis is the limit.",
          "Keep at least 2 replicas, so one can restart without turning requests away.",
        ],
      },
    },
    error: null, created_at: ago(26), started_at: ago(25.9), finished_at: ago(23.5),
  },
  {
    id: "lt_51d0b3f8e6", created_by: "alex.morgan@example.com", team: "platform", status: "done", request: steady,
    progress: { step: 1, concurrency: 32, elapsed_s: 120, requests: held.requests },
    results: {
      steps: [held],
      capacity: { rps: held.rps, concurrency: 32, replicas: 1, per_replica_rps: held.rps, limited_by: "time" },
      recommendation: {
        peak_rps: 0.5, peak_at: ago(6 * 1440 + 95), peak_window_days: 7, headroom: 2, replicas_needed: 2, replicas_now: 1,
        notes: [
          "This test held a load and didn't look for the limit: run Find capacity to see how far it goes.",
          "Run at least 2 replicas, so one can restart without turning requests away.",
        ],
      },
    },
    error: null, created_at: ago(4 * 1440 + 210), started_at: ago(4 * 1440 + 209.9), finished_at: ago(4 * 1440 + 207.8),
  },
];

/** GET /v1/admin/load-tests: the runs without each step's replicas (the list may leave them out), the worker, the peak. */
export function loadTests(): LoadTests {
  return {
    runs: runs.map((r) => ({ ...r, results: r.results && { ...r.results, steps: r.results.steps.map(({ replicas: _r, ...s }) => s) } })),
    runner: { seen_at: ago(0.3), gateway: "http://meritorder-gateway:8000" },
    peak: PEAK,
  };
}

export const loadTest = (id: string): LoadTestRun | null => runs.find((r) => r.id === id) ?? null;

export const LOAD_TEST_REFUSED = "The demo can't run a load test: there's no deployment behind it to send traffic through. "
  + "On your own gateway this starts one, free: the traffic goes to a built-in fake provider.";
