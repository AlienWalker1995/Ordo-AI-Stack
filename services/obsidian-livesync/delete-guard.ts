// Delete guard for the storage peer: a file that disappears from the notes/ mirror is not
// propagated to CouchDB as a deletion until the disappearance has been proven real.
//
// Why: the mirror is a bind mount served by the host. When the host stops serving it (a host
// shutdown or reboot, a file-sharing restart) while this container is still running, every file
// under it stops answering stat(). The watcher polls with stat() and reports each failure as an
// unlink, and the bridge used to forward every one of them at once: thousands of notes were
// marked deleted on every device although no file had been deleted.
//
// A reported unlink now has to pass three checks before it reaches CouchDB:
//   1. It waits holdMs. A container that is being shut down with its host never gets that far,
//      and a mount that comes back is seen as back.
//   2. No more than burstLimit unlinks may be waiting at once. More than that is a vanished
//      mount, not a person or an agent deleting notes.
//   3. When the wait is over, the storage root must still list entries, and the file itself
//      must be confirmed absent by a fresh stat(). A file that is present again is not deleted.
//
// When check 2 or 3 says the mount cannot be trusted, the guard trips: nothing waiting is
// propagated, and the process exits so that the container restarts through the entrypoint's
// mount-readiness gate. A dropped deletion is harmless (the note stays on every device and can
// be deleted again); a wrong deletion is not.

export type FilePresence = "present" | "absent";

export interface DeleteGuardOptions {
    /** How long a reported unlink waits before it may be propagated. */
    holdMs: number;
    /** The most unlinks that may be waiting at once before the guard trips. */
    burstLimit: number;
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

    constructor(options: DeleteGuardOptions) {
        this.options = options;
    }

    get isTripped(): boolean {
        return this.tripped;
    }

    get waitingCount(): number {
        return this.waiting.size;
    }

    /** Report that the watcher saw a file disappear. Never propagates immediately. */
    submit(path: string): void {
        if (this.tripped) {
            return;
        }
        if (!this.waiting.has(path)) {
            this.waiting.set(path, this.options.now());
        }
        if (this.waiting.size > this.options.burstLimit) {
            this.trip(
                `${this.waiting.size} files disappeared within ${this.options.holdMs} ms ` +
                    `(limit ${this.options.burstLimit}): the storage mount is not trustworthy`,
            );
            return;
        }
        this.armTimer();
    }

    /** Check every unlink whose wait is over. Called by the timer; tests call it directly. */
    async confirmDue(): Promise<void> {
        if (this.tripped) {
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

        for (const path of duePaths) {
            if (this.tripped) {
                return;
            }
            this.waiting.delete(path);
            let presence: FilePresence;
            try {
                presence = await this.options.filePresence(path);
            } catch (error) {
                this.trip(`${path} cannot be checked (${describe(error)})`);
                return;
            }
            if (presence === "present") {
                this.options.log(`delete guard: ${path} is present again, deletion not propagated`);
                continue;
            }
            await this.options.propagate(path);
        }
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

/** The guard the storage peer runs: real filesystem, real clock, exits the process on a trip. */
export function createStorageDeleteGuard(wiring: {
    storageRoot: string;
    propagate: (path: string) => Promise<void>;
    log: (message: string) => void;
}): DeleteGuard {
    return new DeleteGuard({
        holdMs: positiveIntegerFromEnv("LSB_DELETE_HOLD_MS", DEFAULT_HOLD_MS, 1000),
        burstLimit: positiveIntegerFromEnv("LSB_DELETE_BURST_LIMIT", DEFAULT_BURST_LIMIT, 1),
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
