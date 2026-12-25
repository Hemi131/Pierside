/**
 * The notification center: a panel from the sidebar's "Notifications" item listing what happened (alerts,
 * finished jobs, toasts, AI access questions, a newer release), kept by the backend for a week
 * (api/notifications.ts). Read / unread is shared by every window on the backend.
 *
 * Reading: a click on an entry opens what it is about and marks it read; everything else the panel showed
 * is marked read when it closes (it stays marked unread while the panel is open, so what was new can
 * still be told apart).
 */
import { MouseEvent, ReactNode, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  Box,
  Button,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Divider,
  FormControlLabel,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Select,
  Stack,
  Switch,
  Tooltip,
  Typography,
} from "@mui/material";
import CheckCircleOutlineIcon from "@mui/icons-material/CheckCircleOutline";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import DoneAllIcon from "@mui/icons-material/DoneAll";
import ErrorOutlineIcon from "@mui/icons-material/ErrorOutline";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";
import MarkEmailUnreadOutlinedIcon from "@mui/icons-material/MarkEmailUnreadOutlined";
import MoreVertIcon from "@mui/icons-material/MoreVert";
import NotificationsOffOutlinedIcon from "@mui/icons-material/NotificationsOffOutlined";
import NotificationsOutlinedIcon from "@mui/icons-material/NotificationsOutlined";
import SettingsOutlinedIcon from "@mui/icons-material/SettingsOutlined";
import WarningAmberIcon from "@mui/icons-material/WarningAmber";
import { api } from "../api/ddclient";
import {
  clearNotifications,
  markAllNotificationsRead,
  markNotifications,
  muteAlerts,
  mutedUntil,
  Notification,
  pauseAlerts,
  refreshNotifications,
  removeNotification,
  setCurrentEngine,
  startNotifications,
  unmuteAlert,
  useNotifications,
} from "../api/notifications";
import { usePersistentState } from "../hooks/usePersistentState";
import { useEngine } from "../hooks/useEngine";
import { href, navigate } from "../hooks/useRoute";
import { relativeTime } from "../utils/format";
import { activateEngine, EngineList, switchFailed } from "../views/engines/engineApi";
import { requestContainerSearch } from "../views/containers/containerSearch";
import { allowDesktopAlerts, DESKTOP_ALERTS_PREF, desktopAlertsSupported, tryDesktopAlert } from "./EngineAlerts";
import { useFeedback } from "./Feedback";

const MUTE_MS = 60 * 60 * 1000;
const PANEL_WIDTH = 420;

/** Keeps this window's list current: the first read, and again whenever the backend says it changed. */
export function NotificationsSync() {
  const { onEvent, engine } = useEngine();
  const activeId = engine?.engine?.id;
  useEffect(() => startNotifications(), []);
  useEffect(() => setCurrentEngine(activeId), [activeId]);
  useEffect(
    () =>
      onEvent((e) => {
        if (e.type === "notifications") refreshNotifications();
      }),
    [onEvent],
  );
  return null;
}

// ---- opening what an entry is about -------------------------------------------------------------------

/** Opens About (the update), from anywhere. */
export function openAbout(): void {
  window.dispatchEvent(new Event("pierside:open-about"));
}

function openEntry(n: Notification, activeId: string | undefined, containerIds: Set<string> | null, showError: (m: string) => void): boolean {
  const link = n.link;
  if (!link?.route?.length) return false;
  if (link.route[0] === "about") {
    openAbout();
    return true;
  }
  if (link.engineId && activeId && link.engineId !== activeId) {
    activateEngine(link.engineId, href(...link.route)).catch((err) => switchFailed(err, showError));
    return true;
  }
  // A container that is gone (recreated, removed): the Containers list, searching for its name.
  if (link.route[0] === "containers" && link.route[1] && containerIds && !containerIds.has(link.route[1]) && link.name) {
    requestContainerSearch(link.name);
    navigate("containers");
    return true;
  }
  navigate(...link.route);
  return true;
}

// ---- the sidebar item's badge -------------------------------------------------------------------------

/** The unread count for the sidebar item: red when an unread entry is an error. */
export function useNotificationBadge(): { count: number; error: boolean } {
  const { unread, unreadErrors } = useNotifications();
  return { count: unread, error: unreadErrors };
}

// ---- the panel --------------------------------------------------------------------------------------------

type Filter = "all" | "unread" | "problems" | "jobs";
const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "unread", label: "Unread" },
  { value: "problems", label: "Problems" },
  { value: "jobs", label: "Jobs" },
];

function matches(n: Notification, f: Filter, engine: string): boolean {
  if (engine && (n.engineId ?? "") !== engine) return false;
  if (f === "unread") return !n.read;
  if (f === "problems") return n.severity === "error" || n.severity === "warning";
  if (f === "jobs") return n.source === "job";
  return true;
}

function dayLabel(at: number, now: Date): string {
  const d = new Date(at * 1000);
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (d.getTime() >= today) return "Today";
  if (d.getTime() >= today - 86_400_000) return "Yesterday";
  return "Earlier";
}

function SeverityIcon({ severity }: { severity: Notification["severity"] }) {
  const sx = { mt: 0.25, fontSize: 18 };
  if (severity === "error") return <ErrorOutlineIcon color="error" sx={sx} />;
  if (severity === "warning") return <WarningAmberIcon color="warning" sx={sx} />;
  if (severity === "success") return <CheckCircleOutlineIcon color="success" sx={sx} />;
  return <InfoOutlinedIcon color="info" sx={sx} />;
}

function EngineChip({ name, color }: { name: string; color?: string }) {
  return (
    <Chip
      size="small"
      variant="outlined"
      label={name}
      icon={color ? <Box component="span" sx={{ width: 8, height: 8, borderRadius: "50%", bgcolor: color, ml: "6px !important" }} /> : undefined}
      sx={{ height: 18, fontSize: 11, maxWidth: 160, "& .MuiChip-label": { px: 0.75 } }}
    />
  );
}

function Row({
  n,
  now,
  activeId,
  engineColor,
  onOpen,
  onMark,
}: {
  n: Notification;
  now: number;
  activeId: string | undefined;
  engineColor?: string;
  onOpen: (n: Notification) => void;
  onMark: (n: Notification) => void;
}) {
  const { toast } = useFeedback();
  const [expanded, setExpanded] = useState(false);
  const [long, setLong] = useState(false);
  const textRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = textRef.current;
    if (el) setLong(el.scrollHeight > el.clientHeight + 1 || n.text.includes("\n"));
  }, [n.text]);
  const unread = !n.read;
  const elsewhere = !!n.link?.engineId && !!activeId && n.link.engineId !== activeId;
  const canOpen = !!n.link?.route?.length;
  const muteKey = n.alert?.muteKey;
  const muted = muteKey ? mutedUntil(muteKey) > Date.now() : false;
  const stop = (e: MouseEvent) => e.stopPropagation();

  return (
    <Box
      role={canOpen ? "button" : undefined}
      tabIndex={0}
      onClick={() => (canOpen ? onOpen(n) : setExpanded((x) => !x))}
      onKeyDown={(e) => {
        // Not Enter on one of its buttons, which bubbles up here.
        if (e.key === "Enter" && e.target === e.currentTarget) canOpen ? onOpen(n) : setExpanded((x) => !x);
      }}
      sx={{
        position: "relative",
        display: "flex",
        gap: 1.25,
        px: 2,
        py: 1.25,
        cursor: "pointer",
        borderTop: 1,
        borderColor: "divider",
        bgcolor: unread ? "action.hover" : undefined,
        "&:hover": { bgcolor: "action.selected" },
        "&:hover .row-actions, &:focus-within .row-actions": { opacity: 1 },
        "&:focus-visible": { outline: 2, outlineColor: "primary.main", outlineOffset: -2 },
      }}
    >
      {unread && <Box sx={{ position: "absolute", left: 6, top: 18, width: 6, height: 6, borderRadius: "50%", bgcolor: "primary.main" }} />}
      <SeverityIcon severity={n.severity} />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Stack direction="row" alignItems="baseline" spacing={1}>
          <Typography variant="body2" noWrap sx={{ fontWeight: unread ? 700 : 500, flex: 1, minWidth: 0 }}>
            {n.title}
            {n.count > 1 && (
              <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 0.75, fontWeight: 500 }}>
                ×{n.count}
              </Typography>
            )}
          </Typography>
          <Tooltip title={`${new Date(n.at * 1000).toLocaleString()}${n.count > 1 ? ` (first ${new Date(n.firstAt * 1000).toLocaleString()})` : ""}`}>
            <Typography variant="caption" color="text.secondary" sx={{ flexShrink: 0 }}>
              {relativeTime(n.at, now)}
            </Typography>
          </Tooltip>
        </Stack>
        <Typography
          ref={textRef}
          variant="body2"
          color="text.secondary"
          sx={{
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            ...(expanded ? {} : { display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden" }),
          }}
        >
          {n.text}
        </Typography>
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 0.5, minHeight: 20 }}>
          {n.engineName && <EngineChip name={n.engineName} color={engineColor} />}
          {elsewhere && (
            <Typography variant="caption" color="text.secondary">
              Opens after switching to it
            </Typography>
          )}
          {muted && (
            <Typography variant="caption" color="text.secondary">
              Muted
            </Typography>
          )}
          {(long || expanded) && (
            <Button
              size="small"
              onClick={(e) => {
                stop(e);
                setExpanded((x) => !x);
              }}
              sx={{ minWidth: 0, p: 0, fontSize: 12 }}
            >
              {expanded ? "Less" : "More"}
            </Button>
          )}
          <Box sx={{ flex: 1 }} />
          <Stack direction="row" className="row-actions" sx={{ opacity: 0, transition: "opacity 120ms" }} onClick={stop}>
            <Tooltip title={n.read ? "Mark as unread" : "Mark as read"}>
              <IconButton size="small" aria-label={n.read ? "Mark as unread" : "Mark as read"} onClick={() => onMark(n)}>
                {n.read ? <MarkEmailUnreadOutlinedIcon sx={{ fontSize: 16 }} /> : <DoneAllIcon sx={{ fontSize: 16 }} />}
              </IconButton>
            </Tooltip>
            {muteKey && !muted && (
              <Tooltip title="Mute alerts about this for 1 hour">
                <IconButton
                  size="small"
                  aria-label="Mute 1 hour"
                  onClick={() => {
                    const until = Date.now() + MUTE_MS;
                    muteAlerts([muteKey], until)
                      .then(() => toast("success", `Muted until ${new Date(until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.`, { keep: false }))
                      .catch((e) => toast("error", `Couldn't mute: ${(e as Error).message}`));
                  }}
                >
                  <NotificationsOffOutlinedIcon sx={{ fontSize: 16 }} />
                </IconButton>
              </Tooltip>
            )}
            <Tooltip title="Copy the text">
              <IconButton
                size="small"
                aria-label="Copy the text"
                onClick={() =>
                  void navigator.clipboard
                    .writeText(`${n.title}${n.engineName ? ` (${n.engineName})` : ""}: ${n.text}`)
                    .then(() => toast("success", "Copied", { keep: false }))
                    .catch(() => toast("error", "Couldn't copy", { keep: false }))
                }
              >
                <ContentCopyIcon sx={{ fontSize: 16 }} />
              </IconButton>
            </Tooltip>
            <Tooltip title="Remove">
              <IconButton size="small" aria-label="Remove" onClick={() => removeNotification(n.id)}>
                <DeleteOutlineIcon sx={{ fontSize: 16 }} />
              </IconButton>
            </Tooltip>
          </Stack>
        </Stack>
      </Box>
    </Box>
  );
}

export function NotificationPanel({ anchor, onClose }: { anchor: HTMLElement | null; onClose: () => void }) {
  const open = !!anchor;
  const { items, loaded } = useNotifications();
  const { engine, containers } = useEngine();
  const { toast, confirm } = useFeedback();
  const activeId = engine?.engine?.id;
  const [filter, setFilter] = usePersistentState<Filter>("notifications.filter", "all");
  const [engineFilter, setEngineFilter] = useState("");
  const [engines, setEngines] = useState<EngineList | null>(null);
  const [menu, setMenu] = useState<HTMLElement | null>(null);
  const [now, setNow] = useState(Date.now());
  // Unread when the panel opened (or came in while it was open): marked read when it closes.
  const seen = useRef(new Set<string>());
  // Marked unread by the user in this opening: they stay unread when it closes.
  const kept = useRef(new Set<string>());

  useEffect(() => {
    if (!open) return;
    setNow(Date.now());
    seen.current = new Set();
    kept.current = new Set();
    api
      .get<EngineList>("/engines")
      .then(setEngines)
      .catch(() => setEngines(null));
    const t = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(t);
  }, [open]);

  const shown = useMemo(() => items.filter((n) => matches(n, filter, engineFilter)), [items, filter, engineFilter]);
  if (open) shown.forEach((n) => !n.read && !kept.current.has(n.id) && seen.current.add(n.id));

  const close = () => {
    const ids = [...seen.current];
    seen.current = new Set();
    markNotifications(
      items.filter((n) => ids.includes(n.id) && !n.read).map((n) => n.id),
      true,
    );
    onClose();
  };

  const containerIds = containers ? new Set(containers.map((c) => c.id)) : null;
  const colorOf = (id?: string | null) => engines?.engines.find((e) => e.id === id)?.color;
  const engineIds = [...new Set(items.map((n) => n.engineId).filter((x): x is string => !!x))];
  const engineName = (id: string) => engines?.engines.find((e) => e.id === id)?.name ?? items.find((n) => n.engineId === id)?.engineName ?? id;

  const onMark = (n: Notification) => {
    if (n.read) {
      kept.current.add(n.id);
      seen.current.delete(n.id);
    }
    markNotifications([n.id], !n.read);
  };
  const onOpen = (n: Notification) => {
    if (!n.read) markNotifications([n.id]);
    if (openEntry(n, activeId, containerIds, (m) => toast("error", m))) close();
  };

  let lastGroup = "";
  const today = new Date(now);
  return (
    <Popover
      open={open}
      anchorEl={anchor}
      onClose={close}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "bottom", horizontal: "left" }}
      slotProps={{ paper: { sx: { width: PANEL_WIDTH, maxWidth: "calc(100vw - 72px)", height: "min(640px, calc(100vh - 24px))", display: "flex", flexDirection: "column", ml: 1 } } }}
    >
      <Stack direction="row" alignItems="center" spacing={1} sx={{ px: 2, pt: 1.5, pb: 1 }}>
        <Typography variant="h3" sx={{ flex: 1 }}>
          Notifications
        </Typography>
        <Tooltip title="Mark all as read">
          <span>
            <IconButton size="small" aria-label="Mark all as read" disabled={!items.some((n) => !n.read)} onClick={() => markAllNotificationsRead()}>
              <DoneAllIcon fontSize="small" />
            </IconButton>
          </span>
        </Tooltip>
        <Tooltip title="Alert settings">
          <IconButton size="small" aria-label="Alert settings" onClick={() => openAlertSettings()}>
            <SettingsOutlinedIcon fontSize="small" />
          </IconButton>
        </Tooltip>
        <IconButton size="small" aria-label="More" onClick={(e) => setMenu(e.currentTarget)}>
          <MoreVertIcon fontSize="small" />
        </IconButton>
        <Menu anchorEl={menu} open={!!menu} onClose={() => setMenu(null)}>
          <MenuItem
            disabled={!items.some((n) => n.read)}
            onClick={() => {
              setMenu(null);
              clearNotifications(true);
            }}
          >
            <ListItemText>Clear read</ListItemText>
          </MenuItem>
          <MenuItem
            disabled={!items.length}
            onClick={async () => {
              setMenu(null);
              if (await confirm({ title: "Clear all notifications?", message: "Every entry goes, unread ones too. Alerts that go on will be reported again.", confirmLabel: "Clear all", destructive: true }))
                clearNotifications(false);
            }}
          >
            <ListItemText>Clear all</ListItemText>
          </MenuItem>
        </Menu>
      </Stack>
      <Stack direction="row" alignItems="center" spacing={0.75} sx={{ px: 2, pb: 1.25, flexWrap: "wrap", rowGap: 0.75 }}>
        {FILTERS.map((f) => (
          <Chip
            key={f.value}
            size="small"
            label={f.value === "unread" ? `Unread${items.some((n) => !n.read) ? ` (${items.filter((n) => !n.read).length})` : ""}` : f.label}
            color={filter === f.value ? "primary" : "default"}
            variant={filter === f.value ? "filled" : "outlined"}
            onClick={() => setFilter(f.value)}
          />
        ))}
        <Box sx={{ flex: 1 }} />
        {engineIds.length > 1 && (
          <Select size="small" value={engineFilter} displayEmpty onChange={(e) => setEngineFilter(e.target.value)} sx={{ fontSize: 12, height: 26, minWidth: 110 }}>
            <MenuItem value="" sx={{ fontSize: 13 }}>
              All engines
            </MenuItem>
            {engineIds.map((id) => (
              <MenuItem key={id} value={id} sx={{ fontSize: 13 }}>
                {engineName(id)}
              </MenuItem>
            ))}
          </Select>
        )}
      </Stack>
      <Box sx={{ flex: 1, overflowY: "auto" }}>
        {!loaded ? (
          <Typography variant="body2" color="text.secondary" sx={{ p: 3, textAlign: "center" }}>
            Loading…
          </Typography>
        ) : shown.length === 0 ? (
          <Stack alignItems="center" spacing={1} sx={{ p: 4, textAlign: "center" }}>
            <NotificationsOutlinedIcon color="disabled" sx={{ fontSize: 40 }} />
            <Typography variant="body2" color="text.secondary">
              {items.length ? "Nothing matches this filter." : "Nothing new. Alerts, finished jobs and messages show up here, and are kept for a week."}
            </Typography>
          </Stack>
        ) : (
          shown.map((n) => {
            const group = dayLabel(n.at, today);
            const header: ReactNode =
              group !== lastGroup ? (
                <Typography key={`g-${group}`} variant="caption" color="text.secondary" sx={{ display: "block", px: 2, pt: 1.25, pb: 0.5, fontWeight: 600, textTransform: "uppercase", letterSpacing: 0.4 }}>
                  {group}
                </Typography>
              ) : null;
            lastGroup = group;
            return (
              <Box key={n.id}>
                {header}
                <Row n={n} now={now} activeId={activeId} engineColor={colorOf(n.engineId)} onOpen={onOpen} onMark={onMark} />
              </Box>
            );
          })
        )}
      </Box>
    </Popover>
  );
}

// ---- alert settings -------------------------------------------------------------------------------------

let settingsOpen = false;
const settingsListeners = new Set<() => void>();
function setSettingsOpen(v: boolean) {
  settingsOpen = v;
  settingsListeners.forEach((l) => l());
}
/** Opens the alert settings (mutes, pause, desktop notifications), from anywhere. */
export function openAlertSettings(): void {
  setSettingsOpen(true);
}

const at = (ms: number) => new Date(ms).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const FOREVER_S = 4_000_000_000; // "until resumed"

function muteLabel(key: string, items: Notification[], engineName: (id: string) => string): string {
  const entry = items.find((n) => n.alert?.muteKey === key);
  if (key.startsWith("service:")) return `Swarm service ${entry?.alert?.name ? `"${entry.alert.name}"` : key.slice(8)}`;
  const [engine, kind, ...rest] = key.split(":");
  if (kind === "engine") return `Engine "${engineName(engine)}" (down / up)`;
  if (kind === "container") return `Container "${rest.join(":")}" on ${engineName(engine)}`;
  if (kind?.startsWith("server-")) return `${entry?.title ?? kind} on ${engineName(engine)}`;
  if (kind === "image") return `Newer images of ${rest.join(":")} on ${engineName(engine)}`;
  return key;
}

export function AlertSettingsDialog() {
  const open = useSyncExternalStore(
    (l) => {
      settingsListeners.add(l);
      return () => void settingsListeners.delete(l);
    },
    () => settingsOpen,
  );
  const { settings, items } = useNotifications();
  const { toast } = useFeedback();
  const [desktopAlerts, setDesktopAlerts] = usePersistentState(DESKTOP_ALERTS_PREF, false);
  const [engines, setEngines] = useState<EngineList | null>(null);
  const [, tick] = useState(0);
  useEffect(() => {
    if (!open) return;
    api
      .get<EngineList>("/engines")
      .then(setEngines)
      .catch(() => setEngines(null));
    const t = window.setInterval(() => tick((x) => x + 1), 30_000);
    return () => window.clearInterval(t);
  }, [open]);
  const engineName = (id: string) => engines?.engines.find((e) => e.id === id)?.name ?? items.find((n) => n.engineId === id)?.engineName ?? id;
  const now = Date.now();
  const pausedUntil = settings.pausedUntil * 1000;
  const paused = pausedUntil > now;
  const mutes = Object.entries(settings.mutes)
    .filter(([, t]) => t * 1000 > now)
    .sort((a, b) => a[1] - b[1]);
  const failed = (e: unknown) => toast("error", `Couldn't save: ${(e as Error).message}`);

  const switchDesktop = async (on: boolean) => {
    if (!on) return setDesktopAlerts(false);
    if (!(await allowDesktopAlerts())) {
      toast("warning", "Notifications are blocked for Pierside here. Allow them in the browser's or system's settings and try again.");
      return;
    }
    setDesktopAlerts(true);
    const why = await tryDesktopAlert("Pierside", "This is how a container problem will be announced.");
    if (why) toast("warning", why);
  };

  return (
    <Dialog open={open} onClose={() => setSettingsOpen(false)} maxWidth="xs" fullWidth>
      <DialogTitle>Alert settings</DialogTitle>
      <DialogContent>
        <Stack spacing={2}>
          {desktopAlertsSupported() && (
            <FormControlLabel
              sx={{ alignItems: "flex-start", ml: 0 }}
              control={<Switch size="small" checked={desktopAlerts} onChange={(e) => void switchDesktop(e.target.checked)} sx={{ mt: 0.25 }} />}
              label={
                <Box sx={{ ml: 1 }}>
                  <Typography variant="body2">Desktop notifications</Typography>
                  <Typography variant="caption" color="text.secondary">
                    A notification of your system for each alert (a container out of memory, unhealthy or restarting, a failing Swarm task, an engine or server problem) while
                    Pierside is open but not in front. Set for this window.
                  </Typography>
                </Box>
              }
            />
          )}
          <Divider />
          <Box>
            <Typography variant="body2" sx={{ fontWeight: 600, mb: 0.5 }}>
              Pause all alerts
            </Typography>
            {paused ? (
              <Stack direction="row" alignItems="center" spacing={1}>
                <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                  {settings.pausedUntil >= FOREVER_S ? "Paused until you resume them." : `Paused until ${at(pausedUntil)}.`} They are still kept here, as read.
                </Typography>
                <Button size="small" variant="outlined" onClick={() => void pauseAlerts(0).catch(failed)}>
                  Resume
                </Button>
              </Stack>
            ) : (
              <Stack direction="row" spacing={1}>
                <Button size="small" variant="outlined" onClick={() => void pauseAlerts(now + 15 * 60_000).catch(failed)}>
                  15 min
                </Button>
                <Button size="small" variant="outlined" onClick={() => void pauseAlerts(now + 60 * 60_000).catch(failed)}>
                  1 hour
                </Button>
                <Button size="small" variant="outlined" onClick={() => void pauseAlerts(FOREVER_S * 1000).catch(failed)}>
                  Until resumed
                </Button>
              </Stack>
            )}
          </Box>
          <Divider />
          <Box>
            <Typography variant="body2" sx={{ fontWeight: 600, mb: 0.5 }}>
              Muted
            </Typography>
            {mutes.length === 0 ? (
              <Typography variant="body2" color="text.secondary">
                Nothing is muted. Mute an alert from its notification or from its entry here.
              </Typography>
            ) : (
              <Stack divider={<Divider flexItem />}>
                {mutes.map(([key, until]) => (
                  <Stack key={key} direction="row" alignItems="center" spacing={1} sx={{ py: 0.75 }}>
                    <ListItemIcon sx={{ minWidth: 0 }}>
                      <NotificationsOffOutlinedIcon fontSize="small" color="disabled" />
                    </ListItemIcon>
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography variant="body2" noWrap>
                        {muteLabel(key, items, engineName)}
                      </Typography>
                      <Typography variant="caption" color="text.secondary">
                        until {at(until * 1000)}
                      </Typography>
                    </Box>
                    <Button size="small" onClick={() => void unmuteAlert(key).catch(failed)}>
                      Unmute
                    </Button>
                  </Stack>
                ))}
              </Stack>
            )}
          </Box>
        </Stack>
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="contained" onClick={() => setSettingsOpen(false)}>
          Close
        </Button>
      </DialogActions>
    </Dialog>
  );
}
