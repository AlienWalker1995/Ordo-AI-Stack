// Build-time patches for the bridge's storage peer (PeerStorage.ts of the pinned livesync-bridge
// source, BRIDGE_REF in the Dockerfile). Two changes, each self-verifying: when the upstream text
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
        `import { createStorageDeleteGuard, type DeleteGuard } from "./delete-guard.ts";\n`,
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
console.log("[storage-peer-patch] delete guard wired into dispatchDeleted(); put() tolerates an unsettable mtime.");
