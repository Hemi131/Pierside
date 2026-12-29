import { Fragment, useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  IconButton,
  Menu,
  MenuItem,
  Paper,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from "@mui/material";
import FilterListIcon from "@mui/icons-material/FilterList";
import RefreshIcon from "@mui/icons-material/Refresh";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import StopIcon from "@mui/icons-material/Stop";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import ViewInArOutlinedIcon from "@mui/icons-material/ViewInArOutlined";
import { useEngine } from "../../hooks/useEngine";
import { usePersistentState } from "../../hooks/usePersistentState";
import { projectKey, useActions, usePending } from "../../hooks/useActions";
import { EmptyState, PageHeader, SearchField } from "../../components/common";
import { buildRows, isActive, isSwarmHistory, matches, Sort, SortKey } from "./model";
import { COLS, ContainerRow, ProjectRow } from "./Rows";
import { DownProjectRow, OpenComposeButton } from "./ComposeRows";
import { useResource } from "../../hooks/useResource";
import { checkImageUpdatesNow, hasUpdate, useImageUpdates } from "../../api/imageUpdates";
import { setKeepRemoved, type ComposeProjects } from "../../api/compose";
import { useFeedback } from "../../components/Feedback";
import { UsageCards } from "./UsageCards";
import { useColumnLayout } from "../../components/table/useColumnLayout";
import { inInteractiveTerminal } from "../../utils/keys";
import { host } from "../../host";
import { onContainerSearch, takeContainerSearch } from "./containerSearch";

const HEADERS: { key?: SortKey; label: string; align?: "right"; width?: number | string }[] = [
  { key: "name", label: "Name" },
  { key: "image", label: "Image" },
  { key: "status", label: "Status", width: 170 },
  { label: "Port(s)", width: 150 },
  { key: "cpu", label: "CPU (%)", align: "right", width: 90 },
  { key: "started", label: "Last started", width: 130 },
  { label: "Actions", align: "right", width: 160 },
];

export function ContainersView() {
  const { containers, stats } = useEngine();
  const pending = usePending();
  const { bulkAction, deleteContainers } = useActions();

  const [search, setSearch] = useState(() => takeContainerSearch() ?? "");
  useEffect(() => onContainerSearch(setSearch), []);
  const [onlyRunning, setOnlyRunning] = usePersistentState("containers.onlyRunning", false);
  const [showSystem, setShowSystem] = usePersistentState("containers.showSystem", false);
  const [showExtension, setShowExtension] = usePersistentState("containers.showExtension", false);
  const [showSwarmHistory, setShowSwarmHistory] = usePersistentState("containers.showSwarmHistory", false);
  const [showVulns, setShowVulns] = usePersistentState("containers.showVulns", true);
  const [showUpdates, setShowUpdates] = usePersistentState("containers.showUpdates", true);
  const imageUpdates = useImageUpdates();
  const updates = imageUpdates?.containers ?? {};
  const [expanded, setExpanded] = usePersistentState<Record<string, boolean>>("containers.expanded", {});
  const [sort, setSort] = usePersistentState<Sort>("containers.sort", { key: "name", dir: "asc" });
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [filterAnchor, setFilterAnchor] = useState<HTMLElement | null>(null);
  // DOM positions: 1 checkbox, 2 status icon, 3.. = HEADERS (Actions last).
  const layout = useColumnLayout("containers", [
    { pos: 3, label: "Name" },
    { pos: 4, label: "Image", autoHide: 2 },
    { pos: 5, label: "Status", autoHide: 5 },
    { pos: 6, label: "Port(s)", autoHide: 3 },
    { pos: 7, label: "CPU (%)", autoHide: 4 },
    { pos: 8, label: "Last started", autoHide: 1 },
    { pos: 9, label: "Actions", resizable: false },
  ]);

  // Remembered compose projects: file locations for the compose actions, and projects that are down.
  const compose = useResource<ComposeProjects>("/compose/projects", ["container"], 800);
  const composeByName = useMemo(() => new Map((compose.data?.projects ?? []).map((p) => [p.name, p])), [compose.data]);
  const engineType = compose.data?.engine.type ?? "local";
  const keepRemoved = compose.data?.keepRemoved ?? true;
  const { toast, confirm } = useFeedback();

  const all = containers ?? [];
  const visible = useMemo(
    () =>
      all.filter(
        (c) =>
          (showSystem || !c.isSystem) &&
          (showExtension || !c.isExtension) &&
          (showSwarmHistory || !isSwarmHistory(c)) &&
          (!onlyRunning || isActive(c.state)) &&
          matches(c, search.trim()),
      ),
    [all, showSystem, showExtension, showSwarmHistory, onlyRunning, search],
  );
  const rows = useMemo(() => buildRows(visible, sort, stats, all), [visible, sort, stats, all]);
  const downProjects = useMemo(() => {
    if (onlyRunning) return [];
    const q = search.trim().toLowerCase();
    const live = new Set(all.map((c) => c.project).filter(Boolean));
    return (compose.data?.projects ?? []).filter((p) => !live.has(p.name) && (!q || p.name.toLowerCase().includes(q)));
  }, [compose.data, all, onlyRunning, search]);
  const byId = useMemo(() => new Map(all.map((c) => [c.id, c])), [all]);

  // Drop selections for containers that disappeared or are filtered out.
  useEffect(() => {
    const ids = new Set(visible.map((c) => c.id));
    setSelected((s) => {
      const next = new Set([...s].filter((id) => ids.has(id)));
      return next.size === s.size ? s : next;
    });
  }, [visible]);

  // "/" or Ctrl+F focuses search, like Docker Desktop.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = (e.target as HTMLElement)?.closest("input, textarea, [contenteditable]");
      if ((e.key === "/" && !typing) || (e.key === "f" && (e.ctrlKey || e.metaKey) && !inInteractiveTerminal(e.target))) {
        e.preventDefault();
        document.querySelector<HTMLInputElement>("input[data-search]")?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const toggle = (ids: string[], on: boolean) =>
    setSelected((s) => {
      const next = new Set(s);
      ids.forEach((id) => (on ? next.add(id) : next.delete(id)));
      return next;
    });

  const selectedContainers = [...selected].map((id) => byId.get(id)).filter((c): c is NonNullable<typeof c> => !!c);
  const allVisibleSelected = visible.length > 0 && visible.every((c) => selected.has(c.id));
  const searching = search.trim().length > 0;
  const hiddenCount = all.filter((c) => (!showSystem && c.isSystem) || (!showExtension && c.isExtension) || (!showSwarmHistory && isSwarmHistory(c))).length;

  const toggleKeepRemoved = async () => {
    setFilterAnchor(null);
    const on = !keepRemoved;
    if (!on) {
      // Projects that were up before and are down now go at the next listing; ones opened but never up stay.
      const live = new Set(all.map((c) => c.project).filter(Boolean));
      const forgotten = (compose.data?.projects ?? []).filter((p) => !live.has(p.name) && p.lastSeen).length;
      if (forgotten > 0) {
        const ok = await confirm({
          title: "Stop keeping removed Compose projects?",
          message: `Pierside forgets ${forgotten === 1 ? "1 project that is" : `${forgotten} projects that are`} down (compose file locations and saved options), and from now on forgets a project once its containers are gone. Nothing is deleted.`,
          confirmLabel: "Forget",
        });
        if (!ok) return;
      }
    }
    try {
      await setKeepRemoved(on);
      await compose.reload();
    } catch (e) {
      toast("error", (e as Error).message);
    }
  };

  const setSortKey = (key: SortKey) =>
    setSort((s) => (s.key === key ? { key, dir: s.dir === "asc" ? "desc" : "asc" } : { key, dir: key === "cpu" || key === "started" ? "desc" : "asc" }));

  return (
    <>
      <PageHeader
        title="Containers"
        subtitle="View all your running containers and compose applications."
        actions={<OpenComposeButton compose={compose.data} onAdded={() => void compose.reload()} />}
      />
      <UsageCards />

      {/* Wraps in a narrow window rather than squeezing the switch's label onto several lines. */}
      <Stack direction="row" alignItems="center" flexWrap="wrap" useFlexGap columnGap={2} rowGap={1} sx={{ mb: 1.5, minHeight: 40 }}>
        <SearchField value={search} onChange={setSearch} />
        <Tooltip title="Filters">
          <IconButton onClick={(e) => setFilterAnchor(e.currentTarget)} color={showSystem || showExtension || showSwarmHistory || !showVulns || !showUpdates || !keepRemoved ? "primary" : "default"}>
            <FilterListIcon fontSize="small" />
          </IconButton>
        </Tooltip>
        <Menu anchorEl={filterAnchor} open={!!filterAnchor} onClose={() => setFilterAnchor(null)}>
          <MenuItem onClick={() => setShowSystem(!showSystem)}>
            <Checkbox size="small" checked={showSystem} sx={{ p: 0, mr: 1 }} />
            Show system containers (Kubernetes)
          </MenuItem>
          <MenuItem onClick={() => setShowExtension(!showExtension)}>
            <Checkbox size="small" checked={showExtension} sx={{ p: 0, mr: 1 }} />
            Show extension containers
          </MenuItem>
          <MenuItem onClick={() => setShowSwarmHistory(!showSwarmHistory)}>
            <Checkbox size="small" checked={showSwarmHistory} sx={{ p: 0, mr: 1 }} />
            Show stopped swarm task containers (task history)
          </MenuItem>
          <MenuItem onClick={() => setShowVulns(!showVulns)}>
            <Checkbox size="small" checked={showVulns} sx={{ p: 0, mr: 1 }} />
            Show vulnerability counts of images
          </MenuItem>
          {imageUpdates?.enabled && (
            <MenuItem onClick={() => setShowUpdates(!showUpdates)}>
              <Checkbox size="small" checked={showUpdates} sx={{ p: 0, mr: 1 }} />
              Show when a newer image is out
            </MenuItem>
          )}
          {imageUpdates?.enabled && (
            <Tooltip placement="right" title="Pierside asks the registries every few hours by itself. Switch the checks off in About.">
              <MenuItem
                onClick={() => {
                  setFilterAnchor(null);
                  checkImageUpdatesNow().then(
                    (r) => {
                      const n = Object.values(r.containers).filter(hasUpdate).length;
                      toast("info", n ? `${n} container${n === 1 ? " has" : "s have"} a newer image` : "Every checked container runs the newest image of its tag", { keep: false });
                    },
                    (e) => toast("error", (e as Error).message),
                  );
                }}
              >
                <RefreshIcon fontSize="small" sx={{ mr: 1, color: "text.secondary" }} />
                Check for newer images now
              </MenuItem>
            </Tooltip>
          )}
          <Tooltip placement="right" title="Keep listing a Compose project as Down after its containers are removed, so it can be brought up again. Applies to all engines.">
            <MenuItem onClick={() => void toggleKeepRemoved()}>
              <Checkbox size="small" checked={keepRemoved} sx={{ p: 0, mr: 1 }} />
              Keep Compose projects after their containers are removed
            </MenuItem>
          </Tooltip>
        </Menu>
        {layout.columnsButton}
        <FormControlLabel
          control={<Switch size="small" checked={onlyRunning} onChange={(e) => setOnlyRunning(e.target.checked)} />}
          label={<Typography variant="body1" sx={{ whiteSpace: "nowrap" }}>Only show running containers</Typography>}
          sx={{ ml: 0, mr: 0 }}
        />
        <Box sx={{ flex: 1 }} />
        {selected.size > 0 && (
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography variant="body1" color="text.secondary" sx={{ mr: 1 }}>
              {selected.size} selected
            </Typography>
            <Button variant="outlined" startIcon={<PlayArrowIcon />} onClick={() => void bulkAction(selectedContainers, "start")}>
              Start
            </Button>
            <Button variant="outlined" startIcon={<StopIcon />} onClick={() => void bulkAction(selectedContainers, "stop")}>
              Stop
            </Button>
            <Button
              variant="contained"
              color="error"
              startIcon={<DeleteOutlineIcon />}
              onClick={() => void deleteContainers(selectedContainers).then((ok) => ok && setSelected(new Set()))}
            >
              Delete
            </Button>
          </Stack>
        )}
      </Stack>

      {all.length === 0 && downProjects.length === 0 ? (
        <EmptyState icon={<ViewInArOutlinedIcon sx={{ fontSize: 48 }} />} title="Your running containers show here">
          <Typography variant="body1">
            A container is an isolated environment for your code. Pull an image in <b>Images</b> and click <b>Run</b>, or use{" "}
            <code>docker run</code> or <code>docker compose up</code>
            {host.dockerCli ? (
              <>
                {" "}
                in the <b>Terminal</b> at the bottom
              </>
            ) : null}
            .
          </Typography>
        </EmptyState>
      ) : (
        <TableContainer ref={layout.containerRef} component={Paper} variant="outlined" sx={{ flex: "0 1 auto", minHeight: 0 }}>
          <Table ref={layout.tableRef} size="small" stickyHeader sx={[{ tableLayout: "auto" }, layout.tableSx] as never}>
            <TableHead>
              <TableRow>
                <TableCell padding="checkbox">
                  <Checkbox
                    size="small"
                    checked={allVisibleSelected}
                    indeterminate={selected.size > 0 && !allVisibleSelected}
                    onChange={(e) => toggle(visible.map((c) => c.id), e.target.checked)}
                    inputProps={{ "aria-label": "Select all" }}
                  />
                </TableCell>
                <TableCell sx={{ width: 36, px: 0 }} />
                {HEADERS.map((h, i) => (
                  <TableCell key={h.label} align={h.align} sx={{ width: h.width }} sortDirection={sort.key === h.key ? sort.dir : false}>
                    {h.key ? (
                      <TableSortLabel active={sort.key === h.key} direction={sort.key === h.key ? sort.dir : "asc"} onClick={() => setSortKey(h.key!)}>
                        {h.label}
                      </TableSortLabel>
                    ) : (
                      h.label
                    )}
                    {layout.resizeHandle(i + 3)}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.length === 0 && downProjects.length === 0 && (
                <TableRow>
                  <TableCell colSpan={COLS} sx={{ py: 6, textAlign: "center", color: "text.secondary" }}>
                    No containers match the current filters.
                  </TableCell>
                </TableRow>
              )}
              {rows.map((r) => {
                if (r.kind === "container") {
                  return (
                    <ContainerRow
                      key={r.c.id}
                      c={r.c}
                      stats={stats[r.c.id]}
                      selected={selected.has(r.c.id)}
                      onSelect={(on) => toggle([r.c.id], on)}
                      pending={pending.get(r.c.id)}
                      showVulns={showVulns}
                      update={updates[r.c.id]}
                      showUpdates={showUpdates}
                      engineType={engineType}
                    />
                  );
                }
                const ids = r.containers.map((c) => c.id);
                const nSel = ids.filter((id) => selected.has(id)).length;
                const isOpen = searching || !!expanded[r.name];
                const running = r.containers.filter((c) => c.state === "running");
                return (
                  <Fragment key={`p:${r.source}:${r.name}`}>
                    <ProjectRow
                      g={r}
                      expanded={isOpen}
                      onToggleExpand={() => setExpanded((e) => ({ ...e, [r.name]: !isOpen }))}
                      checked={nSel === ids.length}
                      indeterminate={nSel > 0 && nSel < ids.length}
                      onSelect={(on) => toggle(ids, on)}
                      cpu={running.length ? running.reduce((s, c) => s + (stats[c.id]?.cpu ?? 0), 0) : null}
                      pending={pending.get(projectKey(r.name))}
                      compose={r.source === "compose" ? composeByName.get(r.name) : undefined}
                      engineType={engineType}
                      updates={showUpdates ? r.containers.filter((c) => hasUpdate(updates[c.id])).length : 0}
                    />
                    {isOpen &&
                      r.containers.map((c) => (
                        <ContainerRow
                          key={c.id}
                          c={c}
                          nested
                          stats={stats[c.id]}
                          selected={selected.has(c.id)}
                          onSelect={(on) => toggle([c.id], on)}
                          pending={pending.get(c.id) ?? pending.get(projectKey(r.name))}
                          showVulns={showVulns}
                          update={updates[c.id]}
                          showUpdates={showUpdates}
                          compose={r.source === "compose" ? composeByName.get(r.name) : undefined}
                          engineType={engineType}
                        />
                      ))}
                  </Fragment>
                );
              })}
              {downProjects.map((p) => (
                <DownProjectRow key={`down:${p.name}`} p={p} engine={engineType} onChanged={() => void compose.reload()} />
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      {hiddenCount > 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
          {hiddenCount} system, extension or swarm-history container{hiddenCount === 1 ? "" : "s"} hidden · change in Filters
        </Typography>
      )}
    </>
  );
}
