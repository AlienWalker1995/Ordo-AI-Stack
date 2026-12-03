// Build-time patches for the bridge's storage peer (PeerStorage.ts of the pinned livesync-bridge
// source, BRIDGE_REF in the Dockerfile). Three changes, each self-verifying: when the upstream text
// a patch expects is gone (a BRIDGE_REF bump changed the code), the build FAILS here instead of
// shipping a bridge without the protection.
//
// 1. Deletions go through the delete guard (delete-guard.ts).
//    dispatchDeleted() is the single point both watchers (chokidar and Deno's) report a vanished
//    file to. Upstream forwards it to CouchDB after 250 ms. The original is kept under the name
//    dispatchDeletedConfirmed(), and dispatchDeleted() now only hands the path to the guard,
//    which calls the original once the deletion is proven real.
//
// 2. put() no longer fails, and no longer leaks its file handle, when the file's mtime cannot be
//    set. On a host-served bind mount the bridge may write a file it does not own, and setting an
//    explicit mtime on such a file is refused (EPERM). Upstream then reported "save failed" after
//    the content was already written, skipped recording the file's stat (so the watcher saw its
//    own write as a host edit and uploaded the file back with a new mtime) and never closed the
//    handle. The content write is what matters: the mtime failure is logged and the save succeeds.
// 3. put() does not write back the version of a file whose deletion the guard is holding. Until a
//    held deletion is propagated the document is still live in CouchDB, and any change event for
//    it (a client saving the note again unchanged, the bridge's own upload coming back) would
//    write the file back and undo the deletion. The storage peer remembers a hash of the content
//    of every file it reads or writes (contentHashes, by storage path), so put() can tell the
//    deleted version (same hash: not written) from an edit made elsewhere (other hash: written,
//    the held deletion is cancelled).
const target = "/app/PeerStorage.ts";
let source = Deno.readTextFileSync(target);

function replaceExactlyOnce(description: string, expected: string, replacement: string): void {
    const occurrences = source.split(expected).length - 1;
    if (occurrences !== 1) {
        console.error(
            `[storage-peer-patch] ${description}: expected the upstream text exactly once in ${target}, ` +
                `found it ${occurrences} time(s). The pinned livesync-bridge source changed (BRIDGE_REF bump?). ` +
                `Re-read PeerStorage.ts and update this patch.`,
        );
        Deno.exit(1);
    }
    source = source.replace(expected, () => replacement);
}

replaceExactlyOnce(
    "delete guard import",
    `import chokidar from "chokidar";\n`,
    `import chokidar from "chokidar";\n` +
        `import { createStorageDeleteGuard, type DeleteGuard } from "./delete-guard.ts";\n` +
        `import { computeHash } from "./util.ts";\n`,
);

replaceExactlyOnce(
    "delete guard in dispatchDeleted",
    `    async dispatchDeleted(pathSrc: string) {\n`,
    `    deleteGuard?: DeleteGuard;\n` +
        `    dispatchDeleted(pathSrc: string): Promise<void> {\n` +
        `        this.deleteGuard ??= createStorageDeleteGuard({\n` +
        `            storageRoot: this.toStoragePath(this.toLocalPath(".")),\n` +
        `            propagate: (path) => this.dispatchDeletedConfirmed(path),\n` +
        `            log: (message) => this.normalLog(message, LOG_LEVEL_NOTICE),\n` +
        `        });\n` +
        `        this.deleteGuard.submit(pathSrc);\n` +
        `        return Promise.resolve();\n` +
        `    }\n` +
        `    async dispatchDeletedConfirmed(pathSrc: string) {\n`,
);

replaceExactlyOnce(
    "held deletion not undone by an incoming version in put",
    `        if (await this.isRepeating(lp, data)) {\n` +
        `            this.receiveLog(\`\${lp} save repeating\`);\n` +
        `            return false;\n` +
        `        }\n`,
    `        if (await this.isRepeating(lp, data)) {\n` +
        `            this.receiveLog(\`\${lp} save repeating\`);\n` +
        `            return false;\n` +
        `        }\n` +
        `        const incomingHash = await computeHash(data.data);\n` +
        `        const knownHash = this.contentHashes.get(path);\n` +
        `        const sameAsDeleted = knownHash === undefined ? undefined : knownHash === incomingHash;\n` +
        `        if (this.deleteGuard && !this.deleteGuard.incomingVersionMustBeWritten(path, data.mtime, sameAsDeleted)) {\n` +
        `            this.receiveLog(\`\${lp} not restored: it is the version that was deleted here\`);\n` +
        `            return false;\n` +
        `        }\n`,
);

// The hash is remembered only once the content is on disk: a failed write must not leave the map
// claiming content the file does not have.
replaceExactlyOnce(
    "content hash remembered after a successful write in put",
    `            this.receiveLog(\`\${lp} saved\`);\n`,
    `            this.receiveLog(\`\${lp} saved\`);\n` +
        `            this.contentHashes.set(path, incomingHash);\n`,
);

replaceExactlyOnce(
    "content hash remembered in dispatch",
    `        const data = await this.get(path);\n\n        if (data === false) return;\n`,
    `        const data = await this.get(path);\n\n        if (data === false) return;\n` +
        `        this.contentHashes.set(pathSrc, await computeHash(data.data));\n`,
);

replaceExactlyOnce(
    "content hash map on the storage peer",
    `    deleteGuard?: DeleteGuard;\n`,
    `    deleteGuard?: DeleteGuard;\n` +
        `    /** Hash of the content each file had when this peer last read or wrote it, by storage path. */\n` +
        `    contentHashes = new Map<string, string>();\n`,
);

replaceExactlyOnce(
    "mtime failure tolerated in put",
    `            await fp.utime(new Date(data.mtime), new Date(data.mtime));\n` +
        `            fp.close();\n`,
    `            try {\n` +
        `                await fp.utime(new Date(data.mtime), new Date(data.mtime));\n` +
        `            } catch (ex) {\n` +
        `                this.receiveLog(\`\${lp} content saved, mtime not set (\${(ex as Error).name})\`);\n` +
        `            } finally {\n` +
        `                fp.close();\n` +
        `            }\n`,
);

Deno.writeTextFileSync(target, source);
console.log("[storage-peer-patch] delete guard wired into dispatchDeleted() and put(); put() tolerates an unsettable mtime.");
