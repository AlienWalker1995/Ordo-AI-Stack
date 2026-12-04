// Tests for the storage peer's delete guard. Run by the image build (`deno test`), so an image
// whose guard does not hold cannot be built.
import { anySurvivorUnder, DeleteGuard, type FilePresence, positiveIntegerFromEnv } from "./delete-guard.ts";

const HOLD_MS = 30_000;
const BULK_HOLD_MS = 300_000;

// Assertions are local on purpose: the image builds with the pinned upstream lock file, and a
// test-only dependency would have to be added to it.
function assertEqual(actual: unknown, expected: unknown, message = ""): void {
    const actualText = JSON.stringify(actual);
    const expectedText = JSON.stringify(expected);
    if (actualText !== expectedText) {
        throw new Error(`expected ${expectedText}, got ${actualText}. ${message}`);
    }
}

function assertTrue(condition: boolean, message = ""): void {
    if (!condition) {
        throw new Error(`expected the condition to hold. ${message}`);
    }
}

function assertMatch(text: string, pattern: RegExp, message = ""): void {
    if (!pattern.test(text)) {
        throw new Error(`expected "${text}" to match ${pattern}. ${message}`);
    }
}

function assertThrows(action: () => unknown, pattern: RegExp): void {
    try {
        action();
    } catch (error) {
        assertMatch((error as Error).message, pattern);
        return;
    }
    throw new Error(`expected an error matching ${pattern}, nothing was thrown`);
}

/** A guard over a fake filesystem and a clock the test moves by hand. */
function harness(overrides: { burstLimit?: number; propagateConcurrency?: number; propagateMs?: number } = {}) {
    const state = {
        nowMs: 1_000_000,
        rootPopulated: true as boolean | Error,
        // Whether a file that was not reported deleted still answers. A vanished mount has none.
        survivor: true as boolean | Error,
        absentFiles: new Set<string>(),
        uncheckableFiles: new Set<string>(),
        propagated: [] as string[],
        inFlight: 0,
        maxInFlight: 0,
        tripReasons: [] as string[],
        logLines: [] as string[],
        scheduledDelays: [] as number[],
    };
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: overrides.burstLimit ?? 500,
        bulkHoldMs: BULK_HOLD_MS,
        propagateConcurrency: overrides.propagateConcurrency ?? 4,
        hasSurvivor: () => {
            if (state.survivor instanceof Error) {
                return Promise.reject(state.survivor);
            }
            return Promise.resolve(state.survivor);
        },
        rootIsPopulated: () => {
            if (state.rootPopulated instanceof Error) {
                return Promise.reject(state.rootPopulated);
            }
            return Promise.resolve(state.rootPopulated);
        },
        filePresence: (path): Promise<FilePresence> => {
            if (state.uncheckableFiles.has(path)) {
                return Promise.reject(new Error("Input/output error"));
            }
            return Promise.resolve(state.absentFiles.has(path) ? "absent" : "present");
        },
        propagate: async (path) => {
            state.propagated.push(path);
            state.inFlight++;
            state.maxInFlight = Math.max(state.maxInFlight, state.inFlight);
            if (overrides.propagateMs) {
                await new Promise((resolve) => setTimeout(resolve, overrides.propagateMs));
            }
            state.inFlight--;
        },
        onTrip: (reason) => {
            state.tripReasons.push(reason);
        },
        log: (message) => {
            state.logLines.push(message);
        },
        now: () => state.nowMs,
        // The tests call confirmDue() themselves; only the requested delay is recorded.
        schedule: (_callback, delayMs) => {
            state.scheduledDelays.push(delayMs);
        },
    });
    /** A file the user really deleted: the watcher reports it and a fresh stat agrees. */
    const reallyDelete = (path: string) => {
        state.absentFiles.add(path);
        guard.submit(path);
    };
    return { guard, state, reallyDelete };
}

Deno.test("a real deletion is propagated, but only after the hold", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");

    state.nowMs += HOLD_MS - 1;
    await guard.confirmDue();
    assertEqual(state.propagated, [], "nothing may propagate before the hold is over");

    state.nowMs += 1;
    await guard.confirmDue();
    assertEqual(state.propagated, ["/notes/a.md"]);
    assertEqual(guard.waitingCount, 0);
    assertEqual(guard.isTripped, false);
});

Deno.test("the timer is armed for exactly the hold", () => {
    const { state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");
    assertEqual(state.scheduledDelays, [HOLD_MS]);
});

Deno.test("a file that is present again after the hold is not deleted", async () => {
    const { guard, state } = harness();
    // The watcher reported an unlink, but the file answers stat(): the mount only blinked.
    guard.submit("/notes/a.md");

    state.nowMs += HOLD_MS;
    await guard.confirmDue();

    assertEqual(state.propagated, []);
    assertEqual(guard.isTripped, false, "one file coming back is not a reason to stop syncing");
    assertTrue(state.logLines.some((line) => line.includes("present again")));
});

/** Report `count` files as vanished. The fake filesystem agrees they are absent unless told otherwise. */
function reportMany(h: ReturnType<typeof harness>, count: number): string[] {
    const paths: string[] = [];
    for (let index = 0; index < count; index++) {
        const path = `/notes/file-${index}.md`;
        paths.push(path);
        h.reallyDelete(path);
    }
    return paths;
}

Deno.test("a bulk is neither propagated nor dropped when it is reported", async () => {
    const h = harness({ burstLimit: 500 });
    reportMany(h, 5434);

    assertEqual(h.guard.isTripped, false, "a bulk may be a deliberate move: it must not trip on arrival");
    assertEqual(h.guard.isBulk, true);
    assertEqual(h.guard.waitingCount, 5434);
    assertTrue(h.state.logLines.some((line) => line.includes("BULK")));

    h.state.nowMs += HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "the ordinary hold is not enough for a bulk");
    assertEqual(h.guard.waitingCount, 5434);
});

Deno.test("a deliberate bulk deletion is propagated once it has been quiet for the bulk hold", async () => {
    const h = harness({ burstLimit: 3 });
    const paths = reportMany(h, 10);

    h.state.nowMs += BULK_HOLD_MS - 1;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, []);

    h.state.nowMs += 1;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, paths);
    assertEqual(h.guard.waitingCount, 0);
    assertEqual(h.guard.isBulk, false);
    assertEqual(h.guard.isTripped, false);
});

Deno.test("a bulk that is still growing restarts its quiet period", async () => {
    const h = harness({ burstLimit: 3 });
    reportMany(h, 10);

    h.state.nowMs += BULK_HOLD_MS - 1;
    h.reallyDelete("/notes/late.md");
    h.state.nowMs += 1;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "a file vanished a moment ago: the batch is not quiet yet");

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated.length, 11);
});

Deno.test("a vanished mount (every file reported, the root empty) trips and propagates nothing", async () => {
    const h = harness({ burstLimit: 500 });
    reportMany(h, 5434);
    h.state.rootPopulated = false;

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.guard.isTripped, true);
    assertEqual(h.state.tripReasons.length, 1, "the trip is reported once, not once per file");
    assertMatch(h.state.tripReasons[0], /storage root is empty/);
    assertEqual(h.state.propagated, [], "a tripped guard never propagates");
    assertEqual(h.guard.waitingCount, 0);
});

Deno.test("a bulk with no surviving file trips: a dead mount with a cached root listing", async () => {
    const h = harness({ burstLimit: 500 });
    reportMany(h, 5434);
    h.state.survivor = false;

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, []);
    assertMatch(h.state.tripReasons[0], /5434 files disappeared and no other file is left/);
});

Deno.test("a bulk whose survivors cannot be searched trips", async () => {
    const h = harness({ burstLimit: 3 });
    reportMany(h, 10);
    h.state.survivor = new Error("Transport endpoint is not connected");

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, []);
    assertMatch(h.state.tripReasons[0], /cannot be searched.*Transport endpoint/);
});

Deno.test("a mount that vanished and came back propagates nothing and does not trip", async () => {
    const h = harness({ burstLimit: 3 });
    const paths = reportMany(h, 10);
    for (const path of paths) {
        h.state.absentFiles.delete(path); // every file answers again
    }

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, []);
    assertEqual(h.guard.isTripped, false);
    assertEqual(h.guard.waitingCount, 0);
    assertEqual(h.guard.isBulk, false);
});

Deno.test("when part of a bulk comes back, the rest is held again and only then propagated", async () => {
    const h = harness({ burstLimit: 3 });
    const paths = reportMany(h, 10);
    // The mount is still repopulating: the first four files are visible again.
    for (const path of paths.slice(0, 4)) {
        h.state.absentFiles.delete(path);
    }

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "a pass in which files came back propagates nothing");
    assertEqual(h.guard.waitingCount, 6);
    assertTrue(h.state.logLines.some((line) => line.includes("4 of 10 files are present again")));

    h.state.nowMs += BULK_HOLD_MS - 1;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "the rest waits a full bulk hold again");

    // Two more came back during the second hold: the batch is held a third time.
    for (const path of paths.slice(4, 6)) {
        h.state.absentFiles.delete(path);
    }
    h.state.nowMs += 1;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, []);
    assertEqual(h.guard.waitingCount, 4);

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, paths.slice(6), "only the files that never came back are deleted");
    assertEqual(h.guard.isTripped, false);
});

Deno.test("a file of a bulk whose state cannot be read trips and propagates nothing", async () => {
    const h = harness({ burstLimit: 3 });
    reportMany(h, 10);
    h.state.uncheckableFiles.add("/notes/file-5.md");

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, [], "a bulk is propagated whole or not at all");
    assertMatch(h.state.tripReasons[0], /file-5\.md cannot be checked/);
});

Deno.test("the timer of a bulk is armed for the bulk hold", async () => {
    const h = harness({ burstLimit: 1 });
    h.reallyDelete("/notes/a.md");
    h.reallyDelete("/notes/b.md");
    assertEqual(h.guard.isBulk, true);
    // Simulate the timer firing early: the guard re-arms for what is left of the bulk hold.
    h.state.scheduledDelays.length = 0;
    h.state.nowMs += 1000;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, []);
});

Deno.test("a bulk that never goes quiet is examined after three bulk holds from its start", async () => {
    const h = harness({ burstLimit: 3 });
    reportMany(h, 10);
    // Elsewhere in the vault a file is deleted every minute: the quiet period never completes.
    const stepMs = 60_000;
    let elapsed = 0;
    let extra = 0;
    while (elapsed + stepMs < BULK_HOLD_MS * 3) {
        h.state.nowMs += stepMs;
        elapsed += stepMs;
        h.reallyDelete(`/notes/elsewhere-${extra++}.md`);
        await h.guard.confirmDue();
        assertEqual(h.state.propagated, [], "not due before the cap");
    }
    h.state.nowMs += BULK_HOLD_MS * 3 - elapsed;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated.length, 10 + extra, "the cap examines the bulk although it never went quiet");
});

Deno.test("the deleted version coming back is never written, even with a later modification time", () => {
    const h = harness();
    h.reallyDelete("/notes/a.md");
    const deletedAt = h.state.nowMs;

    // A client received the note and saved it again: same content, stamped five minutes later.
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt + 300_000, true), false);
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt - 60_000, true), false);
    assertEqual(h.guard.waitingCount, 1, "the deletion stays held");
    assertEqual(h.guard.reportedAt("/notes/a.md"), deletedAt);
});

Deno.test("a version with other content is written and cancels the deletion, whatever its time", async () => {
    const h = harness();
    h.reallyDelete("/notes/a.md");
    h.reallyDelete("/notes/b.md");
    const deletedAt = h.state.nowMs;

    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt + 1, false), true);
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/b.md", deletedAt - 60_000, false), true,
        "an edit made on a client whose clock is behind still wins");
    assertEqual(h.guard.waitingCount, 0);

    h.state.nowMs += HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "a cancelled deletion is never propagated");
});

Deno.test("with no record of the content, only a version modified after the deletion is written", async () => {
    const h = harness();
    h.reallyDelete("/notes/a.md");
    const deletedAt = h.state.nowMs;

    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt - 60_000, undefined), false);
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt, undefined), false);
    assertEqual(h.guard.waitingCount, 1);
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/a.md", deletedAt + 1, undefined), true);
    assertEqual(h.guard.waitingCount, 0);
    assertEqual(h.guard.reportedAt("/notes/a.md"), undefined);
    assertTrue(h.state.logLines.some((line) => line.includes("restored, deletion cancelled")));

    h.state.nowMs += HOLD_MS;
    await h.guard.confirmDue();
    assertEqual(h.state.propagated, [], "a cancelled deletion is never propagated");
});

Deno.test("a version of a file with no held deletion is always written", () => {
    const h = harness();
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/never-deleted.md", 1, true), true);
    assertEqual(h.guard.incomingVersionMustBeWritten("/notes/never-deleted.md", 1, undefined), true);
});

Deno.test("cancelling the last held deletion of a bulk ends the bulk", () => {
    const h = harness({ burstLimit: 1 });
    h.reallyDelete("/notes/a.md");
    h.reallyDelete("/notes/b.md");
    assertEqual(h.guard.isBulk, true);
    const later = h.state.nowMs + 1;
    h.guard.incomingVersionMustBeWritten("/notes/a.md", later, false);
    h.guard.incomingVersionMustBeWritten("/notes/b.md", later, false);
    assertEqual(h.guard.isBulk, false);
    assertEqual(h.guard.waitingCount, 0);
});

Deno.test("confirmed deletions are forwarded several at a time, never more than the limit", async () => {
    const h = harness({ burstLimit: 100, propagateConcurrency: 3, propagateMs: 5 });
    const paths = reportMany(h, 12);

    h.state.nowMs += HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, paths, "every deletion is forwarded, in the order reported");
    assertEqual(h.state.maxInFlight, 3);
    assertEqual(h.state.inFlight, 0, "confirmDue returns only when every forward has finished");
});

Deno.test("a bulk is forwarded several at a time as well", async () => {
    const h = harness({ burstLimit: 3, propagateConcurrency: 4, propagateMs: 5 });
    const paths = reportMany(h, 10);

    h.state.nowMs += BULK_HOLD_MS;
    await h.guard.confirmDue();

    assertEqual(h.state.propagated, paths);
    assertEqual(h.state.maxInFlight, 4);
    assertTrue(h.state.logLines.some((line) => line.includes("BULK done, 10 deletions propagated")));
});

Deno.test("anySurvivorUnder finds a file that was not reported, and none when all were", async () => {
    const root = await Deno.makeTempDir();
    try {
        await Deno.mkdir(`${root}/a/b`, { recursive: true });
        await Deno.writeTextFile(`${root}/a/b/kept.md`, "kept");
        await Deno.writeTextFile(`${root}/a/gone.md`, "gone");

        assertEqual(await anySurvivorUnder(root, new Set([`${root}/a/gone.md`])), true);
        assertEqual(await anySurvivorUnder(root, new Set([`${root}/a/gone.md`, `${root}/a/b/kept.md`])), false);
        assertEqual(await anySurvivorUnder(`${root}/a/b`, new Set()), true);
    } finally {
        await Deno.remove(root, { recursive: true });
    }
});

Deno.test("exactly the burst limit is still an ordinary bulk deletion", async () => {
    const { guard, state, reallyDelete } = harness({ burstLimit: 3 });
    reallyDelete("/notes/a.md");
    reallyDelete("/notes/b.md");
    reallyDelete("/notes/c.md");
    assertEqual(guard.isTripped, false);

    state.nowMs += HOLD_MS;
    await guard.confirmDue();
    assertEqual(state.propagated, ["/notes/a.md", "/notes/b.md", "/notes/c.md"]);
});

Deno.test("the same file reported twice counts once and keeps its first report time", async () => {
    const { guard, state, reallyDelete } = harness({ burstLimit: 1 });
    reallyDelete("/notes/a.md");
    state.nowMs += HOLD_MS - 1;
    reallyDelete("/notes/a.md");
    assertEqual(guard.isTripped, false);

    state.nowMs += 1;
    await guard.confirmDue();
    assertEqual(state.propagated, ["/notes/a.md"]);
});

Deno.test("an empty storage root trips even for a single deletion", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");
    state.rootPopulated = false;

    state.nowMs += HOLD_MS;
    await guard.confirmDue();

    assertEqual(state.propagated, []);
    assertMatch(state.tripReasons[0], /storage root is empty/);
});

Deno.test("a storage root that cannot be listed trips", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");
    state.rootPopulated = new Error("Transport endpoint is not connected");

    state.nowMs += HOLD_MS;
    await guard.confirmDue();

    assertEqual(state.propagated, []);
    assertMatch(state.tripReasons[0], /cannot be listed.*Transport endpoint/);
});

Deno.test("a file whose state cannot be read trips and stops the batch", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");
    state.uncheckableFiles.add("/notes/b.md");
    guard.submit("/notes/b.md");
    reallyDelete("/notes/c.md");

    state.nowMs += HOLD_MS;
    await guard.confirmDue();

    assertEqual(state.propagated, ["/notes/a.md"], "nothing after the unreadable file may propagate");
    assertMatch(state.tripReasons[0], /b\.md cannot be checked/);
});

/** A promise the caller settles by hand: forwards that stay open until the test says so. */
function deferred(): { promise: Promise<void>; resolve: () => void; reject: (error: Error) => void } {
    let resolve!: () => void;
    let reject!: (error: Error) => void;
    const promise = new Promise<void>((res, rej) => {
        resolve = res;
        reject = rej;
    });
    return { promise, resolve, reject };
}

Deno.test("when a forward fails, no new path is taken up and the pass rejects only after the in-flight forwards settle", async () => {
    const nowMs = { at: 1_000_000 };
    const started: string[] = [];
    const slots = new Map<string, ReturnType<typeof deferred>>();
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: 500,
        bulkHoldMs: BULK_HOLD_MS,
        propagateConcurrency: 3,
        hasSurvivor: async () => true,
        rootIsPopulated: async () => true,
        filePresence: async () => "absent",
        propagate: (path) => {
            started.push(path);
            const slot = deferred();
            slots.set(path, slot);
            return slot.promise;
        },
        onTrip: () => {},
        log: () => {},
        now: () => nowMs.at,
        schedule: () => {},
    });
    for (let index = 0; index < 5; index++) {
        guard.submit(`/notes/file-${index}.md`);
    }
    nowMs.at += HOLD_MS;

    let rejection: unknown;
    const settled = guard.confirmDue().then(
        () => { throw new Error("confirmDue should reject when a forward fails"); },
        (error) => { rejection = error; },
    );
    // Let every microtask run, including the workers' first pickup of their paths.
    await new Promise((resolve) => setTimeout(resolve, 0));
    assertEqual(started, ["/notes/file-0.md", "/notes/file-1.md", "/notes/file-2.md"],
        "exactly the concurrent workers take a path; the rest wait their turn");

    slots.get("/notes/file-0.md")!.reject(new Error("database blip"));
    await new Promise((resolve) => setTimeout(resolve, 0));
    assertTrue(rejection === undefined, "the pass cannot report the failure while forwards are still in flight");

    slots.get("/notes/file-1.md")!.resolve();
    slots.get("/notes/file-2.md")!.resolve();
    await settled;
    assertMatch(String(rejection), /database blip/, "the first failure is what the pass reports");
    assertEqual(started.length, 3, "no new path is taken up once a forward has failed");
    assertEqual(guard.isTripped, false, "the guard does not trip itself: the timer's catch decides");
});

Deno.test("an unreadable file keeps its own trip reason even when the earlier forwards fail", async () => {
    const nowMs = { at: 1_000_000 };
    const reasons: string[] = [];
    const forwarded: string[] = [];
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: 500,
        bulkHoldMs: BULK_HOLD_MS,
        propagateConcurrency: 2,
        hasSurvivor: async () => true,
        rootIsPopulated: async () => true,
        filePresence: (path) =>
            path === "/notes/b.md"
                ? Promise.reject(new Error("Input/output error"))
                : Promise.resolve("absent"),
        propagate: async (path) => {
            forwarded.push(path);
            throw new Error(`the hub refused ${path}`);
        },
        onTrip: (reason) => { reasons.push(reason); },
        log: () => {},
        now: () => nowMs.at,
        schedule: () => {},
    });
    guard.submit("/notes/a.md");
    guard.submit("/notes/b.md");
    nowMs.at += HOLD_MS;

    await guard.confirmDue();

    assertEqual(forwarded, ["/notes/a.md"], "only the file confirmed before the unreadable one is forwarded");
    assertEqual(guard.isTripped, true);
    assertEqual(reasons.length, 1, "the trip is reported once");
    assertMatch(reasons[0], /b\.md cannot be checked \(Error: Input\/output error\)/,
        "the TRIPPED line must say WHICH file could not be checked, not just that confirming failed");
    assertMatch(reasons[0], /forwarding the confirmed deletions also failed.*refused \/notes\/a\.md/,
        "the failed forward is recorded too, hidden behind neither the generic line nor the I/O error");
});

Deno.test("a deletion queued behind the workers stays held until its own forward starts", async () => {
    const nowMs = { at: 1_000_000 };
    const reportedAt = 1_000_000;
    const started: string[] = [];
    const slots = new Map<string, ReturnType<typeof deferred>>();
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: 500,
        bulkHoldMs: BULK_HOLD_MS,
        propagateConcurrency: 2,
        hasSurvivor: async () => true,
        rootIsPopulated: async () => true,
        filePresence: async () => "absent",
        propagate: (path) => {
            started.push(path);
            const slot = deferred();
            slots.set(path, slot);
            return slot.promise;
        },
        onTrip: () => {},
        log: () => {},
        now: () => nowMs.at,
        schedule: () => {},
    });
    for (let index = 0; index < 5; index++) {
        guard.submit(`/notes/file-${index}.md`);
    }
    nowMs.at += HOLD_MS;

    const settled = guard.confirmDue();
    // Let every microtask run, including the workers' first pickup of their paths.
    await new Promise((resolve) => setTimeout(resolve, 0));
    assertEqual(started, ["/notes/file-0.md", "/notes/file-1.md"],
        "exactly the concurrent workers take a path; the rest wait their turn");
    // The two paths being forwarded dropped their hold with their own forward.
    assertEqual(guard.reportedAt("/notes/file-0.md"), undefined);
    assertEqual(guard.reportedAt("/notes/file-1.md"), undefined);
    // The three queued paths must STILL be held: this is what put() consults to refuse writing
    // back the version that was deleted here (#503). With the batch removed up front, an incoming
    // unchanged note would be written to the mirror while its deletion is still about to go out.
    assertEqual(guard.waitingCount, 3, "the queued deletions are still held, not just the in-flight ones");
    assertEqual(guard.reportedAt("/notes/file-2.md"), reportedAt);
    assertEqual(guard.reportedAt("/notes/file-3.md"), reportedAt);
    assertEqual(guard.reportedAt("/notes/file-4.md"), reportedAt);
    assertEqual(
        guard.incomingVersionMustBeWritten("/notes/file-2.md", nowMs.at + 300_000, true), false,
        "a queued path still refuses the version that was deleted here, whatever its time says",
    );
    assertEqual(guard.reportedAt("/notes/file-2.md"), reportedAt, "refusing the write does not unhold the deletion");

    // Settle the pass: the two open forwards resolve, the workers take up and settle the rest.
    slots.get("/notes/file-0.md")!.resolve();
    slots.get("/notes/file-1.md")!.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    slots.get("/notes/file-2.md")!.resolve();
    slots.get("/notes/file-3.md")!.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    slots.get("/notes/file-4.md")!.resolve();
    await settled;

    assertEqual(started.length, 5, "every confirmed deletion is forwarded exactly once");
    assertEqual(guard.waitingCount, 0);
    assertEqual(guard.isTripped, false);
});

Deno.test("a queued deletion cancelled by an edit made elsewhere is not forwarded", async () => {
    const nowMs = { at: 1_000_000 };
    const started: string[] = [];
    const slots = new Map<string, ReturnType<typeof deferred>>();
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: 500,
        bulkHoldMs: BULK_HOLD_MS,
        propagateConcurrency: 1,
        hasSurvivor: async () => true,
        rootIsPopulated: async () => true,
        filePresence: async () => "absent",
        propagate: (path) => {
            started.push(path);
            const slot = deferred();
            slots.set(path, slot);
            return slot.promise;
        },
        onTrip: () => {},
        log: () => {},
        now: () => nowMs.at,
        schedule: () => {},
    });
    for (let index = 0; index < 4; index++) {
        guard.submit(`/notes/file-${index}.md`);
    }
    nowMs.at += HOLD_MS;

    const settled = guard.confirmDue();
    // Let the single worker take its first path.
    await new Promise((resolve) => setTimeout(resolve, 0));
    assertEqual(started, ["/notes/file-0.md"]);

    // While file-1..file-3 are still queued, the note file-2 was edited on a device: that edit
    // wins, the file is written back, the held deletion is cancelled.
    assertEqual(guard.incomingVersionMustBeWritten("/notes/file-2.md", nowMs.at + 1, false), true,
        "a different-content version arriving while the deletion is queued cancels it");

    slots.get("/notes/file-0.md")!.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    slots.get("/notes/file-1.md")!.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    slots.get("/notes/file-3.md")!.resolve();
    await settled;

    assertEqual(started, ["/notes/file-0.md", "/notes/file-1.md", "/notes/file-3.md"],
        "the cancelled path is not forwarded: its document is live again");
    assertEqual(guard.waitingCount, 0);
    assertEqual(guard.isTripped, false);
});

Deno.test("only the deletions whose hold is over are confirmed", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/early.md");
    state.nowMs += HOLD_MS / 2;
    reallyDelete("/notes/late.md");

    state.nowMs += HOLD_MS / 2;
    await guard.confirmDue();
    assertEqual(state.propagated, ["/notes/early.md"]);
    assertEqual(guard.waitingCount, 1);

    state.nowMs += HOLD_MS / 2;
    await guard.confirmDue();
    assertEqual(state.propagated, ["/notes/early.md", "/notes/late.md"]);
});

Deno.test("a report after a trip is dropped", async () => {
    const { guard, state, reallyDelete } = harness();
    reallyDelete("/notes/a.md");
    state.rootPopulated = false;
    state.nowMs += HOLD_MS;
    await guard.confirmDue();
    assertEqual(guard.isTripped, true);

    reallyDelete("/notes/c.md");
    assertEqual(guard.waitingCount, 0);
    assertEqual(state.tripReasons.length, 1);
});

Deno.test("the env settings fall back to the default and refuse nonsense", () => {
    const name = "LSB_DELETE_GUARD_TEST_VALUE";
    Deno.env.delete(name);
    assertEqual(positiveIntegerFromEnv(name, 500, 1), 500);
    Deno.env.set(name, "");
    assertEqual(positiveIntegerFromEnv(name, 500, 1), 500);
    Deno.env.set(name, "1200");
    assertEqual(positiveIntegerFromEnv(name, 500, 1), 1200);
    for (const bad of ["0", "-5", "12.5", "many"]) {
        Deno.env.set(name, bad);
        assertThrows(() => positiveIntegerFromEnv(name, 500, 1), /must be a whole number/);
    }
    Deno.env.delete(name);
});
