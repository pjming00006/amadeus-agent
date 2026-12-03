// Preloaded into every node MCP server (node --import, host/lib/mcp_host/mcp_runtime.py): every TCP listen()
// binds 127.0.0.1, whatever host it asked for (none = all interfaces). Many servers call
// listen(port) and offer no host option; this keeps them off the network even if a security
// group rule is ever added. Unix sockets (listen({path})) are left as they are.
import net from "node:net";

const listen = net.Server.prototype.listen;
const isPort = (v) => typeof v === "number" || (typeof v === "string" && /^\d+$/.test(v));

net.Server.prototype.listen = function (...args) {
  if (isPort(args[0])) {
    // listen(port[, host][, backlog][, cb]): drop whatever host came with it.
    const cb = args.find((a) => typeof a === "function");
    return listen.call(this, { port: Number(args[0]), host: "127.0.0.1" }, cb);
  }
  const opts = args[0];
  if (opts && typeof opts === "object" && opts.path === undefined && opts.port !== undefined) {
    args[0] = { ...opts, host: "127.0.0.1" };
  }
  return listen.apply(this, args);
};
