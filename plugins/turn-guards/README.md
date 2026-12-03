# turn-guards

`turn-guards` is a local Claude Code plugin for stock Linux Claude Code
2.1.332. It provides the `/turn-guards` command and three per-session guards for
repeated output, stalled responses, and premature completion. Claude Code can
load it from the marketplace or for one session with `--plugin-dir`. The
plugin preserves the native transcript.

## Load and status

For a persistent installation from GitHub, run the following command in a terminal.

```sh
claude plugin install turn-guards --marketplace joninco/claude-code-turn-guards
```

To load the plugin for one session from its own directory, run the following command. The plugin directory in the GitHub checkout is `plugins/turn-guards`.

```sh
claude --plugin-dir "$PWD"
```

From any other directory, pass the absolute checkout path.

```sh
claude --plugin-dir /absolute/path/to/claude-code-turn-guards/plugins/turn-guards
```

Quote paths that contain spaces. The operator command path works when the
checkout contains spaces. The host supplies `CLAUDE_PLUGIN_ROOT`. No global
install or host settings change is required.

For an interactive zero-model check, start the CLI with `--plugin-dir` and
enter this command.

```text
/turn-guards status
```

For a headless check, run this command.

```sh
claude -p "/turn-guards status" --plugin-dir /absolute/path/to/claude-code-turn-guards/plugins/turn-guards
```

Status makes no provider request in either mode. A first-use local status line
from this checkout looks like this.

```text
turn-guards: capability: state bridge answered; loop=on stall=on stop=on; pending=none; terminal=no; reason=none; engineAccess=unknown; loopHits=0 stallHits=0 continuations=0/110 compactions=0 host=0/8
```

The fields report the saved guard settings, pending action, terminal latch,
engine visibility for the current step, hit counts, continuation and
compaction budgets, and the host's consecutive Stop count and cap. `capability:
state bridge answered` means only that the command reached the plugin's private
state and could read it. It does not prove that a later engine request will be
visible, that a live cut can be armed, or that the Stop handler is healthy. A
live cut also needs the verified prompt and Stop registration and an admitted
streaming Messages send.

`engineAccess=unknown` means there is no main-step admission record yet. A main
step starts as unobserved. Only an admitted outgoing request for exactly that
session, prompt, and step changes it to `observed`. A main step whose request
was not visible reports the limited state.

```text
turn-guards: capability: state bridge answered; loop=on stall=on stop=on; pending=none; terminal=no; reason=none; engineAccess=unobserved; engine request projection unavailable on this step; loopHits=0 stallHits=0 continuations=0/110 compactions=0 host=0/8
```

Before any step, unknown visibility is not yet a restriction. After an actual
unobserved step, the operator sees that projection is unavailable for that
step. A restart can read the last step's record but cannot transfer it to a new
step. A fork does not inherit the parent's engine admission.

For operator checks after a halt or a stranded cut, read status once, restart
or toggle another guard, and read it again. A terminal cause persists through
those reads. A genuine new user prompt clears the terminal latch and starts a
fresh budget. In a fork, issue the desired `/turn-guards` control in the child.
The child setting overrides the inherited value and the parent is unchanged.

## Controls

Controls are per native session and persist in that session's plugin state.

```text
/turn-guards status
/turn-guards loop on|off
/turn-guards stall on|off
/turn-guards stop on|off
```

All three guards default to `on`. `off` cancels the named guard's pending
guidance for that turn, suppresses future detection and marking for that guard,
and leaves unrelated guards unchanged. Turning a guard back on does not
resurrect a canceled cue. A genuine user prompt starts a fresh per-turn budget
and clears the terminal latch. It does not change saved on/off settings. A
plugin-generated continuation does not start a fresh budget. Each guard can be
used independently. Disabling one guard does not disable the others.

A verified fork inherits the parent's guard settings and persistent marks only.
The child starts with its own budget, pending decisions, task freshness,
terminal latch, and engine visibility. A child toggle made before or after
lineage resolution overrides the inherited value for that child and leaves the
parent unchanged. A plain resume differs from a fork. An unverified cwd or
guessed last session is never used for inheritance. A new session has its own
state and ordinary first use starts with all three guards enabled.

## Support classification

- **Implemented:** the local command, hook registration, per-session state, and
  the loop, stall, and stop policies.
- **Qualified:** the release package on Linux stock Claude Code 2.1.332 against
  an isolated scripted Messages API, under the recorded default 300-second idle
  watchdog. See [qualification/coverage.json](qualification/coverage.json) for
  the exact release verdict and source fingerprint.
- **Research-only:** genuine severe-loop recall, provider cache-hit behavior,
  and live signature validation.
- **Unsupported:** between-turn compaction requested by this plugin from the
  stock print host. Native context-overflow recovery remains available.

Python 3 and Node must be on `PATH`. The measured toolchain used Python 3.12
and Node 22. Reproducing the measured managed-policy profile on Linux also needs
bubblewrap (`bwrap`) and mount namespace support. The released CLI, its
Stop-hook registration, and an isolated loopback Messages API are required for
the full checks. No cloud provider account is required.

## Guard behavior

A guard correction is sent as a readable native Stop `additionalContext`
message. The next request may also use an ephemeral projection of owned
history. The owned repeated or stalled visible block is trimmed, the guidance
is added, and later sends omit the guidance. The projection is not written back
to the transcript. Native Stop corrections and notices do not alter the natural
answer. A reserved loop cut is the intentional exception because it ends the
stream after the already delivered prefix.

### Loop guard

The loop guard watches the single visible-text channel of a main step. The
enabled structural signatures are `verbatim`, `low-diversity`,
`replacement-glyph`, and `whitespace-repeat`. The detector retains up to
32,768 UTF-16 code units in its main suffix. Arrays, side state, and staging use
additional memory. For `verbatim`, the unit length is 2 through 60 UTF-16 code
units and a hit requires at least four copies covering at least 180 characters.
Low-diversity uses a 250-character window with a 4096-character lookback. Other
structural families use their own bounded gates.

Lexical signatures (`near-duplicate`, `low-novelty`, `short-intent`,
`micro-frame`, and `intent-thrash`) and `tool-input` are observe-only in the
installed stream adapter. They do not arm a cut. A cut cannot be armed after
thinking or a delivered tool has been observed. Tool inputs are observed
separately and never receive a synthetic result or a duplicate effect.

A cut is decided from the chunks observed at the hit. Before the hit, the
adapter must still have the expected initial visible-text framing. An observed
thinking block, tool, extra text block, opaque engine event, transport change,
abort, or disabled guard makes the step ineligible. Once a hit is reserved, the
adapter closes the upstream without reading the remaining chunks. Later
thinking, tool, or opaque blocks are never observed and cannot retroactively
cancel that cut. The native transcript contains only the content received
before the close. The unobserved remaining output is not supplied to the next
request. No synthetic tool result is created for text that looked like a tool.

An explicit prompt to repeat a phrase exactly a stated number of times, or to
reproduce text verbatim within a short instruction span, is treated as
intentional repetition and suppresses loop cuts for that step.

The reference second-strike ramp repair operates on reasoning blocks and is
conditioned on a second loop strike with the same normalized signature. On the
stock Messages route, thinking, redacted, and opaque history has no verified
editable unsigned reasoning representation. The plugin preserves those blocks
and abstains. A visible-text trim is limited to its verified original block.
Cross-block reasoning repair and live signature/cache qualification are
unmeasured.

The stream adapter has a separate default synthetic-result limit of 262,144
UTF-16 code units (256 Ki). A hit beyond that limit, or an ambiguous hit, leaves
the native response intact.

### Stall guard

The stall guard classifies a completed `end_turn` response for six shapes.

| Signature | Observed shape | Follow-up |
| --- | --- | --- |
| `silent` | No visible text. | Neutral follow-up. |
| `colon` | Final non-whitespace character is `:`, `;`, `,`, or `-`. | Neutral follow-up. Trim at the punctuation. |
| `intent` | An intent lead with an action verb but no delivered action. | Neutral follow-up with no trim. |
| `eaten-call` | A complete tool/function call is written as visible text and no tool ran. | Use the specific no-tool correction. |
| `stray-closer` | A trailing chain of closing tool/function/invoke tags. | Neutral follow-up. Trim at the first closer. |
| `marker-echo` | A standalone host or guard marker tag on its own line. | Neutral follow-up. Trim at the marker. |

The neutral follow-up covers `silent`, `colon`, `intent`, `stray-closer`, and
`marker-echo`. `eaten-call` uses the specific no-tool correction. A real
question or explicit request for user input is treated as a wait. Summaries,
structured responses, aborts, provider errors, synthetic results, and ambiguous
hits after a neutral correction are ineligible. A definite stranded-markup
condition can still act.

The original response and its Stop-hook rows remain in the native transcript.
If a complete native tool was delivered, its result and side effect remain
native. If a malformed or incomplete tool was delivered, the plugin does not
execute it or replace it with prose.

### Stop guard

The stop guard is a completion gate over the session's verified native task
list. It does not create tasks or infer them from prose. A list is eligible only
when it is verified, belongs to the same session and active prompt, tools are
available, and the list is not shared. Foreign-session, foreign-owner, and
list-level agent mismatches abstain. An absent per-item `owner`, `assignee`, or
`agentId` field is accepted. A plain session-local task may therefore have no
per-item assignee. A present field must match the context. Native task
snapshots reconcile the verified task list. A changed task read updates the
subject and status in that list. A read does not create a mutation or user
intent and does not refresh the current prompt. A confirmed native task
mutation records freshness for the current prompt. The selector accepts an
affirmative continuation separately.

The measured stock behavior is direct. After a changed task read, an unrelated
new prompt makes one request and carries no Stop correction. An explicit
`Please continue the task list.` makes two requests and one Stop instruction
naming the updated task.

The native TaskList presents numeric task IDs in ascending order. The selector
uses that native order among equally ranked actionable tasks. Selection first
puts `in_progress` items ahead of other active items, then preserves native list
order. A task with an unfinished blocker is skipped even when it has a lower
ID. A wait, question, approval request, negation, or slash command abstains. An
explicit resume re-arms verified stale work.

The Stop correction names the selected verified actionable subject exactly
once. An ordinary continuation is paid from the ordinary budget and states the
following instruction.

```text
A verified authoritative task remains open: <selected task>. Continue that task before finishing.
```

The installed selection measurement made seven physical sends and five
successful native tool calls. It selected the `in_progress` task, put one cue on
the wire, and did not name the lower-priority task. The dependency measurement
skipped the lower-ID blocked task and named the unblocked task. The measured
native TaskList order for eleven tasks was IDs 1 through 11.

When the guard acts, the next request receives that instruction once and later
sends omit the cue. The native task files and transcript are not changed by the
plugin. A verified completion adds ordinary continuation budget only while
another actionable item remains. A closeout asks the model to finish every
remaining open item or explicitly block it. Both closeout requests direct
resolution rather than new work.

## Budgets and escalation

The effective native Stop-continuation limit is
`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` when set. The measured default is **8**. The
plugin never raises the host limit. The configured reference ceiling is **110**
model-facing continuations, including at most **2 closeouts**. Both the native
limit and the 110 ceiling reserve space for closeouts. Persistent mark and
receipt quotas are bounded, so very old cue history cannot be replayed.

A turn starts with 10 ordinary continuations. A verified completion of an open
task adds 10 ordinary continuations, for at most 10 such grants. The absolute
110 ceiling, native host limit, closeout reservation, and strike counters are
not reset by a tool call or completion grant. A native tool call does reset the
host's consecutive Stop counter. The plugin's ordinary, absolute, and strike
counters remain independent.

Loop and stall have independent strike counters. They share compaction,
closeout, and the same effective host and 110 ceilings. At strikes 3 and 6, an
interactive step requests one native compaction if compaction is supported and
fewer than two compactions have occurred. After a successful compaction the
same logical budget continues. If safe compaction is unsupported, unavailable,
or exhausted, the guard halts directly. A compaction canceled by interruption
also ends with no plugin continuation. Strike 9 terminates the bounded recovery
ladder. The stop guard uses the host, absolute, and closeout limits
independently of the loop and stall strike ladder.

The effective limit is the earlier of the native cap and 110. In the measured
nine-strike run, a cap of 64 ended at strike 9 with `strike-limit:loop`. The
stock default cap of 8 ended the same 13 requests through `host-cap:stop`. A
terminal halt records a redacted cause such as `compaction-unavailable:stall`,
`host-cap:stop`, or `strike-limit:loop`, keeps the native requests and tool
effects, and does not synthesize a nonzero CLI exit. A status read acknowledges
a pending notice but does not erase the terminal reason or reopen the budget. A
genuine user prompt reopens a fresh budget and clears the terminal latch.

## State and lifecycle

The bridge stores state in a plugin-private SQLite database beside, but
separate from the native transcript.

```text
$CLAUDE_CONFIG_DIR/projects/<project-directory>/.turn-guards-<session-uuid>/state.sqlite3
```

When `CLAUDE_CONFIG_DIR` is unset, the root is `~/.claude`. The configuration
root must be absolute when set. The state directory is mode `0700`. The
database and its SQLite sidecars are mode `0600`. The containing project
directory must be writable. The bridge validates the native transcript path,
rejects symlinks and unsafe project paths, opens the transcript read-only, and
never writes native assistant rows or tasks. The release retains no
capability.json sidecar. Durable per-session state is in the SQLite database.

The state directory and settings survive a process restart. Resume the same
session with the plugin loaded and use `/turn-guards status` to read the saved
state with zero model requests. For a one-session load, omit `--plugin-dir`
the next time you start Claude Code. For a persistent installation, run
`claude plugin uninstall turn-guards@joninco-turn-guards` in a terminal. Unloading the plugin preserves the
state directory or alter the transcript. Reattaching the same session can read
the retained state. A new session has its own state.

Removing the Stop handler before a step makes the plugin abstain from a new
unrecoverable cut. After an already acknowledged cut, the hit counter and
reservation are written before the stream closes. If the handler then
disappears, no continuation is sent and the private state retains an
outstanding reservation. A zero-model status read, both while the handler is
missing and after it is restored, shows this line.

```text
turn-guards: capability: state bridge answered; loop=on stall=on stop=on; pending=loop; cut=unconsumed; recovery=incomplete; terminal=no; reason=none; engineAccess=observed; loopHits=1 stallHits=0 continuations=0/110 compactions=0 host=0/8
```

That is an incomplete cut. A terminal `recovery-handler-missing:<guard>` latch
is different and records a specific terminal cause. Restoring the handler does
not retry the stranded reservation. A later genuine user prompt starts fresh
work.

## Modes and host restrictions

An ordinary local install has the classic hooks, module registration, and the
per-step engine request path. When the exact main send is admitted, the guards
can reserve a cut, project owned history on the next request, or return a native
Stop correction.

A restricted managed install can expose the classic hooks and `turn.step`
while withholding the mod's `http.fetch` events. In that measured condition the
plugin cannot prove an engine request, so it abstains from request-dependent
cuts and projection. The native stream, native task tools, and CLI result remain
intact. The same abstention applies when a request is ambiguous, a retry is
foreign, a structured envelope is unknown, or another actor overlaps the main
step.

The adapter reserves a cut only after the exact per-step durable admission
succeeds. A refused admission leaves the native stream untouched, so the full
response stays in the native transcript. An isolated loopback probe stored 4
copies of a 60-copy repeated response with one guidance message on the healthy
path. On the refused path it stored all 60 copies with no guidance.

Interactive mode supports native Stop corrections and the measured
`$.session.compact` handoff at strikes 3 and 6. An Escape during a summary
cancels the compaction and produces zero continuation prompts. Print mode
supports native Stop corrections. The stock print host rejects between-turn
compaction requested by this plugin at strikes 3 and 6, so the guard halts
directly.

Native context-overflow recovery remains available in print mode. On a local
provider's genuine HTTP 400 "prompt is too long" condition, unmodified Claude
Code and all three independent session-disabled profiles made the same four
sends `[400,200,200,200]`, recorded one native compact boundary, finished
normally, spent zero guard continuations, and carried no Stop guidance. This
measured host capability does not establish that every print-mode compaction
request succeeds.

A silent streaming request can be closed by the stock client's 300-second idle
watchdog and retried as a nonstreaming JSON request. An EOF before the finish can
produce a native retry. The plugin treats only a verified retry of the same
active step as the same logical send. It does not arm a second cut for the retry
or project onto a foreign request. A late or ambiguous loop hit remains a native
response.

The measured clock, cue, path, and state quota limits remain. The plugin uses
the host's 300-second idle clock. A cue applies only to its verified owned
request and native row. A checkout path with spaces works. The state root must
be writable and absolute when configured. The stored mark and receipt quota is
finite.

## Notices and transcript

The cut and terminal paths write a bounded diagnostic with `$.ui.log`. The cut
text appears as follows.

```text
turn-guards verbatim: reserved a guarded cut; action=steer; loop=1 stall=0 continuations=0/110 closeouts=0 compactions=0 host=0/8
```

A terminal notice uses the form `turn-guards: terminal action=<kind>;
reason=<specific cause>; <budget fields>`. The measured nine-strike run named
the specific `strike-limit:loop` cause and `compactions=2`. The same state
recorded loop strike 9 and the same budget fields. A terminal-status measurement
of a three-strike stall whose compaction was unavailable captured this local
status view.

```text
turn-guards: capability: state bridge answered; loop=on stall=on stop=on; pending=none; terminal=yes; reason=compaction-unavailable:stall; engineAccess=observed; loopHits=0 stallHits=3 continuations=2/110 compactions=0 host=2/8
```

A later status and a toggle keep the cause and counters. A genuine user prompt
returns `terminal=no` and fresh counters. Measured client behavior is below.

- Interactive UI renders the notice and saves a separate native `system` row.
- Headless `--verbose --output-format stream-json` emits a `system`/`ui_log`
  event on stdout.
- Plain headless `--output-format json` returns only the natural result and
  does not display the notice.

The notice is never sent to the provider. It does not change the natural
assistant answer and does not synthesize a nonzero CLI exit. The terminal
reason and counters are retained for status across restart. The missing-handler
case in State and lifecycle shows the incomplete-reservation exception.

An active intervention is recognizable by the `turn-guards` notice, the native
Stop message carrying the guidance, and a changed next request. End it by
letting the corrected step finish, by `/turn-guards <guard> off` for that
session, or by interrupting the turn. A terminal halt ends that logical budget.
To resume, submit a genuine user prompt in the same session. A normal restart or
resume of the same session does not reset a terminal halt by itself.

## Qualification

The release record is
[qualification/coverage.json](qualification/coverage.json). It is authoritative
for the final verdict and source fingerprint. The release result is
`qualification_result=qualified` for the measured package on Linux stock Claude
Code 2.1.332 against an isolated loopback Messages API, after all 10 obligations,
independent controls, and the default 300-second watchdog. The qualification
set contains 83 stock-host and component measurements.

Detector replay uses hand-labelled synthetic events from
[qa/fixtures/replay-manifest.json](qa/fixtures/replay-manifest.json). It does not
use live provider traffic. The measured detector counts are 9 synthetic replay
cases (3 positive, 6 negative, 3 detected, 0 false fires) and 52 captured clean
control cases (0 positive, 52 negative, 0 false fires). Searches covered 11,203
SSE blocks, 39,962 native blocks, and 486 task-agent transcripts. No confirmed
severe positive was found. The counts do not claim a numerical failure rate on
unseen inputs.

Genuine severe-loop recall remains research-only. Provider cache-hit behavior
remains research-only. Live signature validation remains research-only.
Synthetic signature checks cannot establish that a real provider will accept
preserved signed or redacted history. No live signed-provider positive and
rejection pair is recorded. Opaque and signed blocks remain preserve-and-abstain
cases.

The local hook registration has measured stock-CLI coverage for a live active
cut, one-time guidance across resume and fork, real native tool effects, all 13
installed stream cases, restricted engine visibility, a stranded cut with a
zero-model status read, and zero-request status with a durable terminal cause.
Those measurements are bounded by the recorded host, provider, detector, and
watchdog conditions.

Run these seven repeatable verifier commands from the plugin directory, `plugins/turn-guards` in the GitHub repository.

```sh
claude plugin validate .
python3 -B -m unittest qa.test_oracle
node --test qa/replay.test.mjs
node qa/replay.mjs --manifest qa/fixtures/replay-manifest.json
python3 -B qa/verify.py controls
python3 -B qa/verify.py all
python3 -B qa/check_coverage.py qualification/coverage.json
```

The verifier drives direct tests and the stock CLI against an isolated loopback
Messages provider. `qa/verify.py controls` is the deterministic control group.
`qa/verify.py all` includes the installed CLI paths. The replay command applies
the same labelled manifest used by the synthetic replay tests. No command
requires cloud-provider access or publishing the plugin.
