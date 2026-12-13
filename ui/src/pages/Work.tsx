import { Grid, SimpleGrid, Stack, Table, Text } from "@mantine/core";
import { useMemo } from "react";
import type { Api, Me, Range, WorkReport, WorkTypeRow } from "../api";
import { num, pct, usd } from "../api";
import { HBars } from "../components/charts";
import { AnsweredBy, Kpi, Loading, Panel } from "../components/common";
import { useData } from "../hooks";

/** What the agent did in a task, from its tool calls (work.py DID). */
const DID_LABEL: Record<string, string> = {
  edit_code: "edited code", edit_tests: "edited tests", edit_docs: "edited docs", edit_config: "edited config",
  ran_tests: "ran tests", ran_build: "ran a build", ran_git: "read git", ran_ops: "ran ops tools", ran_sql: "ran SQL", web: "read the web",
};

const EFFORTS = ["easy", "medium", "hard"] as const;
const EFFORT_COLOR: Record<string, string> = { easy: "var(--mo-s1)", medium: "var(--mo-s2)", hard: "var(--mo-s3)" };

function share(part: number, whole: number) {
  return whole ? part / whole : 0;
}

/** Easy, medium and hard tasks as one stacked bar. */
function EffortBar({ row }: { row: WorkTypeRow }) {
  const tip = EFFORTS.map((e) => `${e} ${pct(share(row.effort[e] ?? 0, row.tasks))}`).join(" · ");
  return (
    <div className="effort" data-tip={tip} tabIndex={0} aria-label={tip}
      style={{ display: "flex", height: 8, width: 120, borderRadius: 4, overflow: "hidden", background: "var(--mo-bar)" }}>
      {EFFORTS.map((e) => <i key={e} style={{ width: `${share(row.effort[e] ?? 0, row.tasks) * 100}%`, background: EFFORT_COLOR[e] }} />)}
    </div>
  );
}

/** The levels the rules gave the type's tasks, most common first: "L3 60% · L4 30%". */
function levelMix(row: WorkTypeRow): string {
  const total = Object.values(row.levels).reduce((a, b) => a + b, 0);
  if (!total) return "–";
  return Object.entries(row.levels).sort((a, b) => b[1] - a[1]).slice(0, 3).map(([l, n]) => `L${l} ${pct(n / total)}`).join(" · ");
}

function topDid(row: WorkTypeRow): string {
  const items = Object.entries(row.did).sort((a, b) => b[1] - a[1]).slice(0, 3);
  return items.length ? items.map(([d, n]) => `${DID_LABEL[d] ?? d} ${pct(n / row.tasks)}`).join(" · ") : "–";
}

function byLine(row: WorkTypeRow): string {
  return Object.entries(row.by).sort((a, b) => b[1] - a[1]).map(([b, n]) => `${b} ${pct(n / row.tasks)}`).join(" · ");
}

function Agreement({ rep }: { rep: WorkReport }) {
  const l = rep.labels;
  if (!l.agreement.length) {
    return (
      <Text size="sm" c="dimmed">
        No labels yet. Turn on a team's work labels (Config → Teams → classification.labels) to have a cheap model label a
        sample of task starts: they show how often each classifier is right, and teach the embedding classifier.
      </Text>
    );
  }
  return (
    <Stack gap="sm">
      <Table>
        <Table.Thead><Table.Tr><Table.Th>Classifier</Table.Th><Table.Th ta="right">Labeled tasks</Table.Th><Table.Th ta="right">Agrees with the label</Table.Th></Table.Tr></Table.Thead>
        <Table.Tbody>
          {l.agreement.map((a) => (
            <Table.Tr key={a.by}><Table.Td>{a.by}</Table.Td><Table.Td className="num">{num(a.labeled)}</Table.Td>
              <Table.Td className="num">{a.share === null ? "–" : pct(a.share)}</Table.Td></Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      {l.confusion.some((c) => c.predicted !== c.label) && (
        <Text size="xs" c="dimmed">Most often mistaken: {l.confusion.filter((c) => c.predicted !== c.label).slice(0, 4)
          .map((c) => `${c.predicted} labeled ${c.label} (${num(c.tasks)})`).join(", ")}.</Text>
      )}
      {l.levels.labeled > 0 && (
        <Text size="xs" c="dimmed">Levels: the rules gave the label's level {pct(l.levels.same / l.levels.labeled)} of the time, a higher one
          {" "}{pct(l.levels.rules_higher / l.levels.labeled)}, a lower one {pct(l.levels.rules_lower / l.levels.labeled)}.</Text>
      )}
      <Text size="xs" c="dimmed">Labeling cost {usd(l.cost)} in this period.</Text>
    </Stack>
  );
}

export function Work({ api, range }: { api: Api; me: Me; range: Range }) {
  const res = useData(() => api.work(range), [api, range.start, range.end]);
  const rep = res.data;
  const totals = useMemo(() => {
    const t = { tasks: 0, requests: 0, cost: 0, other: 0 };
    for (const r of rep?.types ?? []) {
      t.tasks += r.tasks;
      t.requests += r.requests;
      t.cost += r.cost;
      if (r.work === "other") t.other += r.tasks;
    }
    return t;
  }, [rep]);
  const descriptions = useMemo(() => new Map((rep?.work_types ?? []).map((t) => [t.name, t.description])), [rep]);
  const modes = rep ? Object.entries(rep.modes).map(([m, n]) => `${n} team${n === 1 ? "" : "s"} on ${m}`).join(", ") : "";
  return (
    <Stack gap="md">
      <Loading loading={res.loading} error={res.error} />
      {rep && (
        <>
          <SimpleGrid cols={{ base: 1, xs: 2, md: 4 }}>
            <Kpi label="Tasks" value={num(totals.tasks)} sub={`${num(totals.requests)} requests`} />
            <Kpi label="Cost per task" value={usd(totals.tasks ? totals.cost / totals.tasks : 0)} sub={`${usd(totals.cost)} in all`} />
            <Kpi label="Classified" value={pct(share(totals.tasks - totals.other, totals.tasks))} sub={`${num(totals.other)} tasks no type matched`} />
            <Kpi label="Requests per task" value={(totals.tasks ? totals.requests / totals.tasks : 0).toFixed(1)}
              sub={`hard from ${rep.effort.hard_requests}, medium from ${rep.effort.medium_requests}`} />
          </SimpleGrid>
          <Grid gap="md">
            <Grid.Col span={{ base: 12, md: 6 }}>
              <Panel h="100%" title="Spend by work type" right={<Text size="xs" c="dimmed">tasks after the amount</Text>}>
                <HBars items={rep.types.map((r) => ({ label: r.work, value: r.cost, note: num(r.tasks) }))} />
              </Panel>
            </Grid.Col>
            <Grid.Col span={{ base: 12, md: 6 }}>
              <Panel h="100%" title="How well it classifies">
                <Agreement rep={rep} />
              </Panel>
            </Grid.Col>
          </Grid>
          <Panel title="Work types" flush
            footer={<><span>A task is a person's prompt and every request the agent sent to carry it out. Effort: easy under
              {" "}{rep.effort.medium_requests} requests, hard from {rep.effort.hard_requests}. {modes}.</span><AnsweredBy by={rep.answered_by} /></>}>
            {!rep.types.length ? <Text size="sm" c="dimmed" p="md">No tasks in this period.</Text> : (
              <Table.ScrollContainer minWidth={980}>
                <Table>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th>Work</Table.Th><Table.Th ta="right">Tasks</Table.Th><Table.Th ta="right">Spent</Table.Th>
                      <Table.Th ta="right">Per task</Table.Th><Table.Th ta="right">Requests per task</Table.Th>
                      <Table.Th>Effort</Table.Th><Table.Th>Levels</Table.Th><Table.Th>What the agents did</Table.Th><Table.Th>Classified by</Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {rep.types.map((r) => (
                      <Table.Tr key={r.work}>
                        <Table.Td><Text span size="sm" data-tip={descriptions.get(r.work) ?? "No work type's rules or examples matched"} tabIndex={0}>{r.work}</Text></Table.Td>
                        <Table.Td className="num">{num(r.tasks)}</Table.Td>
                        <Table.Td className="num">{usd(r.cost)}</Table.Td>
                        <Table.Td className="num">{usd(r.cost_per_task)}</Table.Td>
                        <Table.Td className="num">{r.requests_per_task.toFixed(1)}</Table.Td>
                        <Table.Td><EffortBar row={r} /></Table.Td>
                        <Table.Td><Text size="xs">{levelMix(r)}</Text></Table.Td>
                        <Table.Td><Text size="xs">{topDid(r)}</Text></Table.Td>
                        <Table.Td><Text size="xs" c="dimmed">{byLine(r)}</Text></Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            )}
          </Panel>
          <div className="legend">{EFFORTS.map((e) => <span key={e}><i style={{ background: EFFORT_COLOR[e] }} />{e}</span>)}</div>
        </>
      )}
    </Stack>
  );
}
