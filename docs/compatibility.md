---
title: Durable compatibility wrappers
version: 0.1.0
last_updated: 2026-12-15
---

# Durable compatibility wrappers

Better Colab retains familiar flat commands without maintaining a second
agent execution contract. The executable selects the implementation boundary:

| Workflow | `better-colab` | Optional `colab` |
|---|---|---|
| `new`, `sessions`, `status`, `stop` | Typed SQLite session API | Upstream JSON/session backend |
| `exec`, piped `repl` | Durable controller execution | Direct `ColabRuntime` |
| `run` | Typed ensure → execution → stop | Direct allocate → runtime → unassign |
| `install` | Durable controller execution | Direct runtime/Contents API |
| TTY REPL, console, VM auth, Drive | Exclusive compatibility lease where retained | Exclusive compatibility lease |
| Drive | Not installed or documented | Retained |

## Google Colab CLI compatibility

The upstream baseline is `c8e05b6`. The compatibility command supports
`--public-api` for session listing. Allocation still uses the assignment
endpoint. Only CPU, T4 and A100 requests can include `shape=hm`.
`COLAB_CLI_ASSIGN_RETRIES` defaults to zero. Enabling retries allows a
lookup with the original notebook ID before retrying a timed-out POST or
a 502, 503 or 504 response. HTTP 412 stops the attempt.

`BETTER_COLAB_KEYRING=1` selects a separate Better Colab keyring for the
default OAuth account. Existing files are neither migrated nor deleted.
Named profiles keep their private files. Update checks require an explicit
`update` command. Notices require a configured `notices_url`.

## Durable wrappers

`execution start` itself never allocates. Flat `new` is an explicit adapter to
`session ensure`; source execution requires an existing session. Attached
flat commands wait indefinitely at the controller boundary, render all bounded
cursor pages, and return nonzero for proven terminal user-code failures.

Notebook `exec` reads through `nbformat`. It executes code cells as durable
children and never mutates the input by default. `--write-output` creates and
targets an explicit `*_output.ipynb` copy. Missing IDs are not silently added
to the source notebook.

Session leases prevent the controller and retained direct transports from
owning the same kernel simultaneously. Before a retained interactive command
runs, its legacy session endpoint is resolved by a private controller RPC in the
same profile. Foreground compatibility bridges never open durable SQLite. A matching controller-owned endpoint is leased under its durable
name; a legacy-only endpoint proceeds without a controller lease because there
is no controller owner to release. This endpoint comparison also prevents a
stale same-name record for a different runtime from blocking the command.
Acquisition fails while durable work is active. Release reconnects and
nonce-probes unless the operation is session stop, which releases without
reconnecting after unassignment.

The retained compatibility surface treats local session JSON, OAuth tokens,
logs, and history as private data. Managed directories/files use `0700`/`0600`,
state writes are atomic under stable locks, malformed nonblank state fails
without reset, HTTP diagnostics exclude credential-bearing payloads, and
interactive auth/Drive replies are recorded only as redacted metadata.
