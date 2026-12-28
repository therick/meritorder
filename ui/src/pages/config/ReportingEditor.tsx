import { Accordion, ActionIcon, Alert, Button, Group, Paper, Select, SimpleGrid, Stack, Switch, Table, TagsInput, Text, TextInput, Title } from "@mantine/core";
import type { Api, ClickHouseStatus, Doc, WorkTypeDef } from "../../api";
import { num } from "../../api";
import { Loading, StatusBadge } from "../../components/common";
import { Icon } from "../../components/icons";
import { useData } from "../../hooks";
import { EnvName, Num, Txt, lbl, rich, setIn } from "./fields";
import { REPORTING as H, WORK as WH } from "./help";

const READS = [
  { value: "large", label: "Large reports: over 7 days, and tag breakdowns" },
  { value: "all", label: "All reports it can answer" },
  { value: "none", label: "None: copy only" },
];
const NEW_CLICKHOUSE = { url: "${MERITORDER_CLICKHOUSE_URL:-}", database: "${MERITORDER_CLICKHOUSE_DATABASE:-meritorder}",
  cluster: "${MERITORDER_CLICKHOUSE_CLUSTER:-}",
  user: "${MERITORDER_CLICKHOUSE_USER:-default}", auth: { value_env: "MERITORDER_CLICKHOUSE_PASSWORD" } };

function bytes(n: number): string {
  const units = ["bytes", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) { n /= 1000; i++; }
  return i ? `${n.toFixed(1)} ${units[i]}` : `${n} bytes`;
}

const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : "–");

/** What the running gateways see right now: Postgres, and ClickHouse with how far its copy has got. */
function Status({ api }: { api: Api }) {
  const res = useData(() => api.reporting(), [api], 30_000);
  const d = res.data;
  const ch: ClickHouseStatus | null = d?.clickhouse ?? null;
  return (
    <Paper>
      <Group justify="space-between" mb="xs">
        <Title order={4} fz="sm">Reports come from {ch ? "Postgres and ClickHouse" : d?.store === "memory" ? "memory (no database)" : "Postgres"}</Title>
        <Button size="xs" variant="default" onClick={() => void res.reload()}>Check again</Button>
      </Group>
      <Loading loading={res.loading && !d} error={res.error} />
      {d && (
        <Stack gap="xs">
          <Group gap="xs">
            <Text size="sm" w={110}>Postgres</Text>
            <StatusBadge kind={d.postgres.ok ? "good" : "bad"}>{d.postgres.ok ? "reachable" : "not reachable"}</StatusBadge>
            <Text size="xs" c="dimmed">{d.postgres.error ?? "the record: every request, budgets, keys and configuration"}</Text>
          </Group>
          {d.note && <Alert color="yellow" icon={<Icon name="warn" size={16} />}>{d.note}</Alert>}
          {!ch && !d.note && <Text size="sm" c="dimmed">ClickHouse isn't set up. Postgres handles millions of requests a month; for more, set it up below.</Text>}
          {ch && (
            <>
              <Group gap="xs">
                <Text size="sm" w={110}>ClickHouse</Text>
                <StatusBadge kind={ch.ok ? "good" : "bad"}>{ch.ok ? "reachable" : "not reachable"}</StatusBadge>
                <Text size="xs" c="dimmed" className="mono">{ch.url}, database {ch.database}{ch.cluster ? `, cluster ${ch.cluster}` : ""}, user {ch.user}{ch.password_set ? ", password set" : ", no password"}
                  {ch.version ? ` · version ${ch.version}, ${ch.latency_ms} ms` : ""}</Text>
              </Group>
              {ch.error && <Alert color="red" icon={<Icon name="bad" size={16} />} title="ClickHouse can't be reached">{ch.error}</Alert>}
              <Alert color={ch.answering ? "green" : "gray"} icon={<Icon name={ch.answering ? "ok" : "info"} size={16} />}>
                {ch.answering ? (ch.reads === "all" ? "Every report it can answer reads ClickHouse." : "Reports over more than 7 days and tag breakdowns read ClickHouse.")
                  : `Postgres answers every report: ${ch.answers}`}
              </Alert>
              <Table verticalSpacing={4} fz="sm" maw={720}>
                <Table.Tbody>
                  <Table.Tr><Table.Td w={200}>Holds every request from</Table.Td>
                    <Table.Td>{ch.copy.from?.startsWith("1970-01-01") ? "the ledger's first" : when(ch.copy.from)}</Table.Td></Table.Tr>
                  <Table.Tr><Table.Td>Complete up to</Table.Td><Table.Td>{when(ch.copy.through)}
                    {ch.copy.behind_seconds != null ? ` (${num(ch.copy.behind_seconds)} s behind)` : ""}</Table.Td></Table.Tr>
                  {ch.copy.error && <Table.Tr><Table.Td>Last copy failed</Table.Td><Table.Td c="var(--mo-bad)">{when(ch.copy.error_at)}: {ch.copy.error}</Table.Td></Table.Tr>}
                  {!!ch.copy.repaired?.length && <Table.Tr><Table.Td>Hours copied again</Table.Td><Table.Td>{ch.copy.repaired.map(when).join(", ")}</Table.Td></Table.Tr>}
                  {!!ch.copy.ahead?.length && <Table.Tr><Table.Td>Rows Postgres no longer has</Table.Td>
                    <Table.Td>{ch.copy.ahead.map(when).join(", ")}: ClickHouse keeps them</Table.Td></Table.Tr>}
                  {Object.entries(ch.tables).map(([name, t]) => (
                    <Table.Tr key={name}><Table.Td>{name === "requests" ? "Ledger rows" : name === "usage_hourly" ? "Hourly rollup rows" : name}</Table.Td>
                      <Table.Td>{num(t.rows)} ({bytes(t.bytes_on_disk)} on disk)</Table.Td></Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
              {!ch.copy.from && <Text size="xs" c="dimmed">The worker copies new requests. To copy what the ledger already holds, run <code>meritorder clickhouse backfill</code>.</Text>}
            </>
          )}
        </Stack>
      )}
    </Paper>
  );
}

/** One work type's fields. */
export function TypeFields({ t, set }: { t: WorkTypeDef; set: (k: keyof WorkTypeDef, v: unknown) => void }) {
  return (
    <Stack gap="xs">
      <SimpleGrid cols={{ base: 1, sm: 2 }}>
        <TextInput label="Name" value={t.name} onChange={(e) => set("name", e.currentTarget.value.toLowerCase().replace(/[^a-z0-9_-]/g, ""))}
          description="lowercase; shown in reports" error={!t.name ? "Required" : t.name === "other" ? "'other' is for tasks no type matched" : undefined} />
        <TextInput label="What it means" value={t.description} onChange={(e) => set("description", e.currentTarget.value)} description="the labeling model reads this" />
      </SimpleGrid>
      <TagsInput label="Wording rules (regular expressions)" value={t.words} onChange={(v) => set("words", v)} clearable
        description="case-insensitive, on the person's prompt" styles={{ input: { fontFamily: "var(--mantine-font-family-monospace)" } }} />
      <SimpleGrid cols={{ base: 1, sm: 2 }}>
        <TagsInput label="Claude Code subagent types" value={t.agent_types} onChange={(v) => set("agent_types", v)} clearable description='globs, e.g. "*review*"' />
        <TagsInput label="Slash commands" value={t.commands} onChange={(v) => set("commands", v)} clearable description='without the slash, e.g. "review"' />
      </SimpleGrid>
      <TagsInput label="Example prompts" value={t.examples} onChange={(v) => set("examples", v)} clearable description="for the embedding classifier; a handful is enough" />
    </Stack>
  );
}

/** The top-level `classification` section: the work types and the embedding classifier's settings (decision 78). */
function WorkTypes({ draft, setDraft, api }: { draft: Doc; setDraft: (d: Doc) => void; api: Api }) {
  const shipped = useData(() => api.workTypes(), [api]);
  const c: Doc = draft.classification ?? {};
  const set = (path: (string | number)[], v: unknown) => setDraft(setIn(draft, ["classification", ...path], v));
  const types: WorkTypeDef[] | undefined = c.types;
  const setType = (i: number, k: keyof WorkTypeDef, v: unknown) => set(["types"], types!.map((t, j) => (j === i ? { ...t, [k]: v } : t)));
  const move = (i: number, by: number) => {
    const next = [...types!];
    const [t] = next.splice(i, 1);
    next.splice(Math.max(0, Math.min(next.length, i + by)), 0, t);
    set(["types"], next);
  };
  const names = (types ?? []).map((t) => t.name);
  const dup = names.filter((n, i) => n && names.indexOf(n) !== i);
  return (
    <Paper>
      <Title order={4} fz="sm" mb={4}>Work types</Title>
      <Text size="xs" c="dimmed" mb="sm">{rich(WH.section)} Each team picks its classifier, and can add types of its own (Teams tab).</Text>
      <SimpleGrid cols={{ base: 1, sm: 3 }} mb="md">
        <Txt label="Embedding model" value={c.embedding_model} onChange={(v) => set(["embedding_model"], v || undefined)} placeholder="potion-base-32m" mono help={WH.org_model} />
        <Num label="Lowest score that counts (−1 to 1)" value={c.min_score} onChange={(v) => set(["min_score"], v)} min={-1} max={1} step={0.05} placeholder="0.2" help={WH.min_score} />
        <Num label="Wait for the embedding (ms)" value={c.wait_ms} onChange={(v) => set(["wait_ms"], v)} min={0} max={5000} step={50} placeholder="300" help={WH.wait_ms} />
        <Num label="Prompt characters read" value={c.read_chars} onChange={(v) => set(["read_chars"], v)} min={100} max={20000} step={500} placeholder="2,000" help={WH.read_chars} />
        <Num label="Medium effort from (requests)" value={c.effort?.medium_requests} onChange={(v) => set(["effort", "medium_requests"], v)} min={2} placeholder="5" help={WH.medium_requests} />
        <Num label="Hard from (requests)" value={c.effort?.hard_requests} onChange={(v) => set(["effort", "hard_requests"], v)} min={3} placeholder="25" help={WH.hard_requests} />
      </SimpleGrid>
      <Group justify="space-between" mb="xs">
        <Text size="sm" fw={600}>Types {types ? `(${types.length}, in order: the first whose wording matches wins)` : "(the shipped ones)"}</Text>
        {types
          ? <Group gap="xs">
              <Button size="xs" variant="default" onClick={() => set(["types"], [...types, { name: "", description: "", words: [], agent_types: [], commands: [], examples: [] }])}>Add a type</Button>
              <Button size="xs" variant="subtle" onClick={() => set(["types"], undefined)}>Back to the shipped types</Button>
            </Group>
          : <Button size="xs" variant="default" disabled={!shipped.data} onClick={() => shipped.data && set(["types"], shipped.data.defaults)}>Customize</Button>}
      </Group>
      <Loading loading={shipped.loading && !shipped.data} error={shipped.error} />
      {dup.length > 0 && <Alert color="red" mb="xs" icon={<Icon name="bad" size={16} />}>More than one type is named {[...new Set(dup)].join(", ")}.</Alert>}
      {!types && shipped.data && (
        <Table>
          <Table.Tbody>
            {shipped.data.defaults.map((t) => (
              <Table.Tr key={t.name}><Table.Td fw={600} w={110}>{t.name}</Table.Td><Table.Td><Text size="xs" c="dimmed">{t.description}</Text></Table.Td>
                <Table.Td><Text size="xs" c="dimmed">{t.words.length} rules, {t.examples.length} examples</Text></Table.Td></Table.Tr>
            ))}
          </Table.Tbody>
        </Table>
      )}
      {types && (
        <Accordion variant="separated" multiple>
          {types.map((t, i) => (
            <Accordion.Item key={i} value={String(i)}>
              <Group gap={4} wrap="nowrap">
                <Accordion.Control><Text size="sm" fw={600} span>{t.name || "(unnamed)"}</Text> <Text size="xs" c="dimmed" span>{t.description}</Text></Accordion.Control>
                <ActionIcon variant="subtle" aria-label={`Move ${t.name} up`} disabled={i === 0} onClick={() => move(i, -1)}>↑</ActionIcon>
                <ActionIcon variant="subtle" aria-label={`Move ${t.name} down`} disabled={i === types.length - 1} onClick={() => move(i, 1)}>↓</ActionIcon>
                <ActionIcon variant="subtle" color="red" aria-label={`Remove ${t.name}`} onClick={() => set(["types"], types.filter((_, j) => j !== i))}>×</ActionIcon>
              </Group>
              <Accordion.Panel><TypeFields t={t} set={(k, v) => setType(i, k, v)} /></Accordion.Panel>
            </Accordion.Item>
          ))}
        </Accordion>
      )}
    </Paper>
  );
}

export function ReportingEditor({ draft, setDraft, api }: { draft: Doc; setDraft: (d: Doc) => void; api: Api }) {
  const ch: Doc | undefined = draft.reporting?.clickhouse ?? undefined;
  const set = (path: (string | number)[], v: unknown) => setDraft(setIn(draft, ["reporting", "clickhouse", ...path], v));
  return (
    <Stack gap="md" maw={980}>
      <Text size="sm" c="dimmed">{rich(H.section)}</Text>
      <Status api={api} />
      <Paper>
        <Group justify="space-between" mb="xs">
          <Title order={4} fz="sm">ClickHouse copy of the ledger</Title>
          <Switch label="Set up" checked={!!ch} onChange={(e) => setDraft(e.currentTarget.checked
            ? setIn(draft, ["reporting", "clickhouse"], NEW_CLICKHOUSE)
            : setIn(draft, ["reporting"], undefined))} />
        </Group>
        {!ch && <Text size="sm" c="dimmed">Off: Postgres answers every report.</Text>}
        {ch && (
          <Stack gap="md">
            <SimpleGrid cols={{ base: 1, sm: 2 }}>
              <Txt label="URL" value={ch.url} onChange={(v) => set(["url"], v)} mono help={H.url} placeholder="${MERITORDER_CLICKHOUSE_URL:-}"
                description="http://clickhouse:8123, or https://<host>:8443 for ClickHouse Cloud" />
              <Txt label="Database" value={ch.database} onChange={(v) => set(["database"], v)} mono help={H.database} placeholder="meritorder" />
              <Txt label="Cluster" value={ch.cluster} onChange={(v) => set(["cluster"], v || undefined)} mono help={H.cluster} placeholder="one server, or ClickHouse Cloud" />
              <Txt label="User" value={ch.user} onChange={(v) => set(["user"], v)} mono help={H.user} placeholder="default" />
              <Select {...lbl("Reports that read it", H.reads)} data={READS} value={ch.reads ?? "large"} allowDeselect={false}
                onChange={(v) => set(["reads"], v === "large" ? undefined : v)} />
              <EnvName label="Password environment variable" value={ch.auth?.value_env} onChange={(v) => set(["auth", "value_env"], v)} help={H.password_env} />
              <Txt label="Password file" value={ch.auth?.value_file} onChange={(v) => set(["auth", "value_file"], v)} mono help={H.password_file}
                placeholder="/run/secrets/meritorder/MERITORDER_CLICKHOUSE_PASSWORD" />
              <Num label="Keep ledger rows (days)" value={ch.ttl_days} onChange={(v) => set(["ttl_days"], v)} min={1} placeholder="forever" help={H.ttl_days} />
              <Num label="Keep the hourly rollup (days)" value={ch.rollup_ttl_days} onChange={(v) => set(["rollup_ttl_days"], v)} min={1} placeholder="forever"
                help={H.rollup_ttl_days} />
              <Num label="Copy every (seconds)" value={ch.copy_seconds} onChange={(v) => set(["copy_seconds"], v)} min={1} placeholder="30" help={H.copy_seconds} />
              <Num label="Rows per insert" value={ch.batch_rows} onChange={(v) => set(["batch_rows"], v)} min={1} placeholder="50,000" help={H.batch_rows} />
              <Num label="Timeout (seconds)" value={ch.timeout_seconds} onChange={(v) => set(["timeout_seconds"], v)} min={1} placeholder="60" help={H.timeout_seconds} />
            </SimpleGrid>
          </Stack>
        )}
      </Paper>
      <WorkTypes draft={draft} setDraft={setDraft} api={api} />
    </Stack>
  );
}
