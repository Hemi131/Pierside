/**
 * One build: its source and options, the steps with their times, the images it made, BuildKit's record(s)
 * of it, its log (live while it runs) and, when it failed, why. The id is Pierside's run id, or a BuildKit
 * record's ref for a build started elsewhere.
 */
import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  IconButton,
  Link,
  Paper,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  Tooltip,
  Typography,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import ReplayIcon from "@mui/icons-material/Replay";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import StopCircleOutlinedIcon from "@mui/icons-material/StopCircleOutlined";
import SearchOffIcon from "@mui/icons-material/SearchOff";
import { api } from "../../api/ddclient";
import {
  canBuild,
  inspectRecord,
  liveFeed,
  mergeRows,
  recordLogs,
  staticFeed,
  type KeptLine,
  stopBuild,
  useBuilds,
  useLiveBuilds,
  watchBuild,
  whereName,
  type BuildRecipe,
  type BuildRow,
} from "../../api/builds";
import { explainBuildError, parseBuild, shortImage, type BuildStep, type RecordDetails } from "../../api/buildParse";
import { href, navigate } from "../../hooks/useRoute";
import { EmptyState } from "../../components/common";
import { KeepAliveTabs } from "../../components/KeepAliveTabs";
import { LogViewer } from "../../components/logs/LogViewer";
import { MONO } from "../../theme";
import { relativeTime } from "../../utils/format";
import { useBuildActions } from "./BuildsView";
import { BuildStatus, formatDuration, useActiveEngine } from "./common";

/** "pkg:docker/alpine@3.20?platform=linux%2Famd64" -> "alpine:3.20". */
function material(uri: string): string {
  const m = /^pkg:docker\/([^@?]+)@([^?]+)/.exec(uri);
  if (!m) return uri;
  return `${decodeURIComponent(m[1])}${m[2].startsWith("sha256:") ? "@" : ":"}${decodeURIComponent(m[2])}`;
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <>
      <Typography variant="body2" color="text.secondary" sx={{ whiteSpace: "nowrap" }}>
        {label}
      </Typography>
      <Box sx={{ minWidth: 0, wordBreak: "break-word" }}>{children}</Box>
    </>
  );
}

const mono = (text: string) => <span style={{ fontFamily: MONO, fontSize: 12.5 }}>{text}</span>;

function SourceFacts({ kind, recipe, details }: { kind: BuildRow["kind"]; recipe: BuildRecipe | null; details: RecordDetails | null }) {
  const args = recipe?.buildArgs?.length ? recipe.buildArgs : (details?.buildArgs ?? []);
  return (
    <Box sx={{ display: "grid", gridTemplateColumns: "max-content 1fr", columnGap: 3, rowGap: 1 }}>
      <Fact label={kind === "bake" ? "Folder" : "Context"}>{mono(recipe?.folder || details?.context || "—")}</Fact>
      {kind === "bake" ? (
        <>
          <Fact label="Bake files">{mono(recipe?.bakeFiles?.join(", ") || "found in the folder")}</Fact>
          <Fact label="Targets">{mono(recipe?.bakeTargets?.join(", ") || "default")}</Fact>
          {!!recipe?.set?.filter(Boolean).length && <Fact label="Overrides">{mono(recipe.set.filter(Boolean).join("\n"))}</Fact>}
        </>
      ) : (
        <>
          <Fact label="Dockerfile">{mono(recipe?.dockerfile || details?.dockerfile || "Dockerfile")}</Fact>
          <Fact label="Target">{mono(recipe?.target || details?.target || "the last stage")}</Fact>
          {!!recipe?.tags?.length && <Fact label="Image names">{mono(recipe.tags.join(", "))}</Fact>}
        </>
      )}
      {args.length > 0 && (
        <Fact label="Build arguments">
          {args.map((a) => (
            <Box key={a.name}>{mono(`${a.name}=${a.value}`)}</Box>
          ))}
        </Fact>
      )}
      {!!(recipe?.platforms?.length || details?.platforms.length) && <Fact label="Platforms">{mono((recipe?.platforms?.length ? recipe.platforms : details!.platforms).join(", "))}</Fact>}
      {(recipe?.noCache || recipe?.pull || details?.noCache) && <Fact label="Options">{[recipe?.noCache || details?.noCache ? "no cache" : "", recipe?.pull ? "pull base images" : ""].filter(Boolean).join(", ")}</Fact>}
      {recipe?.extra && <Fact label="Extra arguments">{mono(recipe.extra)}</Fact>}
      {!!details?.materials.length && (
        <Fact label="Base images">
          {details.materials.map((m) => (
            <Box key={m}>{mono(material(m))}</Box>
          ))}
        </Fact>
      )}
    </Box>
  );
}

const RESULT: Record<BuildStep["state"], string> = { running: "Running", done: "Done", cached: "Cached", error: "Failed", canceled: "Stopped" };

function StepsTable({ steps }: { steps: BuildStep[] }) {
  const max = Math.max(...steps.map((s) => s.seconds ?? 0), 0.001);
  return (
    <Paper variant="outlined" sx={{ overflowX: "auto" }}>
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell sx={{ width: 50 }}>#</TableCell>
            <TableCell>Step</TableCell>
            <TableCell sx={{ width: 90 }}>Result</TableCell>
            <TableCell sx={{ width: 200 }}>Time</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {steps.map((s) => (
            <TableRow key={s.n}>
              <TableCell sx={{ color: "text.secondary" }}>{s.n}</TableCell>
              <TableCell sx={{ fontFamily: MONO, fontSize: 12.5, maxWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={s.name}>
                {s.name}
              </TableCell>
              <TableCell sx={{ color: s.state === "error" ? "error.main" : s.state === "cached" ? "text.secondary" : undefined }}>
                {s.state === "running" ? <CircularProgress size={12} /> : RESULT[s.state]}
              </TableCell>
              <TableCell>
                <Stack direction="row" spacing={1} alignItems="center">
                  <Box sx={{ flex: 1, height: 6, borderRadius: 3, bgcolor: "action.hover", overflow: "hidden" }}>
                    {s.seconds != null && <Box sx={{ width: `${Math.max((s.seconds / max) * 100, 1)}%`, height: "100%", bgcolor: s.state === "error" ? "error.main" : "primary.main" }} />}
                  </Box>
                  <Typography variant="body2" color="text.secondary" sx={{ width: 52, textAlign: "right" }}>
                    {s.seconds != null ? formatDuration(s.seconds * 1000) : ""}
                  </Typography>
                </Stack>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Paper>
  );
}

export function BuildDetail({ id, tab }: { id: string; tab?: string }) {
  const engine = useActiveEngine();
  const data = useBuilds(engine);
  const lives = useLiveBuilds();
  const actions = useBuildActions(data);
  const [now, setNow] = useState(Date.now());

  const rows = useMemo(() => mergeRows(data.runs ?? [], lives.filter((b) => b.engineId === engine?.id), data.records, now), [data.runs, data.records, lives, engine?.id, now]);
  // A BuildKit ref that one of Pierside's runs made shows that run.
  const row = rows.find((r) => r.id === id) ?? rows.find((r) => r.records.some((x) => x.ref === id)) ?? null;
  const rowId = row?.id ?? id;
  const isLive = !!row?.live;
  const running = row?.status === "running";

  useEffect(() => (isLive ? watchBuild(rowId) : undefined), [rowId, isLive]);
  useEffect(() => {
    if (!running) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [running]);

  // Its output: live, Pierside's kept log, or BuildKit's record's log (a build Pierside didn't start).
  const source = isLive ? "live" : row?.run ? "run" : row?.records.length ? "record" : null;
  const recordRef = row?.records[0]?.ref;
  const builder = data.facts?.builder;
  const logLoad = useMemo<Promise<KeptLine[]> | null>(() => {
    if (source === "run") return api.get<{ lines: KeptLine[] }>(`/builds/runs/${row!.run!.id}/log`).then((r) => r.lines);
    if (source === "record" && engine && builder && recordRef) return recordLogs(engine.type, builder, recordRef).then((lines) => lines.map((m) => ({ m })));
    return null;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [source, row?.run?.id, recordRef, builder, engine?.type]);
  const [loaded, setLoaded] = useState<{ lines: string[] | null; error: string | null }>({ lines: null, error: null });
  useEffect(() => {
    setLoaded({ lines: null, error: null });
    if (!logLoad) return;
    let alive = true;
    logLoad.then(
      (lines) => alive && setLoaded({ lines: lines.map((l) => l.m), error: null }),
      (e) => alive && setLoaded({ lines: null, error: (e as Error).message }),
    );
    return () => {
      alive = false;
    };
  }, [logLoad]);
  const feed = useMemo(() => (source === "live" ? liveFeed(rowId) : logLoad ? staticFeed(() => logLoad) : null), [source, rowId, logLoad]);

  const lines = row?.live ? row.live.lines.map((l) => l.m) : loaded.lines;
  const progress = useMemo(() => (row?.live ? row.live.progress : lines ? parseBuild(lines) : null), [row?.live, lines, now]); // eslint-disable-line react-hooks/exhaustive-deps

  // BuildKit's details of its records (bake: one per target).
  const [details, setDetails] = useState<Record<string, RecordDetails | null>>({});
  const refsKey = (row?.records ?? []).map((r) => `${r.ref}:${r.status}`).join(",");
  useEffect(() => {
    if (!engine || !builder || !row?.records.length || !canBuild(engine.type)) return;
    let alive = true;
    for (const r of row.records) {
      if (r.status === "running") continue;
      inspectRecord(engine.type, builder, r.ref).then(
        (d) => alive && setDetails((x) => ({ ...x, [r.ref]: d })),
        () => alive && setDetails((x) => ({ ...x, [r.ref]: null })),
      );
    }
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refsKey, builder, engine?.type]);

  if (!row) {
    const stillLoading = data.runs === null || data.loading || (canBuild(engine?.type) && !data.facts && !data.historyProblem);
    if (stillLoading) {
      return (
        <Stack alignItems="center" sx={{ py: 8 }}>
          <CircularProgress size={26} />
        </Stack>
      );
    }
    return (
      <EmptyState icon={<SearchOffIcon sx={{ fontSize: 48 }} />} title="Build not found">
        <Typography sx={{ mb: 2 }}>BuildKit may have dropped it from its history, or it was built on another engine.</Typography>
        <Button variant="contained" onClick={() => navigate("builds")}>
          Back to builds
        </Button>
      </EmptyState>
    );
  }

  const failed = row.status === "failed";
  const TABS = [
    { key: "info", label: "Info" },
    { key: "logs", label: "Logs" },
    ...(failed ? [{ key: "error", label: "Error" }] : []),
  ];
  const active = TABS.some((t) => t.key === tab) ? tab! : "info";
  const recipe = row.live?.recipe ?? row.run?.recipe ?? null;
  const first = row.records.length ? (details[row.records[0].ref] ?? null) : null;
  const where = whereName(row.run?.where ?? row.live?.engine ?? engine?.type ?? "local", engine?.name);
  const hint = failed && lines ? explainBuildError(lines, where) : null;
  const failedStep = failed && lines && progress ? progress.failedStep(lines) : null;
  const recordErrors = row.records.map((r) => details[r.ref]?.error).filter((e): e is string => !!e);
  const counts = progress?.counts();
  const steps = progress?.list() ?? [];

  const fact = (label: string, value: React.ReactNode) => (
    <Typography variant="body2" color="text.secondary" component="span">
      {label} <span style={{ color: "inherit" }}>{value}</span>
    </Typography>
  );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flex: 1, minHeight: 0 }}>
      <Stack direction="row" alignItems="flex-start" spacing={1.5} useFlexGap flexWrap="wrap" sx={{ mb: 1, "& > :last-child": { ml: "auto" } }}>
        <IconButton onClick={() => navigate("builds")} aria-label="Back" sx={{ mt: 0.25 }}>
          <ArrowBackIcon />
        </IconButton>
        <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
          <Typography variant="h2" noWrap title={row.name}>
            {row.name}
          </Typography>
          <Stack direction="row" spacing={2} sx={{ mt: 0.5 }} alignItems="center" flexWrap="wrap" useFlexGap>
            <BuildStatus status={row.status} />
            {fact("Started", relativeTime(row.createdAt))}
            {fact("Took", formatDuration(row.durationMs))}
            {row.steps?.total ? fact("Steps", `${row.steps.total}${row.steps.cached ? `, ${row.steps.cached} cached` : ""}`) : counts?.total ? fact("Steps", `${counts.finished} of ${counts.total}`) : null}
            {row.kind === null && fact("", "Started outside Pierside")}
          </Stack>
        </Box>
        {row.live?.state === "running" ? (
          <Button variant="outlined" color="error" startIcon={<StopCircleOutlinedIcon />} onClick={() => stopBuild(row.id)}>
            Stop
          </Button>
        ) : (
          <>
            <Tooltip title={actions.canRebuild(row) ? "Change the options, then build" : ""}>
              <span>
                <Button variant="outlined" startIcon={<EditOutlinedIcon />} disabled={!actions.canRebuild(row)} onClick={() => actions.rebuild(row, true)}>
                  Change options
                </Button>
              </span>
            </Tooltip>
            <Tooltip title={actions.canRebuild(row) ? "Build again with the same options" : row.kind ? "" : "Started outside Pierside: its options aren't known"}>
              <span>
                <Button variant="contained" startIcon={<ReplayIcon />} disabled={!actions.canRebuild(row)} onClick={() => actions.rebuild(row)}>
                  Rebuild
                </Button>
              </span>
            </Tooltip>
          </>
        )}
        {row.kind && (
          <Tooltip title="Copy command">
            <span>
              <IconButton disabled={!data.facts} onClick={() => actions.copyCommand(row)} aria-label="Copy command" sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
                <ContentCopyIcon fontSize="small" />
              </IconButton>
            </span>
          </Tooltip>
        )}
        <Tooltip title={running ? "Stop it first" : "Delete record"}>
          <span>
            <IconButton
              disabled={running}
              onClick={() => void actions.remove(row).then((ok) => ok && navigate("builds"))}
              aria-label="Delete record"
              sx={{ border: 1, borderColor: "divider", borderRadius: 1, color: "error.main" }}
            >
              <DeleteOutlineIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
      </Stack>
      <Tabs variant="scrollable" scrollButtons="auto" allowScrollButtonsMobile value={active} onChange={(_, t) => navigate("builds", id, t)} sx={{ borderBottom: 1, borderColor: "divider", mb: 2 }}>
        {TABS.map((t) => (
          <Tab key={t.key} value={t.key} label={t.label} sx={t.key === "error" ? { color: "error.main" } : undefined} />
        ))}
      </Tabs>
      <KeepAliveTabs
        active={active}
        panels={{
          info: () => (
            <Box sx={{ overflow: "auto", flex: 1, minHeight: 0 }}>
              <Stack spacing={3} sx={{ pb: 2 }}>
                {failed && (hint || progress?.errors.length || recordErrors.length) ? (
                  <Alert severity="error" action={<Button color="inherit" size="small" onClick={() => navigate("builds", id, "error")}>Details</Button>}>
                    {hint ?? progress?.errors[progress.errors.length - 1] ?? recordErrors[0]}
                  </Alert>
                ) : null}
                <Box>
                  <Typography variant="h3" sx={{ mb: 1.5 }}>
                    Source
                  </Typography>
                  <SourceFacts kind={row.kind} recipe={recipe} details={first} />
                </Box>
                {row.images.length > 0 && (
                  <Box>
                    <Typography variant="h3" sx={{ mb: 1 }}>
                      Images
                    </Typography>
                    {row.images.map((img) => (
                      <Box key={img}>
                        <Link href={href("images", shortImage(img))} underline="hover" sx={{ fontFamily: MONO, fontSize: 13 }}>
                          {shortImage(img)}
                        </Link>
                      </Box>
                    ))}
                  </Box>
                )}
                {row.records.length > 1 && (
                  <Box>
                    <Typography variant="h3" sx={{ mb: 1 }}>
                      Targets
                    </Typography>
                    <Paper variant="outlined">
                      <Table size="small">
                        <TableHead>
                          <TableRow>
                            <TableCell>Build</TableCell>
                            <TableCell>Status</TableCell>
                            <TableCell>Steps</TableCell>
                            <TableCell>Duration</TableCell>
                          </TableRow>
                        </TableHead>
                        <TableBody>
                          {row.records.map((r) => (
                            <TableRow key={r.ref}>
                              <TableCell>{r.name}</TableCell>
                              <TableCell>
                                <BuildStatus status={r.status} />
                              </TableCell>
                              <TableCell>
                                {r.total}
                                {r.cached ? `, ${r.cached} cached` : ""}
                              </TableCell>
                              <TableCell>{formatDuration(r.completedAt ? r.completedAt - r.createdAt : null)}</TableCell>
                            </TableRow>
                          ))}
                        </TableBody>
                      </Table>
                    </Paper>
                  </Box>
                )}
                <Box>
                  <Typography variant="h3" sx={{ mb: 1 }}>
                    Steps
                  </Typography>
                  {steps.length > 0 ? (
                    <StepsTable steps={steps} />
                  ) : loaded.error ? (
                    <Typography color="text.secondary">Couldn't read the build's log: {loaded.error}</Typography>
                  ) : lines === null && source && source !== "live" ? (
                    <CircularProgress size={20} />
                  ) : (
                    <Typography color="text.secondary">{progress?.legacy ? `Built with the legacy builder: ${progress.legacy.of} steps.` : "No steps recorded."}</Typography>
                  )}
                </Box>
              </Stack>
            </Box>
          ),
          logs: (visible) =>
            feed ? (
              <LogViewer path="" feed={feed} downloadName={`build-${row.name.replace(/[^\w.-]+/g, "_")}`} active={visible} />
            ) : (
              <Typography color="text.secondary">{data.historyProblem ?? "This build's log isn't available here."}</Typography>
            ),
          error: () => (
            <Box sx={{ overflow: "auto", flex: 1, minHeight: 0 }}>
              <Stack spacing={2} sx={{ pb: 2 }}>
                {hint && <Alert severity="warning">{hint}</Alert>}
                {[...(progress?.errors ?? []), ...recordErrors.filter((e) => !progress?.errors.some((x) => x.includes(e)))].map((e, i) => (
                  <Paper key={i} variant="outlined" sx={{ p: 1.5, fontFamily: MONO, fontSize: 12.5, whiteSpace: "pre-wrap", wordBreak: "break-word", color: "error.main" }}>
                    {e}
                  </Paper>
                ))}
                {failedStep && (
                  <Box>
                    <Typography variant="h3" sx={{ mb: 1 }}>
                      Failed step
                    </Typography>
                    <Typography sx={{ fontFamily: MONO, fontSize: 13, mb: 1 }}>
                      #{failedStep.step.n} {failedStep.step.name}
                    </Typography>
                    <Paper variant="outlined" sx={{ p: 1.5, fontFamily: MONO, fontSize: 12, whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 420, overflow: "auto", bgcolor: "background.default" }}>
                      {failedStep.output.join("\n") || "(no output)"}
                    </Paper>
                  </Box>
                )}
                {!hint && !progress?.errors.length && !recordErrors.length && !failedStep && <Typography color="text.secondary">The build failed without an error message. See its Logs.</Typography>}
              </Stack>
            </Box>
          ),
        }}
      />
    </Box>
  );
}
