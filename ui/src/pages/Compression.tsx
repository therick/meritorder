import { Group, SegmentedControl, Stack, Table, Text } from "@mantine/core";
import { useState } from "react";
import type { Api, TrialArm, TrialChange, TrialGroup } from "../api";
import { num, pct, usd } from "../api";
import { AnsweredBy, Loading, Panel, StatusBadge } from "../components/common";
import { useData } from "../hooks";

const SIGNALS: Record<string, string> = {
  floor_raised: "raised X-Route-Floor", retried: "sent again", interrupted: "stopped", corrected: "corrected in the next prompt",
  tests_failing: "tests failing at the end", build_broken: "build broken at the end", fix_loop: "fix loop",
};
const VERDICTS: Record<string, { kind: "good" | "bad" | "warn" | "off"; label: string }> = {
  helps: { kind: "good", label: "helps" }, hurts: { kind: "bad", label: "hurts" }, cheaper: { kind: "warn", label: "cheaper, success unknown" },
  unclear: { kind: "off", label: "no clear answer yet" }, not_enough: { kind: "off", label: "not enough data yet" },
};
const signed = (v: number) => `${v > 0 ? "+" : ""}${(v * 100).toFixed(1)}`;

function Change({ c, points }: { c: TrialChange | null; points?: boolean }) {
  if (!c) return <Text span size="sm" c="dimmed">–</Text>;
  const unit = points ? " points" : "%";
  return <>{signed(c.change)}{unit} <Text span size="xs" c="dimmed">({signed(c.low)} to {signed(c.high)})</Text></>;
}

function TeamTrial({ title, d }: { title: string; d: TrialGroup }) {
  const { compressed: a, held_out: b } = d.arms;
  const v = VERDICTS[d.verdict.code];
  const row = (label: string, show: (x: TrialArm) => string, change?: TrialChange | null, points?: boolean) => (
    <Table.Tr key={label}>
      <Table.Td>{label}</Table.Td>
      <Table.Td className="num">{show(a)}</Table.Td>
      <Table.Td className="num">{show(b)}</Table.Td>
      <Table.Td className="num">{change === undefined ? "" : <Change c={change} points={points} />}</Table.Td>
    </Table.Tr>
  );
  const val = (x: number | null, f: (n: number) => string) => (x === null ? "–" : f(x));
  const seen = Object.keys(SIGNALS).filter((k) => a.signals[k] || b.signals[k]);
  return (
    <Panel title={title} right={<StatusBadge kind={v.kind} size="sm">{v.label}</StatusBadge>}>
      <Text size="sm" mb="sm">{d.verdict.text}</Text>
      <Table.ScrollContainer minWidth={640}>
        <Table verticalSpacing={4} fz="sm">
          <Table.Thead><Table.Tr><Table.Th>Per session</Table.Th><Table.Th ta="right">Compressed</Table.Th><Table.Th ta="right">Held out</Table.Th>
            <Table.Th ta="right">Difference (99% interval)</Table.Th></Table.Tr></Table.Thead>
          <Table.Tbody>
            {row("Sessions", (x) => num(x.sessions))}
            {row("Cost", (x) => val(x.cost, usd), d.change.cost)}
            {row("Turns", (x) => val(x.turns, (n) => n.toFixed(1)), d.change.turns)}
            {row("Prompt tokens", (x) => val(x.prompt_tokens, num), d.change.prompt_tokens)}
            {row("Output tokens", (x) => val(x.output_tokens, num), d.change.output_tokens)}
            {row("Tasks that succeeded", (x) => (x.success === null ? "–" : `${(x.success * 100).toFixed(1)}% of ${num(x.tasks)}`), d.change.success, true)}
            {seen.map((k) => row(`Signal: ${SIGNALS[k]}`, (x) => val(x.signals[k] ?? null, pct)))}
          </Table.Tbody>
        </Table>
      </Table.ScrollContainer>
      <Text size="xs" c="dimmed" mt="xs">
        Differences count each session's cost, turns and tokens up to the 99th percentile ({usd(d.cost_cap)} for cost), so a few huge sessions
        don't decide them: {num(a.over_cap)} compressed and {num(b.over_cap)} held-out sessions cost more than that. The averages are uncapped.
      </Text>
    </Panel>
  );
}

/** Reports → Compression: sessions sent compressed against those held out at random (admins and team leads). */
export function Compression({ api }: { api: Api }) {
  const [days, setDays] = useState("30");
  const res = useData(() => api.compressionReport(Number(days)), [api, days]);
  const r = res.data;
  const held = r?.settings.filter((s) => s.on && s.holdout) ?? [];
  const left = r ? [[r.left_out.running, "began in the last 6 hours"], [r.left_out.earlier, "began before this period"],
    [r.left_out.changed, "changed sides when the setting changed"]].filter(([n]) => n) : [];
  return (
    <Stack gap="md">
      <Group justify="space-between" gap="sm">
        <Text size="sm" c="dimmed">{held.length ? `Held out now: ${held.map((s) => `${s.team} ${pct(s.holdout)}`).join(", ")}` : "No sessions are held out now."}</Text>
        <Group gap="sm">
          <AnsweredBy by={r?.answered_by} />
          <SegmentedControl size="xs" value={days} onChange={setDays} aria-label="Days"
            data={[{ value: "7", label: "7 days" }, { value: "30", label: "30 days" }, { value: "90", label: "90 days" }]} />
        </Group>
      </Group>
      <Loading loading={res.loading} error={res.error} />
      {r && !r.teams.length && (
        <Text size="sm" c="dimmed">{held.length ? "No finished sessions to compare yet: a session counts 6 hours after it began."
          : "Nothing to compare. Turn compression on for a team, then set Config → Teams → Sessions sent uncompressed: that share of its sessions, "
            + "drawn at random, goes uncompressed, and this page compares what whole sessions cost and how their tasks went."}</Text>
      )}
      {r && r.teams.length > 0 && !r.recording && (
        <Text size="sm" c="dimmed">Whether tasks succeed isn't being recorded. Set Config → Routing → Learned router → Mode to Shadow: gateways then
          record what followed each answer.</Text>
      )}
      {r?.all && r.teams.length > 1 && <TeamTrial title="All teams" d={r.all} />}
      {r?.teams.map((t) => <TeamTrial key={t.team} title={t.team} d={t} />)}
      {left.length > 0 && <Text size="xs" c="dimmed">Left out: {left.map(([n, why]) => `${num(n as number)} sessions that ${why}`).join("; ")}.</Text>}
    </Stack>
  );
}
