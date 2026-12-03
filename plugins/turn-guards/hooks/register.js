import { createLoopDetector } from '../src/loop.js';
import { guardStream } from '../src/stream.js';
import { matchesRequest, prefixAnchor, projectRequest } from '../src/request.js';

const USAGE =
  'Usage: /turn-guards status | /turn-guards loop on|off | ' +
  '/turn-guards stall on|off | /turn-guards stop on|off';

const STATUS_INACTIVE =
  'inactive: /turn-guards status cannot reach the guard state bridge, policy, ' +
  'or adapters; native hook events pass through.';

const GUARDS = Object.freeze(['loop', 'stall', 'stop']);
const DEFAULT_ENGINE_ORIGIN = 'https://api.anthropic.com';
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/*
 * Process-local routing state. It carries only identities, counters, and
 * bounded control records. The bridge owns durable session state and history.
 */
const activeSteps = new Map();
const stepByTurn = new Map();
const cutRecords = new Map();
let interactive = false;
let interrupted = false;
let commandRegistered = false;
let latestState = null;
let promptHint = null;
let summaryContext = null;
let compacting = null;
let interruptionEpoch = 0;
let eventSeq = 0;
let engineCapable = false;
let lastMainModel = null;
let hookContextFlush = null;
let hookContextBinding = null;

function decodeControls(args) {
  const words = String(args ?? '').trim().split(/\s+/).filter(Boolean);
  if (words.length === 1 && words[0] === 'status') return { kind: 'status' };
  if (
    words.length === 2 &&
    GUARDS.includes(words[0]) &&
    ['on', 'off'].includes(words[1])
  ) {
    return { kind: 'toggle', guard: words[0], enabled: words[1] === 'on' };
  }
  return null;
}

function inactiveToggle(controls) {
  const action = controls.enabled ? 'enabled' : 'disabled';
  return (
    `unavailable: the ${controls.guard} guard was not ${action} because the ` +
    'guard state bridge, policy, and adapters are unreachable. ' +
    'No guard setting changed.'
  );
}

function inactiveResult(controls) {
  return {
    text: controls.kind === 'status' ? STATUS_INACTIVE : inactiveToggle(controls),
    exitCode: controls.kind === 'status' ? 0 : 1,
    isTextDisplayOnly: true
  };
}

function absolutePath(value) {
  if (typeof value !== 'string' || value === '') return false;
  // The host runs on POSIX and Windows; a transcript path is absolute on both.
  return value.startsWith('/') || /^[A-Za-z]:[\\/]/.test(value) || value.startsWith('\\\\');
}

function sessionIdentity(transcriptPath) {
  if (!absolutePath(transcriptPath)) return null;
  const parts = transcriptPath.split(/[\\/]/);
  const base = parts[parts.length - 1];
  if (typeof base !== 'string' || !base.endsWith('.jsonl')) return null;
  const session = base.slice(0, -6);
  return UUID_RE.test(session) ? session.toLowerCase() : null;
}

function nextEventId(kind) {
  eventSeq += 1;
  return `mod:${kind}:${Date.now().toString(36)}:${eventSeq}`;
}

function settingsFrom(state) {
  const source = state && typeof state === 'object' ? state.settings : null;
  const settings = {};
  for (const guard of GUARDS) {
    settings[guard] = source && typeof source[guard] === 'boolean' ? source[guard] : true;
  }
  return settings;
}

function parseBridgeOutput(text) {
  if (typeof text !== 'string') return null;
  const lines = text.trim().split(/\r?\n/).filter(Boolean);
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    try {
      const value = JSON.parse(lines[index]);
      if (
        value &&
        typeof value === 'object' &&
        !Array.isArray(value) &&
        value.state &&
        typeof value.state === 'object' &&
        !Array.isArray(value.state)
      ) {
        return value;
      }
    } catch {
      // A later non-JSON diagnostic line cannot hide an earlier valid record.
    }
  }
  return null;
}

function bridgeRequest(event, transcriptPath, promptId) {
  const request = { transcriptPath: transcriptPath ?? null, event: { ...event } };
  if (request.event.sessionId === undefined && sessionIdentity(transcriptPath)) {
    request.event.sessionId = sessionIdentity(transcriptPath);
  }
  if (typeof promptId === 'string' && promptId !== '' && request.event.promptId === undefined) {
    request.event.promptId = promptId;
  }
  if (typeof request.event.id !== 'string' || request.event.id === '') {
    request.event.id = nextEventId(String(request.event.type ?? 'event'));
  }
  return request;
}

/*
 * One bridge transaction per lifecycle boundary. $ is explicit because the
 * host compiler permits module-level helpers, not closures declared inside
 * register, to receive the host object.
 */

async function callBridge($, event) {
  let info;
  try {
    info = await $.session.info();
  } catch {
    return null;
  }
  const transcriptPath = info && typeof info.transcriptPath === 'string'
    ? info.transcriptPath
    : null;
  if (!absolutePath(transcriptPath)) return null;
  const promptId = info && typeof info.promptId === 'string' ? info.promptId : null;
  const request = bridgeRequest(event, transcriptPath, promptId);
  let run;
  try {
    run = await $.process.run(
      ['python3', '-B', `${$.plugin.root}/hooks/state/bridge.py`],
      { stdin: JSON.stringify(request), timeoutMs: 15000 }
    );
  } catch {
    return null;
  }
  if (!run || run.exitCode !== 0) return null;
  return parseBridgeOutput(run.stdout);
}

function budgetText(state, action) {
  const turn = state && state.turn && typeof state.turn === 'object' ? state.turn : {};
  const budget = action && action.budget && typeof action.budget === 'object'
    ? action.budget
    : {
        loopHits: turn.loopHits ?? 0,
        stallHits: turn.stallHits ?? 0,
        continuations: turn.continuations ?? 0,
        absolute: 110,
        closeouts: turn.closeouts ?? 0,
        compactions: turn.compactions ?? 0,
        hostConsecutive: turn.hostConsecutive ?? 0,
        hostCap: turn.hostCap ?? 8
      };
  const hostCap = Number.isSafeInteger(budget.hostCap) && budget.hostCap >= 0
    ? budget.hostCap
    : 8;
  return (
    `loop=${Number(budget.loopHits) || 0} stall=${Number(budget.stallHits) || 0} ` +
    `continuations=${Number(budget.continuations) || 0}/${Number(budget.absolute) || 110} ` +
    `closeouts=${Number(budget.closeouts) || 0} compactions=${Number(budget.compactions) || 0} ` +
    `host=${Number(budget.hostConsecutive) || 0}/${hostCap}`
  );
}

function engineAccessText(turn) {
  const access = turn.engineAccess;
  if (!access || typeof access !== 'object') return 'engineAccess=unknown';
  if (access.status === 'observed') return 'engineAccess=observed';
  if (access.status === 'unobserved') {
    return 'engineAccess=unobserved; engine request projection unavailable on this step';
  }
  return 'engineAccess=unknown';
}

function statusText(state) {
  const settings = settingsFrom(state);
  const settingsText = GUARDS.map(
    (guard) => `${guard}=${settings[guard] ? 'on' : 'off'}`
  ).join(' ');
  const turn = state && state.turn && typeof state.turn === 'object' ? state.turn : {};
  const pendingInfo = turn.pending && typeof turn.pending === 'object' ? turn.pending : null;
  const pending = pendingInfo ? String(pendingInfo.kind ?? 'pending') : 'none';
  const unconsumed = turn.terminal !== true
    && pendingInfo !== null
    && (pending === 'loop' || pending === 'stall')
    && typeof pendingInfo.cueReceipt === 'string'
    && pendingInfo.cueReceipt !== ''
    ? '; cut=unconsumed; recovery=incomplete'
    : '';
  const terminal = turn.terminal === true ? 'yes' : 'no';
  const reason = typeof turn.terminalReason === 'string' && turn.terminalReason !== ''
    ? turn.terminalReason
    : 'none';
  const hostCap = Number.isSafeInteger(turn.hostCap) && turn.hostCap >= 0 ? turn.hostCap : 8;
  return (
    `capability: state bridge answered; ${settingsText}; ` +
    `pending=${pending}${unconsumed}; terminal=${terminal}; reason=${reason}; ` +
    `${engineAccessText(turn)}; ` +
    `loopHits=${Number(turn.loopHits) || 0} stallHits=${Number(turn.stallHits) || 0} ` +
    `continuations=${Number(turn.continuations) || 0}/110 compactions=${Number(turn.compactions) || 0} ` +
    `host=${Number(turn.hostConsecutive) || 0}/${hostCap}`
  );
}

function commandEvent(controls, transcriptPath, promptId, unique) {
  const event = {
    type: controls.kind,
    id: unique,
    promptId: typeof promptId === 'string' && promptId !== '' ? promptId : null
  };
  if (controls.kind === 'toggle') {
    event.guard = controls.guard;
    event.enabled = controls.enabled;
  }
  const session = sessionIdentity(transcriptPath);
  if (session !== null) {
    event.sessionId = session;
    event.transcriptPath = transcriptPath;
  }
  return event;
}

function forkPending(state) {
  const turn = state && typeof state.turn === 'object' ? state.turn : null;
  return turn !== null && turn.forkPending === true && turn.forkVerified !== true;
}

async function runCommandBridge($, controls) {
  let info;
  try {
    info = await $.session.info();
  } catch {
    return null;
  }
  const transcriptPath = info && typeof info.transcriptPath === 'string'
    ? info.transcriptPath
    : null;
  if (!absolutePath(transcriptPath)) return null;
  const promptId = info && typeof info.promptId === 'string' ? info.promptId : null;
  const event = commandEvent(controls, transcriptPath, promptId, nextEventId(controls.kind));
  let run;
  try {
    run = await $.process.run(
      ['python3', '-B', `${$.plugin.root}/hooks/state/bridge.py`],
      {
        stdin: JSON.stringify({
          transcriptPath,
          event
        }),
        timeoutMs: 15000
      }
    );
  } catch {
    return null;
  }
  if (!run || run.exitCode !== 0) return null;
  return parseBridgeOutput(run.stdout);
}

function engineBaseOrigin(value) {
  if (typeof value !== 'string' || value === '') return DEFAULT_ENGINE_ORIGIN;
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    if (parsed.username !== '' || parsed.password !== '') return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

async function allowedOrigins($) {
  let base = null;
  try {
    base = await $.env.get('ANTHROPIC_BASE_URL');
  } catch {
    base = null;
  }
  const origin = engineBaseOrigin(base);
  if (origin === null) return null;
  return origin === DEFAULT_ENGINE_ORIGIN ? [origin] : [origin];
}


async function readNativeCap($) {
  try {
    const raw = await $.env.get('CLAUDE_CODE_STOP_HOOK_BLOCK_CAP');
    if (typeof raw !== 'string' || raw.trim() === '') return undefined;
    const value = Number.parseInt(raw, 10);
    return Number.isSafeInteger(value) && value >= 0 ? value : undefined;
  } catch {
    return undefined;
  }
}

function explicitRepetition(text) {
  if (typeof text !== 'string' || text === '') return false;
  if (/\brepeat(?:ed|ing)?\b[\s\S]{0,160}\bexactly\s+\d+\s+times\b/i.test(text)) {
    return true;
  }
  return /\b(?:repeat|reproduce)\b[\s\S]{0,120}\bverbatim\b/i.test(text);
}




function activeMainStep() {
  const values = Array.from(activeSteps.values()).filter((step) => step.active === true);
  const main = values.filter((step) => step.main === true);
  return {
    all: values.length,
    main: main.length === 1 ? main[0] : null,
    exclusive: values.length === 1 && main.length === 1
  };
}

function beginStep(e) {
  const step = {
    key: `${e.turnId}/${e.index}`,
    turnId: e.turnId,
    index: e.index,
    model: typeof e.model === 'string' && e.model !== '' ? e.model : null,
    agentId: typeof e.agentId === 'string' ? e.agentId : null,
    main: e.agentId === undefined || e.agentId === null,
    active: true,
    structured: false,
    capable: false,
    fetchCount: 0,
    streamProof: null,
    state: null,
    controller: null,
    signal: null,
    requestObserved: false,
    allowRepetition: false,
    toolsAvailable: true,
    result: null
  };
  activeSteps.set(step.key, step);
  const previous = stepByTurn.get(step.turnId);
  if (!previous || step.index >= previous.index) stepByTurn.set(step.turnId, step);
  return step;
}

function endStep(step) {
  step.active = false;
  activeSteps.delete(step.key);
}


async function beginBridgeStep($, step) {
  /*
   * A later step in the same turn must reconcile at its first fetch, after
   * the native Stop result and its hook-context row are on disk. Calling begin
   * here would advance the stored step before the cue can bind to the prior
   * committed Stop.
   */
  if (step.index > 0) {
    step.state = latestState;
    step.allowRepetition = explicitRepetition(latestState?.turn?.userText ?? promptHint);
    return null;
  }
  const hostCap = await readNativeCap($);
  const event = {
    type: 'begin',
    id: `begin:${step.key}`,
    stepKey: step.key,
    toolsAvailable: true,
    structured: step.structured,
    main: step.main,
    interactive,
    hostCap
  };
  const response = await callBridge($, event);
  if (response !== null) {
    step.state = response.state;
    latestState = response.state;
    step.allowRepetition = explicitRepetition(response.state?.turn?.userText);
  } else {
    step.allowRepetition = explicitRepetition(promptHint);
  }
  return response;
}

function contentBlocks(message) {
  if (!message || typeof message !== 'object') return null;
  const content = message.content;
  if (typeof content === 'string') return [{ type: 'text', text: content }];
  return Array.isArray(content) ? content : null;
}

function nativeMessageText(message) {
  if (!message || typeof message !== 'object') return null;
  if (typeof message.content === 'string') return message.content;
  const blocks = contentBlocks(message);
  if (blocks === null) return null;
  return blocks
    .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
    .map((block) => block.text)
    .join('\n');
}

function nativeToolCount(message) {
  const blocks = contentBlocks(message);
  if (blocks === null) return 0;
  return blocks.filter((block) => block && block.type === 'tool_use').length;
}



async function sha256Text(text) {
  const subtle = globalThis.crypto?.subtle;
  const Encoder = globalThis.TextEncoder;
  if (subtle === undefined || typeof Encoder !== 'function') return null;
  try {
    const digest = await subtle.digest('SHA-256', new Encoder().encode(text));
    return Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, '0')
    ).join('');
  } catch {
    return null;
  }
}



function nativeBlockCandidates(rows) {
  const candidates = [];
  for (const row of rows) {
    if (!row || row.role !== 'assistant') continue;
    if (typeof row.uuid !== 'string' || !UUID_RE.test(row.uuid)) continue;
    const text = typeof row.text === 'string' ? row.text : '';
    const tools = Array.isArray(row.toolUses) ? row.toolUses : [];
    if (text !== '' && tools.length !== 0) {
      // The display view does not expose the relative order of text and tool
      // blocks in one native row. Guessing that order could bind a mark to the
      // wrong serialized block.
      return null;
    }
    if (text !== '') {
      candidates.push({ type: 'text', text, uuid: row.uuid });
    }
    for (const tool of tools) {
      if (!tool || typeof tool !== 'object') return null;
      if (typeof tool.tool_use_id !== 'string' || tool.tool_use_id === '') return null;
      candidates.push({ type: 'tool_use', id: tool.tool_use_id, uuid: row.uuid });
    }
  }
  return candidates;
}

function apiBlockCandidates(api) {
  const candidates = [];
  for (let messageIndex = 0; messageIndex < api.length; messageIndex += 1) {
    const message = api[messageIndex];
    if (!message || message.role !== 'assistant') continue;
    const blocks = contentBlocks(message);
    if (blocks === null) return null;
    for (let blockIndex = 0; blockIndex < blocks.length; blockIndex += 1) {
      const block = blocks[blockIndex];
      if (!block || typeof block !== 'object') return null;
      if (block.type === 'text' && typeof block.text === 'string' && block.text !== '') {
        candidates.push({ type: 'text', text: block.text, messageIndex, blockIndex });
      } else if (block.type === 'tool_use'
          && typeof block.id === 'string' && block.id !== '') {
        candidates.push({ type: 'tool_use', id: block.id, messageIndex, blockIndex });
      }
    }
  }
  return candidates;
}

function sameNativeCandidate(native, serialized) {
  if (native.type !== serialized.type) return false;
  if (native.type === 'text') return native.text === serialized.text;
  return native.id === serialized.id;
}

/*
 * Map native display UUIDs to serialized assistant blocks. The display view
 * can represent one serialized assistant envelope with several rows: one text
 * row and one or more tool rows. Mapping therefore walks the typed blocks, not
 * row counts. Reverse matching keeps recent post-compaction rows bindable when
 * the display view still contains older transcript rows.
 */
async function nativeAssistantMap($, suppliedApi = null) {
  let api = Array.isArray(suppliedApi) ? suppliedApi : null;
  let rows;
  try {
    if (api === null) api = await $.session.messages({ as: 'api' });
    rows = await $.session.messages({ last: 4096 });
  } catch {
    return null;
  }
  if (!Array.isArray(api) || !Array.isArray(rows)) return null;
  const native = nativeBlockCandidates(rows);
  const serialized = apiBlockCandidates(api);
  if (native === null || serialized === null || serialized.length === 0) return null;

  let nativeIndex = native.length - 1;
  const byUuid = new Map();
  for (let index = serialized.length - 1; index >= 0; index -= 1) {
    while (nativeIndex >= 0 && !sameNativeCandidate(native[nativeIndex], serialized[index])) {
      nativeIndex -= 1;
    }
    if (nativeIndex < 0) return null;
    const source = native[nativeIndex];
    const target = serialized[index];
    nativeIndex -= 1;
    if (!byUuid.has(source.uuid)) {
      byUuid.set(source.uuid, {
        uuid: source.uuid,
        messageIndex: target.messageIndex,
        blockIndex: target.blockIndex,
        message: api[target.messageIndex],
        text: target.type === 'text' ? target.text : null
      });
    }
  }
  return { api, byUuid, assistants: Array.from(byUuid.values()) };
}

function textBlocksInUserMessage(message) {
  if (!message || message.role !== 'user') return [];
  if (typeof message.content === 'string') {
    return [{ blockIndex: 0, text: message.content }];
  }
  const blocks = contentBlocks(message);
  if (blocks === null) return [];
  const result = [];
  for (let index = 0; index < blocks.length; index += 1) {
    const block = blocks[index];
    if (block && block.type === 'text' && typeof block.text === 'string' && block.text !== '') {
      result.push({ blockIndex: index, text: block.text });
    }
  }
  return result;
}

function nextAssistantMessageIndex(api, assistantIndex) {
  for (let index = assistantIndex + 1; index < api.length; index += 1) {
    const message = api[index];
    const blocks = contentBlocks(message);
    if (!message || message.role !== 'assistant' || blocks === null) continue;
    if (blocks.some((block) => block && typeof block === 'object'
        && ((block.type === 'text' && typeof block.text === 'string' && block.text !== '')
          || (block.type === 'tool_use' && typeof block.id === 'string' && block.id !== '')))) {
      return index;
    }
  }
  return api.length;
}

async function findCueBlock(api, assistantIndex, contextHash) {
  const matches = [];
  const end = nextAssistantMessageIndex(api, assistantIndex);
  for (let messageIndex = assistantIndex + 1; messageIndex < end; messageIndex += 1) {
    const message = api[messageIndex];
    for (const block of textBlocksInUserMessage(message)) {
      let raw = block.text;
      const wrapped = /^<system-reminder>\nStop hook additional context: ([\s\S]*)\n<\/system-reminder>\n?$/.exec(block.text);
      if (wrapped !== null) raw = wrapped[1];
      const digest = await sha256Text(raw);
      if (digest !== null && `sha256:${digest}` === contextHash) {
        matches.push({ messageIndex, blockIndex: block.blockIndex, text: block.text, steer: raw });
      }
    }
  }
  return { matches, contextHash };
}

function markRowUuid(mark) {
  return typeof mark?.assistantRowUuid === 'string' && UUID_RE.test(mark.assistantRowUuid)
    ? mark.assistantRowUuid
    : (typeof mark?.rowUuid === 'string' && UUID_RE.test(mark.rowUuid) ? mark.rowUuid : null);
}

function markRecoveryStep(mark, step) {
  for (const value of [mark.recoveryStepKey, mark.committedStepKey, mark.stepKey]) {
    if (typeof value === 'string' && value !== '') return value;
  }
  return step?.key ?? null;
}

function retirementGuard(mark, state) {
  if (GUARDS.includes(mark.guard)) return mark.guard;
  if (GUARDS.includes(mark.ownerGuard)) return mark.ownerGuard;
  const settings = settingsFrom(state);
  return GUARDS.find((guard) => settings[guard] === true) ?? null;
}

function projectableMark(mark) {
  if (!mark || typeof mark !== 'object') return false;
  if (mark.owned !== true || mark.ambiguous === true || mark.evidenceOnly === true) {
    return false;
  }
  if (mark.projectable === true && mark.eligible === true) return true;
  // A fork only imports marks whose native parent pair and ordered prefix were
  // verified together. Those records are retired history, not live cues.
  return mark.forkVerified === true && mark.retired === true;
}

function verifiedNativeCueEnvelope(mark) {
  return mark.evidenceOnly === true
    && mark.ambiguous !== true
    && typeof mark.attachmentUuid === 'string'
    && typeof mark.toolUseID === 'string'
    && typeof mark.contextHash === 'string'
    && typeof mark.hookCommand === 'string'
    && /\/hooks\/stop\.py\s+["']?turn-guards-native["']?\s*$/.test(mark.hookCommand);
}

async function projectionMarks($, state, step, suppliedApi = null, summaryMode = false) {
  if (!state || !Array.isArray(state.marks)) return [];
  const mapped = await nativeAssistantMap($, suppliedApi);
  if (mapped === null) return [];
  const marks = [];

  for (const mark of state.marks) {
    if (!mark || typeof mark !== 'object' || mark.kind !== 'trim') continue;
    if (!projectableMark(mark)) continue;
    if (mark.guard !== 'loop' && mark.guard !== 'stall') continue;
    const rowUuid = markRowUuid(mark);
    if (rowUuid === null) continue;
    const target = mapped.byUuid.get(rowUuid);
    if (!target || typeof target.text !== 'string') continue;
    const trimAt = mark.trimAt;
    if (!Number.isSafeInteger(trimAt) || trimAt < 0 || trimAt > target.text.length) continue;
    const anchor = await prefixAnchor(mapped.api, target.messageIndex, target.blockIndex);
    if (typeof anchor !== 'string' || anchor === '') continue;
    marks.push({
      kind: 'trim',
      guard: mark.guard,
      role: 'assistant',
      ownerGuard: mark.ownerGuard ?? mark.guard,
      messageIndex: target.messageIndex,
      blockIndex: target.blockIndex,
      expectedText: target.text,
      trimAt,
      rowId: rowUuid,
      anchor,
      stepKey: typeof mark.stepKey === 'string' ? mark.stepKey : null,
      owned: true,
      eligible: true,
      projectable: true,
      evidenceOnly: false,
      signature: mark.signature
    });
  }

  for (const mark of state.marks) {
    if (!mark || typeof mark !== 'object' || mark.kind !== 'cue') continue;
    const retireEnvelope = verifiedNativeCueEnvelope(mark)
      && (summaryMode || mark.retired === true);
    const guard = retirementGuard(mark, state);
    const assistantUuid = markRowUuid(mark);
    const target = typeof assistantUuid === 'string' ? mapped.byUuid.get(assistantUuid) : null;
    if (mark.ambiguous === true) continue;
    if (!projectableMark(mark) && !retireEnvelope) continue;
    if (guard === null) continue;
    if (typeof mark.contextHash !== 'string' || mark.contextHash === '') continue;
    if (!target) continue;
    if (typeof mark.attachmentUuid !== 'string' || !UUID_RE.test(mark.attachmentUuid)) continue;
    const found = await findCueBlock(mapped.api, target.messageIndex, mark.contextHash);
    if (found.matches.length !== 1) continue;
    const match = found.matches[0];
    const anchor = await prefixAnchor(mapped.api, match.messageIndex, match.blockIndex);
    if (typeof anchor !== 'string' || anchor === '') continue;
    let stepKey = markRecoveryStep(mark, step);
    if (stepKey === null) continue;
    if (mark.retired === true || retireEnvelope) stepKey = `retired:${stepKey}`;
    marks.push({
      kind: 'cue',
      guard,
      role: 'user',
      ownerGuard: GUARDS.includes(mark.ownerGuard) ? mark.ownerGuard : guard,
      messageIndex: match.messageIndex,
      blockIndex: match.blockIndex,
      expectedText: match.text,
      rowId: mark.attachmentUuid,
      anchor,
      stepKey,
      steer: match.text,
      owned: true,
      eligible: true,
      projectable: true,
      evidenceOnly: false,
      cueReceipt: mark.cueReceipt ?? mark.actionReceipt
    });
  }
  return marks;
}

function bodyStructured(body) {
  if (!body || typeof body !== 'object') return false;
  if (Object.prototype.hasOwnProperty.call(body, 'output_format')) return true;
  if (Object.prototype.hasOwnProperty.call(body, 'response_format')) return true;
  if (body.output_config && typeof body.output_config === 'object'
      && Object.prototype.hasOwnProperty.call(body.output_config, 'format')) {
    return true;
  }
  if (!Array.isArray(body.tools)) return false;
  return body.tools.some(
    (tool) => tool && typeof tool === 'object' && tool.name === 'StructuredOutput'
  );
}

function parseBody(e) {
  if (!e || !e.init || typeof e.init.body !== 'string') return null;
  try {
    const value = JSON.parse(e.init.body);
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function requestEndpoint(e) {
  return typeof e?.url === 'string' ? e.url : null;
}

function retryProof(step, body, api, sessionId, origin) {
  if (!step.streamProof) return null;
  if (!body || body.stream !== false && body.stream !== undefined) return null;
  if (!Array.isArray(body.messages)) return null;
  return {
    stepKey: step.key,
    sessionId,
    model: step.model,
    endpoint: step.streamProof.endpoint,
    main: step.main === true,
    stream: true,
    messages: step.streamProof.messages,
    nativeMessages: step.streamProof.nativeMessages
  };
}

async function reconcileHookCue($) {
  const stepKey = latestState?.turn?.stepKey;
  if (typeof stepKey !== 'string' || stepKey === '') return;
  const hostCap = await readNativeCap($);
  const response = await callBridge($, {
    type: 'begin',
    id: `hook-cue:${stepKey}:${nextEventId('cue')}`,
    stepKey,
    rowUuid: latestState?.turn?.lastCue?.assistantRowUuid ?? null,
    toolsAvailable: true,
    structured: false,
    main: true,
    interactive,
    hostCap
  });
  if (response?.state) latestState = response.state;
}

async function reconcileStep($, step) {
  if (!step) return;
  const pendingAtEntry = forkPending(step.state ?? latestState);
  if (step.reconciled === true && !pendingAtEntry) return;
  step.reconciled = true;
  if (hookContextFlush !== null) {
    try {
      await hookContextFlush;
    } catch {
      // A failed append leaves the bridge as the fail-closed authority.
    }
  }
  if (hookContextBinding !== null) {
    try {
      await hookContextBinding;
    } catch {
      // The next begin remains the fallback reconciliation point.
    }
  }
  const hostCap = await readNativeCap($);
  let began = false;
  if (pendingAtEntry) {
    // The native fork write can trail the first attributable fetch by a few
    // milliseconds. Retry only at that fetch, and abstain from cuts if the
    // bridge still cannot authenticate exact parent lineage.
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const response = await callBridge($, {
        type: 'begin',
        id: `fork-reconcile:${step.key}:${attempt}`,
        stepKey: step.key,
        toolsAvailable: true,
        structured: step.structured,
        main: step.main,
        interactive,
        hostCap
      });
      began = true;
      if (response?.state) {
        step.state = response.state;
        latestState = response.state;
      }
      if (!forkPending(step.state)) break;
      if (attempt < 2) {
        try {
          await $.clock.sleep(15);
        } catch {
          break;
        }
      }
    }
    if (forkPending(step.state)) return;
  }
  const priorStep = latestState?.turn?.stepKey;
  if (!began && step.index > 0 && typeof priorStep === 'string' && priorStep !== step.key) {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const probe = await callBridge($, {
        type: 'begin',
        id: `probe:${step.key}:${attempt}`,
        stepKey: priorStep,
        toolsAvailable: true,
        structured: step.structured,
        main: step.main,
        interactive,
        hostCap
      });
      const probeState = probe?.state;
      const waitingCue = probeState?.turn?.lastCue && typeof probeState.turn.lastCue === 'object';
      const hasCue = Array.isArray(probeState?.marks)
        && probeState.marks.some((mark) => mark && mark.kind === 'cue');
      if (!waitingCue || hasCue) break;
      try {
        await $.clock.sleep(15);
      } catch {
        break;
      }
    }
  }
  if (began) return;
  const response = await callBridge($, {
    type: 'begin',
    id: `reconcile:${step.key}`,
    stepKey: step.key,
    toolsAvailable: true,
    structured: step.structured,
    main: step.main,
    interactive,
    hostCap
  });
  if (response?.state) {
    step.state = response.state;
    latestState = response.state;
  }
}


async function markEngineObserved($, step) {
  if (!step || step.main !== true || step.capabilityMarked === true) return false;
  const state = step.state ?? latestState;
  const turn = state && state.turn && typeof state.turn === 'object' ? state.turn : null;
  if (!state || !turn) return false;
  const info = await $.session.info().catch(() => null);
  const sessionId = sessionIdentity(info?.transcriptPath);
  const promptId = turn.promptId;
  if (sessionId === null) return false;
  if (state.sessionId !== undefined && state.sessionId !== null && state.sessionId !== sessionId) {
    return false;
  }
  if (typeof promptId !== 'string' || promptId === '') return false;
  if (turn.stepKey !== step.key) return false;
  if (step.active !== true || activeMainStep().main !== step) return false;
  const current = turn.engineAccess;
  if (
    current && typeof current === 'object' && current.status === 'observed'
    && current.sessionId === sessionId && current.promptId === promptId
    && current.stepKey === step.key
  ) {
    step.capabilityMarked = true;
    return true;
  }
  const response = await callBridge($, {
    type: 'engineAccess',
    id: `engine-access:${step.key}`,
    status: 'observed',
    main: true,
    sessionId,
    promptId,
    stepKey: step.key
  });
  if (!response || !response.state || typeof response.state !== 'object') return false;
  step.state = response.state;
  latestState = response.state;
  const access = response.state.turn?.engineAccess;
  if (
    !access || typeof access !== 'object' || access.status !== 'observed'
    || access.sessionId !== sessionId || access.promptId !== promptId
    || access.stepKey !== step.key
  ) {
    return false;
  }
  step.capabilityMarked = true;
  return true;
}


async function handleFetchEvent($, e, next) {
  try {
    if (!next || next.origin?.plugin !== 'engine' || next.origin?.tier !== 'core') {
      return next(e);
    }
    const guard = activeMainStep();
    const body = parseBody(e);
    if (body === null || typeof body.model !== 'string' || body.model === '') return next(e);
    const summaryActorSafe = guard.all === 0 || guard.exclusive === true;
    let summary = false;
    if (summaryContext !== null && summaryContext.sessionId !== null
        && summaryActorSafe && body.model === summaryContext.model) {
      summary = true;
    }
    let step = summary ? null : (guard.exclusive ? guard.main : null);
    if (step === null && !summary) return next(e);
    if (!summary && step.model === null) return next(e);
    if (!summary) {
      await reconcileStep($, step);
      if (forkPending(step.state ?? latestState)) return next(e);
    }
    const transcriptInfo = await $.session.info().catch(() => null);
    const transcriptPath = transcriptInfo?.transcriptPath;
    const sessionId = sessionIdentity(transcriptPath);
    if (sessionId === null) return next(e);
    if (summary && summaryContext.sessionId !== sessionId) return next(e);
    const origins = await allowedOrigins($);
    if (!Array.isArray(origins) || origins.length === 0) return next(e);
    const state = summary ? latestState : step.state;
    const settings = settingsFrom(state);
    const projectedStep = summary ? summaryContext.stepKey : step.key;
    let api = null;
    let context = null;
    let admitted = false;
    const attempts = summary ? 1 : 4;
    for (let attempt = 0; attempt < attempts; attempt += 1) {
      if (attempt > 0) {
        try {
          await $.clock.sleep(15);
        } catch {
          break;
        }
      }
      if (
        !summary
        && step.streamProof
        && Array.isArray(step.streamProof.nativeMessages)
      ) {
        api = step.streamProof.nativeMessages;
      } else {
        try {
          api = await $.session.messages({ as: 'api' });
        } catch {
          api = null;
        }
      }
      if (!Array.isArray(api)) return next(e);
      try {
        // Compare the API view to the serialized outbound body, not to host
        // objects that carry undefined or non-JSON bookkeeping fields.
        api = JSON.parse(JSON.stringify(api));
      } catch {
        return next(e);
      }
      const projectedMarks = summary
        ? await projectionMarks($, state, { key: summaryContext.stepKey }, api, true)
        : await projectionMarks($, state, step, api, false);
      // A summary wire intentionally omits the last native assistant row. A
      // mark bound to that omitted row remains durable for later normal sends
      // but cannot address the current summary request.
      const marks = summary
        ? projectedMarks.filter((mark) => mark.messageIndex < body.messages.length)
        : projectedMarks;
      context = {
        origin: { plugin: 'engine', tier: 'core' },
        sessionId,
        model: summary ? summaryContext.model : step.model,
        main: true,
        activeSteps: summary ? 1 : guard.all,
        nativeMessages: api,
        stepKey: projectedStep,
        settings,
        marks,
        allowedOrigins: origins,
        structured: bodyStructured(body) || (summary ? false : step.structured),
        retryOf: summary ? undefined : retryProof(step, body, api, sessionId, next.origin)
      };
      if (summary) {
        context.summaryOf = {
          sessionId,
          model: summaryContext.model,
          activeCompactions: 1,
          main: true
        };
      }
      try {
        admitted = await matchesRequest(e, context);
      } catch {
        admitted = false;
      }
      if (admitted) break;
    }
    if (!admitted || context === null) {
      return next(e);
    }
    if (!summary) {
      step.requestObserved = true;
      step.fetchCount += 1;
      engineCapable = true;
      lastMainModel = step.model;
      if (body.stream === true && step.streamProof === null) {
        step.streamProof = {
          endpoint: requestEndpoint(e),
          messages: body.messages,
          nativeMessages: api
        };
      }
      if (await markEngineObserved($, step)) step.capable = true;
    }
    let projected = e;
    try {
      projected = await projectRequest(e, context);
      if (summary && projected !== e) {
        const body = JSON.parse(projected.init.body);
        const cues = context.marks.filter((mark) => mark.kind === 'cue');
        if (cues.length > 0) {
          // Retiring the last native Stop envelope leaves only the host's
          // measured delimiting LF in that text block. The provider rejects a
          // whitespace-only text block. The suffix block and cache fields stay
          // in place; only that empty delimiter is removed from the final user
          // message assembled for this summary request.
          const last = body.messages?.[body.messages.length - 1];
          if (last && last.role === 'user' && Array.isArray(last.content)) {
            for (let index = last.content.length - 1; index >= 0; index -= 1) {
              const block = last.content[index];
              if (block && block.type === 'text' && block.text === '\n') {
                last.content.splice(index, 1);
              }
            }
          }
        }
        projected = { ...projected, init: { ...projected.init, body: JSON.stringify(body) } };
      }
    } catch {
      projected = e;
    }
    return next(projected);
  } catch {
    return next(e);
  }
}

async function recordCutForStep($, step, hit) {
  if (!step || step.capable !== true || !hit || typeof hit !== 'object') return false;
  if (activeMainStep().exclusive !== true || interrupted) return false;
  const trimAt = hit.trimAt;
  if (!Number.isSafeInteger(trimAt) || trimAt < 0) return false;
  if (forkPending(step.state ?? latestState)) return false;
  const mark = {
    kind: 'trim',
    guard: 'loop',
    ownerGuard: 'loop',
    stepKey: step.key,
    signature: hit.signature,
    trimAt,
    expectedText: typeof hit.text === 'string' ? hit.text.slice(0, 2048) : undefined
  };
  const response = await callBridge($, {
    type: 'cut',
    id: `cut:${step.key}:${hit.signature}:${trimAt}`,
    stepKey: step.key,
    signature: hit.signature,
    trimAt,
    mark,
    capable: true,
    main: true
  });
  if (!response || response.action?.acknowledged !== true) return false;
  const current = activeMainStep();
  if (interrupted || step.active !== true || step.signal?.aborted === true
      || current.exclusive !== true || current.main !== step
      || forkPending(response.state ?? step.state)) {
    return false;
  }
  const pending = response.state?.turn?.pending;
  const cueReceipt = pending && typeof pending === 'object'
    ? (pending.cueReceipt ?? pending.receipt ?? null)
    : null;
  step.cut = true;
  cutRecords.set(step.key, {
    trimAt,
    signature: hit.signature,
    expectedText: typeof hit.text === 'string' ? hit.text : '',
    cueReceipt: typeof cueReceipt === 'string' ? cueReceipt : null
  });
  if (response.state) {
    latestState = response.state;
    step.state = response.state;
  }
  const reason = `turn-guards ${String(hit.signature ?? 'loop')}: reserved a guarded cut; ` +
    `action=steer; ${budgetText(response.state, response.action)}`;
  try {
    await $.ui.log(reason);
  } catch {
    // A diagnostic surface is optional; it never changes the reservation.
  }
  return true;
}

async function logTerminal($, state, action) {
  const turn = state && state.turn && typeof state.turn === 'object' ? state.turn : {};
  const selected = action?.kind ?? (turn.terminal === true ? 'halt' : 'none');
  const reason = action?.reason
    ?? turn.pendingTermination?.reason
    ?? turn.terminalReason
    ?? (turn.terminal === true ? 'bounded recovery reached its terminal state' : 'guard status');
  const text = `turn-guards: terminal action=${selected}; reason=${String(reason).slice(0, 240)}; ${budgetText(state, action)}`;
  try {
    await $.ui.log(text);
  } catch {
    // The native answer and exit status remain untouched.
  }
}

function continuationText(state) {
  const cue = state?.turn?.lastCue;
  if (cue && typeof cue.steer === 'string' && cue.steer.trim() !== '') {
    return cue.steer.trim();
  }
  return 'Continue the interrupted task from the last verified state.';
}

async function compactAndContinue($, state) {
  const pending = state?.turn?.pendingCompaction;
  if (!pending || typeof pending !== 'object' || compacting !== null || !interactive
      || interrupted) {
    return false;
  }
  const epoch = interruptionEpoch;
  compacting = {
    guard: typeof pending.guard === 'string' ? pending.guard : 'loop',
    strike: Number(pending.strike) || 0,
    epoch
  };
  if (hookContextBinding !== null) {
    await hookContextBinding.catch(() => undefined);
  }
  await reconcileHookCue($);
  const priorSummary = summaryContext;
  const info = await $.session.info().catch(() => null);
  const transcriptPath = info?.transcriptPath;
  const sessionId = sessionIdentity(transcriptPath);
  const stepKey = latestState?.turn?.stepKey ?? null;
  summaryContext = {
    sessionId,
    model: lastMainModel,
    stepKey: stepKey ?? `${sessionId ?? 'session'}/compact`
  };
  try {
    const value = await $.session.compact({
      instructions: 'Preserve the original request and verified open work, then continue.'
    });
    if (interrupted || epoch !== interruptionEpoch) {
      await callBridge($, {
        type: 'compacted',
        id: `compacted-interrupted:${sessionId ?? 'session'}:${compacting.strike}`,
        status: 'canceled',
        canceled: true,
        error: 'interrupted before continuation',
        verified: true,
        ownerVerified: true
      });
      return false;
    }
    if (value && value.skip) {
      await callBridge($, {
        type: 'compacted',
        id: `compacted-skip:${sessionId ?? 'session'}:${compacting.strike}`,
        status: 'canceled',
        canceled: true,
        error: String(value.skip).slice(0, 240),
        verified: true,
        ownerVerified: true
      });
      return false;
    }
    await callBridge($, {
      type: 'compacted',
      id: `compacted:${sessionId ?? 'session'}:${compacting.strike}`,
      status: 'completed',
      completed: true,
      verified: true,
      ownerVerified: true
    });
    if (interrupted || epoch !== interruptionEpoch) {
      return false;
    }
    const text = continuationText(state);
    await $.prompt.submit({ text }).catch(() => undefined);
    return true;
  } catch (error) {
    await callBridge($, {
      type: 'compacted',
      id: `compacted-error:${sessionId ?? 'session'}:${compacting.strike}`,
      status: 'canceled',
      canceled: true,
      error: String(error?.message ?? error).slice(0, 240),
      verified: true,
      ownerVerified: true
    });
    await logTerminal($, latestState, {
      kind: 'halt',
      reason: 'compaction was canceled or unavailable'
    });
    return false;
  } finally {
    summaryContext = priorSummary;
    compacting = null;
  }
}

async function finishCutRow($, step, e) {
  const cut = cutRecords.get(step.key);
  const rowUuid = e?.uuid;
  if (!cut || typeof rowUuid !== 'string' || !UUID_RE.test(rowUuid)) return;
  const message = e.message && typeof e.message === 'object' ? e.message : null;
  const text = nativeMessageText(message);
  if (text === null) return;
  const stopReason = typeof message?.stop_reason === 'string' ? message.stop_reason : null;
  const response = await callBridge($, {
    type: 'finish',
    id: `finish-cut:${step.key}:${rowUuid}`,
    stepKey: step.key,
    rowUuid,
    text,
    stopReason,
    toolCount: nativeToolCount(message),
    synthetic: true,
    structured: step.structured === true,
    summary: false,
    aborted: false,
    error: false,
    waiting: false,
    main: step.main === true,
    capable: true,
    cueReceipt: cut.cueReceipt ?? null
  });
  if (response?.state) {
    step.state = response.state;
    latestState = response.state;
  }
  if (response?.state?.turn?.finishedStep === step.key) {
    step.cutText = text;
    step.cutFinished = true;
  }
}

async function finishTurn($, e, step) {
  const event = {
    type: 'finish',
    id: `finish:${e.turnId}`,
    stepKey: step?.key ?? latestState?.turn?.stepKey ?? null,
    rowUuid: typeof step?.assistantUuid === 'string' ? step.assistantUuid : null,
    text: typeof e.answer === 'string' ? e.answer : '',
    stopReason: typeof e.stopReason === 'string'
      ? e.stopReason
      : (e.reason === 'answer' && typeof step?.result?.stopReason === 'string'
        ? step.result.stopReason
        : null),
    toolCount: Array.isArray(step?.result?.toolUses) ? step.result.toolUses.length : 0,
    synthetic: false,
    structured: step?.structured === true,
    summary: false,
    aborted: e.isAborted === true || e.reason === 'aborted',
    error: e.reason === 'error',
    // Without an observed engine request the live stream cannot be cut or
    // safely corrected through request projection. The native classic Stop
    // still runs, but the recovery policy abstains rather than issuing an
    // unbounded sequence of blind reminders.
    waiting: step?.requestObserved !== true,
    main: true
  };
  const response = await callBridge($, event);
  if (response?.state) latestState = response.state;
}

async function afterTurnComplete($, e) {
  if (e.agentId !== undefined && e.agentId !== null) return;
  const stateResponse = await callBridge($, {
    type: 'status',
    id: `post-complete:${e.turnId}:${nextEventId('status')}`
  });
  const state = stateResponse?.state ?? latestState;
  if (state) latestState = state;
  if (!state || typeof state !== 'object') return;
  const turn = state.turn && typeof state.turn === 'object' ? state.turn : {};
  if (interactive && turn.pendingCompaction && typeof turn.pendingCompaction === 'object') {
    await compactAndContinue($, state);
    return;
  }
  if (turn.terminal === true) {
    await logTerminal($, state, null);
  }
}


function promptSubmitProof(e, next) {
  const origin = e?.origin;
  const nextOrigin = next?.origin;
  if (!origin || typeof origin !== 'object' || typeof origin.kind !== 'string') return null;
  if (origin.kind === 'composer') {
    if (nextOrigin?.plugin === 'engine' && nextOrigin?.tier === 'core') {
      return { origin: { kind: 'composer' }, genuine: true };
    }
    return null;
  }
  if (
    origin.kind === 'plugin' &&
    origin.name === 'turn-guards' &&
    nextOrigin?.plugin === 'turn-guards' &&
    nextOrigin?.tier === 'user'
  ) {
    return { origin: { kind: 'plugin', name: 'turn-guards' }, genuine: false };
  }
  return null;
}

async function bridgePromptSubmit($, e, next) {
  const proof = promptSubmitProof(e, next);
  if (proof === null) return null;
  const event = {
    type: 'prompt',
    id: nextEventId('prompt'),
    origin: proof.origin,
    verified: true,
    ready: true,
    main: true,
    toolsAvailable: true
  };
  if (!proof.genuine) {
    event.handoffFrom = latestState?.turn?.logicalPromptId
      ?? latestState?.turn?.promptId
      ?? null;
  }
  const response = await callBridge($, event);
  if (response?.state) latestState = response.state;
  return response;
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    interactive = e?.isInteractive === true;
    interrupted = false;
    interruptionEpoch = 0;
    promptHint = null;
    latestState = null;
    summaryContext = null;
    compacting = null;
    activeSteps.clear();
    stepByTurn.clear();
    cutRecords.clear();
    engineCapable = false;
    lastMainModel = null;
    hookContextFlush = null;
    hookContextBinding = null;
    if (!commandRegistered) {
      try {
        await $.command.register({
          name: 'turn-guards',
          description: 'Report guard capability or request a guard setting change',
          argumentHint: 'status | loop|stall|stop on|off'
        });
        commandRegistered = true;
      } catch {
        // The native hooks still pass through when the command cannot register.
      }
    }
    return next(e);
  });

  on('command.run', { command: 'turn-guards' }, async ($, e) => {
    const controls = decodeControls(e.args);
    if (!controls) {
      return { text: USAGE, exitCode: 2, isTextDisplayOnly: true };
    }
    const response = await runCommandBridge($, controls);
    if (!response || !response.state || typeof response.state !== 'object') {
      return inactiveResult(controls);
    }
    latestState = response.state;
    const values = settingsFrom(response.state);
    if (controls.kind === 'toggle') {
      if (values[controls.guard] !== controls.enabled) {
        return {
          text: `unavailable: the ${controls.guard} guard setting did not change.`,
          exitCode: 1,
          isTextDisplayOnly: true
        };
      }
      return {
        text: `applied: ${controls.guard}=${controls.enabled ? 'on' : 'off'}; ` +
          GUARDS.map((guard) => `${guard}=${values[guard] ? 'on' : 'off'}`).join(' '),
        exitCode: 0,
        isTextDisplayOnly: true
      };
    }
    return {
      text: statusText(response.state),
      exitCode: 0,
      isTextDisplayOnly: true
    };
  });

  on('classic.Stop', async ($, e, next) => {
    const result = await next(e);
    if ((e.agent_id ?? e.agentId ?? null) !== null) return result;
    const response = await callBridge($, {
      type: 'status',
      id: nextEventId('classic-stop')
    });
    if (response?.state) latestState = response.state;
    return result;
  });

  on('prompt.submit', async ($, e, next) => {
    const proof = promptSubmitProof(e, next);
    if (proof?.genuine === true) interrupted = false;
    if (typeof e.text === 'string') promptHint = e.text;
    if (proof !== null) await bridgePromptSubmit($, e, next);
    return next(e);
  });

  on('turn.start', ($, e, next) => {
    if (e.agentId === undefined || e.agentId === null) {
      interrupted = false;
      latestState = null;
      stepByTurn.delete(e.turnId);
    }
    return next(e);
  });

  on('session.append', async ($, e, next) => {
    // Keep the native invocation result while completing a durable finish for
    // an acknowledged cut before classic Stop can observe the appended row.
    const result = await next(e);
    if (e && e.door === 'hook-context') {
      hookContextFlush = Promise.resolve(result).catch(() => undefined);
      hookContextBinding = hookContextFlush.then(() => reconcileHookCue($));
    }
    if (e && e.door === 'response' && e.message && e.message.role === 'assistant') {
      for (const step of activeSteps.values()) {
        if (!step.active) continue;
        if ((step.agentId ?? null) === (e.agentId ?? null)) {
          step.assistantUuid = typeof e.uuid === 'string' ? e.uuid : step.assistantUuid;
          if (step.cut === true && typeof e.uuid === 'string') {
            try {
              await finishCutRow($, step, e);
            } catch {
              // The native append result remains authoritative.
            }
          }
          break;
        }
      }
    }
    return result;
  });

  on('turn.step', async function* ($, e, next) {
    const step = beginStep(e);
    try {
      if (step.main) {
        if (step.index > 0) {
          step.state = latestState;
          step.allowRepetition = explicitRepetition(latestState?.turn?.userText ?? promptHint);
          await reconcileStep($, step);
        } else {
          const began = await beginBridgeStep($, step);
          if (began !== null) step.reconciled = true;
        }
        step.controller = new AbortController();
        step.signal = step.controller.signal;
        const settings = settingsFrom(step.state ?? latestState);
        if (step.allowRepetition) settings.allowRepetition = true;
        const ports = {
          detectorFactory: createLoopDetector,
          settings,
          signal: step.signal,
          qualification: { structural: true },
          allowCut: async () => {
            /*
             * The matched fetch handler may still be reconciling native rows
             * when the first detector hit arrives. The cut remains forbidden
             * until that admission finishes, but a short bounded wait avoids
             * losing the hit to a scheduling race.
             */
            for (let attempt = 0; attempt < 20 && step.capable !== true; attempt += 1) {
              if (interrupted || step.signal?.aborted === true) return false;
              try {
                await $.clock.sleep(5);
              } catch {
                break;
              }
            }
            if (interrupted || step.signal?.aborted === true) return false;
            if (step.capable !== true) return false;
            return activeMainStep().exclusive === true;
          },
          recordCut: (hit) => recordCutForStep($, step, hit)
        };
        const result = yield* guardStream(e, next, ports);
        step.result = result;
        return result;
      }
      const parts = next(e);
      for await (const chunk of parts) yield chunk;
      const result = await parts.result;
      step.result = result;
      return result;
    } finally {
      endStep(step);
    }
  });

  on('http.fetch', ($, e, next) => handleFetchEvent($, e, next));

  on('turn.complete', async ($, e, next) => {
    const result = await next(e);
    if (e.agentId === undefined || e.agentId === null) {
      const step = stepByTurn.get(e.turnId) ?? null;
      if (step?.rowBinding) await step.rowBinding.catch(() => undefined);
      if (step?.cutFinished !== true) await finishTurn($, e, step);
      await afterTurnComplete($, e);
    }
    return result;
  });

  on('session.stop', ($, e, next) => {
    // Interruption is process-local and must be visible before any await.
    interrupted = true;
    interruptionEpoch += 1;
    for (const step of activeSteps.values()) {
      try {
        step.controller?.abort();
      } catch {
        // An unavailable controller cannot suppress the native Stop.
      }
    }
    const event = {
      type: 'interrupt',
      id: nextEventId('interrupt'),
      reason: 'user interrupted the turn'
    };
    void callBridge($, event).catch(() => undefined);
    return next(e);
  });

  on('session.compact', async ($, e, next) => {
    const owner = compacting !== null;
    const prior = summaryContext;
    if (owner && (e.agentId === undefined || e.agentId === null)) {
      // The owner already set the summary context in compactAndContinue.
    } else if ((e.agentId === undefined || e.agentId === null)
        && engineCapable && activeMainStep().exclusive === true) {
      const info = await $.session.info().catch(() => null);
      const sessionId = sessionIdentity(info?.transcriptPath);
      if (sessionId !== null) {
        summaryContext = {
          sessionId,
          model: lastMainModel,
          stepKey: latestState?.turn?.stepKey ?? `${sessionId}/compact`
        };
      }
    }
    try {
      const result = await next(e);
      if (owner) {
        const info = await $.session.info().catch(() => null);
        const sessionId = sessionIdentity(info?.transcriptPath) ?? 'session';
        const skipped = result && typeof result === 'object' && 'skip' in result;
        const revoked = interrupted || compacting?.epoch !== interruptionEpoch;
        await callBridge($, {
          type: 'compacted',
          id: `compact-handler:${sessionId}:${compacting?.strike ?? 0}`,
          status: skipped || revoked ? 'canceled' : 'completed',
          completed: skipped || revoked ? false : true,
          canceled: skipped || revoked ? true : false,
          error: revoked
            ? 'interrupted before continuation'
            : (skipped ? String(result.skip).slice(0, 240) : null),
          verified: true,
          ownerVerified: true
        });
      }
      return result;
    } catch (error) {
      if (owner) {
        const info = await $.session.info().catch(() => null);
        const sessionId = sessionIdentity(info?.transcriptPath) ?? 'session';
        await callBridge($, {
          type: 'compacted',
          id: `compact-handler-error:${sessionId}:${compacting?.strike ?? 0}`,
          status: 'canceled',
          canceled: true,
          error: String(error?.message ?? error).slice(0, 240),
          verified: true,
          ownerVerified: true
        });
      }
      throw error;
    } finally {
      summaryContext = prior;
    }
  });
}
