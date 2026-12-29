/**
 * Asks the user to allow an AI assistant's request (see AccessView.tsx). Mounted once in the layout
 * so the question appears wherever the user is in Pierside; the backend holds the assistant's call
 * meanwhile (backend/app/services/mcp_access.py, Approvals).
 */
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Menu, MenuItem, Stack, Tooltip, Typography } from "@mui/material";
import ArrowDropDownIcon from "@mui/icons-material/ArrowDropDown";
import { api, ApiError } from "../../api/ddclient";
import { useFeedback } from "../../components/Feedback";
import { useEngine } from "../../hooks/useEngine";
import { MONO } from "../../theme";
import type { AccessRequest, ShownContent, Trust } from "./AccessView";

// The backend announces new questions over the live channel; this slow check only covers a window
// whose live channel is down.
const POLL_MS = 20000;
/** How long a new question's allowing buttons stay disabled. */
const ARM_MS = 700;

/** What the user decided, for the toast after answering (so a wrong click is noticed at once). */
const DECIDED: Record<string, string> = {
  deny: "Denied",
  deny_pause: "Denied; further requests paused for 2 minutes",
  session: "Allowed for this session",
  permanent: "Added to the connection",
  once: "Assistant allowed for this session",
  day: "Assistant trusted for 24 hours",
  week: "Assistant trusted for 7 days",
  month: "Assistant trusted for 30 days",
  always: "Assistant trusted always",
  allow: "Allowed",
};

/** One question. A session's questions share an id (there is one at a time), so the id alone would
 * also hide the next question from a session whose earlier one was answered here. */
const questionKey = (r: AccessRequest) => `${r.id}@${r.createdAt}`;

/** "delete_container" -> "delete container". */
const toolText = (tool: string) => tool.replace(/_/g, " ");

const boxSx = { p: 1.5, borderRadius: 1, bgcolor: "action.hover", fontFamily: MONO, fontSize: 12.5, whiteSpace: "pre-wrap", wordBreak: "break-all", overflow: "auto", m: 0 } as const;

const count = (n: number) => n.toLocaleString("en-US");

/** A longer text: how long it is and whether something is missing come first, since the box scrolls. */
function TextBox({ label, text, maxHeight = 200 }: { label?: string; text: ShownContent; maxHeight?: number }) {
  const size = text.chars ?? text.value.length;
  const lines = text.value.split("\n").length;
  return (
    <>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 0.5 }}>
        {[label, `${count(size)} characters${text.omitted ? "" : `, ${count(lines)} line${lines === 1 ? "" : "s"}`}`].filter(Boolean).join(": ")}
      </Typography>
      {!!text.omitted && (
        <Alert severity="warning" sx={{ mb: 0.5, py: 0 }}>
          Only the start is shown: {count(text.omitted)} more characters aren&apos;t.
        </Alert>
      )}
      <Box component="pre" tabIndex={0} sx={{ ...boxSx, maxHeight }}>
        {text.value}
      </Box>
    </>
  );
}

/** Code with line numbers and wrapped lines, so nothing of a long line lies outside the box. */
function CodeBox({ code, maxHeight }: { code: string; maxHeight: number }) {
  const lines = code.replace(/\n$/, "").split("\n");
  return (
    <Box tabIndex={0} sx={{ ...boxSx, mt: 1, maxHeight, tabSize: 4, display: "grid", gridTemplateColumns: "auto minmax(0, 1fr)", columnGap: 1.5 }}>
      {lines.map((line, i) => (
        <Fragment key={i}>
          <Box component="span" sx={{ color: "text.disabled", textAlign: "right", userSelect: "none" }}>
            {i + 1}
          </Box>
          <span>{line}</span>
        </Fragment>
      ))}
    </Box>
  );
}

/** One change of a plan; the content of a file it writes opens under it. */
function PlanItem({ line, content, strong }: { line: string; content?: ShownContent | null; strong?: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <Typography component="li" color={strong ? undefined : "text.secondary"} sx={{ fontFamily: MONO, fontSize: 12.5, fontWeight: strong ? 600 : undefined, wordBreak: "break-word" }}>
      {line}
      {content && (
        <Box sx={{ fontWeight: 400 }}>
          <Button size="small" onClick={() => setOpen((v) => !v)}>
            {open ? "Hide the content" : `Show the content (${count(content.chars ?? content.value.length)} characters)`}
          </Button>
          {open && <TextBox text={content} maxHeight={180} />}
        </Box>
      )}
    </Typography>
  );
}

export function AccessPrompt() {
  const { toast } = useFeedback();
  const { onEvent } = useEngine();
  const [requests, setRequests] = useState<AccessRequest[]>([]);
  const [busy, setBusy] = useState(false);
  const [longer, setLonger] = useState<HTMLElement | null>(null);
  const [showScript, setShowScript] = useState(false);
  const answered = useRef(new Set<string>());

  const stopped = useRef(false);
  const load = useCallback(
    () =>
      api
        .get<AccessRequest[]>("/mcp-access/requests")
        .then((r) => !stopped.current && setRequests(r.filter((x) => !answered.current.has(questionKey(x)))))
        .catch(() => undefined), // backend not reachable right now: nothing to ask
    [],
  );

  useEffect(() => {
    stopped.current = false;
    void load();
    const timer = window.setInterval(() => void load(), POLL_MS);
    const off = onEvent((e) => {
      if (e.type === "mcp") void load();
    });
    return () => {
      stopped.current = true;
      window.clearInterval(timer);
      off();
    };
  }, [onEvent, load]);

  const req = requests[0];

  // A new question can open right where the last one was answered: its allowing buttons wait a moment,
  // so a click (or double click) meant for the previous question can't answer this one. Deny is never held.
  const key = req ? questionKey(req) : "";
  const [armed, setArmed] = useState("");
  useEffect(() => {
    if (!key) return;
    const timer = window.setTimeout(() => setArmed(key), ARM_MS);
    return () => window.clearTimeout(timer);
  }, [key]);
  const held = armed !== key;
  useEffect(() => setLonger(null), [key]); // its menu belongs to the question it was opened for

  if (!req) return null;

  const answer = async (decision: "deny" | "deny_pause" | "allow" | "allow_kind" | "once" | "session" | "permanent" | Exclude<Trust, "none">) => {
    setLonger(null);
    setShowScript(false);
    setBusy(true);
    let stale = false;
    try {
      // createdAt names the question shown here: if the assistant replaced it meanwhile, the backend
      // decides nothing (409) and the new question is shown instead.
      await api.post(`/mcp-access/requests/${encodeURIComponent(req.id)}`, { decision, createdAt: req.createdAt });
      // Not after each call's confirmation (those can come one after another); the grants are the ones
      // that last, so a wrong click there is told at once.
      if (req.kind === "session" || req.kind === "access") {
        const what = req.kind === "access" && req.items?.length ? `: ${req.items.join("; ")}` : ` (${req.profile})`;
        toast(decision.startsWith("deny") ? "info" : "success", `${DECIDED[decision] ?? decision}${what}`);
      }
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      stale = status === 409;
      if (!stale && status !== 404) {
        // It wasn't answered: the assistant still waits, so the question stays.
        toast("error", `Your answer didn't get through, so the question stays open. Try again. (${(e as Error).message})`);
        setBusy(false);
        return;
      }
      toast(stale ? "warning" : "info", (e as Error).message);
    }
    answered.current.add(questionKey(req));
    setRequests((cur) => cur.filter((x) => questionKey(x) !== questionKey(req)));
    setBusy(false);
    if (stale) void load();
  };

  const call = req.kind === "call";
  const access = req.kind === "access";
  const script = req.kind === "script";
  const plan = req.kind === "plan";
  const fields = req.fields ?? [];
  const codeLines = (req.script ?? "").replace(/\n$/, "").split("\n").length;
  const changes = (req.items ?? []).length + (req.also ?? []).length;
  const isLong = (f: ShownContent) => f.chars !== undefined || f.value.length > 120 || f.value.includes("\n");
  const unseen = req.hidden && (
    <Alert severity="warning" sx={{ mt: 1.5 }}>
      This has characters you couldn&apos;t see. They are written out here, for example as \u202e or [600 spaces]. Look closely before you allow it.
    </Alert>
  );
  return (
    <Dialog open maxWidth={script || plan || fields.some(isLong) ? "md" : access || call ? "sm" : "xs"} fullWidth>
      <DialogTitle>
        {access ? "Give the assistant more access?" : script ? "Run this script?" : plan ? "Allow the script's changes?" : call ? "Allow this action?" : "Allow an AI assistant?"}
      </DialogTitle>
      <DialogContent>
        {script ? (
          <>
            <Typography>
              An assistant using <b>{req.profile}</b> (code <b style={{ fontFamily: MONO }}>{req.code}</b>) wants to run this script ({count(codeLines)} line{codeLines === 1 ? "" : "s"}):
            </Typography>
            {unseen}
            <CodeBox code={req.script ?? ""} maxHeight={380} />
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
              It runs in a sandbox on this computer and can only call the tools this connection allows; each call is checked like a direct one, and changes are asked
              about as the connection says.
            </Typography>
          </>
        ) : plan ? (
          <>
            <Typography>
              A script of an assistant using <b>{req.profile}</b> ran once without changing anything. If you allow it, it runs again and may make only{" "}
              <b>{changes === 1 ? "this change" : `these ${count(changes)} changes`}</b>:
            </Typography>
            {unseen}
            <Box component="ul" sx={{ mt: 1, mb: 0, pl: 2.5, maxHeight: 260, overflow: "auto" }}>
              {(req.items ?? []).map((item, i) => (
                <PlanItem key={`${key}-${i}`} line={item} content={req.itemContents?.[i]} strong />
              ))}
            </Box>
            {(req.also ?? []).length > 0 && (
              <>
                <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                  Also made, which this connection doesn't ask about:
                </Typography>
                <Box component="ul" sx={{ mt: 0.5, mb: 0, pl: 2.5, maxHeight: 160, overflow: "auto" }}>
                  {(req.also ?? []).map((item, i) => (
                    <PlanItem key={`${key}-also-${i}`} line={item} content={req.alsoContents?.[i]} />
                  ))}
                </Box>
              </>
            )}
            <Button size="small" sx={{ mt: 1 }} onClick={() => setShowScript((v) => !v)}>
              {showScript ? "Hide the script" : "Show the script"}
            </Button>
            {showScript && <CodeBox code={req.script ?? ""} maxHeight={300} />}
          </>
        ) : access ? (
          <>
            <Typography>
              An assistant using <b>{req.profile}</b> asks for more than that connection allows:
            </Typography>
            <Box component="ul" sx={{ mt: 1, mb: 0, pl: 2.5, maxHeight: 300, overflow: "auto" }}>
              {(req.items ?? []).map((item) => (
                <Typography component="li" key={item} sx={{ fontWeight: 600, wordBreak: "break-word" }}>
                  {item}
                </Typography>
              ))}
            </Box>
            {(req.items ?? []).some((item) => item.startsWith("Container:") || item.startsWith("Compose project:")) && (
              <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                Pierside&apos;s own, extension and Kubernetes containers never match, even when allowed.
              </Typography>
            )}
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
              Its reason, in its own words:
            </Typography>
            {unseen}
            <Box sx={{ mt: 0.5, p: 1.5, borderRadius: 1, bgcolor: "action.hover", fontSize: 13.5, whiteSpace: "pre-wrap", wordBreak: "break-word", maxHeight: 140, overflow: "auto" }}>{req.detail}</Box>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1.5 }}>
              Decide by the list, not by the reason. If you didn't ask the assistant for something that needs this, deny.
            </Typography>
          </>
        ) : call ? (
          <>
            <Typography>
              {req.via ? <>A script ({req.via}) of an assistant using </> : <>An assistant using </>}
              <b>{req.profile}</b> wants to <b>{toolText(req.tool)}</b>
              {req.target ? (
                <>
                  {" on "}
                  <b>{req.target}</b>
                </>
              ) : null}
              {fields.length > 0 ? ":" : "."}
            </Typography>
            {req.about && (
              <Typography variant="body2" color="text.secondary" sx={{ wordBreak: "break-word" }}>
                {req.about}
              </Typography>
            )}
            {req.warning && (
              <Alert severity="warning" sx={{ mt: 1.5 }}>
                This container {req.warning}. An assistant renamed it.
              </Alert>
            )}
            {unseen}
            <Stack spacing={1} sx={{ mt: 1.5 }}>
              {fields.map((f, i) =>
                isLong(f) ? (
                  <Box key={`${key}-${i}`}>
                    <TextBox label={toolText(f.name)} text={f} maxHeight={fields.filter(isLong).length > 1 ? 180 : 320} />
                  </Box>
                ) : (
                  <Typography key={`${key}-${i}`} variant="body2" sx={{ wordBreak: "break-word" }}>
                    <Box component="span" sx={{ color: "text.secondary" }}>
                      {toolText(f.name)}:{" "}
                    </Box>
                    <Box component="span" sx={{ fontFamily: MONO, fontSize: 12.5, whiteSpace: "pre-wrap" }}>
                      {f.value}
                    </Box>
                  </Typography>
                ),
              )}
            </Stack>
          </>
        ) : (
          <>
            <Typography>
              An assistant wants to use the connection <b>{req.profile}</b>. It will be able to do what that connection allows, and nothing else.
            </Typography>
            <Stack direction="row" alignItems="baseline" spacing={1} sx={{ mt: 1.5 }}>
              <Typography color="text.secondary">Code</Typography>
              <Typography sx={{ fontFamily: MONO, fontSize: 18, fontWeight: 600, letterSpacing: 2 }}>{req.code}</Typography>
            </Stack>
            <Typography variant="body2" color="text.secondary">
              The assistant shows the same code. If you didn't just start an assistant, or the code differs, deny.
            </Typography>
          </>
        )}
        {requests.length > 1 && (
          <Alert severity="info" sx={{ mt: 2, py: 0 }}>
            {requests.length - 1} more waiting.
          </Alert>
        )}
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" color="error" disabled={busy} onClick={() => void answer("deny")} autoFocus>
          Deny
        </Button>
        {access && (
          <Tooltip title="Deny, and this assistant session can't ask for more access for 2 minutes">
            <Button color="error" disabled={busy} onClick={() => void answer("deny_pause")}>
              Deny, pause 2 min
            </Button>
          </Tooltip>
        )}
        <Box sx={{ flex: 1 }} />
        {access ? (
          <>
            <Button variant="outlined" disabled={busy || held} onClick={() => void answer("permanent")}>
              Add to connection
            </Button>
            <Button variant="contained" disabled={busy || held} onClick={() => void answer("session")}>
              Allow this session
            </Button>
          </>
        ) : call || script || plan ? (
          <>
            {call && req.kindOption && (
              <Tooltip title="This call and the script's later calls of this tool on the same engine, until the script ends. One with more reach (a host folder, replacing the container) asks again.">
                <Button variant="outlined" disabled={busy || held} onClick={() => void answer("allow_kind")}>
                  Allow all &quot;{toolText(req.tool)}&quot; of this script
                </Button>
              </Tooltip>
            )}
            <Button variant="contained" disabled={busy || held} onClick={() => void answer("allow")}>
              {script ? "Run" : plan ? "Allow these changes" : "Allow"}
            </Button>
          </>
        ) : (
          <>
            <Button variant="outlined" disabled={busy || held} endIcon={<ArrowDropDownIcon />} onClick={(e) => setLonger(e.currentTarget)}>
              Allow longer
            </Button>
            <Menu anchorEl={longer} open={!!longer} onClose={() => setLonger(null)}>
              <MenuItem disabled={busy || held} onClick={() => void answer("day")}>For 24 hours</MenuItem>
              <MenuItem disabled={busy || held} onClick={() => void answer("week")}>For 7 days</MenuItem>
              <MenuItem disabled={busy || held} onClick={() => void answer("month")}>For 30 days</MenuItem>
              <MenuItem disabled={busy || held} onClick={() => void answer("always")}>Always (never ask again)</MenuItem>
            </Menu>
            <Button variant="contained" disabled={busy || held} onClick={() => void answer("once")}>
              Allow this session
            </Button>
          </>
        )}
      </DialogActions>
    </Dialog>
  );
}
