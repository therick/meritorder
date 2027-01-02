import { Alert, Button, Checkbox, Group, Modal, NumberInput, Select, Stack, Table, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useState } from "react";
import type { Api, StopKind } from "../api";
import { Loading, Panel } from "../components/common";
import { Icon } from "../components/icons";
import { useData } from "../hooks";
import { Person } from "../people";

const KINDS: { value: StopKind; label: string; name: string }[] = [
  { value: "user", label: "A person", name: "Their id or email address" }, { value: "team", label: "A team", name: "Team" },
  { value: "model", label: "A model", name: "Model" }, { value: "backend", label: "A provider (backend)", name: "Backend" },
  { value: "tool_server", label: "A tool server", name: "MCP server" }, { value: "all", label: "Everything", name: "" },
];
const say = (e: unknown) => notifications.show({ color: "red", title: "Not done", message: e instanceof Error ? e.message : String(e) });

function StopForm({ api, onDone }: { api: Api; onDone: () => void }) {
  const [kind, setKind] = useState<StopKind>("user");
  const [name, setName] = useState("");
  const [reason, setReason] = useState("");
  const [minutes, setMinutes] = useState<number | undefined>();
  const [busy, setBusy] = useState(false);
  const k = KINDS.find((x) => x.value === kind)!;
  const go = async () => {
    setBusy(true);
    try { await api.stop({ kind, name: kind === "all" ? "all" : name.trim(), reason: reason.trim() || undefined, minutes }); onDone(); } catch (e) { say(e); } finally { setBusy(false); }
  };
  return (
    <Stack>
      <Select label="What to stop" data={KINDS} value={kind} onChange={(v) => setKind((v ?? "user") as StopKind)} allowDeselect={false} />
      {kind !== "all" && <TextInput label={k.name} value={name} onChange={(e) => setName(e.currentTarget.value)} data-autofocus />}
      <TextInput label="Reason (optional)" description="People whose requests are refused see it" value={reason} onChange={(e) => setReason(e.currentTarget.value)} />
      <NumberInput label="Minutes (optional)" description="It runs again by itself after this long. Empty: until someone lifts it" min={1} allowDecimal={false}
        value={minutes ?? ""} onChange={(v) => setMinutes(v === "" ? undefined : Number(v))} />
      <Text size="sm" c="dimmed">{kind === "model" || kind === "backend" || kind === "tool_server"
        ? "New requests go elsewhere, or are refused if nothing else can take them. Answers under way finish."
        : "New requests are refused on every gateway within seconds, and answers under way are cut. The console keeps working."}</Text>
      <Group justify="flex-end"><Button color="red" loading={busy} disabled={kind !== "all" && !name.trim()} onClick={() => void go()}>
        {kind === "all" ? "Stop everything" : "Stop"}</Button></Group>
    </Stack>
  );
}

function RevokeForm({ api, onDone }: { api: Api; onDone: () => void }) {
  const [who, setWho] = useState<"user" | "team" | "everyone">("user");
  const [name, setName] = useState("");
  const [sure, setSure] = useState(false);
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    try {
      const r = await api.revokeCredentials(who === "everyone" ? { everyone: true } : { [who]: name.trim() });
      notifications.show({ color: "green", title: "Ended", autoClose: 15_000, message: `${r.keys} keys, ${r.sessions} console sessions, ${r.sign_ins} laptop and tool sign-ins.${
        r.not_ended.length ? ` Still working, from the config file: ${r.not_ended.join(", ")}.` : ""}` });
      onDone();
    } catch (e) { say(e); } finally { setBusy(false); }
  };
  return (
    <Stack>
      <Select label="Whose" data={[{ value: "user", label: "A person's" }, { value: "team", label: "A team's" }, { value: "everyone", label: "Everyone's" }]} value={who}
        onChange={(v) => { setWho((v ?? "user") as typeof who); setSure(false); }} allowDeselect={false} />
      {who !== "everyone" && <TextInput label={who === "user" ? "Their id or email address" : "Team"} value={name} onChange={(e) => setName(e.currentTarget.value)} data-autofocus />}
      <Text size="sm" c="dimmed">Every key, console session and laptop sign-in ends, services' keys too. People can sign in again; to keep someone out, disable them on the
        People page. The key or session you are using now stays; your others end too.</Text>
      {who === "everyone" && <Checkbox checked={sure} onChange={(e) => setSure(e.currentTarget.checked)} label="Yes, sign everyone out and end every service's key" />}
      <Group justify="flex-end"><Button color="red" loading={busy} disabled={who === "everyone" ? !sure : !name.trim()} onClick={() => void go()}>End them</Button></Group>
    </Stack>
  );
}

/** Kill switches (stops.py): what's stopped, and the buttons to stop something or end credentials. Admins only. */
export function StopsPanel({ api }: { api: Api }) {
  const res = useData(() => api.stops(), [api], 15_000);
  const [form, setForm] = useState<"stop" | "revoke" | null>(null);
  const rows = res.data?.stops ?? [];
  const all = rows.find((s) => s.kind === "all");
  const done = () => { setForm(null); void res.reload(); };
  const resume = async (kind: StopKind, name: string) => { try { await api.resume(kind, name); await res.reload(); } catch (e) { say(e); } };
  return (
    <>
      {all && <Alert color="red" icon={<Icon name="bad" size={16} />} title="Everything is stopped">By <Person id={all.by} />{all.reason ? `: ${all.reason}` : ""}. Nobody can use a model or a tool until it's lifted.</Alert>}
      <Panel title="Kill switches" flush={rows.length > 0} right={<Group gap="xs">
        <Button size="xs" variant="default" onClick={() => setForm("revoke")}>End keys and sign-ins</Button>
        <Button size="xs" color="red" variant="outline" leftSection={<Icon name="stop" size={12} />} onClick={() => setForm("stop")}>Stop something</Button>
      </Group>}>
        <Loading loading={res.loading && !res.data} error={res.error} rows={1} />
        {res.data && !rows.length && <Text size="sm" c="dimmed">Nothing is stopped. Stop a person, team, model, provider, tool server or everything here; it reaches every gateway within seconds.</Text>}
        {rows.length > 0 && (
          <Table>
            <Table.Thead><Table.Tr><Table.Th>Stopped</Table.Th><Table.Th>By</Table.Th><Table.Th>Since</Table.Th><Table.Th>Until</Table.Th><Table.Th>Reason</Table.Th><Table.Th /></Table.Tr></Table.Thead>
            <Table.Tbody>
              {rows.map((s) => (
                <Table.Tr key={`${s.kind}:${s.name}`}>
                  <Table.Td>{s.kind === "all" ? "Everything" : <>{s.kind === "user" ? <Person id={s.name} /> : s.name}<Text size="xs" c="dimmed">{s.kind.replace("_", " ")}</Text></>}</Table.Td>
                  <Table.Td><Person id={s.by} /></Table.Td>
                  <Table.Td>{new Date(s.at * 1000).toLocaleString()}</Table.Td>
                  <Table.Td>{s.until ? new Date(s.until * 1000).toLocaleString() : "Someone lifts it"}</Table.Td>
                  <Table.Td>{s.reason ?? "–"}</Table.Td>
                  <Table.Td ta="right"><Button size="compact-xs" variant="default" onClick={() => void resume(s.kind, s.name)}>Let it run again</Button></Table.Td>
                </Table.Tr>
              ))}
            </Table.Tbody>
          </Table>
        )}
      </Panel>
      <Modal opened={form === "stop"} onClose={() => setForm(null)} title="Stop something"><StopForm api={api} onDone={done} /></Modal>
      <Modal opened={form === "revoke"} onClose={() => setForm(null)} title="End keys and sign-ins"><RevokeForm api={api} onDone={done} /></Modal>
    </>
  );
}
