import { MouseEvent } from "react";
import { Box, Tooltip } from "@mui/material";
import UpgradeIcon from "@mui/icons-material/Upgrade";
import { hasUpdate, ImageUpdateStatus, updateText } from "../api/imageUpdates";

/** "Update" next to an image name when its registry has a newer one; nothing otherwise. `count`: a
 *  Compose project's containers with one. */
export function UpdateBadge({ status, count, title, onClick }: { status?: ImageUpdateStatus; count?: number; title?: string; onClick?: () => void }) {
  if (count === undefined ? !hasUpdate(status) : count === 0) return null;
  const tip = title ?? (status ? updateText(status) : "");
  return (
    <Tooltip title={tip}>
      <Box
        component="button"
        type="button"
        aria-label={tip}
        onClick={(e: MouseEvent) => {
          e.stopPropagation();
          onClick?.();
        }}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.25,
          flexShrink: 0,
          px: 0.5,
          py: 0,
          border: 1,
          borderRadius: 0.75,
          borderColor: "primary.main",
          bgcolor: "transparent",
          color: "primary.main",
          font: "inherit",
          fontSize: 11,
          fontWeight: 600,
          lineHeight: "18px",
          cursor: onClick ? "pointer" : "default",
          whiteSpace: "nowrap",
          "&:hover": onClick ? { bgcolor: "action.hover" } : undefined,
        }}
      >
        <UpgradeIcon sx={{ fontSize: 14 }} />
        {count && count > 1 ? `Update ${count}` : "Update"}
      </Box>
    </Tooltip>
  );
}
