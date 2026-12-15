import { Box, Button, Chip, CircularProgress, List, ListItemButton, Stack, Typography } from "@mui/material";
import StarBorderIcon from "@mui/icons-material/StarBorder";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import VerifiedOutlinedIcon from "@mui/icons-material/VerifiedOutlined";
import WorkspacePremiumOutlinedIcon from "@mui/icons-material/WorkspacePremiumOutlined";
import type { HubResult, HubSearch } from "../../api/registries";
import { MONO } from "../../theme";

const SOURCE_NOTE: Record<HubSearch["source"], string | null> = {
  hub: null,
  "hub-v2": "Docker Hub's older search answered: no verified publisher badges.",
  engine: "Docker Hub couldn't be reached; these are the engine's basic search results.",
};

/** Docker Hub's search results in the Pull dialog: pick one to choose its tag. */
export function HubSearchResults({
  pages,
  loading,
  onPick,
  onMore,
}: {
  pages: HubSearch[];
  loading: boolean;
  onPick: (r: HubResult) => void;
  onMore: () => void;
}) {
  const results = pages.flatMap((p) => p.results);
  const last = pages[pages.length - 1];
  const more = last && last.source !== "engine" && (last.page + 1) * last.pageSize < last.total;
  const note = last ? SOURCE_NOTE[last.source] : null;

  if (!pages.length && loading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 3 }}>
        <CircularProgress size={22} />
      </Box>
    );
  }
  if (last && !results.length) {
    return (
      <Typography variant="body2" color="text.secondary" sx={{ py: 2 }}>
        Nothing on Docker Hub matches “{last.query}”. Type a full name (e.g. ghcr.io/org/app:1.2) to pull from another registry.
      </Typography>
    );
  }
  return (
    <Box>
      {note && (
        <Typography variant="caption" color="text.secondary" sx={{ display: "block", mb: 0.5 }}>
          {note}
        </Typography>
      )}
      <List dense disablePadding sx={{ maxHeight: 360, overflow: "auto", border: 1, borderColor: "divider", borderRadius: 1 }}>
        {results.map((r) => (
          <ListItemButton key={r.ref} onClick={() => onPick(r)} sx={{ alignItems: "flex-start", py: 1 }}>
            <Box sx={{ minWidth: 0, flex: 1 }}>
              <Stack direction="row" spacing={1} alignItems="center" sx={{ minWidth: 0 }}>
                <Typography sx={{ fontFamily: MONO, fontWeight: 600 }} noWrap>
                  {r.ref}
                </Typography>
                {r.official && <Chip size="small" color="primary" variant="outlined" icon={<WorkspacePremiumOutlinedIcon />} label="Docker Official Image" />}
                {r.verified && <Chip size="small" color="success" variant="outlined" icon={<VerifiedOutlinedIcon />} label="Verified Publisher" />}
              </Stack>
              {r.description && (
                <Typography variant="body2" color="text.secondary" noWrap title={r.description}>
                  {r.description}
                </Typography>
              )}
            </Box>
            <Stack direction="row" spacing={1.5} sx={{ ml: 2, flexShrink: 0, color: "text.secondary" }} alignItems="center">
              {r.stars !== null && (
                <Stack direction="row" spacing={0.25} alignItems="center" title="Stars">
                  <StarBorderIcon fontSize="small" />
                  <Typography variant="body2">{r.stars}</Typography>
                </Stack>
              )}
              {r.pulls && (
                <Stack direction="row" spacing={0.25} alignItems="center" title="Pulls">
                  <DownloadOutlinedIcon fontSize="small" />
                  <Typography variant="body2">{r.pulls}</Typography>
                </Stack>
              )}
            </Stack>
          </ListItemButton>
        ))}
      </List>
      {more && (
        <Button size="small" onClick={onMore} disabled={loading} sx={{ mt: 0.5 }}>
          {loading ? "Loading…" : "More results"}
        </Button>
      )}
    </Box>
  );
}
