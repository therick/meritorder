import { Anchor, Button, Code, Group, Select, Stack, Table, Text, TextInput } from "@mantine/core";
import { useState } from "react";
import type { Api, AuditEvent, Me, Refusal } from "../api";
import { Loading, Panel, Status } from "../components/common";
import { useData } from "../hooks";
import { Person } from "../people";

const AREAS = [
  { value: "", label: "Everything" }, { value: "sign_in", label: "Sign-ins" }, { value: "key.", label: "Keys" }, { value: "person.", label: "People" },
  { value: "config.", label: "Configuration" }, { value: "scim.", label: "Directory (SCIM)" }, { value: "account.", label: "Own account" },
  { value: "gpu.", label: "GPUs" }, { value: "mcp.", label: "Tools" }, { value: "stop.", label: "Kill switches" },
  { value: "credentials.", label: "Ended keys and sign-ins" },
];
const when = (ts: string) => new Date(ts).toLocaleString();

/** What an event changed, in words where there are some: the rest as the names and values it was recorded with. */
function Detail({ e }: { e: AuditEvent }) {
  const { changes, people, ...rest } = e.detail as { changes?: { path: string; from: unknown; to: unknown }[]; people?: { id: string; team: string; role: string }[] };
  const show = (v: unknown) => (v === null || v === undefined ? "none" : typeof v === "object" ? JSON.stringify(v) : String(v));
  const lines = [
    ...(changes ?? []).map((c) => `${c.path}: ${show(c.from)} → ${show(c.to)}`),
    ...(people ?? []).map((p) => `${p.id}: ${p.team}, ${p.role}`),
    ...Object.entries(rest).map(([k, v]) => `${k.replaceAll("_", " ")}: ${show(v)}`),
  ];
  const [all, setAll] = useState(false);
  return (
    <Stack gap={0}>
      {(all ? lines : lines.slice(0, 3)).map((l) => <Text key={l} size="xs" c="dimmed" style={{ overflowWrap: "anywhere" }}>{l}</Text>)}
      {lines.length > 3 && <Anchor component="button" type="button" size="xs" ta="left" onClick={() => setAll(!all)}>{all ? "Less" : `${lines.length - 3} more`}</Anchor>}
    </Stack>
  );
}

export function AuditTrail({ api }: { api: Api }) {
  const [area, setArea] = useState("");
  const [actor, setActor] = useState("");
  const [before, setBefore] = useState<number[]>([]);  // the pages gone through, for Newer
  const at = before[before.length - 1];
  const res = useData(() => api.auditTrail({ action: area, actor: actor.trim(), before: at }), [api, area, actor, at]);
  const rows = res.data?.events ?? [];
  const reset = () => setBefore([]);
  return (
    <Panel title="Audit trail" flush right={<Group gap="xs">
      <Select size="xs" w={160} data={AREAS} value={area} onChange={(v) => { setArea(v ?? ""); reset(); }} allowDeselect={false} aria-label="Kind of event" />
      <TextInput size="xs" w={200} placeholder="Who (exact id)" value={actor} onChange={(e) => { setActor(e.currentTarget.value); reset(); }} aria-label="Who" />
      <Button size="xs" variant="default" onClick={() => void api.downloadAuditTrail()}>Export (JSONL)</Button>
    </Group>} footer={<Group justify="space-between" w="100%">
      <span>Sign-ins, and every change to people, keys and settings, the refused ones too. Events can only be added.</span>
      <Group gap="xs">
        <Button size="compact-xs" variant="default" disabled={!before.length} onClick={() => setBefore(before.slice(0, -1))}>Newer</Button>
        <Button size="compact-xs" variant="default" disabled={!res.data?.next} onClick={() => setBefore([...before, res.data!.next!])}>Older</Button>
      </Group>
    </Group>}>
      <Loading loading={res.loading && !res.data} error={res.error} />
      {res.data && !rows.length && <Text size="sm" c="dimmed" p="md">Nothing recorded{area || actor ? " that matches" : " yet"}.</Text>}
      {rows.length > 0 && (
        <Table.ScrollContainer minWidth={860}>
          <Table verticalSpacing="xs">
            <Table.Thead><Table.Tr><Table.Th>When</Table.Th><Table.Th>Who</Table.Th><Table.Th>What</Table.Th><Table.Th>To what</Table.Th>
              <Table.Th>Details</Table.Th><Table.Th>From</Table.Th></Table.Tr></Table.Thead>
            <Table.Tbody>
              {rows.map((e) => (
                <Table.Tr key={e.id} style={{ verticalAlign: "top" }}>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>{when(e.ts)}</Table.Td>
                  <Table.Td>{e.actor ? <Person id={e.actor} /> : "Not signed in"}<Text size="xs" c="dimmed">{[e.actor_role, e.via].filter(Boolean).join(", ")}</Text></Table.Td>
                  <Table.Td><Code>{e.action}</Code>{e.outcome !== "ok" && <div><Status kind="warn">{e.outcome}</Status></div>}</Table.Td>
                  <Table.Td style={{ overflowWrap: "anywhere" }}>{e.target ?? "–"}</Table.Td>
                  <Table.Td maw={380}><Detail e={e} /></Table.Td>
                  <Table.Td title={e.user_agent ?? undefined}>{e.ip ?? "–"}</Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Panel>
  );
}

export function Refused({ api, me }: { api: Api; me: Me }) {
  const [find, setFind] = useState("");
  const res = useData(() => api.refusals(), [api], 15_000);
  const q = find.trim().toLowerCase();
  const rows = (res.data?.refusals ?? []).filter((r: Refusal) => !q || [r.request_id, r.user_id, r.team, r.reason, String(r.status)]
    .some((v) => v?.toLowerCase().includes(q)));
  return (
    <Panel title="Refused requests" flush right={<TextInput size="xs" w={260} placeholder="Request id, person, team or reason" value={find}
      onChange={(e) => setFind(e.currentTarget.value)} aria-label="Find a refused request" />}
      footer={`The latest requests${me.role === "admin" ? "" : " from your team"} stopped before reaching a model: the limit, policy or sign-in problem that did it. `
        + "The caller got the same id in the x-meritorder-request-id header. Prompts aren't kept."}>
      <Loading loading={res.loading && !res.data} error={res.error} />
      {res.data && !rows.length && <Text size="sm" c="dimmed" p="md">{q ? "None match." : "None."}</Text>}
      {rows.length > 0 && (
        <Table.ScrollContainer minWidth={760}>
          <Table verticalSpacing="xs">
            <Table.Thead><Table.Tr><Table.Th>When</Table.Th><Table.Th>Who</Table.Th><Table.Th>Status</Table.Th><Table.Th>Why</Table.Th><Table.Th>Request</Table.Th></Table.Tr></Table.Thead>
            <Table.Tbody>
              {rows.slice(0, 200).map((r) => (
                <Table.Tr key={r.request_id + r.ts} style={{ verticalAlign: "top" }}>
                  <Table.Td style={{ whiteSpace: "nowrap" }}>{when(r.ts)}</Table.Td>
                  <Table.Td>{r.user_id ? <Person id={r.user_id} /> : "Not known"}<Text size="xs" c="dimmed">{r.team ?? r.ip}</Text></Table.Td>
                  <Table.Td>{r.status}</Table.Td>
                  <Table.Td maw={460} style={{ overflowWrap: "anywhere" }}>{r.reason}</Table.Td>
                  <Table.Td><Text size="xs">{r.path}</Text><Text size="xs" c="dimmed" ff="monospace">{r.request_id}</Text></Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        </Table.ScrollContainer>
      )}
    </Panel>
  );
}
