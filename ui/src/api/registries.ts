/**
 * Registries (backend routers/registries.py): Docker Hub search and tag lists for the Pull dialog, the
 * switch for using the user's docker logins, and answering the backend when it wants one.
 *
 * The backend can't read the user's computer: when a registry wants a login (an update check, a pull,
 * the scanner, a tag list) it sends the event `credentials` with the registries; the page asks its
 * host (host.registryCredentials: ~/.docker/config.json and its credential helpers) and posts the
 * answer at once. Nothing of it is kept in the page. A host that can't read them (the separate
 * window, the dev server) answers `noHost`, so the backend can say why.
 */
import { useEffect } from "react";
import { host } from "../host";
import { useEngine } from "../hooks/useEngine";
import { api } from "./ddclient";

export interface HubResult {
  /** What to pull: "nginx", "bitnami/redis". */
  ref: string;
  namespace: string;
  name: string;
  description: string;
  stars: number | null;
  /** Hub's own rounding: "10M+". */
  pulls: string | null;
  official: boolean;
  verified: boolean;
  architectures: string[];
}

export interface HubSearch {
  query: string;
  page: number;
  pageSize: number;
  total: number;
  /** hub: Hub's own search; hub-v2: its older one (no verified badges); engine: the engine's basic search. */
  source: "hub" | "hub-v2" | "engine";
  results: HubResult[];
}

export interface TagImage {
  os: string;
  architecture: string;
  variant: string | null;
  size: number | null;
  digest: string | null;
}

export interface RepoTag {
  name: string;
  lastPushed: string | null;
  images: TagImage[];
}

export interface RepoTags {
  ref: string;
  /** hub: with architectures and sizes; registry: names only. */
  source: "hub" | "registry";
  page: number;
  pageSize: number;
  total: number;
  tags: RepoTag[];
}

export const searchHub = (q: string, page = 0) => api.get<HubSearch>(`/registries/search?q=${encodeURIComponent(q)}&page=${page}`);

export const repoTags = (ref: string, page = 0, q = "") =>
  api.get<RepoTags>(`/registries/tags?ref=${encodeURIComponent(ref)}&page=${page}&q=${encodeURIComponent(q)}`);

export const getRegistrySettings = () => api.get<{ useLogins: boolean }>("/registries/settings");
export const setUseLogins = (useLogins: boolean) => api.put<{ useLogins: boolean }>("/registries/settings", { useLogins });

/** The host can read the user's docker logins (not in the separate window or the dev server). */
export const canReadLogins = !!host.registryCredentials;

const answering = new Set<string>(); // requestIds this page is answering

async function answer(requestId: string, servers: string[]) {
  if (answering.has(requestId)) return;
  answering.add(requestId);
  try {
    let body: { requestId: string; items: unknown[]; missing: { server: string; reason: string }[] };
    if (!host.registryCredentials) {
      body = { requestId, items: [], missing: servers.map((server) => ({ server, reason: "noHost" })) };
    } else {
      try {
        const got = await host.registryCredentials(servers);
        body = { requestId, items: got.items, missing: got.missing };
      } catch {
        body = { requestId, items: [], missing: servers.map((server) => ({ server, reason: "noLogin" })) };
      }
    }
    // Another window may have answered first: the backend then says 404, which is fine.
    await api.post("/registries/credentials", body).catch(() => undefined);
  } finally {
    window.setTimeout(() => answering.delete(requestId), 60_000);
  }
}

/** Answers the backend's `credentials` events for as long as the page is open (mounted in Layout). */
export function useRegistryCredentials() {
  const { onEvent } = useEngine();
  useEffect(
    () =>
      onEvent((e) => {
        if (e.type === "credentials" && e.requestId && Array.isArray(e.registries) && e.registries.length) {
          void answer(e.requestId, e.registries.filter((r) => typeof r === "string").slice(0, 20));
        }
      }),
    [onEvent],
  );
}

export function RegistryCredentialsSync() {
  useRegistryCredentials();
  return null;
}
