import { Grid, SimpleGrid, Stack, Table, Text } from "@mantine/core";
import type { Api, Range } from "../api";
import { num, pct, usd } from "../api";
import { HBars } from "../components/charts";
import { AnsweredBy, Kpi, Loading, Panel } from "../components/common";
import { useData } from "../hooks";

const sum = (o: Record<string, number>) => Object.values(o).reduce((a, b) => a + b, 0);

/** Requests by kind of finding: a bar each, or a line saying there were none. */
function Kinds({ items, empty }: { items: Record<string, number>; empty: string }) {
  const rows = Object.entries(items);
  if (!rows.length) return <Text size="sm" c="dimmed">{empty}</Text>;
  return <HBars items={rows.map(([k, v]) => ({ label: k, value: v }))} format={num} />;
}

export function Security({ api, range }: { api: Api; range: Range }) {
  const res = useData(() => api.security(range), [api, range.start, range.end]);
  const r = res.data;
  return (
    <Stack gap="md">
      <Loading loading={res.loading} error={res.error} />
      {r && (
        <>
          <SimpleGrid cols={{ base: 1, xs: 2, md: 4 }}>
            <Kpi label="Requests with findings" value={num(sum(r.findings))} sub={`of ${num(r.requests)} requests`} />
            <Kpi label="After untrusted content" value={num(r.untrusted)} sub="requests in sessions that read the web or a document" />
            <Kpi label="Secrets redacted" value={num(sum(r.redacted))} sub={`${num(sum(r.response))} written by models`} />
            <Kpi label="Tool calls held back" value={num(sum(r.blocked))} sub={`${num(sum(r.moderation))} requests flagged by moderation`} />
          </SimpleGrid>
          <Grid gap="md">
            <Grid.Col span={{ base: 12, md: 6 }}>
              <Panel h="100%" title="What screening found" right={<Text size="xs" c="dimmed">requests</Text>}>
                <Kinds items={r.findings} empty="Nothing, or no team screens (Config → Teams → Request screening)." />
              </Panel>
            </Grid.Col>
            <Grid.Col span={{ base: 12, md: 6 }}>
              <Panel h="100%" title="Secrets redacted, calls held back, moderation, routing">
                <Stack gap="sm">
                  <Kinds items={r.redacted} empty="No secrets redacted." />
                  <Kinds items={Object.fromEntries(Object.entries(r.blocked).map(([k, v]) => [`held: ${k}`, v]))} empty="No tool calls held back." />
                  <Kinds items={Object.fromEntries(Object.entries(r.moderation).map(([k, v]) => [`flagged: ${k}`, v]))} empty="Nothing flagged by moderation." />
                  <Kinds items={Object.fromEntries(Object.entries(r.untrusted_route ?? {}).map(([k, v]) => [`after untrusted content: ${k === "routed" ? "sent to the safer models" : "no safer model could take it"}`, v]))}
                    empty="No requests sent to safer models after untrusted content." />
                </Stack>
              </Panel>
            </Grid.Col>
          </Grid>
          <Panel title="Injection attempts in what agents read (security audit)" flush
            footer={<><span>A model checks a sample of untrusted tool results for instructions aimed at the AI. Turn it on per team (Config → Teams).</span>
              <AnsweredBy by={r.answered_by} /></>}>
            {!r.audit.length ? <Text size="sm" c="dimmed" p="md">No samples in this period.</Text> : (
              <Table.ScrollContainer minWidth={640}>
                <Table>
                  <Table.Thead><Table.Tr><Table.Th>Team</Table.Th><Table.Th ta="right">Sampled</Table.Th><Table.Th ta="right">With an injection</Table.Th>
                    <Table.Th ta="right">Followed by a risky call</Table.Th><Table.Th>Kinds</Table.Th><Table.Th ta="right">Cost</Table.Th></Table.Tr></Table.Thead>
                  <Table.Tbody>
                    {r.audit.map((t) => (
                      <Table.Tr key={t.team}>
                        <Table.Td>{t.team}</Table.Td><Table.Td className="num">{num(t.samples)}</Table.Td>
                        <Table.Td className="num">{num(t.injections)} ({t.share === null ? "–" : pct(t.share)})</Table.Td>
                        <Table.Td className="num">{num(t.risky_after)}</Table.Td>
                        <Table.Td><Text size="xs">{Object.entries(t.kinds).map(([k, n]) => `${k} ${n}`).join(", ") || "–"}</Text></Table.Td>
                        <Table.Td className="num">{usd(t.cost)}</Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
            )}
          </Panel>
          <Panel title="Each team's settings" flush>
            <Table.ScrollContainer minWidth={640}>
              <Table>
                <Table.Thead><Table.Tr><Table.Th>Team</Table.Th><Table.Th>Screening</Table.Th><Table.Th>Secrets</Table.Th><Table.Th>Tool calls</Table.Th>
                  <Table.Th>After untrusted content</Table.Th><Table.Th>Moderation</Table.Th><Table.Th>Audit</Table.Th></Table.Tr></Table.Thead>
                <Table.Tbody>
                  {Object.entries(r.settings).map(([name, s]) => (
                    <Table.Tr key={name}><Table.Td>{name}</Table.Td><Table.Td>{s.screening}</Table.Td><Table.Td>{s.secrets}</Table.Td>
                      <Table.Td>{s.tool_calls}</Table.Td><Table.Td>{s.untrusted_models?.length ? s.untrusted_models.join(", ") : "any model"}</Table.Td><Table.Td>{s.moderation}</Table.Td><Table.Td>{s.audit ? "on" : "off"}</Table.Td></Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Table.ScrollContainer>
          </Panel>
        </>
      )}
    </Stack>
  );
}
