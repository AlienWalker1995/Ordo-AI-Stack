// Tests for the storage peer's delete guard. Run by the image build (`deno test`), so an image
// whose guard does not hold cannot be built.
import { DeleteGuard, type FilePresence, positiveIntegerFromEnv } from "./delete-guard.ts";

const HOLD_MS = 30_000;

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

function assertMatch(text: string, pattern: RegExp): void {
    if (!pattern.test(text)) {
        throw new Error(`expected "${text}" to match ${pattern}`);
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
function harness(overrides: { burstLimit?: number } = {}) {
    const state = {
        nowMs: 1_000_000,
        rootPopulated: true as boolean | Error,
        absentFiles: new Set<string>(),
        uncheckableFiles: new Set<string>(),
        propagated: [] as string[],
        tripReasons: [] as string[],
        logLines: [] as string[],
        scheduledDelays: [] as number[],
    };
    const guard = new DeleteGuard({
        holdMs: HOLD_MS,
        burstLimit: overrides.burstLimit ?? 500,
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
        propagate: (path) => {
            state.propagated.push(path);
            return Promise.resolve();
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

Deno.test("a vanished mount (every file reported at once) trips and propagates nothing", async () => {
    const { guard, state, reallyDelete } = harness({ burstLimit: 500 });
    for (let index = 0; index < 5434; index++) {
        reallyDelete(`/notes/file-${index}.md`);
    }

    assertEqual(guard.isTripped, true);
    assertEqual(state.tripReasons.length, 1, "the trip is reported once, not once per file");
    assertMatch(state.tripReasons[0], /501 files disappeared/);

    state.nowMs += HOLD_MS * 10;
    await guard.confirmDue();
    assertEqual(state.propagated, [], "a tripped guard never propagates");
    assertEqual(guard.waitingCount, 0);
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

Deno.test("a report after a trip is dropped", () => {
    const { guard, state, reallyDelete } = harness({ burstLimit: 1 });
    reallyDelete("/notes/a.md");
    reallyDelete("/notes/b.md");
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
