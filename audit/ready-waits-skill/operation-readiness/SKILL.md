---
name: operation-readiness
description: Wait for operation completion and verified readiness.
version: 1.0.0
author: FroRaut
license: MIT
metadata:
  hermes:
    tags: [operations, readiness]
    related_skills: []
---

# Operation Readiness Skill

Use completion signals when waiting for processes, downloads, builds, or services. A timeout is a maximum wait window: return as soon as the operation completes instead of adding a fixed 15, 20, or 100 second pause.

## When to Use

Apply when a later action depends on an operation finishing or a service becoming usable. Preserve delays the user requested and sleeps that implement rate limits, backoff, pacing, scheduled timing, or behavior under test; do not automatically rewrite existing code.

## Prerequisites

Use the tools available in this session. `terminal` and `process_manage` provide tracked process handles. Within `execute_code`, retain the actual subprocess, future, or event handle instead of starting an untracked replacement.

## Procedure

- For a short command, call `terminal(command=..., timeout=30)` in the foreground; it returns immediately on exit. The timeout is not a delay.
- For a finite command that should run while you do other work, use `terminal(command=..., background=true, notify=true)`. Retain its returned `session_id`. Do independent work while it runs. When the result is needed, use `process_manage(action="wait", session_id=..., timeout=30)`; this wakes on completion. The 30 seconds are an example bounded response window, not an expected duration or repeated timer.
- If that wait reports `timeout` or `process_running`, the job is still pending. Follow its notification guidance: use completion delivery when available, or another bounded wait only when its result is needed. Avoid repeated `poll` calls or sleep-and-poll loops. On interruption, respond to the user and retain the handle; do not silently restart the operation.
- For a server that stays alive, use a documented ready notification such as `terminal(..., background=true, notify=["exact ready marker"])` when supported, then check the relevant health endpoint or intended action. Process creation and an open port alone do not establish application readiness. If no ready signal exists, use a bounded health probe with a deadline and a modest polling interval, and stop on success, process exit, interruption, or deadline.
- Inside `execute_code`, use the handle's existing blocking primitive with a bounded timeout: `proc.communicate(timeout=30)` when collecting subprocess output, `proc.wait(timeout=30)` when output is already drained, `future.result(timeout=30)`, or `event.wait(timeout=30)` followed by checking its boolean result. For asynchronous code, await the operation with an appropriate timeout. A future's completion can carry an exception; inspect the result. A timed-out or unset event is pending, not successful. Do not leave a raw child running after losing its handle; move work that must span tool calls to the tracked `terminal` background mechanism. The `hermes_tools.terminal` helper inside `execute_code` is foreground only; use the normal `terminal` tool for background execution.

## Verification

For a finite process, read its exit status and relevant result before claiming completion. Confirm the actual output or mutation the task requires. For downloads, require successful transfer completion and validate the intended artifact as appropriate (for example, parse it or check its expected size/checksum); a file merely existing or its size appearing stable does not prove completion. Empty stdout can be legitimate, but it does not substitute for the operation's completion/result evidence. A readiness timeout is a pending or failed readiness check; report that state and preserve ownership of any still-running work.
