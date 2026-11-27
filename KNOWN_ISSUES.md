# Known issues

Observed during the default-profile live rollout on 2026-11-27. These are not fixed yet.

## Interactive CLI slash command rejects local surface

**Reproduce:** In an interactive `hermes --cli` session, run `/imark-review /absolute/path/to/file.md --app --wait`. The command returned `interactive_surface_required`: it reported the current surface as `local`, while the plugin accepts `cli`, `tui`, or `desktop`.

**Workaround:** Ask the interactive Hermes agent to call `imark_review` on the file with `target="app"` and `wait=true`. A live test opened Imark.app, waited, and returned the approval.

**Investigation:** Compare the slash-command and tool-handler session contexts. Do not simply allow every `local` context: retain fail-closed behavior for cron, subagents, single-query and other unattended sessions. Add regression coverage for interactive CLI slash commands and unattended contexts before changing the guard.

## Review delivery requires a visible originating composer

**Reproduce:** Request an asynchronous Desktop review in conversation A, switch to conversation B so A's composer is not visible, then approve in the Imark pane. The decision was not delivered to B. The UI said the target chat had no visible composer and instructed the reviewer to open A and click Retry.

**Workaround:** Return to the originating conversation and click Retry. In the live test, the approval arrived in A and the pending request and decision files were cleared.

**Limitation:** Delivery is fail-closed rather than automatic while the originating composer is not visible. Investigate whether a supported Hermes API can safely deliver to an inactive session; do not deliver to the wrong conversation or silently discard the decision. Retain or improve explicit retry and duplicate-delivery safeguards if automatic delivery is not available.
