import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Alert, Box, Button, Chip, CircularProgress, IconButton, Link, Paper, Stack, Tab, Table, TableBody, TableCell, TableHead, TableRow, Tabs, Tooltip, Typography } from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import StopIcon from "@mui/icons-material/Stop";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import PauseIcon from "@mui/icons-material/Pause";
import RestartAltIcon from "@mui/icons-material/RestartAlt";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import RefreshIcon from "@mui/icons-material/Refresh";
import ViewInArOutlinedIcon from "@mui/icons-material/ViewInArOutlined";
import ArrowRightAltIcon from "@mui/icons-material/ArrowRightAlt";
import SearchOffIcon from "@mui/icons-material/SearchOff";
import CameraAltOutlinedIcon from "@mui/icons-material/CameraAltOutlined";
import TuneOutlinedIcon from "@mui/icons-material/TuneOutlined";
import { RenameableName } from "../../components/RenameContainer";
import { openEditContainer } from "../../components/EditContainerDialog";
import { editUnavailable } from "../../api/containerEdit";
import type { Container } from "../../api/types";
import { api } from "../../api/ddclient";
import { useEngine } from "../../hooks/useEngine";
import { useActions, usePending } from "../../hooks/useActions";
import { href, navigate } from "../../hooks/useRoute";
import { CopyableId, EmptyState, PortLinks, StatusDot, stateColor } from "../../components/common";
import { KeepAliveTabs } from "../../components/KeepAliveTabs";
import { JsonTree } from "../../components/JsonTree";
import { LogViewer } from "../../components/logs/LogViewer";
import { ShellView } from "../../components/shell/ShellView";
import { FileBrowser, containerFsApi } from "../../components/FileBrowser";
import { StatsTab } from "./StatsTab";
import { HealthTab } from "./HealthTab";
import { formatBytes, relativeTime, onWindows } from "../../utils/format";
import { snapshotSize } from "../../api/snapshots";
import { isActive, statusLabel } from "./model";

export const CONTAINER_TABS = [
  { key: "logs", label: "Logs" },
  { key: "inspect", label: "Inspect" },
  { key: "mounts", label: "Bind mounts" },
  { key: "exec", label: "Exec" },
  { key: "files", label: "Files" },
  { key: "stats", label: "Stats" },
  { key: "health", label: "Health" }, // only shown for containers with a health check
] as const;

export function findContainer(list: Container[] | null, ref: string): Container | undefined {
  return list?.find((c) => c.id === ref) ?? list?.find((c) => c.name === ref) ?? list?.find((c) => c.id.startsWith(ref));
}

function Header({ c }: { c: Container }) {
  const { containerAction, deleteContainers, copyRunCommand } = useActions();
  const pending = usePending().get(c.id);
  const active = isActive(c.state);
  const paused = c.state === "paused";
  const back = c.project ? () => navigate("projects", c.project!) : () => navigate("containers");

  const btn = (title: string, icon: JSX.Element, onClick: () => void, opts: { disabled?: boolean; danger?: boolean } = {}) => (
    <Tooltip title={title}>
      <span>
        <IconButton
          aria-label={title}
          onClick={onClick}
          disabled={!!pending || opts.disabled}
          sx={{ border: 1, borderColor: "divider", borderRadius: 1, color: opts.danger ? "error.main" : undefined }}
        >
          {icon}
        </IconButton>
      </span>
    </Tooltip>
  );

  return (
    <Stack direction="row" alignItems="flex-start" spacing={1.5} useFlexGap flexWrap="wrap" sx={{ mb: 1, "& > :last-child": { ml: "auto" } }}>
      <Tooltip title={c.project ? `Back to ${c.project}` : "Back to containers"}>
        <IconButton onClick={back} aria-label="Back" sx={{ mt: 0.25 }}>
          <ArrowBackIcon />
        </IconButton>
      </Tooltip>
      <ViewInArOutlinedIcon sx={{ fontSize: 32, color: stateColor(c.state, c.health), mt: 0.25 }} />
      <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
        <Stack direction="row" alignItems="center" spacing={1.5} useFlexGap flexWrap="wrap">
          <RenameableName c={c} />
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <StatusDot state={c.state} health={c.health} size={8} />
            <Typography variant="body1" color="text.secondary" noWrap>
              {statusLabel(c)}
              {c.state === "running" && c.startedAt ? ` (${relativeTime(c.startedAt)})` : ""}
            </Typography>
          </Stack>
          {pending && <CircularProgress size={16} />}
        </Stack>
        <Stack direction="row" alignItems="center" spacing={2} sx={{ mt: 0.5, flexWrap: "wrap" }} useFlexGap>
          <CopyableId id={c.id} />
          <Link href={href("images", c.image)} underline="hover" sx={{ fontSize: 13 }}>
            {c.image}
          </Link>
          {c.project && (
            <Typography variant="body2" color="text.secondary">
              Project{" "}
              <Link href={href("projects", c.project)} underline="hover">
                {c.project}
              </Link>
              {c.service ? ` · service ${c.service}` : ""}
            </Typography>
          )}
          <PortLinks ports={c.ports} max={6} />
        </Stack>
      </Box>
      <Stack direction="row" spacing={1} alignItems="center">
        {paused
          ? btn("Resume", <PlayArrowIcon fontSize="small" />, () => void containerAction(c, "unpause"))
          : btn("Pause", <PauseIcon fontSize="small" />, () => void containerAction(c, "pause"), { disabled: c.state !== "running" })}
        {active
          ? btn("Stop", <StopIcon fontSize="small" />, () => void containerAction(c, "stop"))
          : btn("Start", <PlayArrowIcon fontSize="small" />, () => void containerAction(c, "start"))}
        {btn("Restart", <RestartAltIcon fontSize="small" />, () => void containerAction(c, "restart"))}
        {btn(editUnavailable(c) ?? "Edit settings", <TuneOutlinedIcon fontSize="small" />, () => openEditContainer({ id: c.id, name: c.name }), { disabled: !!editUnavailable(c) })}
        {btn(onWindows ? "Copy docker run command (PowerShell)" : "Copy docker run command", <ContentCopyIcon fontSize="small" />, () => void copyRunCommand(c))}
        {btn("Delete", <DeleteOutlineIcon fontSize="small" />, () => void deleteContainers([c]).then((ok) => ok && back()), { danger: true })}
      </Stack>
    </Stack>
  );
}

function InspectTab({ id, stateKey }: { id: string; stateKey: string }) {
  const [data, setData] = useState<unknown>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const load = useCallback(() => {
    setLoading(true);
    api
      .get(`/containers/${id}`)
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e) => setError((e as Error).message))
      .finally(() => setLoading(false));
  }, [id]);
  // Refresh when the container's state changes (started, stopped, …).
  useEffect(load, [load, stateKey]);
  if (error) return <Alert severity="error">{error}</Alert>;
  if (!data) return <CircularProgress size={24} />;
  return (
    <Box sx={{ position: "relative", display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      <Tooltip title="Refresh">
        <IconButton onClick={load} disabled={loading} sx={{ position: "absolute", right: 90, top: 0 }} aria-label="Refresh inspect data">
          <RefreshIcon fontSize="small" />
        </IconButton>
      </Tooltip>
      <JsonTree data={data} />
    </Box>
  );
}

function MountsTab({ c }: { c: Container }) {
  if (c.mounts.length === 0) {
    return (
      <EmptyState title="No mounts">
        <Typography variant="body1">This container has no bind mounts or volumes.</Typography>
      </EmptyState>
    );
  }
  return (
    <Paper variant="outlined" sx={{ overflowX: "auto" }}>
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell>Type</TableCell>
            <TableCell>Source</TableCell>
            <TableCell />
            <TableCell>Destination</TableCell>
            <TableCell>Mode</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {c.mounts.map((m) => (
            <TableRow key={m.destination}>
              <TableCell sx={{ textTransform: "capitalize" }}>{m.type}</TableCell>
              <TableCell sx={{ fontFamily: "monospace", wordBreak: "break-all" }}>
                {m.type === "volume" && m.name ? (
                  <Link href={href("volumes", m.name)} underline="hover">
                    {m.name}
                  </Link>
                ) : (
                  m.source
                )}
              </TableCell>
              <TableCell sx={{ width: 32, px: 0, color: "text.secondary" }}>
                <ArrowRightAltIcon fontSize="small" />
              </TableCell>
              <TableCell sx={{ fontFamily: "monospace", wordBreak: "break-all" }}>{m.destination}</TableCell>
              <TableCell>{m.rw ? "Read / write" : "Read only"}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Paper>
  );
}

const STOPPED_CANNOT = {
  delete: "Docker can't delete files in a stopped container. Start it to delete.",
  chmodRecursive: "In a stopped container permissions change one entry at a time. Start it to change a whole folder.",
};

/** The Files tab. The browser stays mounted while a file in it has unsaved changes, whatever the container
 *  does meanwhile (a restart policy, `compose up` elsewhere): only its listing is read again. */
function FilesTab({ c, gone, editing, onEditing }: { c: Container; gone: boolean; editing: boolean; onEditing: (editing: boolean) => void }) {
  const live = !gone && (c.state === "running" || c.state === "paused");
  // Stopped (exited / never started): its files come from a snapshot, changes go into the container.
  const stopped = !gone && (c.state === "exited" || c.state === "created");
  const run = `${c.id}:${c.startedAt ?? ""}`;
  // Before the first snapshot of a stopped container whose changes are large: ask (it copies them).
  const [asked, setAsked] = useState<{ run: string; size: number | "ok" } | null>(null);
  const size = asked?.run === run ? asked.size : null;
  useEffect(() => {
    if (!stopped) return setAsked(null);
    let stop = false;
    snapshotSize(c.id)
      .then((s) => !stop && setAsked({ run, size: s.large && s.sizeRw ? s.sizeRw : "ok" }))
      .catch(() => !stop && setAsked({ run, size: "ok" }));
    return () => {
      stop = true;
    };
  }, [stopped, run, c.id]);
  // A container without a shell: its files are reached through Pierside's helper (the backend says so).
  const [viaHelper, setViaHelper] = useState(false);
  const fs = useMemo(
    () => ({
      ...containerFsApi(c.id),
      onResult: (r: unknown) => {
        if (r && typeof r === "object" && (r as { via?: string }).via === "helper") setViaHelper(true);
      },
    }),
    [c.id],
  );
  const ready = live || (stopped && size === "ok");
  // What the listing was read from; kept until the next one can be read.
  const version = useRef("");
  if (ready) version.current = `${live ? "live" : "stopped"}:${run}`;

  const notice = gone
    ? "This container was removed. Your unsaved changes are still here: copy them if you need them, they can't be saved into it any more."
    : c.state === "paused"
      ? "The container is paused: opening, saving and other file actions work again once it is resumed. Unsaved changes are kept."
      : editing && !live
        ? `The container ${stopped ? "has stopped" : "isn't running"}. Your unsaved changes are kept${stopped ? ": Save writes them into the stopped container" : ""}.`
        : null;

  return (
    <>
      {notice && (
        <Alert severity={gone ? "warning" : "info"} sx={{ mb: 1, py: 0 }}>
          {notice}
        </Alert>
      )}
      {ready || editing ? (
        <FileBrowser
          fs={fs}
          version={version.current}
          onEditing={onEditing}
          cannot={stopped ? STOPPED_CANNOT : undefined}
          toolbar={
            stopped ? (
              <Tooltip title="The container is stopped. Pierside shows its files from a snapshot (a copy it removes later) and writes your changes into the container while it stays stopped. Deleting needs it running.">
                <Chip size="small" variant="outlined" icon={<CameraAltOutlinedIcon />} label="Stopped: read from a snapshot" sx={{ ml: 1 }} />
              </Tooltip>
            ) : (
              viaHelper && (
                <Tooltip title="This container has no shell. Pierside reaches its files with its own tools from a helper container that shares its processes, as root: what you see is what the container sees, its tmpfs included. New files get the container's user.">
                  <Chip size="small" variant="outlined" icon={<ViewInArOutlinedIcon />} label="No shell: through Pierside's helper" sx={{ ml: 1 }} />
                </Tooltip>
              )
            )
          }
        />
      ) : !stopped ? (
        <EmptyState title="The container isn't running">
          <Typography variant="body1">Start it to browse its filesystem.</Typography>
        </EmptyState>
      ) : typeof size !== "number" ? (
        <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
          <CircularProgress size={24} />
        </Box>
      ) : (
        <EmptyState title="The container is stopped">
          <Typography variant="body1" sx={{ mb: 2 }}>
            Pierside shows a stopped container's files from a snapshot, which copies everything it changed: {formatBytes(size)} here. That takes a while and needs as much disk
            space; the copy is removed a minute after you leave.
          </Typography>
          <Button variant="contained" startIcon={<CameraAltOutlinedIcon />} onClick={() => setAsked({ run, size: "ok" })}>
            Browse its files
          </Button>
        </EmptyState>
      )}
    </>
  );
}

export function ContainerDetail({ id, tab }: { id: string; tab?: string }) {
  const { containers } = useEngine();
  const { containerAction } = useActions();
  const found = findContainer(containers, id);
  // Removed (or recreated under another id) while a file in it is being edited: kept until that is settled.
  const [editing, setEditing] = useState(false);
  const last = useRef(found);
  if (found) last.current = found;
  const c = found ?? (editing ? last.current : undefined);
  const live = !!found && (found.state === "running" || found.state === "paused");
  // Stopped (exited / never started): a snapshot shell instead of an exec.
  const stopped = found?.state === "exited" || found?.state === "created";
  const tabs = CONTAINER_TABS.filter((t) => t.key !== "health" || c?.health);
  const active = tabs.some((t) => t.key === tab) ? tab! : "logs";

  if (!c) {
    return (
      <EmptyState icon={<SearchOffIcon sx={{ fontSize: 48 }} />} title="Container not found">
        <Typography variant="body1" sx={{ mb: 2 }}>
          It may have been removed.
        </Typography>
        <Button variant="contained" onClick={() => navigate("containers")}>
          Back to containers
        </Button>
      </EmptyState>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      <Header c={c} />
      <Tabs variant="scrollable" scrollButtons="auto" allowScrollButtonsMobile value={active} onChange={(_, v) => navigate("containers", id, v)} sx={{ borderBottom: 1, borderColor: "divider", mb: 2 }}>
        {tabs.map((t) => (
          <Tab
            key={t.key}
            value={t.key}
            label={
              t.key === "health" ? (
                <Stack direction="row" spacing={0.75} alignItems="center">
                  <StatusDot state={c.state} health={c.health} size={8} />
                  <span>Health</span>
                </Stack>
              ) : (
                t.label
              )
            }
          />
        ))}
      </Tabs>
      <KeepAliveTabs
        active={active}
        panels={{
          logs: (visible) => <LogViewer path={`/ws/logs/container/${c.id}`} params={{ tail: "5000" }} downloadName={c.name} active={visible} />,
          inspect: () => <InspectTab id={c.id} stateKey={`${c.state}:${c.startedAt}`} />,
          mounts: () => <MountsTab c={c} />,
          // Paused keeps the shell session and the file browser (with any unsaved edit); they carry on after Resume.
          exec: (visible) => (
            <ShellView
              containerId={c.id}
              target={c}
              running={live}
              paused={c.state === "paused"}
              active={visible}
              onStart={() => void containerAction(c, "start")}
              canSnapshot={stopped}
            />
          ),
          files: () => <FilesTab c={c} gone={!found} editing={editing} onEditing={setEditing} />,
          stats: () => <StatsTab containerId={c.id} running={c.state === "running"} />,
          health: (visible) => <HealthTab id={c.id} active={visible} />,
        }}
      />
    </Box>
  );
}
