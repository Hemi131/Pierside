/** File browser for volume stored data (read-only) and container files (upload, edit, new file/folder). */
import { DragEvent, lazy, MouseEvent as ReactMouseEvent, ReactNode, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Breadcrumbs,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  LinearProgress,
  Menu,
  MenuItem,
  Link,
  Paper,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import UploadFileOutlinedIcon from "@mui/icons-material/UploadFileOutlined";
import NoteAddOutlinedIcon from "@mui/icons-material/NoteAddOutlined";
import CreateNewFolderOutlinedIcon from "@mui/icons-material/CreateNewFolderOutlined";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import SaveOutlinedIcon from "@mui/icons-material/SaveOutlined";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import FolderIcon from "@mui/icons-material/Folder";
import InsertDriveFileOutlinedIcon from "@mui/icons-material/InsertDriveFileOutlined";
import LinkIcon from "@mui/icons-material/Link";
import RefreshIcon from "@mui/icons-material/Refresh";
import ArrowUpwardIcon from "@mui/icons-material/ArrowUpward";
import FileDownloadOutlinedIcon from "@mui/icons-material/FileDownloadOutlined";
import CloseIcon from "@mui/icons-material/Close";
import ContentCopyIcon from "@mui/icons-material/ContentCopy";
import { api, ApiError } from "../api/ddclient";
import { downloadFromBackend, uploadToBackend } from "../api/download";
import { copyText, formatBytes, relativeTime } from "../utils/format";
import { MONO } from "../theme";
import { useFeedback } from "./Feedback";
import { usePersistentState } from "../hooks/usePersistentState";
import { detectLanguage, LanguageId, languageLabel, LANGUAGES } from "./codeLanguages";
import { PermissionsDialog, PermissionsTarget } from "./PermissionsDialog";
import WrapTextIcon from "@mui/icons-material/WrapText";
import OpenInFullIcon from "@mui/icons-material/OpenInFull";
import CloseFullscreenIcon from "@mui/icons-material/CloseFullscreen";
import EditLocationAltOutlinedIcon from "@mui/icons-material/EditLocationAltOutlined";
import SearchIcon from "@mui/icons-material/Search";
import DifferenceOutlinedIcon from "@mui/icons-material/DifferenceOutlined";
import MoreVertIcon from "@mui/icons-material/MoreVert";
import EditOffOutlinedIcon from "@mui/icons-material/EditOffOutlined";
import LockOutlinedIcon from "@mui/icons-material/LockOutlined";
import CheckIcon from "@mui/icons-material/Check";
import { useElementWidth } from "../hooks/useElementWidth";
import { useHoldPage } from "../hooks/useHoldPage";
import { parseHash } from "../hooks/useRoute";
import { addEdit, addUpload } from "../api/unsaved";
import { holdPage } from "../api/pageEngine";
import { visible, visibleText } from "../utils/visible";
import { detectEol, toEditor, toFile, type Eol } from "../api/eol";

export interface FsEntry {
  name: string;
  path: string;
  type: "dir" | "file" | "link" | "other";
  size: number | null;
  mtime: number | null;
  mode: string;
  owner: string;
  linkToDir: boolean;
  /** Its name isn't UTF-8 (shown escaped), so no request can name it: listed only. */
  unusable?: boolean;
}

const UNUSABLE = "This name isn't UTF-8 text, so Pierside can only list it. Rename it in a terminal to open or change it.";
/** What a search below a folder found. Entries carry their full path. */
interface SearchResult {
  path: string;
  query: string;
  entries: FsEntry[];
  truncated: boolean;
  timedOut: boolean;
  skipped: boolean;
}

interface Preview {
  path: string;
  size: number | null;
  truncated: boolean;
  binary: boolean;
  content: string | null;
  /** What a save says it expects there still (backend: fswrite.check_version). */
  version?: string | null;
}

export interface FileBrowserApi {
  list: (path: string) => string; // vm.service URL
  preview: (path: string) => string; // vm.service URL
  download: (path: string) => string; // backend path (TCP)
  /** Names below a folder that contain the text; vm.service URL. */
  search?: (path: string, text: string) => string;
  /** Writable filesystems only (containers; volumes are browsed read-only). */
  write?: {
    upload: (dir: string, name: string) => string; // backend path (TCP), raw body
    save: string; // vm.service URL, PUT {path, content}
    mkdir: string; // vm.service URL, POST {path}
    remove: string; // vm.service URL, POST {path}: a file, or a folder with its contents
    chmod: string; // vm.service URL, POST {path, mode, recursive}
  };
  /** Sees every answer (server files: to show whether it went over SSH or through Docker). */
  onResult?: (result: unknown) => void;
  /** A failed request: resolve true to send it once more (e.g. after the user allowed something). */
  onDenied?: (error: unknown) => Promise<boolean>;
}

// Loaded when the first file is opened: the editor and its languages are a large part of the bundle.
const CodeEditor = lazy(() => import("./CodeEditor").then((m) => ({ default: m.CodeEditor })));

/** Rows drawn at once: a table with 100,000 of them freezes the window. */
const ROWS_STEP = 2000;

const q = (p: string) => encodeURIComponent(p);
export const volumeFsApi = (name: string): FileBrowserApi => ({
  list: (p) => `/volumes/${q(name)}/files?path=${q(p)}`,
  preview: (p) => `/volumes/${q(name)}/file?path=${q(p)}`,
  download: (p) => `/volumes/${q(name)}/download?path=${q(p)}`,
  search: (p, text) => `/volumes/${q(name)}/search?path=${q(p)}&q=${q(text)}`,
  // Changes go through a separate writable helper; browsing stays read-only (see backend helper.py).
  write: {
    upload: (dir, file) => `/volumes/${q(name)}/upload?path=${q(dir)}&filename=${q(file)}`,
    save: `/volumes/${q(name)}/file`,
    mkdir: `/volumes/${q(name)}/mkdir`,
    remove: `/volumes/${q(name)}/delete`,
    chmod: `/volumes/${q(name)}/chmod`,
  },
});

export const containerFsApi = (id: string): FileBrowserApi => ({
  list: (p) => `/containers/${id}/files?path=${q(p)}`,
  preview: (p) => `/containers/${id}/file?path=${q(p)}`,
  download: (p) => `/containers/${id}/download?path=${q(p)}`,
  search: (p, text) => `/containers/${id}/search?path=${q(p)}&q=${q(text)}`,
  write: {
    upload: (dir, name) => `/containers/${id}/upload?path=${q(dir)}&name=${q(name)}`,
    save: `/containers/${id}/file`,
    mkdir: `/containers/${id}/mkdir`,
    remove: `/containers/${id}/delete`,
    chmod: `/containers/${id}/chmod`,
  },
});

const join = (dir: string, name: string) => (dir === "/" ? `/${name}` : `${dir}/${name}`);
const parent = (p: string) => (p === "/" ? "/" : p.slice(0, p.lastIndexOf("/")) || "/");

function EntryIcon({ e }: { e: FsEntry }) {
  if (e.type === "dir") return <FolderIcon fontSize="small" sx={{ color: "primary.main" }} />;
  if (e.type === "link") return <LinkIcon fontSize="small" sx={{ color: e.linkToDir ? "primary.main" : "text.secondary" }} />;
  return <InsertDriveFileOutlinedIcon fontSize="small" sx={{ color: "text.secondary" }} />;
}

/** Asks for a file or folder name (window.prompt doesn't work inside Rancher Desktop). */
function NameDialog({ title, dir, onClose }: { title: string | null; dir: string; onClose: (name: string | null) => void }) {
  const [name, setName] = useState("");
  const valid = !!name.trim() && !name.includes("/") && name !== "." && name !== "..";
  useEffect(() => setName(""), [title]);
  return (
    <Dialog open={!!title} onClose={() => onClose(null)} maxWidth="xs" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <TextField
          autoFocus
          fullWidth
          label="Name"
          value={name}
          onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && valid && onClose(name.trim())}
          helperText={`In ${visible(dir)}`}
          sx={{ mt: 1 }}
          InputProps={{ sx: { fontFamily: MONO } }}
        />
      </DialogContent>
      <DialogActions sx={{ px: 3, pb: 2 }}>
        <Button variant="outlined" onClick={() => onClose(null)}>
          Cancel
        </Button>
        <Button variant="contained" disabled={!valid} onClick={() => onClose(name.trim())}>
          Create
        </Button>
      </DialogActions>
    </Dialog>
  );
}

export function FileBrowser({ fs, cannot, version = "", onEditing, emptyHint, start = "/", toolbar, goTo = false }: {
  fs: FileBrowserApi;
  /** Changes this filesystem can't make now, with the reason shown (a stopped container: no delete). */
  cannot?: { delete?: string; chmodRecursive?: string };
  /** Another value reads the folder shown again (the container restarted). An open edit stays. */
  version?: string;
  /** Whether a file is open with unsaved changes. */
  onEditing?: (editing: boolean) => void;
  emptyHint?: string;
  /** The folder shown first. */
  start?: string;
  /** Extra controls at the end of the path bar. */
  toolbar?: ReactNode;
  /** A button to type a folder to go to. */
  goTo?: boolean;
}) {
  const { toast, confirm } = useFeedback();
  const fileInput = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState<{ name: string; pct: number; index: number; total: number } | null>(null);
  // `coming`: the paths being uploaded or waiting for it.
  const uploads = useRef({ last: Promise.resolve(), stop: new AbortController(), turn: 0, waiting: 0, coming: new Set<string>() });
  const [dragOver, setDragOver] = useState(false);
  const [naming, setNaming] = useState<"file" | "folder" | null>(null);
  const [permissions, setPermissions] = useState<PermissionsTarget | null>(null);
  // Editor: draft text for `selected`; `isNew` when the file doesn't exist yet.
  const [draft, setDraft] = useState<string | null>(null);
  const [isNew, setIsNew] = useState(false);
  // Line endings: the editor always holds \n; `eol` is what gets written back.
  const [eol, setEol] = useState<Eol>("\n");
  // Review: the editor shows the edit as a diff against the file as loaded (read-only meanwhile).
  const [reviewing, setReviewing] = useState(false);
  // The preview/editor panel: maximized over the whole window, or beside the list at a width the
  // user can drag (kept between sessions).
  const [maximized, setMaximized] = useState(false);
  // Syntax highlighting: detected from the file name, unless the user picks another for this file.
  const [languageChoice, setLanguageChoice] = useState<{ path: string; id: LanguageId } | null>(null);
  const [languageMenu, setLanguageMenu] = useState<HTMLElement | null>(null);
  const [panelWidth, setPanelWidth] = usePersistentState<number | null>("files.previewWidth", null);
  const container = useRef<HTMLDivElement | null>(null);
  // Narrow layouts are decided by the widths of the browser's own boxes (it sits in tabs and dialogs).
  const [measureBox, boxWidth] = useElementWidth<HTMLDivElement>();
  const containerRef = useCallback(
    (el: HTMLDivElement | null) => {
      container.current = el;
      measureBox(el);
    },
    [measureBox],
  );
  const [listRef, listWidth] = useElementWidth<HTMLDivElement>();
  const [headerRef, headerWidth] = useElementWidth<HTMLDivElement>();
  const [moreMenu, setMoreMenu] = useState<HTMLElement | null>(null);
  const [saving, setSaving] = useState(false);
  // One setting for preview and editor, so long lines look the same in both.
  const [wrap, setWrap] = usePersistentState("files.wrapLines", true);
  const [path, setPath] = useState(start);
  const [typedPath, setTypedPath] = useState<string | null>(null);
  // Find by name: typing narrows the folder shown; Enter looks through its subfolders too.
  const [find, setFind] = useState("");
  const [found, setFound] = useState<SearchResult | null>(null);
  const [finding, setFinding] = useState(false);
  const [entries, setEntries] = useState<FsEntry[] | null>(null);
  const [cutOff, setCutOff] = useState(false); // the folder has more than the backend listed
  const [drawn, setDrawn] = useState(ROWS_STEP);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  // Answers can arrive out of order (a slow file, then a quick one): only the latest request counts, or a
  // late answer for file A would show, and be saved, under file B's name.
  const listSeq = useRef(0);
  const previewSeq = useRef(0);
  const searchSeq = useRef(0);
  // The folder the user is in or heading to: an action that ends later reloads its folder only if it's
  // still this one, rather than pulling the user back.
  const wantPath = useRef(start);

  // Every request goes through here, so the caller can watch answers and retry a refused one.
  const call = useCallback(
    async <T,>(run: () => Promise<T>): Promise<T> => {
      try {
        const r = await run();
        fs.onResult?.(r);
        return r;
      } catch (e) {
        if (!fs.onDenied || !(await fs.onDenied(e))) throw e;
        const r = await run();
        fs.onResult?.(r);
        return r;
      }
    },
    [fs],
  );

  const load = useCallback(
    (p: string) => {
      const seq = ++listSeq.current;
      searchSeq.current++; // a search still running was for the folder being left
      setFinding(false);
      wantPath.current = p;
      setLoading(true);
      setError(null);
      setFind("");
      setFound(null);
      call(() => api.get<{ path: string; entries: FsEntry[]; truncated?: boolean }>(fs.list(p)))
        .then((r) => {
          if (seq !== listSeq.current) return;
          wantPath.current = r.path; // the server's spelling, as `path` has it
          setEntries(r.entries);
          setCutOff(!!r.truncated);
          setDrawn(ROWS_STEP);
          setPath(r.path);
        })
        .catch((e) => seq === listSeq.current && setError((e as Error).message))
        .finally(() => seq === listSeq.current && setLoading(false));
    },
    [fs, call],
  );

  useEffect(() => load(start), [load, start]);

  /** After an action in `dir`: show its result there, if the user is still there. */
  const refreshIfStill = (dir: string) => {
    const same = (a: string) => (a.length > 1 ? a.replace(/\/+$/, "") : a);
    if (same(wantPath.current) === same(dir)) load(dir);
  };

  const loadPreview = (p: string) => {
    const seq = ++previewSeq.current;
    setPreview(null);
    setPreviewError(null);
    setPreviewLoading(true);
    call(() => api.get<Preview>(fs.preview(p)))
      .then((r) => seq === previewSeq.current && setPreview(r))
      .catch((err) => seq === previewSeq.current && setPreviewError((err as Error).message))
      .finally(() => seq === previewSeq.current && setPreviewLoading(false));
  };

  const detected = selected ? detectLanguage(selected) : "plain";
  const language = languageChoice && languageChoice.path === selected ? languageChoice.id : detected;
  // Worked out once per loaded file, not on every key press: each of these reads the whole text.
  const loaded = preview?.content ?? "";
  const original = useMemo(() => detectEol(loaded), [loaded]);
  const shown = useMemo(() => toEditor(loaded), [loaded]);
  const dirty = draft !== null && (isNew || draft !== shown || eol !== original.eol || original.mixed);

  // Leaving the editor (saved, cancelled, another file) ends a review too.
  useEffect(() => {
    if (draft === null) setReviewing(false);
  }, [draft]);

  const startEditing = () => {
    if (!preview) return;
    setEol(original.eol);
    setDraft(shown);
  };

  // Below this width of its own box the preview opens as a drawer over the list instead of beside it.
  const narrow = boxWidth !== null && boxWidth < 900;
  const drawer = narrow && !!selected && !maximized;
  // The list's columns that make way in a narrow list (Modified first, then Mode).
  const hideModified = listWidth !== null && listWidth < 620;
  const hideMode = listWidth !== null && listWidth < 500;
  // The preview header in steps: labelled buttons, then icons, then the extras in one menu.
  const compactHeader = headerWidth !== null && headerWidth < 520;
  const tinyHeader = headerWidth !== null && headerWidth < 400;

  // Esc leaves the maximized view, or closes the drawer, unless the editor used the key (e.g. to close its
  // search bar). Closing goes through closePreview, so an unsaved edit still asks.
  const closeRef = useRef<() => Promise<void>>(async () => undefined);
  useEffect(() => {
    if (!maximized && !drawer) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (maximized) setMaximized(false);
      else void closeRef.current();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [maximized, drawer]);

  // Drag the divider between the list and the preview/editor.
  const startPanelResize = (e: ReactMouseEvent) => {
    e.preventDefault();
    const box = container.current;
    if (!box) return;
    const right = box.getBoundingClientRect().right;
    const max = box.clientWidth - 260;
    const onMove = (ev: MouseEvent) => setPanelWidth(Math.round(Math.max(320, Math.min(max, right - ev.clientX))));
    const onUp = () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  };

  useHoldPage(dirty || saving); // an upload holds the page itself: it goes on when this browser is closed
  useEffect(() => (dirty && selected ? addEdit(visible(selected.split("/").pop() ?? ""), parseHash()) : undefined), [dirty, selected]);
  useEffect(() => onEditing?.(dirty), [dirty, onEditing]);
  useEffect(() => () => onEditing?.(false), [onEditing]);
  // The latest text, for a save whose answer arrives while the user types on.
  const typed = useRef({ draft, eol });
  typed.current = { draft, eol };

  const versionShown = useRef(version);
  useEffect(() => {
    if (versionShown.current === version) return;
    versionShown.current = version;
    load(wantPath.current);
    if (selected && draft === null) loadPreview(selected);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [version]);

  /** Leaving the editor with unsaved changes asks first. */
  const leaveEditor = async () => {
    if (!dirty) return true;
    return confirm({ title: "Discard changes?", message: "Your edits to this file haven't been saved.", confirmLabel: "Discard", destructive: true });
  };

  const searchBelow = () => {
    const text = find.trim();
    if (!fs.search || text.length < 2) return;
    const search = fs.search;
    const seq = ++searchSeq.current; // a newer search or a change of folder makes this one stale
    setFinding(true);
    setError(null);
    call(() => api.get<SearchResult>(search(path, text)))
      .then((r) => seq === searchSeq.current && setFound(r))
      .catch((e) => seq === searchSeq.current && setError((e as Error).message))
      .finally(() => seq === searchSeq.current && setFinding(false));
  };

  // The rows shown: what a search found (with full paths), or the folder, narrowed while typing.
  const needle = find.trim().toLowerCase();
  const rows = found ? found.entries : needle ? (entries ?? []).filter((e) => e.name.toLowerCase().includes(needle)) : entries;
  const rowPath = (e: FsEntry) => (found ? e.path : join(path, e.name));

  const open = async (e: FsEntry) => {
    if (e.unusable) return;
    if (!(await leaveEditor())) return;
    setDraft(null);
    setIsNew(false);
    const p = rowPath(e);
    if (e.type === "dir" || e.linkToDir) {
      setSelected(null);
      setPreview(null);
      load(p);
    } else if (e.type === "file" || e.type === "link") {
      setSelected(p);
      loadPreview(p);
    }
  };

  const closePreview = async () => {
    if (!(await leaveEditor())) return;
    setDraft(null);
    setIsNew(false);
    setSelected(null);
    setMaximized(false);
  };
  closeRef.current = closePreview;

  const uploadFiles = async (files: File[]) => {
    const w = fs.write;
    if (!w || !files.length) return;
    const dir = path;
    const queue = uploads.current;
    const existing = new Set((entries ?? []).map((e) => join(dir, e.name)));
    const clashes = files.filter((f) => existing.has(join(dir, f.name)) || queue.coming.has(join(dir, f.name)));
    if (clashes.length) {
      const ok = await confirm({
        title: clashes.length === 1 ? `Replace ${visible(clashes[0].name)}?` : `Replace ${clashes.length} files?`,
        message: `${clashes.map((f) => visible(f.name)).join(", ")} already exist${clashes.length === 1 ? "s" : ""} in ${visible(dir)}.`,
        confirmLabel: "Replace",
        destructive: true,
      });
      if (!ok) return;
    } else if (cutOff) {
      const ok = await confirm({
        title: "Upload into this folder?",
        message: `${visible(dir)} has more files than Pierside can list, so it can't tell whether ${files.length === 1 ? `${visible(files[0].name)} is` : "these files are"} there already. A file with the same name is replaced.`,
        confirmLabel: "Upload",
      });
      if (!ok) return;
    }
    // One after another: files dropped meanwhile wait for the ones before them. Cancel ends them all.
    const { signal } = queue.stop;
    files.forEach((f) => queue.coming.add(join(dir, f.name)));
    queue.waiting += files.length;
    const releases = [holdPage(), ...files.map((f) => addUpload(visible(f.name)))];
    const before = queue.last;
    const turn = (queue.turn += 1);
    queue.last = (async () => {
      await before;
      let done = 0;
      for (const [i, f] of files.entries()) {
        queue.waiting--;
        const show = (pct: number) => !signal.aborted && setUploading({ name: visible(f.name), pct, index: i + 1, total: files.length + queue.waiting - (files.length - i - 1) });
        if (!signal.aborted) {
          show(0);
          try {
            await call(() => uploadToBackend(w.upload(dir, f.name), f, (sent, total) => show(total ? (sent / total) * 100 : 0), signal));
            done++;
          } catch (e) {
            if (!signal.aborted) toast("error", `${visible(f.name)}: ${visibleText((e as Error).message)}`);
          }
        }
        queue.coming.delete(join(dir, f.name));
        releases[i + 1]();
      }
      releases[0]();
      if (queue.turn === turn) setUploading(null); // nothing waits after it
      if (done) toast("success", done === 1 ? `Uploaded ${files.length === 1 ? visible(files[0].name) : "1 file"} to ${visible(dir)}` : `Uploaded ${done} files to ${visible(dir)}`);
      refreshIfStill(dir);
    })();
  };

  const cancelUploads = () => {
    uploads.current.stop.abort();
    uploads.current.stop = new AbortController(); // for the next ones
    setUploading(null);
    toast("info", "Upload cancelled", { keep: false });
  };

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setDragOver(false);
    if (!fs.write) return;
    void uploadFiles([...e.dataTransfer.files].filter((f) => f.size > 0 || f.type !== ""));
  };

  const remove = async (e: FsEntry) => {
    if (!fs.write) return;
    const p = join(path, e.name);
    const isDir = e.type === "dir";
    const ok = await confirm({
      title: `Delete ${visible(e.name)}${isDir ? "/" : ""}?`,
      message: isDir ? `The folder ${visible(p)} and everything in it will be permanently deleted.` : `${visible(p)} will be permanently deleted.`,
      confirmLabel: "Delete",
      destructive: true,
    });
    if (!ok) return;
    try {
      const remove = fs.write.remove;
      await call(() => api.post(remove, { path: p }));
      toast("success", `${visible(e.name)} deleted`);
      if (selected === p || selected?.startsWith(p + "/")) {
        setDraft(null);
        setIsNew(false);
        setSelected(null);
      }
    } catch (err) {
      toast("error", visibleText((err as Error).message));
    }
    refreshIfStill(path);
  };

  const applyPermissions = async (change: { mode: string; recursive: boolean } | null) => {
    const target = permissions;
    setPermissions(null);
    if (!change || !target || !fs.write) return;
    try {
      const chmod = fs.write.chmod;
      await call(() => api.post(chmod, { path: target.path, ...change }));
      toast("success", `Permissions of ${visible(target.path.split("/").pop() ?? "")} set to ${change.mode}`);
    } catch (e) {
      toast("error", visibleText((e as Error).message));
    }
    refreshIfStill(path);
  };

  const create = async (name: string | null) => {
    const kind = naming;
    setNaming(null);
    if (!name || !fs.write) return;
    const p = join(path, name);
    if (kind === "folder") {
      try {
        const mkdir = fs.write.mkdir;
        await call(() => api.post(mkdir, { path: p }));
        toast("success", `Folder ${visible(name)} created`);
        load(p);
      } catch (e) {
        toast("error", visibleText((e as Error).message));
      }
      return;
    }
    if ((entries ?? []).some((e) => e.name === name)) {
      toast("error", `${visible(name)} already exists`);
      return;
    }
    if (!(await leaveEditor())) return;
    setSelected(p);
    previewSeq.current++; // a preview still loading belongs to another file
    setPreviewLoading(false);
    setPreview({ path: p, size: 0, truncated: false, binary: false, content: "" });
    setPreviewError(null);
    setIsNew(true);
    setEol("\n");
    setDraft("");
  };

  const save = async (overwrite = false) => {
    if (!fs.write || !selected || draft === null) return;
    setSaving(true);
    const seq = previewSeq.current; // opening another file meanwhile changes it
    let again = false;
    try {
      const content = toFile(draft, eol);
      const saveUrl = fs.write.save;
      const version = overwrite ? undefined : isNew ? "new" : (preview?.version ?? undefined);
      const saved = await call(() => api.put<{ version?: string }>(saveUrl, { path: selected, content, version }));
      toast("success", `${visible(selected.split("/").pop() ?? "")} ${isNew ? "created" : "saved"}`);
      if (previewSeq.current === seq) {
        // Still on this file: show what was saved. (Otherwise another file is open now; leave it alone.)
        previewSeq.current++;
        setPreview({ path: selected, size: new Blob([content]).size, truncated: false, binary: false, content, version: saved.version });
        setIsNew(false);
        // Typed on meanwhile: that stays, as an edit of what was just saved.
        if (typed.current.draft === draft && typed.current.eol === eol) setDraft(null);
      }
      refreshIfStill(path);
    } catch (e) {
      const changed = e instanceof ApiError && (e.detail as { changed?: boolean } | undefined)?.changed;
      if (!changed) toast("error", visibleText((e as Error).message));
      else if (
        await confirm({
          title: "Overwrite the file?",
          message: `${visibleText((e as Error).message)} Saving replaces it with what you have here. Cancel keeps your text in the editor, so you can compare or copy it first.`,
          confirmLabel: "Overwrite",
          destructive: true,
        })
      )
        again = previewSeq.current === seq;
    } finally {
      setSaving(false);
    }
    if (again) await save(true);
  };

  const download = (p: string) => {
    const name = p.split("/").pop() || "download";
    call(() => downloadFromBackend(fs.download(p), name))
      .then(() => toast("success", `Downloading ${visible(name)}`, { keep: false }))
      .catch((e) => toast("error", visibleText((e as Error).message)));
  };

  const crumbs = path.split("/").filter(Boolean);
  const narrowToolbar = listWidth !== null && listWidth < 600;
  const findField = (
    <TextField
      size="small"
      value={find}
      onChange={(e) => {
        setFind(e.target.value);
        setFound(null);
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") searchBelow();
        else if (e.key === "Escape" && find) {
          e.stopPropagation();
          setFind("");
          setFound(null);
        }
      }}
      placeholder="Find by name"
      InputProps={{
        startAdornment: <SearchIcon sx={{ fontSize: 16, mr: 0.5, color: "text.secondary" }} />,
        endAdornment: find ? (
          <IconButton
            size="small"
            edge="end"
            aria-label="Clear the search"
            onClick={() => {
              setFind("");
              setFound(null);
            }}
          >
            <CloseIcon sx={{ fontSize: 14 }} />
          </IconButton>
        ) : undefined,
      }}
      inputProps={{ "aria-label": "Find files by name", style: { fontSize: 13, paddingTop: 5, paddingBottom: 5 } }}
      sx={narrowToolbar ? { width: "100%" } : { width: 190, flexShrink: 0 }}
    />
  );

  const cancelEditing = async () => {
    if (!(await leaveEditor())) return;
    setDraft(null);
    if (isNew) {
      setIsNew(false);
      setSelected(null);
    }
  };

  const reviewButton = !isNew && !tinyHeader && (
    <Tooltip disableInteractive title={reviewing ? "Back to editing" : "Review changes: compare with the file as loaded"}>
      <span>
        <IconButton onClick={() => setReviewing(!reviewing)} disabled={!reviewing && !dirty} color={reviewing ? "primary" : "default"} aria-label="Review changes" aria-pressed={reviewing}>
          <DifferenceOutlinedIcon fontSize="small" />
        </IconButton>
      </span>
    </Tooltip>
  );

  return (
    <Box ref={containerRef} sx={{ display: "flex", gap: 2, flex: 1, minHeight: 0, position: "relative" }}>
      <Paper ref={listRef} variant="outlined" sx={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", minHeight: 0 }}>
        <Stack direction="row" alignItems="center" spacing={1} sx={{ px: 1, py: 0.75, borderBottom: 1, borderColor: "divider" }}>
          <Tooltip title="Up one level">
            <span>
              <IconButton disabled={path === "/"} onClick={() => load(parent(path))} aria-label="Up one level">
                <ArrowUpwardIcon fontSize="small" />
              </IconButton>
            </span>
          </Tooltip>
          {typedPath !== null ? (
            <TextField
              size="small"
              autoFocus
              value={typedPath}
              onChange={(e) => setTypedPath(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && typedPath.trim().startsWith("/")) {
                  load(typedPath.trim());
                  setTypedPath(null);
                } else if (e.key === "Escape") {
                  e.stopPropagation();
                  setTypedPath(null);
                }
              }}
              onBlur={() => setTypedPath(null)}
              placeholder="/path/to/folder"
              inputProps={{ "aria-label": "Folder to go to", style: { fontFamily: MONO, fontSize: 13 } }}
              sx={{ flex: 1 }}
            />
          ) : (
            <Breadcrumbs
              // One line: a narrow list collapses the middle (/ … / last) instead of stacking the parts.
              sx={{
                flex: 1,
                minWidth: 0,
                overflow: "hidden",
                fontFamily: MONO,
                fontSize: 13,
                "& .MuiBreadcrumbs-ol": { flexWrap: "nowrap" },
                "& .MuiBreadcrumbs-li": { whiteSpace: "nowrap" },
                "& .MuiBreadcrumbs-li:last-of-type": { minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" },
              }}
              maxItems={listWidth !== null && listWidth < 600 ? 3 : 8}
            >
              <Link component="button" underline="hover" onClick={() => load("/")} aria-label="Root folder" sx={{ display: "flex", alignItems: "center" }}>
                <FolderIcon sx={{ fontSize: 16 }} />
              </Link>
              {crumbs.map((c, i) => (
                <Link
                  key={i}
                  component="button"
                  underline="hover"
                  color={i === crumbs.length - 1 ? "text.primary" : "primary"}
                  onClick={() => load("/" + crumbs.slice(0, i + 1).join("/"))}
                  sx={{ fontFamily: MONO, fontSize: 13 }}
                >
                  {visible(c)}
                </Link>
              ))}
            </Breadcrumbs>
          )}
          {goTo && typedPath === null && (
            <Tooltip title="Go to a folder by its path">
              <IconButton onClick={() => setTypedPath(path)} aria-label="Go to a folder">
                <EditLocationAltOutlinedIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          )}
          {(loading || finding) && <CircularProgress size={16} />}
          {fs.search && !narrowToolbar && findField}
          {toolbar}
          {fs.write && (
            <>
              <Tooltip title="Upload files here (or drop them on the list)">
                <IconButton onClick={() => fileInput.current?.click()} aria-label="Upload files">
                  <UploadFileOutlinedIcon fontSize="small" />
                </IconButton>
              </Tooltip>
              <input
                ref={fileInput}
                type="file"
                multiple
                hidden
                onChange={(e) => {
                  void uploadFiles([...(e.target.files ?? [])]);
                  e.target.value = "";
                }}
              />
              <Tooltip title="New file">
                <IconButton onClick={() => setNaming("file")} aria-label="New file">
                  <NoteAddOutlinedIcon fontSize="small" />
                </IconButton>
              </Tooltip>
              <Tooltip title="New folder">
                <IconButton onClick={() => setNaming("folder")} aria-label="New folder">
                  <CreateNewFolderOutlinedIcon fontSize="small" />
                </IconButton>
              </Tooltip>
            </>
          )}
          <Tooltip title="Copy path">
            <IconButton onClick={() => void copyText(path).then(() => toast("success", "Path copied", { keep: false }))} aria-label="Copy path">
              <ContentCopyIcon fontSize="small" />
            </IconButton>
          </Tooltip>
          <Tooltip title="Refresh">
            <IconButton onClick={() => load(path)} aria-label="Refresh">
              <RefreshIcon fontSize="small" />
            </IconButton>
          </Tooltip>
        </Stack>
        {/* A narrow list: the search gets its own row, so the path keeps the toolbar's room. */}
        {fs.search && narrowToolbar && <Box sx={{ px: 1, py: 0.75, borderBottom: 1, borderColor: "divider" }}>{findField}</Box>}
        {uploading && (
          <Box sx={{ px: 1.5, py: 0.75, borderBottom: 1, borderColor: "divider" }}>
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography variant="body2" color="text.secondary" noWrap sx={{ flex: 1, minWidth: 0 }}>
                Uploading {uploading.name}
                {uploading.total > 1 ? ` (${uploading.index}/${uploading.total})` : ""}… {Math.round(uploading.pct)}%
              </Typography>
              <Button size="small" onClick={cancelUploads} sx={{ minHeight: 0, py: 0 }}>
                Cancel
              </Button>
            </Stack>
            <LinearProgress variant="determinate" value={uploading.pct} sx={{ mt: 0.5 }} />
          </Box>
        )}
        {error && (
          <Alert severity="error" sx={{ m: 1 }}>
            {visibleText(error)}
          </Alert>
        )}
        <Box
          sx={{ overflow: "auto", flex: 1, position: "relative" }}
          onDragOver={(e) => {
            if (!fs.write || !e.dataTransfer.types.includes("Files")) return;
            e.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragOver(false);
          }}
          onDrop={onDrop}
        >
          {dragOver && (
            <Stack
              alignItems="center"
              justifyContent="center"
              sx={{ position: "absolute", inset: 4, zIndex: 3, border: 2, borderStyle: "dashed", borderColor: "primary.main", borderRadius: 1, bgcolor: "action.selected", pointerEvents: "none" }}
            >
              <UploadFileOutlinedIcon color="primary" sx={{ fontSize: 36 }} />
              <Typography color="primary" sx={{ fontWeight: 600 }}>
                Drop to upload to {visible(path)}
              </Typography>
            </Stack>
          )}
          {entries === null && !error ? (
            <Stack alignItems="center" sx={{ py: 6 }} spacing={1}>
              <CircularProgress size={24} />
              <Typography color="text.secondary">Reading files…</Typography>
            </Stack>
          ) : entries && entries.length === 0 && !found ? (
            <Typography color="text.secondary" sx={{ p: 3, textAlign: "center" }}>
              {path === "/" && emptyHint ? emptyHint : "This folder is empty."}
            </Typography>
          ) : rows && rows.length === 0 ? (
            <Stack alignItems="center" spacing={1} sx={{ p: 3 }}>
              <Typography color="text.secondary">
                {found ? `Nothing below ${visible(found.path)} has "${found.query}" in its name.` : `Nothing in this folder has "${find.trim()}" in its name.`}
                {found?.timedOut ? " The search was stopped after 20 seconds, so it didn't get everywhere: try a subfolder." : ""}
                {found?.skipped ? " Folders you can't read were skipped." : ""}
              </Typography>
              {!found && fs.search && find.trim().length >= 2 && (
                <Button size="small" onClick={searchBelow} disabled={finding}>
                  Search the subfolders too
                </Button>
              )}
            </Stack>
          ) : (
            <>
            {(found || needle) && (
              <Stack direction="row" alignItems="center" spacing={1} sx={{ px: 2, py: 0.75, borderBottom: 1, borderColor: "divider", bgcolor: "action.hover" }}>
                <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                  {found ? (
                    <>
                      {found.entries.length}
                      {found.truncated ? "+" : ""} below {visible(found.path)} with "{found.query}" in the name
                      {found.truncated && !found.timedOut ? ` (the first ${found.entries.length})` : ""}
                      {found.timedOut ? ". Stopped after 20 seconds: try a subfolder for the rest" : ""}
                      {found.skipped ? ". Folders you can't read were skipped" : ""}
                    </>
                  ) : (
                    <>
                      {rows?.length} of {entries?.length} in this folder
                    </>
                  )}
                </Typography>
                {!found && fs.search && find.trim().length >= 2 && (
                  <Button size="small" onClick={searchBelow} disabled={finding} sx={{ minHeight: 0, py: 0 }}>
                    Search the subfolders too (Enter)
                  </Button>
                )}
              </Stack>
            )}
            <Table
              size="small"
              stickyHeader
              sx={{
                ...(hideModified && { "& th:nth-of-type(4), & td:nth-of-type(4)": { display: "none" } }),
                ...(hideMode && { "& th:nth-of-type(5), & td:nth-of-type(5)": { display: "none" } }),
              }}
            >
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: 32, pr: 0 }} />
                  <TableCell>Name</TableCell>
                  <TableCell align="right" sx={{ width: 100 }}>
                    Size
                  </TableCell>
                  <TableCell sx={{ width: 140 }}>Modified</TableCell>
                  <TableCell sx={{ width: 110 }}>Mode</TableCell>
                  <TableCell sx={{ width: (fs.write ? 84 : 48) + (hideMode && fs.write ? 40 : 0) }} />
                </TableRow>
              </TableHead>
              <TableBody>
                {rows?.slice(0, drawn).map((e) => {
                  const p = rowPath(e);
                  // A search result is shown with where it is, below the folder searched.
                  const label = found ? (found.path === "/" ? p.slice(1) : p.slice(found.path.length + 1)) : e.name;
                  return (
                    <TableRow
                      key={e.unusable ? `unusable:${p}` : p}
                      hover
                      selected={selected === p && !e.unusable}
                      onClick={() => void open(e)}
                      sx={{ cursor: e.type === "other" || e.unusable ? "default" : "pointer" }}
                    >
                      <TableCell sx={{ pr: 0 }}>
                        <EntryIcon e={e} />
                      </TableCell>
                      <TableCell sx={{ fontFamily: MONO, fontSize: 12.5, overflowWrap: "anywhere" }}>
                        {visible(label)}
                        {e.type === "dir" || e.linkToDir ? "/" : ""}
                        {e.unusable && (
                          <Tooltip title={UNUSABLE}>
                            <Chip size="small" variant="outlined" label="Name not readable" sx={{ ml: 1, height: 18, fontFamily: "inherit", fontSize: 11 }} />
                          </Tooltip>
                        )}
                      </TableCell>
                      <TableCell align="right">{e.type === "file" ? formatBytes(e.size) : ""}</TableCell>
                      <TableCell>
                        <Tooltip title={e.mtime ? new Date(e.mtime * 1000).toLocaleString() : ""}>
                          <span>{e.mtime ? relativeTime(e.mtime * 1000) : "—"}</span>
                        </Tooltip>
                      </TableCell>
                      <TableCell sx={{ fontFamily: MONO, fontSize: 12 }} onClick={fs.write && (e.type === "file" || e.type === "dir") ? (ev) => ev.stopPropagation() : undefined}>
                        {fs.write && !e.unusable && (e.type === "file" || e.type === "dir") ? (
                          <Tooltip disableInteractive title={`${e.owner} · click to change permissions`}>
                            <Link
                              component="button"
                              underline="hover"
                              color="inherit"
                              onClick={() => setPermissions({ path: p, mode: e.mode, owner: e.owner, isDir: e.type === "dir" })}
                              aria-label={`Permissions of ${visible(e.name)}`}
                              sx={{ fontFamily: MONO, fontSize: 12 }}
                            >
                              {e.mode}
                            </Link>
                          </Tooltip>
                        ) : (
                          <Tooltip title={e.owner}>
                            <span>{e.mode}</span>
                          </Tooltip>
                        )}
                      </TableCell>
                      <TableCell sx={{ py: 0, whiteSpace: "nowrap" }} onClick={(ev) => ev.stopPropagation()}>
                        {/* The Mode column made way: its permissions dialog moves here. */}
                        {hideMode && fs.write && !e.unusable && (e.type === "file" || e.type === "dir") && (
                          <Tooltip title={`Permissions: ${e.mode} · ${e.owner}`}>
                            <IconButton
                              onClick={() => setPermissions({ path: p, mode: e.mode, owner: e.owner, isDir: e.type === "dir" })}
                              aria-label={`Permissions of ${visible(e.name)}`}
                            >
                              <LockOutlinedIcon fontSize="small" />
                            </IconButton>
                          </Tooltip>
                        )}
                        {e.type === "file" && !e.unusable && (
                          <Tooltip title="Download">
                            <IconButton onClick={() => download(p)} aria-label={`Download ${visible(e.name)}`}>
                              <FileDownloadOutlinedIcon fontSize="small" />
                            </IconButton>
                          </Tooltip>
                        )}
                        {fs.write && !found && !e.unusable && (
                          <Tooltip title={cannot?.delete ?? (e.type === "dir" ? "Delete folder" : "Delete")}>
                            <span>
                              <IconButton onClick={() => void remove(e)} aria-label={`Delete ${visible(e.name)}`} disabled={!!cannot?.delete}>
                                <DeleteOutlineIcon fontSize="small" />
                              </IconButton>
                            </span>
                          </Tooltip>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
            {rows && (rows.length > drawn || (cutOff && !found)) && (
              <Stack direction="row" alignItems="center" spacing={1} sx={{ px: 2, py: 1 }}>
                <Typography variant="body2" color="text.secondary" sx={{ flex: 1 }}>
                  {rows.length > drawn && `The first ${drawn.toLocaleString()} of ${rows.length.toLocaleString()} are shown. Type a part of the name above to find the others. `}
                  {cutOff && !found && `Only the first ${(entries ?? []).length.toLocaleString()} entries were read: this folder has too many for Pierside to list.`}
                </Typography>
                {rows.length > drawn && (
                  <Button size="small" onClick={() => setDrawn((n) => n + ROWS_STEP)}>
                    Show more
                  </Button>
                )}
              </Stack>
            )}
            </>
          )}
        </Box>
      </Paper>

      {selected && maximized && <Box onClick={() => setMaximized(false)} sx={{ position: "fixed", inset: 0, zIndex: 1249, bgcolor: "rgba(0,0,0,0.5)" }} />}
      {drawer && <Box onClick={() => void closePreview()} sx={{ position: "absolute", inset: 0, zIndex: 4, bgcolor: "rgba(0,0,0,0.25)", borderRadius: 1 }} />}
      {selected && (
        <Paper
          variant="outlined"
          sx={
            maximized
              ? { position: "fixed", inset: 16, zIndex: 1250, display: "flex", flexDirection: "column", minHeight: 0, boxShadow: 24 }
              : drawer
                ? // Narrow: over the list from the right, leaving a strip of it to click back to.
                  { position: "absolute", top: 0, bottom: 0, right: 0, width: "min(calc(100% - 48px), 720px)", zIndex: 5, display: "flex", flexDirection: "column", minHeight: 0, boxShadow: 8 }
                : { width: panelWidth ?? "45%", maxWidth: "75%", minWidth: 320, flexShrink: 0, display: "flex", flexDirection: "column", minHeight: 0, position: "relative" }
          }
        >
          {!maximized && !drawer && (
            <Box
              onMouseDown={startPanelResize}
              onDoubleClick={() => setPanelWidth(null)}
              title="Drag to resize · double-click to reset"
              sx={{ position: "absolute", left: -12, top: 0, bottom: 0, width: 8, cursor: "col-resize", zIndex: 1, "&:hover": { bgcolor: "action.hover" }, borderRadius: 1 }}
            />
          )}
          <Stack ref={headerRef} direction="row" alignItems="center" spacing={1} sx={{ px: 1.5, py: 0.75, borderBottom: 1, borderColor: "divider" }}>
            {/* Buttons keep their places when switching to edit mode (Edit -> Save, Download -> Cancel), so
                nothing new appears under the cursor: a tooltip opened that way stuck on screen. A narrow header
                shows them as icons, then moves language, line endings, wrap and review into the ⋮ menu. */}
            <Stack direction="row" alignItems="center" spacing={1} sx={{ flex: 1, minWidth: 64 }}>
              <Typography sx={{ fontFamily: MONO, fontSize: 13, minWidth: 0 }} noWrap title={visible(selected)}>
                {visible(selected.split("/").pop() ?? "")}
                {dirty ? " •" : ""}
              </Typography>
              {preview && !preview.binary && !tinyHeader && (
                <Tooltip disableInteractive title="Syntax highlighting. Click to choose a language">
                  <Button
                    size="small"
                    color="inherit"
                    onClick={(e) => setLanguageMenu(e.currentTarget)}
                    sx={{ minWidth: 0, px: 0.75, flexShrink: 0, fontSize: 12, color: "text.secondary", whiteSpace: "nowrap" }}
                    aria-label="Language"
                  >
                    {languageLabel(language)}
                  </Button>
                </Tooltip>
              )}
              {draft !== null ? (
                !tinyHeader && (
                  <Tooltip
                    disableInteractive
                    title={
                      original.mixed && !isNew
                        ? `This file mixes Windows (CRLF) and Unix (LF) line endings; saving writes all lines as ${eol === "\r\n" ? "CRLF" : "LF"}. Click to switch.`
                        : `Line endings: ${eol === "\r\n" ? "Windows (CRLF)" : "Unix (LF)"}. Click to switch.`
                    }
                  >
                    <Button
                      size="small"
                      color={original.mixed && !isNew ? "warning" : "inherit"}
                      onClick={() => setEol((e) => (e === "\n" ? "\r\n" : "\n"))}
                      sx={{ minWidth: 0, px: 0.75, flexShrink: 0, fontFamily: MONO, fontSize: 12, color: original.mixed && !isNew ? undefined : "text.secondary" }}
                      aria-label="Line endings"
                    >
                      {eol === "\r\n" ? "CRLF" : "LF"}
                      {original.mixed && !isNew ? " (mixed)" : ""}
                    </Button>
                  </Tooltip>
                )
              ) : (
                preview?.size != null &&
                !compactHeader && (
                  <Typography variant="body2" color="text.secondary" sx={{ flexShrink: 0 }}>
                    {formatBytes(preview.size)}
                  </Typography>
                )
              )}
            </Stack>
            {draft !== null ? (
              <>
                {/* Icons: Review first, so Cancel and Save land where Download and Edit were. */}
                {compactHeader && reviewButton}
                {compactHeader ? (
                  <Tooltip disableInteractive title="Cancel editing">
                    <IconButton onClick={() => void cancelEditing()} aria-label="Cancel editing">
                      <EditOffOutlinedIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                ) : (
                  <Button size="small" sx={{ minWidth: isNew ? 104 : 62 }} onClick={() => void cancelEditing()}>
                    Cancel
                  </Button>
                )}
                {/* Labels: Cancel is narrower, so Cancel + Review take Download's room and Save stays put. */}
                {!compactHeader && reviewButton}
                {compactHeader ? (
                  <Tooltip disableInteractive title="Save">
                    <span>
                      <IconButton color="primary" disabled={saving || !dirty} onClick={() => void save()} aria-label="Save">
                        {saving ? <CircularProgress size={18} /> : <SaveOutlinedIcon fontSize="small" />}
                      </IconButton>
                    </span>
                  </Tooltip>
                ) : (
                  <Button
                    size="small"
                    variant="contained"
                    sx={{ minWidth: 80 }}
                    startIcon={saving ? <CircularProgress size={14} /> : <SaveOutlinedIcon />}
                    disabled={saving || !dirty}
                    onClick={() => void save()}
                  >
                    Save
                  </Button>
                )}
              </>
            ) : (
              <>
                {/* Holds Review's place, so Edit -> Save stays under the cursor in the icon layout. */}
                {compactHeader && !tinyHeader && fs.write && preview && !preview.binary && <Box sx={{ width: 40, flexShrink: 0 }} />}
                {compactHeader ? (
                  <Tooltip disableInteractive title="Download">
                    <IconButton onClick={() => download(selected)} aria-label="Download">
                      <FileDownloadOutlinedIcon fontSize="small" />
                    </IconButton>
                  </Tooltip>
                ) : (
                  <Button size="small" sx={{ minWidth: 104 }} startIcon={<FileDownloadOutlinedIcon />} onClick={() => download(selected)}>
                    Download
                  </Button>
                )}
                {fs.write && preview && !preview.binary && (
                  <Tooltip disableInteractive title={preview.truncated ? "Files over 1 MB can't be edited here" : compactHeader ? "Edit" : ""}>
                    <span>
                      {compactHeader ? (
                        <IconButton disabled={preview.truncated} onClick={startEditing} aria-label="Edit">
                          <EditOutlinedIcon fontSize="small" />
                        </IconButton>
                      ) : (
                        <Button size="small" sx={{ minWidth: 80 }} startIcon={<EditOutlinedIcon />} disabled={preview.truncated} onClick={startEditing}>
                          Edit
                        </Button>
                      )}
                    </span>
                  </Tooltip>
                )}
              </>
            )}
            {tinyHeader && preview && !preview.binary && (
              <IconButton onClick={(e) => setMoreMenu(e.currentTarget)} aria-label="More">
                <MoreVertIcon fontSize="small" />
              </IconButton>
            )}
            <Tooltip disableInteractive title={maximized ? "Restore size (Esc)" : "Maximize"}>
              <IconButton onClick={() => setMaximized(!maximized)} aria-label={maximized ? "Restore size" : "Maximize"}>
                {maximized ? <CloseFullscreenIcon fontSize="small" /> : <OpenInFullIcon fontSize="small" />}
              </IconButton>
            </Tooltip>
            {preview && !preview.binary && !tinyHeader && (
              <Tooltip disableInteractive title={wrap ? "Long lines wrap. Click to scroll sideways instead" : "Long lines scroll sideways. Click to wrap them"}>
                <IconButton onClick={() => setWrap(!wrap)} color={wrap ? "primary" : "default"} aria-label="Wrap lines" aria-pressed={wrap}>
                  <WrapTextIcon fontSize="small" />
                </IconButton>
              </Tooltip>
            )}
            <Tooltip disableInteractive title={drawer ? "Close (Esc)" : ""}>
              <IconButton onClick={() => void closePreview()} aria-label="Close preview">
                <CloseIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          </Stack>
          <Box sx={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
            {previewLoading && (
              <Stack alignItems="center" sx={{ py: 4 }}>
                <CircularProgress size={22} />
              </Stack>
            )}
            {previewError && (
              <Alert severity="error" sx={{ m: 1 }}>
                {visibleText(previewError)}
              </Alert>
            )}
            {preview?.binary && (
              <Typography color="text.secondary" sx={{ p: 2 }}>
                Binary file: no preview. Use Download to save it.
              </Typography>
            )}
            {preview?.truncated && (
              <Alert severity="info" sx={{ m: 1, py: 0 }}>
                Showing the first 1 MB only.
              </Alert>
            )}
            {reviewing && draft !== null && (eol !== original.eol || original.mixed) && (
              <Alert severity="info" sx={{ m: 1, py: 0 }}>
                {original.mixed
                  ? `Line endings: all lines will be written as ${eol === "\r\n" ? "CRLF" : "LF"} (the file mixes both).`
                  : `Line endings change from ${original.eol === "\r\n" ? "CRLF" : "LF"} to ${eol === "\r\n" ? "CRLF" : "LF"}.`}
              </Alert>
            )}
            {preview && !preview.binary && (
              // One editor for viewing and editing: clicking Edit only unlocks it, so the view stays put.
              <Box sx={{ flex: 1, minHeight: 0 }}>
                <Suspense fallback={<CircularProgress size={22} sx={{ m: 2 }} />}>
                  <CodeEditor
                    path={selected}
                    language={language}
                    value={draft ?? shown}
                    readOnly={draft === null}
                    original={reviewing && draft !== null && !isNew ? shown : null}
                    check={!preview.truncated}
                    wrap={wrap}
                    onChange={draft !== null ? setDraft : undefined}
                    onSave={() => {
                      if (dirty && !saving) void save();
                    }}
                  />
                </Suspense>
              </Box>
            )}
          </Box>
        </Paper>
      )}
      <Menu anchorEl={languageMenu} open={!!languageMenu} onClose={() => setLanguageMenu(null)} slotProps={{ paper: { sx: { maxHeight: 360 } } }}>
        {LANGUAGES.map((l) => (
          <MenuItem
            key={l.id}
            dense
            selected={l.id === language}
            onClick={() => {
              setLanguageMenu(null);
              if (selected) setLanguageChoice(l.id === detected ? null : { path: selected, id: l.id });
            }}
          >
            {l.label}
            {l.id === detected && (
              <Typography component="span" variant="body2" color="text.secondary" sx={{ ml: 1 }}>
                (detected)
              </Typography>
            )}
          </MenuItem>
        ))}
      </Menu>
      {/* A narrow preview header: what no longer fits beside the file name. */}
      <Menu anchorEl={moreMenu} open={!!moreMenu} onClose={() => setMoreMenu(null)}>
        <MenuItem
          dense
          onClick={() => {
            // The language list opens at the ⋮ button, which stays on screen.
            setLanguageMenu(moreMenu);
            setMoreMenu(null);
          }}
        >
          Language: {languageLabel(language)}
        </MenuItem>
        {draft !== null && (
          <MenuItem dense onClick={() => setEol((x) => (x === "\n" ? "\r\n" : "\n"))}>
            Line endings: {eol === "\r\n" ? "CRLF" : "LF"}
            {original.mixed && !isNew ? " (mixed)" : ""}. Click to switch
          </MenuItem>
        )}
        <MenuItem dense onClick={() => setWrap(!wrap)}>
          <CheckIcon fontSize="small" sx={{ mr: 1, visibility: wrap ? "visible" : "hidden" }} />
          Wrap long lines
        </MenuItem>
        {draft !== null && !isNew && (
          <MenuItem
            dense
            disabled={!reviewing && !dirty}
            onClick={() => {
              setMoreMenu(null);
              setReviewing(!reviewing);
            }}
          >
            {reviewing ? "Back to editing" : "Review changes"}
          </MenuItem>
        )}
      </Menu>
      <PermissionsDialog target={permissions} onClose={(c) => void applyPermissions(c)} noRecursive={cannot?.chmodRecursive} />
      <NameDialog title={naming === "folder" ? "New folder" : naming === "file" ? "New file" : null} dir={path} onClose={(n) => void create(n)} />
    </Box>
  );
}
