/**
 * A container's settings as Docker Desktop's "Optional settings" lay them out (name, ports, volumes,
 * environment), plus restart policy and limits, and an Advanced part (command, entrypoint, networks,
 * labels). Shared by Run (views/images/RunDialog) and Edit (EditContainerDialog).
 */
import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Autocomplete,
  Box,
  Checkbox,
  Chip,
  FormControlLabel,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import AddIcon from "@mui/icons-material/Add";
import RemoveCircleOutlineIcon from "@mui/icons-material/RemoveCircleOutline";
import { useResource } from "../hooks/useResource";
import { LineBreakField } from "./LineBreakField";
import {
  argsText,
  ContainerSettings,
  formatMemory,
  KeyValue,
  NAME_RE,
  NAME_RULE,
  parseMemory,
  SettingsFacts,
  textArgs,
} from "../api/containerEdit";

export function Section({ title, hint, children, onAdd, addLabel }: { title: string; hint?: ReactNode; children: ReactNode; onAdd?: () => void; addLabel?: string }) {
  return (
    <Box sx={{ mt: 2 }}>
      <Stack direction="row" alignItems="center" sx={{ minHeight: 34 }}>
        <Typography variant="h5" sx={{ flex: 1 }}>
          {title}
        </Typography>
        {onAdd && (
          <Tooltip title={addLabel ?? `Add ${title.toLowerCase()}`}>
            <IconButton onClick={onAdd} aria-label={addLabel ?? `Add ${title}`}>
              <AddIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        )}
      </Stack>
      {hint && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          {hint}
        </Typography>
      )}
      <Stack spacing={1}>{children}</Stack>
    </Box>
  );
}

const FromImage = () => (
  <Tooltip title="Comes from the image. You can give it another value; removing it isn't possible (Docker adds the image's back).">
    <Chip label="image" size="small" variant="outlined" sx={{ height: 20, fontSize: 11, color: "text.secondary" }} />
  </Tooltip>
);

function RemoveButton({ label, onClick, disabled, hint }: { label: string; onClick: () => void; disabled?: boolean; hint?: string }) {
  const button = (
    <IconButton onClick={onClick} aria-label={`Remove ${label}`} disabled={disabled}>
      <RemoveCircleOutlineIcon fontSize="small" />
    </IconButton>
  );
  return hint ? (
    <Tooltip title={hint}>
      <span>{button}</span>
    </Tooltip>
  ) : (
    button
  );
}

/** A text field holding its own text while the value is parsed from it (command lines, sizes, alias lists). */
function ParsedField<T>({ value, format, parse, invalid, ...rest }: {
  value: T;
  format: (v: T) => string;
  parse: (text: string) => T;
  invalid?: (v: T) => string | null;
  onValue: (v: T) => void;
  label: string;
  placeholder?: string;
  helperText?: ReactNode;
  disabled?: boolean;
  sx?: object;
  fullWidth?: boolean;
  inputMono?: boolean;
}) {
  const { onValue, helperText, inputMono, ...field } = rest;
  const [text, setText] = useState(() => format(value));
  // Follow a value set from outside (e.g. "Use image default"), not our own parse of the text.
  useEffect(() => {
    if (JSON.stringify(parse(text)) !== JSON.stringify(value)) setText(format(value));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value]);
  const error = invalid?.(parse(text)) ?? null;
  return (
    <LineBreakField
      {...field}
      value={text}
      error={!!error}
      helperText={error ?? helperText}
      onText={(t) => {
        setText(t);
        onValue(parse(t));
      }}
      InputProps={inputMono ? { sx: { fontFamily: "monospace", fontSize: 13 } } : undefined}
    />
  );
}

function KeyValueRows({ rows, onChange, keyLabel, what, canRemoveFromImage = false }: {
  rows: KeyValue[];
  onChange: (rows: KeyValue[]) => void;
  keyLabel: string;
  what: string;
  canRemoveFromImage?: boolean;
}) {
  const set = (i: number, patch: Partial<KeyValue>) => onChange(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  return (
    <>
      {rows.map((r, i) => (
        <Stack key={i} direction="row" spacing={1} alignItems="center">
          <TextField label={keyLabel} value={r.key} disabled={r.fromImage} onChange={(e) => set(i, { key: e.target.value })} sx={{ flex: 1 }} />
          <LineBreakField label="Value" value={r.value} onText={(t) => set(i, { value: t })} sx={{ flex: 1 }} />
          {r.fromImage && <FromImage />}
          <RemoveButton
            label={what}
            onClick={() => onChange(rows.filter((_, j) => j !== i))}
            disabled={r.fromImage && !canRemoveFromImage}
            hint={r.fromImage && !canRemoveFromImage ? "From the image: change its value instead" : undefined}
          />
        </Stack>
      ))}
    </>
  );
}

const RESTART = [
  { value: "no", label: "Don't restart" },
  { value: "on-failure", label: "On failure" },
  { value: "unless-stopped", label: "Unless stopped" },
  { value: "always", label: "Always" },
];

export function ContainerSettingsForm({ value, onChange, mode, facts, imageField, disabled }: {
  value: ContainerSettings;
  onChange: (v: ContainerSettings) => void;
  mode: "run" | "edit";
  /** Edit: the container's facts (image defaults, network mode, ...). */
  facts?: SettingsFacts | null;
  /** Edit: the image field, made by the dialog (it knows the engine's images). */
  imageField?: ReactNode;
  disabled?: boolean;
}) {
  const set = <K extends keyof ContainerSettings>(k: K, v: ContainerSettings[K]) => onChange({ ...value, [k]: v });
  const nets = useResource<{ name: string; builtin: boolean; driver: string | null }[]>("/networks", ["network"]);
  const networkNames = useMemo(() => (nets.data ?? []).map((n) => n.name).filter((n) => n !== "host" && n !== "none"), [nets.data]);
  const published = new Set(value.ports.map((p) => (p.container.includes("/") ? p.container : `${p.container}/tcp`)));
  const unpublished = mode === "edit" ? (facts?.exposed ?? []).filter((p) => !published.has(p)) : [];
  const nameError = value.name && !NAME_RE.test(value.name.trim()) ? NAME_RULE : null;
  const networksEditable = facts ? facts.networksEditable : true;
  const imageCmd = facts?.imageCmd ?? null;
  const imageEntrypoint = facts?.imageEntrypoint ?? null;
  const noEntrypoint = value.entrypoint?.length === 0;
  const live = mode === "edit" ? "Changes here apply without restarting the container." : undefined;

  return (
    <Box component="fieldset" disabled={disabled} sx={{ border: 0, p: 0, m: 0, minWidth: 0 }}>
      <TextField
        fullWidth
        label="Container name"
        placeholder={mode === "run" ? "A random name is generated if left empty" : undefined}
        value={value.name}
        error={!!nameError || (mode === "edit" && !value.name.trim())}
        helperText={nameError ?? (mode === "edit" && !value.name.trim() ? "A container needs a name" : undefined)}
        onChange={(e) => set("name", e.target.value)}
      />
      {imageField}

      <Section
        title="Ports"
        hint={mode === "run" ? "Leave the host port empty to not publish an exposed port; enter 0 for a random port." : "Leave the host port empty for a random one."}
        onAdd={() => set("ports", [...value.ports, { container: "", host: "" }])}
      >
        {value.ports.map((p, i) => (
          <Stack key={i} direction="row" spacing={1} alignItems="center">
            {p.hostIp ? <Chip label={p.hostIp} size="small" title="Published on this address only" /> : null}
            <TextField
              label="Host port"
              value={p.host}
              placeholder={mode === "edit" ? "random" : undefined}
              helperText={p.actual && !p.host ? `now ${p.actual}` : undefined}
              onChange={(e) => set("ports", value.ports.map((x, j) => (j === i ? { ...x, host: e.target.value.replace(/[^0-9]/g, "") } : x)))}
              sx={{ width: 140 }}
            />
            <Typography color="text.secondary">:</Typography>
            <TextField
              label="Container port"
              value={p.container}
              disabled={p.fixed}
              onChange={(e) => set("ports", value.ports.map((x, j) => (j === i ? { ...x, container: e.target.value } : x)))}
              placeholder="80 or 53/udp"
              sx={{ flex: 1 }}
            />
            {!p.fixed ? <RemoveButton label="port" onClick={() => set("ports", value.ports.filter((_, j) => j !== i))} /> : <Box sx={{ width: 34 }} />}
          </Stack>
        ))}
        {unpublished.length > 0 && (
          <Stack direction="row" spacing={0.75} alignItems="center" useFlexGap flexWrap="wrap">
            <Typography variant="body2" color="text.secondary">
              Exposed by the image:
            </Typography>
            {unpublished.map((p) => (
              <Chip key={p} label={p} size="small" icon={<AddIcon />} onClick={() => set("ports", [...value.ports, { container: p, host: "" }])} />
            ))}
          </Stack>
        )}
      </Section>

      <Section
        title="Volumes"
        hint="Volume name, Linux path, or Windows path (C:\… is mapped automatically)."
        onAdd={() => set("volumes", [...value.volumes, { source: "", target: "", readOnly: false }])}
      >
        {value.volumes.map((v, i) => {
          const special = v.kind === "anonymous" || v.kind === "tmpfs";
          return (
            <Stack key={i} direction="row" spacing={1} alignItems="center">
              <TextField
                label="Host path / volume"
                value={v.kind === "tmpfs" ? "tmpfs (in memory)" : v.kind === "anonymous" ? "anonymous volume, kept" : v.source}
                disabled={special}
                placeholder={v.fixed ? "anonymous volume" : undefined}
                InputLabelProps={v.fixed ? { shrink: true } : undefined}
                title={v.kind === "anonymous" ? v.source : undefined}
                onChange={(e) => set("volumes", value.volumes.map((x, j) => (j === i ? { ...x, source: e.target.value } : x)))}
                sx={{ flex: 1 }}
              />
              <TextField
                label="Container path"
                value={v.target}
                disabled={special || v.fixed}
                helperText={v.options || undefined}
                onChange={(e) => set("volumes", value.volumes.map((x, j) => (j === i ? { ...x, target: e.target.value } : x)))}
                sx={{ flex: 1 }}
              />
              <FormControlLabel
                control={<Checkbox size="small" checked={v.readOnly} onChange={(e) => set("volumes", value.volumes.map((x, j) => (j === i ? { ...x, readOnly: e.target.checked } : x)))} />}
                label="RO"
              />
              <RemoveButton
                label="volume"
                onClick={() => set("volumes", value.volumes.filter((_, j) => j !== i))}
                hint={v.fixed ? "The image declares this volume: without the row Docker still makes an anonymous one" : v.kind === "anonymous" ? "Without it the container gets a new, empty anonymous volume there (the old one stays on the engine)" : undefined}
              />
            </Stack>
          );
        })}
      </Section>

      <Section title="Environment variables" onAdd={() => set("env", [...value.env, { key: "", value: "" }])} addLabel="Add variable">
        <KeyValueRows rows={value.env} onChange={(env) => set("env", env)} keyLabel="Variable" what="variable" />
      </Section>

      <Section title="Restart policy and limits" hint={live}>
        <Stack direction="row" spacing={1} alignItems="flex-start">
          <TextField
            select
            label="Restart policy"
            value={value.restart.name || "no"}
            onChange={(e) => set("restart", { ...value.restart, name: e.target.value })}
            sx={{ flex: 1 }}
            helperText={facts?.autoRemove ? "Removed when it stops (--rm): Docker allows no restart policy" : undefined}
          >
            {RESTART.map((r) => (
              <MenuItem key={r.value} value={r.value}>
                {r.label}
              </MenuItem>
            ))}
          </TextField>
          {value.restart.name === "on-failure" && (
            <TextField
              label="Max retries"
              value={value.restart.maxRetries || ""}
              placeholder="unlimited"
              onChange={(e) => set("restart", { ...value.restart, maxRetries: Number(e.target.value.replace(/[^0-9]/g, "")) || 0 })}
              sx={{ width: 120 }}
            />
          )}
        </Stack>
        <Stack direction="row" spacing={1} alignItems="flex-start">
          <ParsedField
            label="Memory limit"
            placeholder="none, e.g. 512m or 2g"
            value={value.memory}
            format={formatMemory}
            parse={parseMemory}
            invalid={(v) => (Number.isNaN(v) ? "A size like 512m or 2g" : v > 0 && v < 6 * 1024 ** 2 ? "At least 6m" : null)}
            onValue={(v) => set("memory", v)}
            sx={{ flex: 1 }}
          />
          <ParsedField
            label="CPUs"
            placeholder="none, e.g. 1.5"
            value={value.cpus}
            format={(v) => (v ? String(v) : "")}
            parse={(t) => (t.trim() ? Number(t.replace(",", ".")) : 0)}
            invalid={(v) => (Number.isNaN(v) || v < 0 ? "A number of CPUs, e.g. 0.5 or 2" : null)}
            onValue={(v) => set("cpus", v)}
            helperText={facts?.cpuSource === "quota" ? "Set by CPU quota; a change recreates the container" : undefined}
            sx={{ flex: 1 }}
          />
        </Stack>
      </Section>

      <Accordion disableGutters variant="outlined" sx={{ mt: 2, "&:before": { display: "none" } }}>
        <AccordionSummary expandIcon={<ExpandMoreIcon />}>
          <Typography variant="h5">Advanced: command, networks, labels</Typography>
        </AccordionSummary>
        <AccordionDetails>
          <Stack spacing={1.5}>
            <ParsedField
              fullWidth
              inputMono
              label="Command"
              value={value.cmd}
              format={argsText}
              parse={textArgs}
              onValue={(v) => set("cmd", v)}
              placeholder={value.entrypoint ? "none" : imageCmd ? argsText(imageCmd) : "the image's"}
              helperText={value.cmd === null ? (value.entrypoint ? "Empty: no arguments (the entrypoint is changed)" : "Empty: the image's command") : undefined}
            />
            <ParsedField
              fullWidth
              inputMono
              label="Entrypoint"
              value={value.entrypoint}
              format={argsText}
              parse={textArgs}
              onValue={(v) => set("entrypoint", v)}
              disabled={noEntrypoint}
              placeholder={noEntrypoint ? "none" : imageEntrypoint ? argsText(imageEntrypoint) : "the image's (none)"}
              helperText={value.entrypoint === null ? "Empty: the image's entrypoint" : undefined}
            />
            {(imageEntrypoint || noEntrypoint) && (
              <FormControlLabel
                control={<Checkbox size="small" checked={noEntrypoint} onChange={(e) => set("entrypoint", e.target.checked ? [] : null)} />}
                label="No entrypoint: run the command directly, not through the image's"
              />
            )}
          </Stack>

          {networksEditable ? (
            <Section title="Networks" onAdd={() => set("networks", [...value.networks, { name: "", aliases: [] }])} addLabel="Add network">
              {value.networks.map((n, i) => (
                <Stack key={i} direction="row" spacing={1} alignItems="flex-start">
                  <Autocomplete
                    freeSolo
                    options={networkNames.filter((x) => x === n.name || !value.networks.some((m) => m.name === x))}
                    value={n.name}
                    onInputChange={(_e, v) => set("networks", value.networks.map((x, j) => (j === i ? { ...x, name: v } : x)))}
                    renderInput={(params) => <TextField {...params} label="Network" />}
                    sx={{ flex: 1 }}
                  />
                  <ParsedField
                    label="Aliases"
                    placeholder="comma separated"
                    value={n.aliases}
                    format={(a) => a.join(", ")}
                    parse={(t) => t.split(",").map((s) => s.trim()).filter(Boolean)}
                    onValue={(aliases) => set("networks", value.networks.map((x, j) => (j === i ? { ...x, aliases } : x)))}
                    sx={{ flex: 1 }}
                  />
                  <RemoveButton label="network" onClick={() => set("networks", value.networks.filter((_, j) => j !== i))} />
                </Stack>
              ))}
              {mode === "run" && value.networks.length === 0 && (
                <Typography variant="body2" color="text.secondary">
                  The default bridge network.
                </Typography>
              )}
            </Section>
          ) : (
            <Section title="Networks">
              <Typography variant="body2" color="text.secondary">
                Network mode <code>{facts?.networkMode}</code>: the container uses another's network or the host's, which can't be changed here.
              </Typography>
            </Section>
          )}

          <Section title="Labels" onAdd={() => set("labels", [...value.labels, { key: "", value: "" }])} addLabel="Add label">
            <KeyValueRows rows={value.labels} onChange={(labels) => set("labels", labels)} keyLabel="Label" what="label" />
          </Section>
        </AccordionDetails>
      </Accordion>
    </Box>
  );
}

/** Whether the form can be sent: names, ports and sizes readable. */
export function settingsProblem(v: ContainerSettings, mode: "run" | "edit"): string | null {
  if (mode === "edit" && !v.name.trim()) return "A container needs a name";
  if (v.name.trim() && !NAME_RE.test(v.name.trim())) return NAME_RULE;
  if (Number.isNaN(v.memory)) return "The memory limit isn't a size";
  if (v.memory > 0 && v.memory < 6 * 1024 ** 2) return "The memory limit must be at least 6m";
  if (Number.isNaN(v.cpus) || v.cpus < 0) return "CPUs must be a number";
  if (v.ports.some((p) => p.container.trim() && !/^\d+(\/(tcp|udp|sctp))?$/.test(p.container.trim()))) return "A container port is a number, e.g. 80 or 53/udp";
  if (v.volumes.some((x) => x.target.trim() && !x.target.trim().startsWith("/"))) return "A container path starts with /";
  if (v.volumes.some((x) => x.target.trim() && !x.source.trim() && x.kind !== "anonymous" && x.kind !== "tmpfs" && !(mode === "run" && x.fixed))) return "A volume needs a host path or volume name";
  if (v.entrypoint?.length === 0 && !v.cmd) return "Without an entrypoint the container needs a command";
  if (v.env.some((e) => e.key.includes("="))) return "A variable name can't contain =";
  if (v.networks.some((n) => !n.name.trim())) return "Choose a network or remove the empty row";
  return null;
}
