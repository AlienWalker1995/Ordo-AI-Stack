// Preloaded into the LiveSync CLI's node process by `ordo notes-sync` (node --require).
//
// The CLI shuts down cleanly on SIGINT and SIGTERM: it finishes its writes and closes its database.
// On Windows a process cannot be sent either. `ordo notes-sync` sends CTRL_BREAK_EVENT, which node
// delivers as SIGBREAK, and this hands it to the CLI's SIGINT handler. The CLI itself is not changed.
process.on("SIGBREAK", () => process.emit("SIGINT", "SIGINT"));
