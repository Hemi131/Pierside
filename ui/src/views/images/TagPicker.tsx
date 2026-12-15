import { useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Chip, CircularProgress, InputAdornment, List, ListItemButton, Stack, TextField, Typography } from "@mui/material";
import SearchIcon from "@mui/icons-material/Search";
import { repoTags, type RepoTag, type RepoTags } from "../../api/registries";
import { MONO } from "../../theme";
import { formatBytes, relativeTime } from "../../utils/format";

/** uname's machine name (the engine's /info Architecture) -> the registry's architecture name. */
export function registryArch(machine: string | undefined): string | null {
  if (!machine) return null;
  const m = machine.toLowerCase();
  if (m === "x86_64" || m === "amd64") return "amd64";
  if (m === "aarch64" || m === "arm64") return "arm64";
  if (m.startsWith("armv") || m === "arm") return "arm";
  if (/^i[3-6]86$/.test(m)) return "386";
  return m;
}

/** The engine's own image of a tag, if the registry lists architectures. */
function own(tag: RepoTag, arch: string | null) {
  return arch ? tag.images.find((i) => i.architecture === arch && (i.os === "linux" || !i.os)) : undefined;
}

/** A repository's tags (Docker Hub: with architectures, sizes and when pushed; other registries: names). */
export function TagPicker({
  repo,
  arch,
  selected,
  onSelect,
}: {
  repo: string;
  /** The engine's architecture as the registry names it (amd64, arm64, …). */
  arch: string | null;
  selected: string | null;
  onSelect: (tag: RepoTag) => void;
}) {
  const [filter, setFilter] = useState("");
  const [pages, setPages] = useState<RepoTags[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);

  const load = (q: string, page: number) => {
    const my = ++seq.current;
    setLoading(true);
    setError(null);
    repoTags(repo, page, q).then(
      (r) => {
        if (my !== seq.current) return;
        setPages((p) => (page === 0 ? [r] : [...p, r]));
        setLoading(false);
      },
      (e) => {
        if (my !== seq.current) return;
        setError((e as Error).message);
        setLoading(false);
      },
    );
  };

  // The first page at once, a filter after the user stops typing.
  useEffect(() => {
    const t = window.setTimeout(() => load(filter.trim(), 0), filter ? 400 : 0);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo, filter]);

  const tags = pages.flatMap((p) => p.tags);
  const last = pages[pages.length - 1];
  const more = last && (last.page + 1) * last.pageSize < last.total;

  return (
    <Box>
      <TextField
        size="small"
        fullWidth
        placeholder="Filter tags"
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
        InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon fontSize="small" /></InputAdornment> }}
        sx={{ mb: 1 }}
      />
      {error && <Alert severity="error" sx={{ mb: 1 }}>{error}</Alert>}
      {last?.source === "registry" && (
        <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 0.5 }}>
          The registry lists only the tags' names.
        </Typography>
      )}
      {!pages.length && loading ? (
        <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
          <CircularProgress size={22} />
        </Box>
      ) : (
        <List dense disablePadding sx={{ maxHeight: 320, overflow: "auto", border: 1, borderColor: "divider", borderRadius: 1 }}>
          {tags.map((t) => {
            const mine = own(t, arch);
            const archs = [...new Set(t.images.map((i) => i.architecture + (i.variant ? `/${i.variant}` : "")).filter((a) => a && a !== "unknown"))];
            return (
              <ListItemButton key={t.name} selected={selected === t.name} onClick={() => onSelect(t)} sx={{ py: 0.75 }}>
                <Box sx={{ minWidth: 0, flex: 1 }}>
                  <Typography sx={{ fontFamily: MONO }} noWrap>
                    {t.name}
                  </Typography>
                  {archs.length > 0 && (
                    <Stack direction="row" spacing={0.5} sx={{ mt: 0.25, flexWrap: "wrap", rowGap: 0.5 }}>
                      {archs.map((a) => (
                        <Chip key={a} size="small" label={a} color={arch && a.split("/")[0] === arch ? "primary" : "default"} variant={arch && a.split("/")[0] === arch ? "filled" : "outlined"} />
                      ))}
                    </Stack>
                  )}
                </Box>
                <Box sx={{ ml: 2, textAlign: "right", flexShrink: 0 }}>
                  {mine?.size != null && <Typography variant="body2">{formatBytes(mine.size)}</Typography>}
                  {t.lastPushed && (
                    <Typography variant="caption" color="text.secondary">
                      pushed {relativeTime(t.lastPushed)}
                    </Typography>
                  )}
                </Box>
              </ListItemButton>
            );
          })}
          {last && !tags.length && (
            <Typography variant="body2" color="text.secondary" sx={{ p: 1.5 }}>
              No tags{filter ? ` matching “${filter}”` : ""}.
            </Typography>
          )}
        </List>
      )}
      {more && (
        <Button size="small" onClick={() => load(filter.trim(), last.page + 1)} disabled={loading} sx={{ mt: 0.5 }}>
          {loading ? "Loading…" : "More tags"}
        </Button>
      )}
    </Box>
  );
}

/** The tag has architectures listed, and none is the engine's. */
export function wrongArch(tag: RepoTag | null, arch: string | null): boolean {
  return !!tag && !!arch && tag.images.length > 0 && !own(tag, arch);
}
