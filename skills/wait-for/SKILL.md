---
name: wait-for
description: Blocked on something external (PR review comments, an access grant, a deploy, a CI check, a file or table that will appear later, a reply in a tracker)? Do not end the turn with "I'll wait". Start a background poller with wait-for.sh, and the harness wakes you when the condition holds. Use whenever a task cannot proceed until an external event happens.
---

# Wait for an external event instead of ending the turn

An agent that writes "I'll check back once the reviewer replies" and stops leaves the task
stranded until the user returns. The harness can wait for you: a background command re-invokes
the agent when it exits. Use that.

## How

1. Write a check command that exits 0 only when you can proceed. A real probe, not `true`:
   `curl -sf` on the resource, an API call compared against a count you saved before starting,
   `test -f`, a SQL count, `gh pr view --json comments --jq 'length' | grep -qx 3`.
2. Start the poller. How depends on the harness:
   - **Claude Code**: Bash with `run_in_background: true`:

     ```bash
     ${CLAUDE_PLUGIN_ROOT}/bin/wait-for.sh start --id pr-123-comments --what "new review comments on PR 123" \
       --every 300 --for 2d -- '<check command>'
     ```

   - **OpenCode / pi**: call the `wait_for` tool with `action=start`, `id`, `what`, `check`, `every`, `for`.
   - **Codex**: run the helper directly. It schedules a background job and returns immediately:

     ```bash
     ${PLUGIN_ROOT}/bin/wait-for.sh start --id pr-123-comments --what "new review comments on PR 123" \
       --every 300 --for 2d -- '<check command>'
     ```

     On plugin installations, if `PLUGIN_ROOT` is unavailable, resolve the helper relative to
     this skill (`../../bin/wait-for.sh`). It sends the outcome to the original thread through
     `codex queue --resume`.

3. Verify `list` shows the wait, then continue work or end the turn, saying what you are waiting
   for: condition, interval, deadline.
4. On completion or timeout you are woken up. In Codex, read the recorded outcome with
   `${PLUGIN_ROOT}/bin/wait-for.sh result <id>`. Handle the result and acknowledge with the
   same helper's `ack <id>` (or `wait_for(action=ack)` on OpenCode/pi). On a timeout, tell the
   user and stop; never poll forever.

## Rules

- Intervals: remote APIs and trackers 300s or more, access or permission checks 600s or more,
  local files and deploy status 60s or more. The helper refuses anything under 15s.
- Every wait has a deadline. Default 24h; pick what the task really allows.
- No hand-rolled `for … sleep` loops and no blind long `sleep`: hooks deny them, and they leave
  no record and no deadline.
- One `start` per condition, distinct `--id`s. `wait-for.sh list` shows what is open.
- The Stop hook refuses to end a turn while a wait is finished but not acknowledged, or while a
  wait is open but its poller is dead. In Codex, registered jobs and queued results allow the turn
  to end, and a failed watch is reported once per stop.
- Long waits need the machine awake (`caffeinate` on macOS, `systemd-inhibit` on Linux).
