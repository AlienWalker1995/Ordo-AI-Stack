#!/usr/bin/env node
/**
 * mcpvault-attach: the Ordo extension point for the memory-vault MCP server.
 *
 * Wraps the pinned @bitbonsai/mcpvault stdio server (upstream dist left byte-pristine) and adds
 * five tools around it, served on the same stdio channel the existing mcp-proxy bridge already
 * speaks:
 *
 *   write_attachment     import one verified PNG into notes/resources/attachments/<name>.png
 *                        from base64 carried in the call (standard path for frames whose
 *                        base64+envelope fits the bridge's 4 MiB request body limit, i.e.
 *                        payloads of roughly 3.0 MiB or less)
 *   write_staged_attachment  the bounded route for large frames, enabled only when the
 *                        MCP_VAULT_STAGE_ROOT environment variable names an operator-approved
 *                        READ-ONLY handoff directory: the publisher stages the package there
 *                        CONTENT-ADDRESSED as <sha256>.png, and the call carries just the
 *                        destination path plus the expected SHA-256 (~100 bytes on the wire).
 *                        The server re-hashes the staged file against the pin and re-checks
 *                        the PNG structure before installing it with the same commit
 *                        machinery, so the full allowed 5 MiB frame size crosses the stateless
 *                        HTTP bridge intact under the pinned 4 MiB POST cap. Hidden from
 *                        tools/list until the environment variable is set and the vault is
 *                        writable.
 *   read_attachment      read an attachment back (server-computed SHA-256, optional bytes)
 *   read_note_exact      exact UTF-8 text of an authorized publication note (frontmatter and
 *                        line endings preserved verbatim; publishers verify by this digest)
 *   change_note_if_equal whole-note compare-and-swap under the protected writer lock: writes
 *                        only when the stored text equals `before` exactly, otherwise reports
 *                        changed:false and leaves the stored bytes untouched
 *
 * Everything else (initialization eras, the existing upstream tools, --read-only/--exclude
 * handling, shutdown behaviour) delegates to the upstream server object, so the authorization
 * boundary stays what the image and manifest define: one container, one RW vault bind at
 * /vault, plus the optional RO handoff bind, internal network only.
 *
 * Attachment commits use a hard link to install complete bytes and refuse an existing destination.
 * This supports shared filesystems that do not implement renameat2 RENAME_NOREPLACE:

 *
 *  - the full payload is staged beside the destination and fsynced, then installed with a hard
 *    link: atomic, same volume, NO-REPLACE. The final file therefore only ever materializes
 *    with complete bytes; nothing is ever overwritten.
 *  - identical bytes already present is an idempotent 'identical' retry; different bytes is a
 *    collision error and the stored file is left untouched.
 *  - a symlinked final component is an alias: rejected on write (never followed, never
 *    replaced); reads may pass through a link.
 *  - destination shape (exact flat area, leaf rule, no dot segments) is enforced on BOTH the
 *    requested path string and the resolved path, so planted symlinks cannot smuggle a
 *    destination past the requested-string checks.
 *  - staging files carry the reserved hidden prefix `.~stage.` (dot-prefixed, so mcpvault's
 *    own hidden-path rule and the RAG ingestion hidden-path rule keep them out of
 *    tool-addressable paths and out of the index); a crash mid-commit leaves only inert
 *    remnants, never a partial final file.
 *  - per-resolved-destination commit chains serialize cooperating writers in this process.
 *    Production dependency (recorded): the guard is process-local, the same kind of guarantee
 *    mcpvault itself gives notes through FileSystemService.withPathLock (its writeChains
 *    promise chain keyed by resolved path, protecting patch_note's string-exact
 *    compare-and-swap). The single long-lived mcp-memory-vault process makes that global for
 *    gateway traffic; editors OUTSIDE the guard (an Obsidian desktop client, any other process
 *    with RW access to the shared vault bind) are not excluded by either lock.
 *
 * Payload policy: raw PNG bytes only (signature + IEND trailer, 33..5 MiB), base64 on the wire
 * together with the caller-declared SHA-256, which the server verifies BEFORE any filesystem
 * action (fail closed). Frame names follow the pinned pipeline rule [A-Za-z0-9_-]+\.png.
 */
import { createHash, randomBytes } from "node:crypto";
import { constants } from "node:fs";
import { link, lstat, mkdir, open, readFile, realpath, stat, unlink } from "node:fs/promises";
import { createRequire } from "node:module";
import { dirname, join, relative, resolve, sep } from "node:path";
import process from "node:process";
import { fileURLToPath, pathToFileURL } from "node:url";

// ── locating the pinned upstream ─────────────────────────────────────────────────────────────
// This file is installed by the image build as a sibling package in the SAME npm global modules
// tree as @bitbonsai/mcpvault (npm prefixes always pair <prefix>/bin with <prefix>/lib/
// node_modules), so the upstream location is derived from our own position and asserted to
// exist. Nothing is monkey-patched inside the upstream dist: we intercept the two protocol
// handlers while the upstream factory registers them, then wrap them on the same Server
// instance.
const here = dirname(fileURLToPath(import.meta.url));
const globalModules = resolve(here, "..");
const UPSTREAM_ROOT = join(globalModules, "@bitbonsai", "mcpvault");
const UPSTREAM_FILES = {
  packageJson: join(UPSTREAM_ROOT, "package.json"),
  createServer: join(UPSTREAM_ROOT, "dist", "src", "createServer.js"),
  cli: join(UPSTREAM_ROOT, "dist", "src", "cli.js"),
};
for (const file of Object.values(UPSTREAM_FILES)) {
  const checked = await stat(file);
  if (!checked.isFile())
    throw new Error(`mcpvault-attach: missing upstream file: ${file}`);
}
const UPSTREAM_VERSION = JSON.parse(await readFile(UPSTREAM_FILES.packageJson, "utf-8")).version;
const { createServer: createUpstreamServer } = await import(pathToFileURL(UPSTREAM_FILES.createServer).href);
const { parseCliArgs } = await import(pathToFileURL(UPSTREAM_FILES.cli).href);

// The MCP SDK resolves from wherever npm put it (nested under mcpvault's own node_modules or
// hoisted to the prefix level depending on the install). Try the CJS entry as seen from the
// upstream package first, then the known dist layouts.
async function importSdk(entry) {
  const candidates = [];
  try {
    const requireFromUpstream = createRequire(pathToFileURL(UPSTREAM_FILES.packageJson).href);
    if (entry === "")
      candidates.push(requireFromUpstream.resolve("@modelcontextprotocol/server"));
    else
      candidates.push(requireFromUpstream.resolve(`@modelcontextprotocol/server/${entry}`));
  }
  catch { /* fall through to the layout guesses */ }
  const distNames = entry === "" ? ["index.cjs", "index.mjs"] : [`${entry}.cjs`, `${entry}.mjs`];
  for (const base of [join(UPSTREAM_ROOT, "node_modules"), globalModules])
    for (const name of distNames)
      candidates.push(join(base, "@modelcontextprotocol", "server", "dist", name));
  for (const candidate of candidates.flatMap(p => p.endsWith(".cjs") ? [p.slice(0, -4) + ".mjs", p] : [p])) {
    try {
      const probe = await stat(candidate);
      if (probe.isFile())
        return import(pathToFileURL(candidate).href);
    }
    catch { /* try the next candidate */ }
  }
  throw new Error(`mcpvault-attach: cannot locate @modelcontextprotocol/server/${entry}: tried ${candidates.join(", ")}`);
}
const { serveStdio } = await importSdk("stdio");
const { Server } = await importSdk("");

// ── the attachment area and payload policy ───────────────────────────────────────────────────
const AREA = ["notes", "resources", "attachments"]; // the ONLY place this transport writes
const AREA_SLASHED = AREA.join("/");
const LEAF = /^[A-Za-z0-9_-]+\.png$/;               // the pinned pipeline's frame-name rule
const MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024;       // one framed screenshot package
const MIN_PNG_BYTES = 33;                           // signature 8 + IHDR chunk (4+4+13+4)
const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const PNG_IEND = Buffer.from([0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60, 0x82]);
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const SHA_HEX = /^[0-9a-f]{64}$/;
const STAGE_PREFIX = ".~stage.";                    // dot-prefixed: hidden from every upstream tool
const MAX_PATH_LEN = 256;
const MAX_SEGMENT_LEN = 96;

function fail(message) {
  const error = new Error(message);
  error.code = "ATTACH_REFUSED";
  return error;
}

function sha256Hex(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

function segmentProblem(segment) {
  if (!segment || segment === "." || segment === "..")
    return "empty or dot segment";
  if (segment.startsWith("."))
    return "dot-prefixed path segment";
  if (segment.endsWith(".") || segment.endsWith(" "))
    return "trailing dot or space in segment";
  for (const char of segment) {
    const code = char.charCodeAt(0);
    if (code < 32 || code === 127)
      return "control character in segment";
  }
  if (segment.length > MAX_SEGMENT_LEN)
    return `segment longer than ${MAX_SEGMENT_LEN} characters`;
  return undefined;
}

function requestedSegments(path, what) {
  if (typeof path !== "string" || path.length === 0)
    throw fail(`${what}: path must be a non-empty string`);
  if (path.length > MAX_PATH_LEN || path.includes("\0") || path.includes("\\"))
    throw fail(`${what}: path has unsafe characters`);
  if (path.startsWith("/") || path.endsWith("/"))
    throw fail(`${what}: path must be vault-relative`);
  const segments = path.split("/");
  for (const segment of segments) {
    const problem = segmentProblem(segment);
    if (problem)
      throw fail(`${what}: ${problem}`);
  }
  return segments;
}

function checkAreaShape(segments, what) {
  if (segments.length !== AREA.length + 1 || AREA.some((value, index) => value !== segments[index]))
    throw fail(`${what} destination must be exactly ${AREA_SLASHED}/<name>.png`);
  if (!LEAF.test(segments[segments.length - 1]))
    throw fail(`${what} destination must be exactly ${AREA_SLASHED}/<name>.png`);
}

async function realRoot(vaultPath) {
  const root = resolve(vaultPath);
  const probe = await lstat(root);
  if (probe.isSymbolicLink())
    throw fail("vault root is a symbolic link; refusing to follow it");
  if (!probe.isDirectory())
    throw fail(`vault root missing or not a directory: ${root}`);
  return root;
}

/**
 * Resolve one requested vault-relative attachment path to { candidate, real }, enforcing the
 * area shape on BOTH the requested string and the resolved path. candidate keeps the final
 * component distinct (a symlinked destination stays a separate entry the kernel refuses to
 * replace); real is every symlink resolved for the shape checks.
 */
async function destination(vaultReal, requested, allowMissingLeaf = false) {
  const segments = requestedSegments(requested, "attachment");
  checkAreaShape(segments, "attachment");
  const candidate = join(vaultReal, requested);
  let real;
  try { real = await realpath(candidate); }
  catch (error) {
    if (!allowMissingLeaf || error?.code !== "ENOENT") throw error;
    // A fresh destination can miss several levels (a brand-new vault has none of the area
    // tree yet). Mirror upstream's own resolvePath walk: find the nearest existing
    // ancestor, resolve it, and re-append the validated missing tail.
    let probe = dirname(candidate);
    for (;;) {
      try {
        real = join(await realpath(probe), relative(probe, candidate));
        break;
      }
      catch (probeError) {
        if (probeError?.code !== "ENOENT")
          throw probeError;
        const up = dirname(probe);
        if (up === probe)
          throw error;
        probe = up;
      }
    }
  }
  if (real === vaultReal)
    throw fail("attachment path is the vault root itself");
  if (!real.startsWith(vaultReal + sep))
    throw fail("attachment path escapes the vault root");
  const resolvedSegments = relative(vaultReal, real).split(sep);
  for (const segment of resolvedSegments) {
    const problem = segmentProblem(segment);
    if (problem)
      throw fail(`resolved attachment path: ${problem}`);
  }
  checkAreaShape(resolvedSegments, "resolved attachment");
  return { candidate, real };
}

function checkPngPayload(input, where) {
  if (!(input instanceof Uint8Array))
    throw fail(`${where}: payload must be raw bytes`);
  // Normalize to a real Buffer up front: subarray().equals is only guaranteed on Buffer
  // slices, and a bare Uint8Array came back from at least one client stack already.
  const bytes = Buffer.isBuffer(input) ? input : Buffer.from(input);
  if (bytes.length === 0)
    throw fail(`${where}: empty payload`);
  if (bytes.length > MAX_ATTACHMENT_BYTES)
    throw fail(`${where}: payload exceeds ${MAX_ATTACHMENT_BYTES} byte limit`);
  const magicOk = bytes.subarray(0, PNG_MAGIC.length).equals(PNG_MAGIC);
  const iendOffset = Math.max(0, bytes.length - PNG_IEND.length);
  const iendOk = bytes.subarray(iendOffset).equals(PNG_IEND);
  if (bytes.length < MIN_PNG_BYTES || !magicOk || !iendOk)
    throw fail(`${where}: not a structurally valid PNG stream`);
  return bytes;
}

// ── commit machinery ─────────────────────────────────────────────────────────────────────────
class AttachmentStore {
  constructor(vaultReal) {
    this.vaultReal = vaultReal;
    // Mirrors mcpvault's own withPathLock idiom: a per-resolved-destination promise chain, so
    // cooperating writers in this process never interleave a read and a write of one file.
    this.chains = new Map();
  }
  chainFor(key, work) {
    const previous = this.chains.get(key) ?? Promise.resolve();
    let release;
    const current = new Promise((resolve) => {
      release = resolve;
    });
    this.chains.set(key, current);
    return previous
      .then(work)
      .finally(() => {
        release();
        if (this.chains.get(key) === current)
          this.chains.delete(key);
      });
  }
  static async fsyncDirectory(directory) {
    const handle = await open(directory, constants.O_RDONLY);
    try {
      await handle.sync();
    }
    finally {
      await handle.close();
    }
  }
  async areaExists() {
    await mkdir(join(this.vaultReal, ...AREA), { recursive: true });
  }
  async writeIfAbsent(requested, bytes) {
    const { candidate, real } = await destination(this.vaultReal, requested, true);
    const areaDir = dirname(candidate);
    const leaf = requested.split("/").pop();
    return this.chainFor(real, async () => {
      await this.areaExists();
      let occupant;
      try {
        occupant = await lstat(candidate);
      }
      catch (error) {
        if (error instanceof Error && "code" in error && error.code === "ENOENT")
          occupant = undefined;
        else
          throw error;
      }
      if (occupant?.isSymbolicLink())
        throw fail("attachment destination is an alias; refusing to follow or replace");
      if (occupant?.isDirectory())
        throw fail(`different attachment at ${requested}: destination is a directory`);
      if (occupant) {
        const stored = await readFile(candidate);
        if (Buffer.compare(stored, Buffer.from(bytes)) === 0)
          return { status: "identical", path: requested, sha256: sha256Hex(bytes), bytes: bytes.length };
        throw fail(`different attachment at ${requested}`);
      }
      const stage = join(areaDir, `${STAGE_PREFIX}${leaf}.${randomBytes(8).toString("hex")}`);
      let installed;
      try {
        const handle = await open(stage, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL, 0o644);
        try {
          await handle.writeFile(Buffer.from(bytes));
          await handle.sync();
        }
        finally {
          await handle.close();
        }
        try {
          await link(stage, candidate);
        }
        catch (error) {
          if (error instanceof Error && "code" in error && error.code === "EEXIST") {
            // Lost a same-instant race: re-read once, never replace.
            const stored = await readFile(candidate);
            if (Buffer.compare(stored, Buffer.from(bytes)) === 0)
              installed = "identical";
            else
              throw fail(`different attachment at ${requested}`);
          }
          else
            throw error;
        }
        if (installed === undefined) {
          const committed = await readFile(candidate);
          if (Buffer.compare(committed, Buffer.from(bytes)) !== 0)
            throw fail("attachment install readback failed");
          installed = "created";
        }
      }
      finally {
        await unlink(stage).catch(() => {}); // best effort, every outcome
      }
      await AttachmentStore.fsyncDirectory(areaDir);
      return { status: installed, path: requested, sha256: sha256Hex(bytes), bytes: bytes.length };
    });
  }
  async read(requested, includeData) {
    const { candidate } = await destination(this.vaultReal, requested);
    const probe = await lstat(candidate).catch((error) => {
      if (error instanceof Error && "code" in error && error.code === "ENOENT")
        return undefined;
      throw error;
    });
    if (probe === undefined)
      throw fail(`attachment not found: ${requested}`);
    const resolved = await stat(candidate);
    if (!resolved.isFile())
      throw fail(`attachment path is a directory: ${requested}`);
    const bytes = await readFile(candidate);
    const result = { path: requested, bytes: bytes.length, sha256: sha256Hex(bytes) };
    if (includeData)
      result.data_base64 = Buffer.from(bytes).toString("base64");
    return result;
  }
}

function toolDefinition(name, description, properties, required) {
  return {
    name,
    description,
    inputSchema: { type: "object", properties, required },
  };
}

const WRITE_TOOL = toolDefinition(
  "write_attachment",
  `Import one verified PNG into the vault's attachment area, exactly ${AREA_SLASHED}/<name>.png (flat area only; name matches [A-Za-z0-9_-]+\\.png). The payload is standard base64 of the complete PNG stream (signature through IEND, at most ${MAX_ATTACHMENT_BYTES} bytes) and sha256 is its lowercase hex SHA-256; the digest is verified before anything is written. The commit is an atomic hard-link install: the file only ever appears with complete bytes and is NEVER replaced — identical bytes retry as 'identical', different bytes are a collision error. Returns {"status": "created"|"identical", "path", "sha256", "bytes"}.`,
  {
    path: { type: "string", description: `Exact vault-relative destination, e.g. ${AREA_SLASHED}/frame-abc123.png` },
    data_base64: { type: "string", description: "Standard base64 (alphabet + padding) of the complete PNG payload" },
    sha256: { type: "string", description: "Lowercase hex SHA-256 of the decoded payload" },
  },
  ["path", "data_base64", "sha256"],
);

const READ_TOOL = toolDefinition(
  "read_attachment",
  `Read an attachment back from ${AREA_SLASHED}/<name>.png. Returns the SHA-256 of the committed ` +
    `bytes (computed on read, so it is a verification, not an echo) plus the size; pass ` +
    `include_data=false to keep the bytes off the wire and verify by digest alone. A missing ` +
    `file is an error naming the path.`,
  {
    path: { type: "string", description: `Exact vault-relative source, e.g. ${AREA_SLASHED}/frame-abc123.png` },
    include_data: { type: "boolean", description: "Include the payload as data_base64 (default: true)", default: true },
  },
  ["path"],
);

const WRITE_ANNOTATIONS = { readOnlyHint: false, destructiveHint: true, openWorldHint: false };
const READ_ANNOTATIONS = { readOnlyHint: true, destructiveHint: false, openWorldHint: false };

function parseBase64(value, where) {
  if (typeof value !== "string")
    throw fail(`${where}: data_base64 must be a string`);
  if (!BASE64.test(value))
    throw fail(`${where}: data_base64 is not standard base64`);
  return Buffer.from(value, "base64");
}

// ── assembling the wrapped server ────────────────────────────────────────────────────────────
const { vaultPathArg, readOnly, excludePaths } = parseCliArgs(process.argv.slice(2));
const vaultPath = resolve(vaultPathArg || process.cwd());
const storePromise = realRoot(vaultPath).then((root) => new AttachmentStore(root));

const { FileSystemService } = await import(pathToFileURL(join(UPSTREAM_ROOT, "dist/src/filesystem.js")).href);
const { PathFilter } = await import(pathToFileURL(join(UPSTREAM_ROOT, "dist/src/pathfilter.js")).href);
const publicationPathFilter = new PathFilter();
const publicationNotes = new FileSystemService(vaultPath, publicationPathFilter);
const noteMutationTools = new Set([
  "write_note", "patch_note", "delete_note", "move_note", "move_file",
  "update_frontmatter", "manage_tags",
]);
let queuedNoteMutation = Promise.resolve();
function serializeNoteMutation(action) {
  const result = queuedNoteMutation.then(action);
  queuedNoteMutation = result.then(() => undefined, () => undefined);
  return result;
}
function publicationNotePath(requested) {
  const parts = requestedSegments(requested, "publication note");
  const path = parts.join("/");
  if (parts.length < 2 || parts[0] !== "notes" || !path.endsWith(".md")
      || !publicationPathFilter.isAllowedNote(path))
    throw fail("Publication note must be an allowed Markdown file under notes/");
  return path;
}
const exactNoteTool = toolDefinition(
  "read_note_exact", "Read the exact UTF-8 text of an authorized publication note.",
  { path: { type: "string" } }, ["path"],
);
const conditionalNoteTool = toolDefinition(
  "change_note_if_equal", "Replace an authorized note only when the saved whole text matches before.",
  { path: { type: "string" }, before: { type: "string" }, after: { type: "string" } },
  ["path", "before", "after"],
);

const captured = new Map();
const originalSetHandler = Server.prototype.setRequestHandler;
Server.prototype.setRequestHandler = function (method, handler) {
  captured.set(method, handler);
  return originalSetHandler.call(this, method, handler);
};
let server;
try {
  server = createUpstreamServer(vaultPath, { version: UPSTREAM_VERSION, readOnly, excludePaths, pathFilter: publicationPathFilter });
}
finally {
  Server.prototype.setRequestHandler = originalSetHandler;
}
const stagedRoot = process.env.MCP_VAULT_STAGE_ROOT;
const stagedImportTool = toolDefinition(
  "write_staged_attachment",
  "Import a content-addressed PNG from an operator-approved read-only handoff directory.",
  { path: { type: "string" }, sha256: { type: "string" } }, ["path", "sha256"],
);
async function readStagedPng(sha) {
  const stage = await realpath(stagedRoot);
  const handle = await open(join(stage, sha + ".png"), constants.O_RDONLY | constants.O_NOFOLLOW);
  try {
    const info = await handle.stat();
    if (!info.isFile() || info.size < MIN_PNG_BYTES || info.size > MAX_ATTACHMENT_BYTES)
      throw fail("Staged payload must be a bounded regular PNG file");
    const bytes = Buffer.alloc(info.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await handle.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== info.size)
      throw fail("Staged file changed during read");
    const payload = bytes.subarray(0, offset);
    if (sha256Hex(payload) !== sha)
      throw fail("Staged file digest does not match the approved handoff");
    return checkPngPayload(payload, "write_staged_attachment");
  } finally {
    await handle.close();
  }
}

const upstreamList = captured.get("tools/list");
const upstreamCall = captured.get("tools/call");
if (!upstreamList || !upstreamCall)
  throw new Error("mcpvault-attach: upstream mcpvault registered no tools/list or tools/call handler");

server.setRequestHandler("tools/list", async () => {
  const result = await upstreamList.call(server);
  const tools = [
    ...result.tools,
    ...(readOnly || !stagedRoot ? [] : [{ ...stagedImportTool, annotations: WRITE_ANNOTATIONS }]),
    { ...READ_TOOL, annotations: READ_ANNOTATIONS },
    { ...exactNoteTool, annotations: READ_ANNOTATIONS },
    ...(readOnly ? [] : [
      { ...WRITE_TOOL, annotations: WRITE_ANNOTATIONS },
      { ...conditionalNoteTool, annotations: WRITE_ANNOTATIONS },
    ]),
  ];
  return { ...result, tools };
});

server.setRequestHandler("tools/call", async (request) => {
  const params = request.params ?? {};
  const name = params.name;
  const args = params.arguments ?? {};
  const reply = (payload) => ({ content: [{ type: "text", text: JSON.stringify(payload, null, 2) }] });
  try {
    if (name === "read_note_exact") {
      const path = publicationNotePath(args.path);
      const { originalContent } = await publicationNotes.readNote(path);
      return reply({ path, content: originalContent, sha256: sha256Hex(Buffer.from(originalContent)) });
    }
    if (name === "change_note_if_equal") {
      if (readOnly) throw fail("Note changes require write access");
      const path = publicationNotePath(args.path);
      if (typeof args.before !== "string" || typeof args.after !== "string")
        throw fail("Conditional note writes require before and after text");
      return await serializeNoteMutation(() => publicationNotes.withPathLock(path, async (resolved) => {
        const { originalContent } = await publicationNotes.readNote(path);
        if (originalContent !== args.before) return reply({ path, changed: false });
        if (args.before !== args.after) await publicationNotes.atomicWrite(resolved, args.after);
        return reply({ path, changed: true });
      }));
    }
    if (name === "write_staged_attachment") {
      if (readOnly || !stagedRoot) throw fail("Approved staged import is not enabled");
      if (typeof args.path !== "string" || typeof args.sha256 !== "string" || !SHA_HEX.test(args.sha256))
        throw fail("Staged import requires the attachment path and SHA-256");
      const payload = await readStagedPng(args.sha256);
      const store = await storePromise;
      return reply(await store.writeIfAbsent(args.path, payload));
    }
    if (name === "write_attachment") {
      if (readOnly)
        return {
          content: [{ type: "text", text: "Error: write_attachment is disabled because the vault is running in read-only mode. Restart without --read-only to enable it." }],
          isError: true,
        };
      const path = args.path;
      if (typeof path !== "string")
        throw fail("write_attachment: path is required");
      const sha = args.sha256;
      if (typeof sha !== "string" || !SHA_HEX.test(sha))
        throw fail("write_attachment: sha256 must be 64 lowercase hex characters");
      const bytes = parseBase64(args.data_base64, "write_attachment");
      if (sha256Hex(bytes) !== sha)
        throw fail("write_attachment: declared SHA-256 does not match the payload");
      const payload = checkPngPayload(bytes, "write_attachment");
      const store = await storePromise;
      return reply(await store.writeIfAbsent(path, payload));
    }
    if (name === "read_attachment") {
      const path = args.path;
      if (typeof path !== "string")
        throw fail("read_attachment: path is required");
      const includeData = args.include_data === undefined ? true : args.include_data;
      if (typeof includeData !== "boolean")
        throw fail("read_attachment: include_data must be a boolean");
      const store = await storePromise;
      return reply(await store.read(path, includeData));
    }
    if (noteMutationTools.has(name))
      return await serializeNoteMutation(() => upstreamCall.call(server, request));
    return upstreamCall.call(server, request);
  }
  catch (error) {
    return {
      content: [{ type: "text", text: `Error: ${error instanceof Error ? error.message : "Unknown error"}` }],
      isError: true,
    };
  }
});

const handle = serveStdio(async () => server, { onerror: (error) => console.error(error) });
let shuttingDown = false;
async function shutdown() {
  if (shuttingDown)
    return;
  shuttingDown = true;
  try {
    await handle.close();
  }
  catch { /* exit regardless of transport close errors, as upstream does */ }
  process.exit(0);
}
process.stdin.on("end", shutdown);
process.stdin.on("close", shutdown);
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);
