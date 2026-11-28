// Names of extensions' Compose projects, as the backend's hostenv.is_extension_project / is_extension_name:
// Rancher Desktop: rd-extension-<image>; Docker Desktop: <image, "/" → "_">-desktop-extension, whose
// containers are hidden, so its volumes and networks are known only by this name.
const RANCHER_PREFIX = "rd-extension-";
const DD_SUFFIX = "-desktop-extension";
const DD_NAME = /^[a-z0-9][a-z0-9_.-]*-desktop-extension[-_]/;

export const isExtensionProject = (project?: string | null) =>
  !!project && (project.startsWith(RANCHER_PREFIX) || project.endsWith(DD_SUFFIX));

/** A container, volume or network name that only an extension's project gives. */
export const isExtensionName = (name?: string | null) => !!name && (name.startsWith(RANCHER_PREFIX) || DD_NAME.test(name));
