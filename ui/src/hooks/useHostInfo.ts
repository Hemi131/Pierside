/**
 * Where Pierside runs and what the local engine is (GET /system/host, backend/app/services/hostenv.py),
 * for wording: "Local (Rancher Desktop)", "other Rancher Desktop extensions", ... Asked once per window.
 * Until the answer arrives (and if it never does) the values are Rancher's, which is what an extension
 * always is today, so nothing on screen changes wording after start-up.
 */
import { useEffect, useState } from "react";
import { api } from "../api/ddclient";

export interface HostInfo {
  host: "rancher-extension" | "docker-desktop-extension" | "app";
  hostName: string;
  engine: "rancher" | "docker-desktop" | "wsl" | "other";
  /** The desktop program behind the local engine; null for a plain dockerd. */
  engineLabel: string | null;
  localEngineName: string;
  extensionHost: string;
}

const RANCHER: HostInfo = {
  host: "rancher-extension",
  hostName: "Rancher Desktop",
  engine: "rancher",
  engineLabel: "Rancher Desktop",
  localEngineName: "Local (Rancher Desktop)",
  extensionHost: "Rancher Desktop",
};

let current: HostInfo = RANCHER;
let loading: Promise<HostInfo> | null = null;
const listeners = new Set<(i: HostInfo) => void>();

function load(): Promise<HostInfo> {
  loading ??= api
    .get<HostInfo>("/system/host")
    .then((i) => {
      current = { ...RANCHER, ...i };
      listeners.forEach((l) => l(current));
      return current;
    })
    .catch(() => {
      loading = null; // ask again next time something needs it
      return current;
    });
  return loading;
}

/** The latest known value, for code outside components (messages built on demand). */
export function hostInfo(): HostInfo {
  void load();
  return current;
}

export function useHostInfo(): HostInfo {
  const [info, setInfo] = useState(current);
  useEffect(() => {
    listeners.add(setInfo);
    void load();
    return () => void listeners.delete(setInfo);
  }, []);
  return info;
}

/** "Local engine (Rancher Desktop)", or "Local engine" for a plain dockerd. */
export const localEngineLabel = (i: HostInfo) => (i.engineLabel ? `Local engine (${i.engineLabel})` : "Local engine");
