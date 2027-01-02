import { Anchor, Group, MultiSelect, Paper, Select, SimpleGrid, Stack, Switch, Text, Textarea, Title } from "@mantine/core";
import type { Doc } from "../../api";
import { Txt, lbl, setIn } from "./fields";
import { HELP_PAGE as H } from "./help";

const TOOLS = [
  { value: "claude-code", label: "Claude Code" },
  { value: "codex", label: "Codex" },
  { value: "pi", label: "pi" },
  { value: "other", label: "Another app" },
];
const ALL = TOOLS.map((t) => t.value);

/** The page to send to the people who use the gateway: GET /help. */
export function HelpEditor({ draft, setDraft }: { draft: Doc; setDraft: (d: Doc) => void }) {
  const help: Doc = draft.help ?? {};
  const set = (key: string, v: unknown) => setDraft(setIn(draft, ["help", key], v));
  const on = help.enabled !== false;
  return (
    <Stack gap="md" maw={980}>
      <Paper>
        <Group justify="space-between" mb="xs">
          <Title order={4} fz="sm">Help page for everyone who uses the gateway</Title>
          <Switch label="Enabled" checked={on} onChange={(e) => set("enabled", e.currentTarget.checked ? undefined : false)} />
        </Group>
        <Text size="sm" c="dimmed" mb="sm">
          One link to send to everyone: how to start with each tool, what's recorded, and what each message means.
          {" "}<Anchor href="/help" target="_blank" size="sm">Open the page</Anchor> to see it as they do, or to save it as a PDF. Anyone who can reach
          the gateway can read it without signing in, so write nothing private here.
        </Text>
        {on && (
          <Stack gap="md">
            <SimpleGrid cols={{ base: 1, sm: 2 }}>
              <Txt label="Company name" value={help.company} onChange={(v) => set("company", v)} placeholder="Acme" help={H.company} />
              <Txt label="Who to ask" value={help.contact} onChange={(v) => set("contact", v)} placeholder="ai-help@example.com" help={H.contact} />
              <Select {...lbl("Laptops", H.laptops)} value={help.laptops ?? "self"} allowDeselect={false}
                data={[{ value: "self", label: "People set up their own" }, { value: "managed", label: "IT has set up Claude Code for them" }]}
                onChange={(v) => set("laptops", v === "self" ? undefined : v)} />
              <MultiSelect {...lbl("Tools to show", H.tools)} data={TOOLS} value={help.tools ?? ALL}
                error={help.tools?.length === 0 ? "Choose at least one" : undefined}
                onChange={(v) => set("tools", v.length === ALL.length ? undefined : ALL.filter((t) => v.includes(t)))} />
            </SimpleGrid>
            <Textarea {...lbl("A note of your own", H.note)} value={help.note ?? ""} autosize minRows={2} maxRows={8} maxLength={2000}
              onChange={(e) => set("note", e.currentTarget.value || undefined)} />
            <Txt label="Install command" value={help.install} onChange={(v) => set("install", v)} mono help={H.install}
              placeholder="uv tool install git+https://github.com/therick/meritorder" />
          </Stack>
        )}
      </Paper>
    </Stack>
  );
}
