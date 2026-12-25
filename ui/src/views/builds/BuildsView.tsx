/**
 * Builds: the builds of the active engine, from BuildKit's own history (terminal builds too) and the runs
 * Pierside started, with New build / Bake, Rebuild, and the build cache. api/builds.ts does the work.
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  IconButton,
  LinearProgress,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Paper,
  Select,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import ReplayIcon from "@mui/icons-material/Replay";
import RefreshIcon from "@mui/icons-material/Refresh";
import MoreVertIcon from "@mui/icons-material/MoreVert";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import ArticleOutlinedIcon from "@mui/icons-material/ArticleOutlined";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import StopCircleOutlinedIcon from "@mui/icons-material/StopCircleOutlined";
import CleaningServicesOutlinedIcon from "@mui/icons-material/CleaningServicesOutlined";
import ConstructionOutlinedIcon from "@mui/icons-material/ConstructionOutlined";
import { api } from "../../api/ddclient";
import {
  buildUnavailable,
  canBuild,
  cliLine,
  commandArgs,
  mergeRows,
  onBuildEnded,
  removeRecord,
  stopBuild,
  useBuilds,
  useLiveBuilds,
  type BuildRow,
  type BuildsData,
} from "../../api/builds";
import { shortImage } from "../../api/buildParse";
import { useColumnLayout } from "../../components/table/useColumnLayout";
import { usePersistentState } from "../../hooks/usePersistentState";
import { href, navigate } from "../../hooks/useRoute";
import { EmptyState, PageHeader, SearchField } from "../../components/common";
import { useFeedback } from "../../components/Feedback";
import { copyText, formatBytes, relativeTime, shellFor } from "../../utils/format";
import { openBuild } from "./BuildDialog";
import { BuildStatus, formatDuration, useActiveEngine } from "./common";

type Filter = "all" | "pierside" | "failed";

/** Rebuild, copy the command, delete: shared by the list and a build's page. */
export function useBuildActions(data: BuildsData) {
  const { toast, confirm } = useFeedback();
  const engine = useActiveEngine();
  const recipeOf = (row: BuildRow) => row.live?.recipe ?? row.run?.recipe ?? null;

  const rebuild = (row: BuildRow, change = false) => {
    const recipe = recipeOf(row);
    if (!row.kind || !recipe) return;
    openBuild({ kind: row.kind, recipe, direct: !change });
  };

  const copyCommand = (row: BuildRow) => {
    const recipe = recipeOf(row);
    if (!row.kind || !recipe || !data.facts) return;
    const line = cliLine(commandArgs(row.kind, recipe, data.facts), shellFor(engine?.type), row.kind === "bake" ? recipe.folder : "");
    void copyText(line).then(() => toast("success", "Command copied", { keep: false }));
  };

  const remove = async (row: BuildRow): Promise<boolean> => {
    const ok = await confirm({
      title: "Delete this build's record?",
      message: `The record of ${row.name}${row.records.length ? " is removed from BuildKit's history" : ""}${row.run ? " and Pierside forgets its options and log" : ""}. Images it built stay.`,
      confirmLabel: "Delete",
      destructive: true,
    });
    if (!ok) return false;
    const problems: string[] = [];
    if (row.run) await api.del(`/builds/runs/${row.run.id}`).catch((e) => problems.push((e as Error).message));
    if (row.records.length && engine && data.facts && canBuild(engine.type)) {
      for (const r of row.records) await removeRecord(engine.type, data.facts.builder, r.ref).catch((e) => problems.push((e as Error).message));
    }
    if (problems.length) toast("error", problems.join("; "));
    else toast("success", `Build record deleted`);
    data.reload();
    return problems.length === 0;
  };

  return { rebuild, copyCommand, remove, canRebuild: (row: BuildRow) => !!row.kind && !!recipeOf(row) && canBuild(engine?.type) && row.status !== "running" };
}

function useBuildCache() {
  const [cache, setCache] = useState<{ size: number; reclaimable: number } | null>(null);
  const engine = useActiveEngine();
  const load = useCallback(() => {
    void api.get<{ size: number; reclaimable: number }>("/builds/cache").then(setCache, () => setCache(null));
  }, []);
  useEffect(load, [load, engine?.id]);
  useEffect(() => onBuildEnded(load), [load]);
  return { cache, reload: load };
}

function StepsCell({ row }: { row: BuildRow }) {
  const s = row.steps;
  if (row.status === "running" && row.live) {
    const c = row.live.progress.counts();
    return (
      <Box sx={{ minWidth: 90 }}>
        <Typography variant="body2" color="text.secondary" noWrap>
          {c.total ? `${c.finished} of ${c.total}` : "Starting…"}
        </Typography>
        <LinearProgress variant={c.total ? "determinate" : "indeterminate"} value={c.total ? (c.finished / c.total) * 100 : 0} sx={{ mt: 0.5, height: 4, borderRadius: 2 }} />
      </Box>
    );
  }
  if (!s || !s.total) return <span>—</span>;
  return (
    <Tooltip title={`${s.completed} of ${s.total} steps finished, ${s.cached} from the cache`}>
      <span>
        {s.total} steps{s.cached ? ` · ${Math.round((s.cached / s.total) * 100)}% cached` : ""}
      </span>
    </Tooltip>
  );
}

export function BuildsView() {
  const engine = useActiveEngine();
  const data = useBuilds(engine);
  const lives = useLiveBuilds();
  const { toast, confirm } = useFeedback();
  const actions = useBuildActions(data);
  const { cache, reload: reloadCache } = useBuildCache();
  const [search, setSearch] = useState("");
  const [filter, setFilter] = usePersistentState<Filter>("builds.filter", "all");
  const [menu, setMenu] = useState<{ el: HTMLElement; row: BuildRow } | null>(null);
  const [clearing, setClearing] = useState(false);
  const [now, setNow] = useState(Date.now());
  const unavailable = buildUnavailable(engine?.type);
  const layout = useColumnLayout("builds", [
    { pos: 1, label: "Name" },
    { pos: 2, label: "Status" },
    { pos: 3, label: "Steps", autoHide: 2 },
    { pos: 4, label: "Duration", autoHide: 3 },
    { pos: 5, label: "Created", autoHide: 1 },
    { pos: 6, label: "Actions", resizable: false },
  ]);

  const running = lives.some((b) => b.state === "running" && b.engineId === engine?.id);
  useEffect(() => {
    if (!running) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [running]);

  const rows = useMemo(
    () => mergeRows(data.runs ?? [], lives.filter((b) => b.engineId === engine?.id), data.records, now),
    [data.runs, data.records, lives, engine?.id, now],
  );
  const list = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter(
      (r) =>
        (filter === "all" || (filter === "pierside" ? r.kind !== null : r.status === "failed")) &&
        (!q || r.name.toLowerCase().includes(q) || r.images.some((i) => i.toLowerCase().includes(q)) || (r.run?.recipe.folder ?? "").toLowerCase().includes(q)),
    );
  }, [rows, search, filter]);

  const clearCache = async () => {
    const ok = await confirm({ title: "Clear build cache?", message: "The build cache will be cleared. Your next image builds will take longer.", confirmLabel: "Clean up", destructive: true });
    if (!ok) return;
    setClearing(true);
    try {
      const r = await api.post<{ deleted: number; spaceReclaimed: number }>("/system/prune/buildCache");
      toast("success", `Build cache: ${r.deleted} removed, ${formatBytes(r.spaceReclaimed)} reclaimed`);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setClearing(false);
      reloadCache();
    }
  };

  const loadingFirst = data.runs === null && !data.error;

  return (
    <>
      <PageHeader
        title="Builds"
        subtitle="Build images from a Dockerfile or a bake file, follow their steps and logs, and build again with one click. Builds started from a terminal are listed too."
        actions={
          <Stack direction="row" spacing={1} alignItems="center">
            {cache && (
              <Tooltip title={`${formatBytes(cache.reclaimable)} of it can be cleared`}>
                <Typography variant="body2" color="text.secondary" sx={{ mr: 0.5, whiteSpace: "nowrap" }}>
                  Build cache {formatBytes(cache.size)}
                </Typography>
              </Tooltip>
            )}
            <Button variant="outlined" startIcon={clearing ? <CircularProgress size={14} /> : <CleaningServicesOutlinedIcon />} onClick={() => void clearCache()} disabled={clearing || !cache?.reclaimable}>
              Clear build cache
            </Button>
            <Tooltip title={unavailable ?? ""}>
              <span>
                <Button variant="outlined" onClick={() => openBuild({ kind: "bake" })} disabled={!!unavailable}>
                  Bake…
                </Button>
              </span>
            </Tooltip>
            <Tooltip title={unavailable ?? ""}>
              <span>
                <Button variant="contained" startIcon={<AddIcon />} onClick={() => openBuild({ kind: "build" })} disabled={!!unavailable}>
                  New build
                </Button>
              </span>
            </Tooltip>
          </Stack>
        }
      />
      <Stack direction="row" alignItems="center" spacing={2} sx={{ mb: 1.5, minHeight: 40 }}>
        <SearchField value={search} onChange={setSearch} />
        <Select size="small" value={filter} onChange={(e) => setFilter(e.target.value as Filter)} sx={{ minWidth: 170 }}>
          <MenuItem value="all">All builds</MenuItem>
          <MenuItem value="pierside">Started in Pierside</MenuItem>
          <MenuItem value="failed">Failed</MenuItem>
        </Select>
        {layout.columnsButton}
        <Box sx={{ flex: 1 }} />
        <Tooltip title="Refresh">
          <span>
            <IconButton onClick={data.reload} disabled={data.loading} aria-label="Refresh">
              {data.loading ? <CircularProgress size={18} /> : <RefreshIcon fontSize="small" />}
            </IconButton>
          </span>
        </Tooltip>
      </Stack>
      {data.historyProblem && (
        <Alert severity="info" sx={{ mb: 1.5 }}>
          {data.historyProblem}
        </Alert>
      )}

      {data.error && data.runs === null ? (
        <EmptyState title="Couldn't load builds">
          <Typography>{data.error}</Typography>
        </EmptyState>
      ) : loadingFirst ? (
        <Stack alignItems="center" sx={{ py: 8 }}>
          <CircularProgress size={26} />
        </Stack>
      ) : rows.length === 0 && !data.loading ? (
        <EmptyState icon={<ConstructionOutlinedIcon sx={{ fontSize: 48 }} />} title="No builds yet">
          <Typography sx={{ mb: 2 }}>Build an image from a folder with a Dockerfile, or run a bake file. Builds you start from a terminal on this engine show up here too.</Typography>
          {!unavailable && (
            <Button variant="contained" startIcon={<AddIcon />} onClick={() => openBuild({ kind: "build" })}>
              New build
            </Button>
          )}
        </EmptyState>
      ) : (
        <TableContainer ref={layout.containerRef} component={Paper} variant="outlined" sx={{ flex: "0 1 auto", minHeight: 0 }}>
          <Table ref={layout.tableRef} size="small" stickyHeader sx={layout.tableSx}>
            <TableHead>
              <TableRow>
                <TableCell sx={{ minWidth: 220 }}>
                  Name
                  {layout.resizeHandle(1)}
                </TableCell>
                <TableCell sx={{ width: 130 }}>
                  Status
                  {layout.resizeHandle(2)}
                </TableCell>
                <TableCell sx={{ width: 170 }}>
                  Steps
                  {layout.resizeHandle(3)}
                </TableCell>
                <TableCell sx={{ width: 100 }}>
                  Duration
                  {layout.resizeHandle(4)}
                </TableCell>
                <TableCell sx={{ width: 130 }}>
                  Created
                  {layout.resizeHandle(5)}
                </TableCell>
                <TableCell align="right" sx={{ width: 100 }}>
                  Actions
                </TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {list.length === 0 && (
                <TableRow>
                  <TableCell colSpan={6} sx={{ py: 6, textAlign: "center", color: "text.secondary" }}>
                    No builds match the current filters.
                  </TableCell>
                </TableRow>
              )}
              {list.map((row) => (
                <TableRow key={row.id} hover onClick={() => navigate("builds", row.id)} sx={{ cursor: "pointer" }}>
                  <TableCell sx={{ maxWidth: 0 }}>
                    <Link href={href("builds", row.id)} underline="hover" onClick={(e) => e.stopPropagation()} noWrap sx={{ display: "block", fontWeight: 500 }}>
                      {row.name}
                    </Link>
                    <Typography variant="body2" color="text.secondary" noWrap>
                      {row.images.length ? row.images.map(shortImage).join(", ") : row.kind ? (row.kind === "bake" ? "Bake" : "No image name") : "Started outside Pierside"}
                    </Typography>
                  </TableCell>
                  <TableCell>
                    <BuildStatus status={row.status} />
                  </TableCell>
                  <TableCell>
                    <StepsCell row={row} />
                  </TableCell>
                  <TableCell>{formatDuration(row.durationMs)}</TableCell>
                  <TableCell>
                    <Tooltip title={new Date(row.createdAt).toLocaleString()}>
                      <span>{relativeTime(row.createdAt)}</span>
                    </Tooltip>
                  </TableCell>
                  <TableCell align="right" onClick={(e) => e.stopPropagation()} sx={{ py: 0, whiteSpace: "nowrap" }}>
                    {row.live?.state === "running" ? (
                      <Tooltip title="Stop the build">
                        <IconButton onClick={() => stopBuild(row.id)} aria-label={`Stop ${row.name}`}>
                          <StopCircleOutlinedIcon fontSize="small" />
                        </IconButton>
                      </Tooltip>
                    ) : (
                      <Tooltip title={actions.canRebuild(row) ? "Build again" : row.kind ? (unavailable ?? "") : "Started outside Pierside: its options aren't known"}>
                        <span>
                          <IconButton disabled={!actions.canRebuild(row)} onClick={() => actions.rebuild(row)} aria-label={`Rebuild ${row.name}`}>
                            <ReplayIcon fontSize="small" />
                          </IconButton>
                        </span>
                      </Tooltip>
                    )}
                    <IconButton onClick={(e) => setMenu({ el: e.currentTarget, row })} aria-label={`More actions for ${row.name}`}>
                      <MoreVertIcon fontSize="small" />
                    </IconButton>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      <Menu anchorEl={menu?.el} open={!!menu} onClose={() => setMenu(null)}>
        {menu && [
          <MenuItem key="logs" onClick={() => (setMenu(null), navigate("builds", menu.row.id, "logs"))}>
            <ListItemIcon>
              <ArticleOutlinedIcon fontSize="small" />
            </ListItemIcon>
            <ListItemText>View logs</ListItemText>
          </MenuItem>,
          <MenuItem key="change" disabled={!actions.canRebuild(menu.row)} onClick={() => (setMenu(null), actions.rebuild(menu.row, true))}>
            <ListItemIcon>
              <EditOutlinedIcon fontSize="small" />
            </ListItemIcon>
            <ListItemText>Change options and build</ListItemText>
          </MenuItem>,
          <MenuItem key="copy" disabled={!menu.row.kind || !data.facts} onClick={() => (setMenu(null), actions.copyCommand(menu.row))}>
            <ListItemIcon>
              <ContentCopyIcon fontSize="small" />
            </ListItemIcon>
            <ListItemText>Copy command</ListItemText>
          </MenuItem>,
          <MenuItem key="delete" disabled={menu.row.status === "running"} onClick={() => (setMenu(null), void actions.remove(menu.row))} sx={{ color: "error.main" }}>
            <ListItemIcon>
              <DeleteOutlineIcon fontSize="small" color="error" />
            </ListItemIcon>
            <ListItemText>Delete record</ListItemText>
          </MenuItem>,
        ]}
      </Menu>
      {data.records.length > 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          BuildKit keeps only a limited history of recent builds; Pierside keeps its own last 50 builds per engine with their logs.
        </Typography>
      )}
    </>
  );
}
