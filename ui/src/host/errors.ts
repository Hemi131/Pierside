export class ApiError extends Error {
  constructor(
    message: string,
    public status?: number,
    /** The backend's `detail` when it is structured, e.g. {message, portConflict}. */
    public detail?: unknown,
  ) {
    super(message);
  }
}

/** FastAPI `detail`: a string, a {message, ...} object, or a validation error list. */
export function fromDetail(detail: unknown, status?: number): ApiError {
  if (detail && typeof detail === "object" && !Array.isArray(detail) && "message" in detail) {
    return new ApiError(String((detail as { message: unknown }).message), status, detail);
  }
  if (Array.isArray(detail)) {
    return new ApiError(detail.map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : String(d))).join("; "), status, detail);
  }
  return new ApiError(String(detail), status);
}
