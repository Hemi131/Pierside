/** Where a published port can be opened from this computer. No imports, so tests can load it alone (dev/tests/test_port_address.mjs). */

/** An address that means "this very computer" to whoever uses it. */
const loopback = (ip: string) => /^127\./.test(ip) || ip === "::1" || /^::ffff:127\./i.test(ip);

/** `host`: the address to show. `open`: it leads to the port from here; on a server (`remote`) one bound to the
 *  server's own localhost doesn't, and the same address here is another program's. (A server that is
 *  reached at this computer's own address, such as a WSL distro, may well: its links stay.) */
export function portAddress(ip: string | null | undefined, portHost: string, remote: boolean): { host: string; open: boolean } {
  const host = ip && ip !== "0.0.0.0" && ip !== "::" ? ip : portHost;
  return { host, open: !(remote && !!ip && loopback(ip) && portHost !== "localhost" && !loopback(portHost)) };
}

export const ONLY_THERE = "Only reachable on the server itself. Forward it on the Ports page to open it here.";
