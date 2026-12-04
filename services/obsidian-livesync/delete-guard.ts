// Delete guard for the storage peer: a file that disappears from the notes/ mirror is not
// propagated to CouchDB as a deletion until the disappearance has been proven real.
//
// Why: the mirror is a bind mount served by the host. When the host stops serving it (a host
// shutdown or reboot, a file-sharing restart) while this container is still running, every file
// under it stops answering stat(). The watcher polls with stat() and reports each failure as an
// unlink, and the bridge used to forward every one of them at once: thousands of notes were
// marked deleted on every device although no file had been deleted.
//
// A reported unlink now has to pass these checks before it reaches CouchDB:
//   1. It waits holdMs. A container that is being shut down with its host never gets that far,
//      and a mount that comes back is seen as back.
//   2. When the wait is over, the storage root must still list entries, and the file itself
//      must be confirmed absent by a fresh stat(). A file that is present again is not deleted.
//   3. More than burstLimit unlinks waiting at once is a BULK: either a vanished mount, or a
//      person or an agent moving or deleting a whole folder. The two look the same when they are
//      reported, so a bulk is neither propagated nor dropped on the spot. It is held until no new
//      unlink has been reported for bulkHoldMs, and then the mount has to prove itself:
//        a. the storage root lists entries;
//        b. at least one file that was NOT reported deleted still answers (a survivor). A
//           vanished mount has none;
//        c. every reported file is looked at again. If any is present again, the mount was
//           still coming back: those files are dropped from the batch and the rest is held for
//           another bulkHoldMs. Only a pass in which nothing came back is propagated.
//      A deliberate move or delete of any size therefore reaches every device, a few minutes
//      late. A mount that vanished and returned propagates nothing.
//      The quiet period restarts with every new unlink, but a bulk is examined at the latest
//      BULK_MAX_HOLDS bulk holds after it began: in a vault that agents write to all day, single
//      deletions elsewhere must not postpone a move for ever.
//
// A deletion that is being held must also not be undone by the database. Until it is propagated
// the document is still live there, and any change event for it (the bridge's own upload coming
// back through the changes feed, a device re-saving the note unchanged) would make the storage
// peer write the file again: the folder that was just moved away reappears and the guard, seeing
// the files present, cancels the deletion. So an incoming version is compared with the content
// the file had on this side before it vanished (incomingVersionMustBeWritten):
//   - the same content is the version that was deleted here. It is not written, whatever its
//     modification time says: a client that receives a new note saves it again with the time of
//     its own write, so "newer" by the clock is the normal case for an unchanged note;
//   - different content means the note was edited elsewhere after it was deleted here: that edit
//     wins, the file is restored and the held deletion is cancelled;
//   - when this side has no record of the content (the bridge restarted since it last read the
//     file), the modification time decides: only a version later than the deletion is written.
//
// When the mount cannot be trusted (the root is empty or unreadable, a file cannot be looked at,
// a bulk has no survivor), the guard trips: nothing waiting is propagated, and the process exits
// so that the container restarts through the entrypoint's mount-readiness gate. A dropped
// deletion is repairable (scripts/notes_reconcile.py makes CouchDB match the mirror again); a
// wrong deletion reaches every device.

export type FilePresence = "present" | "absent";

export interface DeleteGuardOptions {
    /** How long a reported unlink waits before it may be propagated. */
    holdMs: number;
    /** More unlinks than this waiting at once are handled as a bulk (held longer, proven harder). */
    burstLimit: number;
    /** How long a bulk must stay quiet (no new unlink reported) before it is examined. */
    bulkHoldMs: number;
    /**
     * How many confirmed deletions are forwarded at the same time. Forwarding one costs seconds
     * (a database round trip per note), so one after the other a folder of a few hundred notes
     * takes half an hour and holds up everything reported after it.
     */
    propagateConcurrency: number;
    /**
     * True when at least one file under the storage root that is not in `reported` still answers.
     * May throw: that trips the guard.
     */
    hasSurvivor: (reported: ReadonlySet<string>) => Promise<boolean>;
    /** True when the storage root lists at least one entry. May throw: that trips the guard. */
    rootIsPopulated: () => Promise<boolean>;
    /** A fresh look at one file. Throws on anything other than a clear present / absent. */
    filePresence: (path: string) => Promise<FilePresence>;
    /** Forwards one confirmed deletion to the hub. */
    propagate: (path: string) => Promise<void>;
    /** Called once, with the reason, when the guard trips. Production exits the process. */
    onTrip: (reason: string) => void;
    log: (message: string) => void;
    now: () => number;
    schedule: (callback: () => void, delayMs: number) => void;
}

export class DeleteGuard {
    private readonly options: DeleteGuardOptions;
    /** Reported unlinks that are still waiting, with the time each was reported. */
    private readonly waiting = new Map<string, number>();
    private timerArmed = false;
    private tripped = false;
    /** True while more than burstLimit unlinks are waiting, until that batch is settled. */
    private bulk = false;
    /** When the most recent unlink of the current bulk was reported. */
    private bulkLastReportAt = 0;
    /** When the current bulk began (the report that took the batch over the limit). */
    private bulkStartedAt = 0;

    constructor(options: DeleteGuardOptions) {
        this.options = options;
    }

    get isTripped(): boolean {
        return this.tripped;
    }

    get waitingCount(): number {
        return this.waiting.size;
    }

    get isBulk(): boolean {
        return this.bulk;
    }

    /** When the unlink of this path was reported, or undefined when no deletion of it is held. */
    reportedAt(path: string): number | undefined {
        return this.waiting.get(path);
    }

    /**
     * Decide what to do with a version of a file that arrives from the database while the
     * deletion of that file is held here. Returns true when the version must be written (the
     * held deletion is then cancelled), false when writing it would only undo the deletion.
     *
     * `sameContentAsDeleted` says whether the version has the content the file had here before it
     * vanished: true means it is the deleted version (never written), false means it was edited
     * elsewhere (written), undefined means this side has no record of the content, and then only
     * a version modified after the deletion is written. A path with no held deletion returns true.
     */
    incomingVersionMustBeWritten(
        path: string,
        versionMtimeMs: number,
        sameContentAsDeleted: boolean | undefined,
    ): boolean {
        const deletedAt = this.waiting.get(path);
        if (deletedAt === undefined) {
            return true;
        }
        if (sameContentAsDeleted === true) {
            return false;
        }
        if (sameContentAsDeleted === undefined && versionMtimeMs <= deletedAt) {
            return false;
        }
        this.waiting.delete(path);
        if (this.waiting.size === 0) {
            this.bulk = false;
        }
        this.options.log(`delete guard: ${path} was changed elsewhere after it was deleted here: restored, deletion cancelled`);
        return true;
    }

    /** Report that the watcher saw a file disappear. Never propagates immediately. */
    submit(path: string): void {
        if (this.tripped) {
            return;
        }
        if (!this.waiting.has(path)) {
            this.waiting.set(path, this.options.now());
        }
        if (this.waiting.size > this.options.burstLimit && !this.bulk) {
            this.bulk = true;
            this.bulkStartedAt = this.options.now();
            this.options.log(
                `delete guard: BULK, more than ${this.options.burstLimit} files disappeared at once. ` +
                    `Nothing is propagated until no file has disappeared for ${this.options.bulkHoldMs} ms ` +
                    `and the mount has proven itself`,
            );
        }
        if (this.bulk) {
            this.bulkLastReportAt = this.options.now();
        }
        this.armTimer();
    }

    /** Check every unlink whose wait is over. Called by the timer; tests call it directly. */
    async confirmDue(): Promise<void> {
        if (this.tripped) {
            return;
        }
        if (this.bulk) {
            await this.confirmBulk();
            return;
        }
        const duePaths = this.pathsWhoseWaitIsOver();
        if (duePaths.length === 0) {
            return;
        }

        let rootPopulated: boolean;
        try {
            rootPopulated = await this.options.rootIsPopulated();
        } catch (error) {
            this.trip(`the storage root cannot be listed (${describe(error)})`);
            return;
        }
        if (!rootPopulated) {
            this.trip("the storage root is empty: the mount is gone");
            return;
        }

        const confirmedAbsent: string[] = [];
        for (const path of duePaths) {
            let presence: FilePresence;
            try {
                presence = await this.options.filePresence(path);
            } catch (error) {
                // What was confirmed before the unreadable file is real: forward it, then stop.
                // A failing forward does not replace this trip reason: the unreadable file is what
                // stops the batch, and losing its name from the TRIPPED line loses the diagnosis.
                let forwardFailure: unknown;
                try {
                    await this.propagateAll(confirmedAbsent);
                } catch (caught) {
                    forwardFailure = caught;
                }
                const reason = `${path} cannot be checked (${describe(error)})`;
                this.trip(forwardFailure === undefined
                    ? reason
                    : `${reason}, and forwarding the confirmed deletions also failed (${describe(forwardFailure)})`);
                return;
            }
            if (presence === "present") {
                this.waiting.delete(path);
                this.options.log(`delete guard: ${path} is present again, deletion not propagated`);
                continue;
            }
            confirmedAbsent.push(path);
        }
        await this.propagateAll(confirmedAbsent);
    }

    /**
     * Forward confirmed deletions, propagateConcurrency at a time, in the order given. A path
     * leaves `waiting` only when its own forward starts: while it is queued behind the workers,
     * it must stay held, because that is exactly what incomingVersionMustBeWritten (and the
     * storage peer's put(), which relies on it) consults to refuse writing back the version
     * that was deleted here. Removing the whole batch up front would leave every queued path
     * unprotected for the whole pass, not just its own forward. Staying in `waiting` also
     * CLAIMS a path: a forward that starts while the hold is gone (another pass took it up, or
     * an edited version arrived elsewhere and cancelled the deletion) is not repeated. On the
     * first failed forward no further path is taken up; the forwards already in flight settle
     * (or fail) before the first failure is rethrown. Nothing unconfirmed reaches CouchDB either
     * way, but a rejection observed mid-batch would trip the guard while other workers were
     * still dispatching deletes against it, and an unreadable file's own trip reason would be
     * replaced by the generic "confirming deletions failed" line.
     */
    private async propagateAll(paths: string[]): Promise<void> {
        let nextIndex = 0;
        let firstFailure: unknown;
        const worker = async () => {
            while (nextIndex < paths.length && firstFailure === undefined && !this.tripped) {
                const path = paths[nextIndex++];
                if (!this.waiting.has(path)) {
                    continue;
                }
                this.waiting.delete(path);
                try {
                    await this.options.propagate(path);
                } catch (error) {
                    if (firstFailure === undefined) {
                        firstFailure = error;
                    }
                }
            }
        };
        const workerCount = Math.max(1, Math.min(this.options.propagateConcurrency, paths.length));
        await Promise.allSettled(Array.from({ length: workerCount }, () => worker()));
        if (firstFailure !== undefined) {
            throw firstFailure;
        }
    }

    /**
     * Examine a bulk once it has been quiet for bulkHoldMs: prove the mount, then either drop the
     * files that came back and hold the rest again, or propagate the whole batch.
     */
    private async confirmBulk(): Promise<void> {
        if (this.options.now() < this.bulkDueAt()) {
            return;
        }

        let rootPopulated: boolean;
        try {
            rootPopulated = await this.options.rootIsPopulated();
        } catch (error) {
            this.trip(`the storage root cannot be listed (${describe(error)})`);
            return;
        }
        if (!rootPopulated) {
            this.trip("the storage root is empty: the mount is gone");
            return;
        }

        const reported = new Set(this.waiting.keys());
        let survivorFound: boolean;
        try {
            survivorFound = await this.options.hasSurvivor(reported);
        } catch (error) {
            this.trip(`the storage root cannot be searched for a surviving file (${describe(error)})`);
            return;
        }
        if (!survivorFound) {
            this.trip(
                `${reported.size} files disappeared and no other file is left under the storage root: ` +
                    `a vanished mount cannot be told from a deliberate wipe`,
            );
            return;
        }

        const absentPaths: string[] = [];
        let presentAgain = 0;
        for (const path of reported) {
            let presence: FilePresence;
            try {
                presence = await this.options.filePresence(path);
            } catch (error) {
                this.trip(`${path} cannot be checked (${describe(error)})`);
                return;
            }
            if (presence === "present") {
                presentAgain++;
                this.waiting.delete(path);
            } else {
                absentPaths.push(path);
            }
        }

        if (presentAgain > 0) {
            this.options.log(
                `delete guard: BULK, ${presentAgain} of ${reported.size} files are present again: the mount was ` +
                    `still coming back. Their deletion is not propagated; ${absentPaths.length} stay held`,
            );
            this.bulkLastReportAt = this.options.now();
            this.bulkStartedAt = this.options.now();
            if (this.waiting.size === 0) {
                this.bulk = false;
            }
            return;
        }

        this.options.log(`delete guard: BULK confirmed, propagating ${absentPaths.length} deletions`);
        await this.propagateAll(absentPaths);
        this.options.log(`delete guard: BULK done, ${absentPaths.length} deletions propagated`);
        // Unlinks reported while this pass ran are an ordinary batch again unless they exceed the limit.
        this.bulk = this.waiting.size > this.options.burstLimit;
        if (this.bulk) {
            this.bulkLastReportAt = this.options.now();
            this.bulkStartedAt = this.options.now();
        }
    }

    /** When the current bulk may be examined: quiet for one bulk hold, or BULK_MAX_HOLDS after it began. */
    private bulkDueAt(): number {
        const quietAt = this.bulkLastReportAt + this.options.bulkHoldMs;
        const latestAt = this.bulkStartedAt + BULK_MAX_HOLDS * this.options.bulkHoldMs;
        return Math.min(quietAt, latestAt);
    }

    private pathsWhoseWaitIsOver(): string[] {
        const now = this.options.now();
        const duePaths: string[] = [];
        for (const [path, reportedAt] of this.waiting) {
            if (now - reportedAt >= this.options.holdMs) {
                duePaths.push(path);
            }
        }
        return duePaths;
    }

    private armTimer(): void {
        if (this.timerArmed || this.waiting.size === 0) {
            return;
        }
        this.timerArmed = true;
        this.options.schedule(() => {
            this.timerArmed = false;
            this.confirmDue()
                .catch((error) => this.trip(`confirming deletions failed (${describe(error)})`))
                .finally(() => this.armTimer());
        }, this.delayUntilNextIsDue());
    }

    private delayUntilNextIsDue(): number {
        const now = this.options.now();
        if (this.bulk) {
            return Math.max(0, this.bulkDueAt() - now);
        }
        let earliestReportedAt = now;
        for (const reportedAt of this.waiting.values()) {
            earliestReportedAt = Math.min(earliestReportedAt, reportedAt);
        }
        return Math.max(0, earliestReportedAt + this.options.holdMs - now);
    }

    private trip(reason: string): void {
        if (this.tripped) {
            return;
        }
        this.tripped = true;
        this.bulk = false;
        const dropped = this.waiting.size;
        this.waiting.clear();
        this.options.log(
            `delete guard: TRIPPED, ${dropped} deletion(s) NOT propagated to CouchDB. Reason: ${reason}`,
        );
        this.options.onTrip(reason);
    }
}

function describe(error: unknown): string {
    return error instanceof Error ? `${error.name}: ${error.message}` : String(error);
}

/** A whole number of at least `minimum` from the environment, or the default when unset. */
export function positiveIntegerFromEnv(name: string, defaultValue: number, minimum: number): number {
    const text = Deno.env.get(name);
    if (text === undefined || text === "") {
        return defaultValue;
    }
    const value = Number(text);
    if (!Number.isInteger(value) || value < minimum) {
        throw new Error(`${name} must be a whole number >= ${minimum}, got "${text}"`);
    }
    return value;
}

export const DEFAULT_HOLD_MS = 30_000;
export const DEFAULT_BURST_LIMIT = 500;
export const DEFAULT_BULK_HOLD_MS = 300_000;
export const DEFAULT_PROPAGATE_CONCURRENCY = 8;
/** A bulk that never goes quiet is examined after this many bulk holds from its start. */
export const BULK_MAX_HOLDS = 3;

/**
 * True when some file under `root` that is not in `reported` answers a fresh lstat(). Stops at the
 * first one, so on a healthy mount it reads a handful of directory entries, not the whole tree.
 */
export async function anySurvivorUnder(root: string, reported: ReadonlySet<string>): Promise<boolean> {
    const pendingFolders = [root];
    while (pendingFolders.length > 0) {
        const folder = pendingFolders.pop() as string;
        for await (const entry of Deno.readDir(folder)) {
            const path = `${folder}/${entry.name}`;
            if (entry.isDirectory) {
                pendingFolders.push(path);
                continue;
            }
            if (!entry.isFile || reported.has(path)) {
                continue;
            }
            try {
                await Deno.lstat(path);
                return true;
            } catch (error) {
                if (!(error instanceof Deno.errors.NotFound)) {
                    throw error;
                }
            }
        }
    }
    return false;
}

/** The guard the storage peer runs: real filesystem, real clock, exits the process on a trip. */
export function createStorageDeleteGuard(wiring: {
    storageRoot: string;
    propagate: (path: string) => Promise<void>;
    log: (message: string) => void;
}): DeleteGuard {
    return new DeleteGuard({
        holdMs: positiveIntegerFromEnv("LSB_DELETE_HOLD_MS", DEFAULT_HOLD_MS, 1000),
        burstLimit: positiveIntegerFromEnv("LSB_DELETE_BURST_LIMIT", DEFAULT_BURST_LIMIT, 1),
        bulkHoldMs: positiveIntegerFromEnv("LSB_DELETE_BULK_HOLD_MS", DEFAULT_BULK_HOLD_MS, 1000),
        propagateConcurrency: positiveIntegerFromEnv("LSB_DELETE_CONCURRENCY", DEFAULT_PROPAGATE_CONCURRENCY, 1),
        hasSurvivor: (reported) => anySurvivorUnder(wiring.storageRoot, reported),
        rootIsPopulated: async () => {
            for await (const _entry of Deno.readDir(wiring.storageRoot)) {
                return true;
            }
            return false;
        },
        filePresence: async (path) => {
            try {
                await Deno.lstat(path);
                return "present";
            } catch (error) {
                if (error instanceof Deno.errors.NotFound) {
                    return "absent";
                }
                throw error;
            }
        },
        propagate: wiring.propagate,
        onTrip: () => {
            // Exit non-zero: the restart policy brings the container back through the entrypoint,
            // whose mount-readiness gate refuses to start the sync until the mount is whole again.
            Deno.exit(1);
        },
        log: wiring.log,
        now: () => Date.now(),
        schedule: (callback, delayMs) => {
            setTimeout(callback, delayMs);
        },
    });
}
