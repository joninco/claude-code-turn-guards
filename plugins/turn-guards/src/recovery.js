/*
 * Pure session recovery policy.
 *
 * One transition folds one normalized lifecycle event into the durable session
 * state and returns the action the host may take. The module performs no I/O,
 * keeps no process-global state, and never mutates the caller's values.
 */

import { classifyStall } from './stall.js';
import { nextWork, updateWorklist } from './worklist.js';

const DEFAULT_HOST_CAP = 8;
const INITIAL_ORDINARY = 10;
const MAX_RESETS = 10;
const MAX_CONTINUATIONS = 110;
const MAX_CLOSEOUTS = 2;
const MAX_RECEIPTS = 2048;
const MAX_MARKS = 64;
const MAX_TEXT = 2048;

const GUARDS = Object.freeze(['loop', 'stall', 'stop']);
const LOOP_SIGNATURES = new Set([
  'replacement-glyph', 'micro-frame', 'verbatim', 'short-intent',
  'intent-thrash', 'whitespace-repeat', 'near-duplicate', 'low-diversity',
  'low-novelty', 'tool-input'
]);

function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function clone(value) {
  if (value === null || typeof value !== 'object') return value;
  try {
    return JSON.parse(JSON.stringify(value));
  } catch {
    return null;
  }
}

function stringValue(value) {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function boundedText(value, limit = MAX_TEXT) {
  if (typeof value !== 'string') return null;
  return value.length <= limit ? value : value.slice(0, limit);
}

function integer(value, fallback = 0) {
  return typeof value === 'number' && Number.isFinite(value)
    ? Math.max(0, Math.trunc(value))
    : fallback;
}

function eventSession(event) {
  return stringValue(event?.sessionId ?? event?.session_id);
}

function eventPrompt(event) {
  return stringValue(event?.promptId ?? event?.prompt_id);
}

function eventId(event) {
  const id = event?.id ?? event?.eventId ?? event?.event_id;
  if (typeof id === 'string' && id.length > 0) return id;
  if (typeof id === 'number' && Number.isFinite(id)) return String(id);
  return null;
}

function normalizeEngineAccess(value) {
  if (!isObject(value)) return null;
  const sessionId = stringValue(value.sessionId);
  const promptId = stringValue(value.promptId);
  const stepKey = stringValue(value.stepKey ?? value.step_key);
  const status = stringValue(value.status);
  if (sessionId === null || promptId === null || stepKey === null
      || (status !== 'observed' && status !== 'unobserved')) {
    return null;
  }
  return {sessionId, promptId, stepKey, status};
}

function normalizeSettings(previous) {
  const source = isObject(previous) ? previous : {};
  const settings = isObject(source.settings) ? source.settings : {};
  const normalized = {};
  for (const guard of GUARDS) normalized[guard] = settings[guard] !== false;
  return normalized;
}

function normalizeTurn(previous) {
  const source = isObject(previous) ? previous : {};
  const turn = isObject(source.turn) ? clone(source.turn) : {};
  if (!isObject(turn)) return freshTurn(null);
  turn.promptId = stringValue(turn.promptId);
  turn.logicalPromptId = stringValue(turn.logicalPromptId) ?? turn.promptId;
  turn.previousPromptId = stringValue(turn.previousPromptId);
  turn.stepKey = stringValue(turn.stepKey);
  turn.ready = turn.ready === true;
  turn.terminal = turn.terminal === true;
  turn.loopHits = integer(turn.loopHits);
  turn.stallHits = integer(turn.stallHits);
  turn.compactions = integer(turn.compactions);
  turn.ordinary = integer(turn.ordinary);
  turn.closeouts = Math.min(MAX_CLOSEOUTS, integer(turn.closeouts), integer(turn.continuations));
  turn.resets = integer(turn.resets);
  turn.hostConsecutive = integer(turn.hostConsecutive);
  turn.continuations = integer(turn.continuations);
  turn.neutralFollowup = turn.neutralFollowup === true;
  turn.hostCap = integer(turn.hostCap, DEFAULT_HOST_CAP);
  turn.pending = isObject(turn.pending) ? turn.pending : null;
  turn.pendingCompaction = isObject(turn.pendingCompaction) ? turn.pendingCompaction : null;
  turn.lastStall = isObject(turn.lastStall) ? turn.lastStall : null;
  turn.handlerMissing = turn.handlerMissing === true;
  turn.handoff = isObject(turn.handoff) ? turn.handoff : null;
  turn.lastCue = isObject(turn.lastCue) ? turn.lastCue : null;
  turn.pendingTermination = isObject(turn.pendingTermination) ? turn.pendingTermination : null;
  turn.terminalReason = boundedText(turn.terminalReason, 160);
  if (!Array.isArray(turn.promptIds)) turn.promptIds = turn.promptId ? [turn.promptId] : [];
  turn.suppressed = stringValue(turn.suppressed);
  if (!Array.isArray(turn.credited)) turn.credited = [];
  if (!Array.isArray(turn.pendingCredits)) turn.pendingCredits = [];
  const engineAccess = normalizeEngineAccess(turn.engineAccess);
  if (engineAccess === null) delete turn.engineAccess;
  else turn.engineAccess = engineAccess;
  return turn;
}

function freshTurn(promptId) {
  return {
    promptId: promptId ?? null,
    logicalPromptId: promptId ?? null,
    previousPromptId: null,
    ready: false,
    stepKey: null,
    pending: null,
    pendingCompaction: null,
    terminal: false,
    loopHits: 0,
    stallHits: 0,
    compactions: 0,
    ordinary: 0,
    closeouts: 0,
    resets: 0,
    hostConsecutive: 0,
    continuations: 0,
    neutralFollowup: false,
    hostCap: DEFAULT_HOST_CAP,
    lastStall: null,
    handlerMissing: false,
    handoff: null,
    lastCue: null,
    pendingTermination: null,
    terminalReason: null,
    promptIds: [],
    suppressed: null,
    credited: [],
    pendingCredits: []
  };
}

function emptyState(sessionId, previous) {
  return {
    schema: 1,
    sessionId: sessionId ?? null,
    settings: normalizeSettings(previous),
    worklist: isObject(previous?.worklist) ? clone(previous.worklist) : null,
    marks: Array.isArray(previous?.marks) ? clone(previous.marks) : [],
    receipts: Array.isArray(previous?.receipts) ? clone(previous.receipts) : [],
    turn: freshTurn(null)
  };
}

function normalizeState(previous, sessionId) {
  if (!isObject(previous)) return emptyState(sessionId, null);
  const previousSession = stringValue(previous.sessionId);
  if (previousSession !== null && sessionId !== null && previousSession !== sessionId) {
    return emptyState(sessionId, null);
  }
  const state = {
    schema: 1,
    sessionId: previousSession ?? sessionId ?? null,
    settings: normalizeSettings(previous),
    worklist: isObject(previous.worklist) ? clone(previous.worklist) : null,
    marks: Array.isArray(previous.marks) ? clone(previous.marks).slice(-MAX_MARKS) : [],
    receipts: Array.isArray(previous.receipts) ? clone(previous.receipts).slice(-MAX_RECEIPTS) : [],
    turn: normalizeTurn(previous)
  };
  return state;
}

function budgetOf(state, action = null) {
  const turn = state.turn;
  return {
    ordinary: turn.ordinary,
    resets: turn.resets,
    continuations: turn.continuations,
    absolute: MAX_CONTINUATIONS,
    closeouts: turn.closeouts,
    compactions: turn.compactions,
    loopHits: turn.loopHits,
    stallHits: turn.stallHits,
    hostConsecutive: turn.hostConsecutive,
    hostCap: turn.hostCap,
    kind: action ?? null
  };
}

function noneAction(state, reason = null, acknowledged = false) {
  const action = { kind: 'none', acknowledged: acknowledged === true };
  if (reason !== null) action.reason = reason;
  action.budget = budgetOf(state);
  return action;
}

function boundedReceipts(items) {
  if (!Array.isArray(items)) return [];
  const unique = [];
  const seen = new Set();
  for (let index = items.length - 1; index >= 0 && unique.length < MAX_RECEIPTS; index -= 1) {
    const value = items[index];
    if (typeof value !== 'string' || value.length === 0 || seen.has(value)) continue;
    seen.add(value);
    unique.push(value);
  }
  return unique.reverse();
}

function receiptKey(event, state) {
  const id = eventId(event);
  if (id === null) return null;
  const session = eventSession(event) ?? state.sessionId ?? '';
  const prompt = eventPrompt(event) ?? state.turn.promptId ?? '';
  return `${session}\u0000${prompt}\u0000${id}`;
}

function alreadySeen(state, event) {
  const key = receiptKey(event, state);
  return key !== null && state.receipts.includes(key);
}

function recordReceipt(state, event) {
  const key = receiptKey(event, state);
  if (key === null) return;
  state.receipts.push(key);
  state.receipts = boundedReceipts(state.receipts);
}

/*
 * Durable mark interface shared with bridge registration and request
 * projection:
 *
 * - native-row: {kind,rowUuid,rowIndex,prefixAnchor}. The bridge emits one
 *   only after finding a main model row inside the active prompt.
 * - cue: the bridge's native hook pair, including rowUuid/prefixAnchor,
 *   attachmentUuid/hookRowUuid, the exact action receipt and the boolean
 *   owned/eligible/projectable/evidenceOnly/ambiguous flags. recovery adds
 *   recoveryStepKey only to one exact committed cue for the first later step
 *   in its logical turn.
 * - trim: historical response range, joined to the committed action's
 *   rowUuid/assistantRowUuid, prefixAnchor, rowIndex, stepKey, guard and
 *   trimAt. Native Stop evidence is required; ambiguous or unbound input does
 *   not create this record.
 *
 * A committed cue and its matching trim receive the same recoveryStepKey once:
 * the one later step observed on begin in that logical turn. lastCue carries
 * logicalPromptId, trimAt and signature so an unflushed Stop can be completed
 * from the next begin's native row without treating lastStall as a row mark.
 *
 * Trim records are history and are not retired when the steer cue expires.
 */
function markIdentity(value) {
  const trim = value.kind === 'trim';
  return JSON.stringify([
    value.kind ?? null, value.guard ?? null, value.ownerGuard ?? null,
    value.rowUuid ?? null, value.assistantRowUuid ?? null,
    value.toolUseID ?? null, value.cueReceipt ?? null,
    value.actionReceipt ?? null, value.owned ?? null, value.projectable ?? null,
    value.rowIndex ?? null, value.attachmentUuid ?? null,
    value.hookRowUuid ?? null, value.prefixAnchor ?? null,
    value.messageHash ?? null, trim ? value.stepKey ?? null : null,
    trim ? value.trimAt ?? null : null, trim ? value.at ?? null : null,
    trim ? value.signature ?? null : null
  ]);
}

function addMark(state, mark, sourceEvent = null) {
  if (!isObject(mark)) return null;
  const value = {};
  for (const key of [
    'kind', 'guard', 'ownerGuard', 'at', 'trimAt', 'signature', 'rowUuid',
    'toolUseID', 'rowIndex', 'prefixAnchor', 'position', 'expected',
    'provenance', 'hookCommand', 'cueReceipt', 'receipt', 'stepKey',
    'attachmentUuid', 'hookRowUuid', 'cueRowIndex', 'contextHash',
    'messageHash', 'assistantRowUuid', 'promptId', 'actionReceipt',
    'originReceipt', 'transportReceipt', 'owned', 'eligible', 'projectable',
    'evidenceOnly', 'ambiguous', 'committedPromptId', 'committedStepKey',
    'committedAssistantRowUuid', 'parentRowIndex', 'sourceSessionId',
    'inheritedFromSessionId', 'forkVerified', 'retired', 'logicalPromptId',
    'committedLogicalPromptId', 'assistantRowIndex', 'recoveryStepKey'
  ]) {
    if (mark[key] !== undefined) {
      const raw = typeof mark[key] === 'string' ? boundedText(mark[key]) : mark[key];
      value[key] = clone(raw);
    }
  }
  if (sourceEvent !== null) {
    const step = stringValue(sourceEvent.stepKey);
    if (step !== null && value.stepKey === undefined) value.stepKey = step;
  }
  const identity = markIdentity(value);
  const existing = state.marks.find((item) => isObject(item) && markIdentity(item) === identity);
  if (existing) return existing;
  state.marks.push(value);
  if (state.marks.length > MAX_MARKS) state.marks = state.marks.slice(-MAX_MARKS);
  return value;
}

function nativeRowMarks(event) {
  const candidates = [];
  if (isObject(event?.mark) && event.mark.kind === 'native-row') candidates.push(event.mark);
  if (Array.isArray(event?.marks)) {
    for (const mark of event.marks) {
      if (isObject(mark) && mark.kind === 'native-row') candidates.push(mark);
    }
  }
  return candidates;
}

function nativeRowEvidence(event) {
  const candidates = nativeRowMarks(event);
  const byUuid = new Map();
  let ambiguous = false;
  for (const candidate of candidates) {
    const uuid = stringValue(candidate.rowUuid ?? candidate.assistantRowUuid);
    if (uuid === null) continue;
    const rowIndex = Number.isInteger(candidate.rowIndex) && candidate.rowIndex >= 0
      ? candidate.rowIndex
      : null;
    const prefixAnchor = stringValue(candidate.prefixAnchor);
    const messageHash = stringValue(candidate.messageHash);
    const prior = byUuid.get(uuid);
    if (prior === undefined) {
      byUuid.set(uuid, {rowUuid: uuid, rowIndex, prefixAnchor, messageHash});
      continue;
    }
    if ((prior.rowIndex !== null && rowIndex !== null && prior.rowIndex !== rowIndex)
        || (prior.prefixAnchor !== null && prefixAnchor !== null
          && prior.prefixAnchor !== prefixAnchor)
        || (prior.messageHash !== null && messageHash !== null
          && prior.messageHash !== messageHash)) {
      ambiguous = true;
    }
    prior.rowIndex ??= rowIndex;
    prior.prefixAnchor ??= prefixAnchor;
    prior.messageHash ??= messageHash;
  }
  if (ambiguous || byUuid.size > 1) return null;

  const declaredUuid = stringValue(
    event?.rowUuid ?? event?.row_uuid ?? event?.assistantRowUuid ?? event?.assistant_row_uuid
  );
  const declaredIndex = Number.isInteger(event?.rowIndex) && event.rowIndex >= 0
    ? event.rowIndex
    : Number.isInteger(event?.assistantRowIndex) && event.assistantRowIndex >= 0
      ? event.assistantRowIndex
      : null;
  if (declaredUuid !== null) {
    if (byUuid.size === 1 && !byUuid.has(declaredUuid)) return null;
    if (byUuid.size === 0) {
      return {
        rowUuid: declaredUuid,
        rowIndex: declaredIndex,
        prefixAnchor: null,
        messageHash: null
      };
    }
  }
  if (byUuid.size !== 1) return null;
  const value = byUuid.values().next().value;
  if (value.rowIndex !== null && declaredIndex !== null && value.rowIndex !== declaredIndex) {
    return null;
  }
  if (value.rowIndex === null) value.rowIndex = declaredIndex;
  return value;
}

function trimOffset(value) {
  return Number.isSafeInteger(value) && value >= 0
    ? value
    : null;
}

function trimOffsetFrom(stall, mark) {
  return trimOffset(stall?.trimAt)
    ?? trimOffset(mark?.trimAt)
    ?? trimOffset(mark?.at);
}

function validTrimOffset(trimAt, text) {
  if (trimAt === null || trimAt < 0) return false;
  return typeof text !== 'string' || trimAt <= text.length;
}

function trimSourceFor(candidate, state) {
  if (candidate?.kind === 'loop') {
    return {
      guard: 'loop',
      stepKey: candidate.pending.stepKey,
      trimAt: trimOffsetFrom(null, candidate.pending.mark),
      cueReceipt: candidate.pending.cueReceipt,
      signature: candidate.pending.signature,
      mark: candidate.pending.mark
    };
  }
  if (candidate?.kind === 'stall') {
    const stall = candidate.stall ?? candidate.pending;
    return {
      guard: 'stall',
      stepKey: stall.stepKey ?? state.turn.stepKey,
      trimAt: stall.trimAt,
      signature: stall.signature,
      mark: stall.mark
    };
  }
  return null;
}

// A verified handoff keeps the original prompt as this turn's logical source.
// Return it only while the handoff's logical source and physical target agree.
function verifiedHandoffSource(state) {
  const handoff = state.turn.handoff;
  if (!isObject(handoff) || handoff.verified !== true || handoff.consumed === true) return null;
  const from = stringValue(handoff.from);
  const to = stringValue(handoff.to);
  const logical = stringValue(state.turn.logicalPromptId);
  const prompt = stringValue(state.turn.promptId);
  if (from === null || from !== logical) return null;
  if (to === null || to !== prompt) return null;
  return from;
}

function commitTrimMark(state, event, source) {
  const guard = source?.guard;
  if (!['loop', 'stall'].includes(guard) || state.settings[guard] === false) return null;
  const stepKey = stringValue(source.stepKey);
  const actionReceipt = stringValue(source.actionReceipt);
  const trimAt = trimOffset(source.trimAt) ?? trimOffsetFrom(source.stall, source.mark);
  if (stepKey === null || actionReceipt === null) return null;
  if (!validTrimOffset(trimAt, source.text ?? event?.text)) return null;
  const native = nativeRowEvidence(event);
  if (native === null) return null;

  const sourceMark = isObject(source.mark) ? source.mark : null;
  const cueReceipt = stringValue(source.cueReceipt ?? sourceMark?.cueReceipt);
  const sourcePrompt = stringValue(source.promptId) ?? state.turn.promptId;
  const sourceLogical = stringValue(source.logicalPromptId)
    ?? stringValue(state.turn.logicalPromptId)
    ?? sourcePrompt;
  const existing = state.marks.find((mark) => {
    if (!isObject(mark) || mark.kind !== 'trim' || mark.guard !== guard) return false;
    if (mark.actionReceipt === actionReceipt) return true;
    if (cueReceipt !== null && mark.cueReceipt === cueReceipt) return true;
    if (mark.stepKey !== stepKey) return false;
    const markOffset = trimOffsetFrom(null, mark);
    if (markOffset !== trimAt) return false;
    return mark.rowUuid === undefined || mark.rowUuid === null || mark.rowUuid === native.rowUuid;
  });

  const patch = {
    kind: 'trim',
    guard,
    ownerGuard: guard,
    rowUuid: native.rowUuid,
    assistantRowUuid: native.rowUuid,
    rowIndex: native.rowIndex ?? (Number.isInteger(sourceMark?.rowIndex) ? sourceMark.rowIndex : null),
    position: native.rowIndex ?? (Number.isInteger(sourceMark?.position) ? sourceMark.position : null),
    prefixAnchor: native.prefixAnchor ?? sourceMark?.prefixAnchor,
    messageHash: native.messageHash ?? sourceMark?.messageHash
      ?? native.prefixAnchor ?? sourceMark?.prefixAnchor,
    trimAt,
    at: trimAt,
    signature: stringValue(source.signature ?? sourceMark?.signature),
    stepKey,
    promptId: sourcePrompt,
    logicalPromptId: sourceLogical,
    sourceSessionId: state.sessionId,
    actionReceipt,
    originReceipt: actionReceipt,
    cueReceipt,
    committedPromptId: sourcePrompt,
    committedLogicalPromptId: sourceLogical,
    committedStepKey: stepKey,
    committedAssistantRowUuid: native.rowUuid,
    owned: true,
    eligible: true,
    projectable: true,
    evidenceOnly: false,
    ambiguous: false,
    provenance: stringValue(sourceMark?.provenance) ?? 'committed-native-trim'
  };
  if (typeof sourceMark?.expected === 'string') patch.expected = sourceMark.expected;

  if (existing) {
    const existingRow = stringValue(existing.rowUuid ?? existing.assistantRowUuid);
    const existingTrim = trimOffsetFrom(null, existing);
    const existingStep = stringValue(existing.stepKey);
    if ((existingRow !== null && existingRow !== native.rowUuid)
        || (existingTrim !== null && existingTrim !== trimAt)
        || (existingStep !== null && existingStep !== stepKey)) {
      return null;
    }
    for (const [key, value] of Object.entries(patch)) {
      if (value !== undefined && value !== null) existing[key] = clone(value);
    }
    return existing;
  }
  return addMark(state, patch, event);
}

function committedCueMatchesTurn(state, cue, step) {
  if (!isObject(cue) || cue.kind !== 'cue') return false;
  if (cue.retired === true || cue.ambiguous === true || cue.evidenceOnly === true) return false;
  if (cue.owned !== true || cue.eligible !== true || cue.projectable !== true
      || cue.evidenceOnly !== false) return false;
  const guard = stringValue(cue.guard);
  const ownerGuard = stringValue(cue.ownerGuard);
  if (!GUARDS.includes(guard) || ownerGuard !== guard) return false;
  if (state.settings[guard] === false) return false;
  for (const value of [cue.sourceSessionId, cue.inheritedFromSessionId]) {
    const sourceSession = stringValue(value);
    if (sourceSession !== null && sourceSession !== state.sessionId) return false;
  }
  const receipt = stringValue(cue.actionReceipt ?? cue.cueReceipt ?? cue.originReceipt);
  const cueStep = stringValue(cue.stepKey);
  const committedStep = stringValue(cue.committedStepKey);
  if (cueStep !== null && committedStep !== null && cueStep !== committedStep) return false;
  const sourceStep = committedStep ?? cueStep;
  if (receipt === null || sourceStep === null || step === null || sourceStep === step) return false;
  if (cueStep !== null && cueStep === step) return false;

  const last = state.turn.lastCue;
  if (!isObject(last)) return false;
  const cuePrompt = stringValue(cue.promptId);
  const committedPrompt = stringValue(cue.committedPromptId) ?? cuePrompt;
  const currentPrompt = stringValue(state.turn.promptId);
  const lastPrompt = stringValue(last.promptId);
  if (lastPrompt === null || committedPrompt === null || committedPrompt !== lastPrompt) return false;
  if (currentPrompt !== lastPrompt && verifiedHandoffSource(state) !== lastPrompt) return false;
  if (cuePrompt !== null && cuePrompt !== currentPrompt && cuePrompt !== lastPrompt) return false;
  if (stringValue(last.actionReceipt) !== receipt) return false;
  if (stringValue(last.guard) !== guard) return false;
  if (stringValue(last.stepKey) !== sourceStep) return false;
  const lastRow = stringValue(last.assistantRowUuid);
  const cueRow = stringValue(cue.assistantRowUuid ?? cue.committedAssistantRowUuid);
  if (lastRow !== null && cueRow !== null && lastRow !== cueRow) return false;
  const cueAssistantRow = stringValue(cue.assistantRowUuid);
  const cueCommittedRow = stringValue(cue.committedAssistantRowUuid);
  if (cueAssistantRow !== null && cueCommittedRow !== null
      && cueAssistantRow !== cueCommittedRow) return false;
  if (last.logicalPromptId !== undefined && state.turn.logicalPromptId !== null
      && stringValue(last.logicalPromptId) !== state.turn.logicalPromptId) return false;
  if (cue.committedLogicalPromptId !== undefined && cue.committedLogicalPromptId !== null
      && cue.committedLogicalPromptId !== state.turn.logicalPromptId) return false;
  return true;
}

function bindRecoveryStep(state, cues, step) {
  if (step === null || state.turn.terminal) return;
  const unique = new Map();
  for (const cue of cues) {
    if (!committedCueMatchesTurn(state, cue, step)) continue;
    unique.set(markIdentity(cue), cue);
  }
  if (unique.size !== 1) return;
  const cue = unique.values().next().value;
  const boundedStep = cue.recoveryStepKey;
  const receipt = stringValue(cue.actionReceipt ?? cue.cueReceipt ?? cue.originReceipt);
  const guard = stringValue(cue.guard ?? cue.ownerGuard);
  const destination = boundedStep !== undefined && boundedStep !== null ? boundedStep : step;
  if (boundedStep === undefined || boundedStep === null) cue.recoveryStepKey = step;
  for (const mark of state.marks) {
    if (!isObject(mark) || mark.kind !== 'trim' || mark.retired === true) continue;
    if (mark.guard === guard && mark.actionReceipt === receipt
        && (mark.recoveryStepKey === undefined || mark.recoveryStepKey === null)) {
      mark.recoveryStepKey = destination;
    }
  }
}

function originOf(event) {
  const raw = event?.origin;
  if (typeof raw === 'string') return raw.toLowerCase();
  if (isObject(raw) && typeof raw.kind === 'string') return raw.kind.toLowerCase();
  for (const value of [event?.source, event?.promptSource, event?.prompt_source, event?.turnOrigin]) {
    if (typeof value === 'string' && value.length > 0) return value.toLowerCase();
  }
  return '';
}

function isPluginOrigin(event) {
  return originOf(event) === 'plugin' || originOf(event) === 'mod' || originOf(event) === 'system';
}

function isGenuinePrompt(event) {
  const origin = originOf(event);
  if (origin === 'plugin' || origin === 'mod' || origin === 'system') return false;
  return true;
}

function resetBudget(turn) {
  turn.ordinary = INITIAL_ORDINARY;
  turn.closeouts = 0;
  turn.resets = 0;
  turn.continuations = 0;
  turn.hostConsecutive = 0;
  turn.loopHits = 0;
  turn.stallHits = 0;
  turn.compactions = 0;
  turn.credited = [];
  turn.pendingCredits = [];
  turn.terminalReason = null;
}

function handlePrompt(state, event) {
  const incoming = eventPrompt(event) ?? state.turn.promptId;
  const pluginOrigin = isPluginOrigin(event);
  const plugin = pluginOrigin && event.verified !== false;
  const genuine = (pluginOrigin && !plugin) || (!pluginOrigin && isGenuinePrompt(event));
  const oldPrompt = state.turn.promptId;
  const oldLogical = state.turn.logicalPromptId ?? oldPrompt;
  const changed = incoming !== null && incoming !== oldPrompt;

  if (oldPrompt === null) {
    if (state.turn.terminal && plugin) {
      return noneAction(state, 'terminal recovery state');
    }
    delete state.turn.engineAccess;
    turnStart:
    {
      state.turn.promptId = incoming;
      state.turn.logicalPromptId = incoming;
      state.turn.ordinary = INITIAL_ORDINARY;
      state.turn.closeouts = 0;
      state.turn.resets = 0;
      state.turn.continuations = 0;
      state.turn.hostConsecutive = 0;
      state.turn.loopHits = 0;
      state.turn.stallHits = 0;
      state.turn.compactions = 0;
      state.turn.terminal = false;
      state.turn.pending = null;
      state.turn.pendingCompaction = null;
      state.turn.lastStall = null;
      state.turn.handoff = null;
      state.turn.handlerMissing = false;
      state.turn.pendingTermination = null;
      state.turn.terminalReason = null;
      state.turn.lastCue = null;
    }
  } else if (changed) {
    delete state.turn.engineAccess;
    state.turn.previousPromptId = oldPrompt;
    if (plugin) {
      const canceled = state.turn.handoffCanceled === true;
      state.turn.promptId = incoming;
      if (!canceled) {
        const from = stringValue(event.handoffFrom ?? event.handoff_from) ?? oldLogical ?? oldPrompt;
        state.turn.logicalPromptId = from ?? incoming;
        state.turn.handoff = {
          from: from ?? null,
          to: incoming,
          verified: event.verified !== false,
          consumed: false
        };
      } else {
        state.turn.logicalPromptId = oldLogical ?? incoming;
        state.turn.handoff = null;
      }
      state.turn.pending = null;
      state.turn.pendingCompaction = null;
      state.turn.lastStall = null;
      const cueSource = stringValue(state.turn.lastCue?.logicalPromptId)
        ?? stringValue(state.turn.lastCue?.promptId);
      // Keep a paid cue through a verified handoff so the first new step can
      // bind its destination once. A canceled or foreign handoff cannot.
      if (canceled || verifiedHandoffSource(state) === null
          || cueSource !== state.turn.handoff?.from) {
        state.turn.lastCue = null;
      }
      state.turn.neutralFollowup = false;
      state.turn.handoffCanceled = false;
    } else if (genuine) {
      state.turn.promptId = incoming;
      state.turn.logicalPromptId = incoming;
      resetBudget(state.turn);
      state.turn.terminal = false;
      state.turn.pending = null;
      state.turn.pendingCompaction = null;
      state.turn.lastStall = null;
      state.turn.handoff = null;
      state.turn.handoffCanceled = false;
      state.turn.handlerMissing = false;
      state.turn.pendingTermination = null;
      state.turn.stepKey = null;
      state.turn.neutralFollowup = false;
      state.turn.lastCue = null;
    } else {
      state.turn.promptId = incoming;
    }
  } else if (genuine && state.turn.terminal) {
    delete state.turn.engineAccess;
    resetBudget(state.turn);
    state.turn.terminal = false;
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    state.turn.lastStall = null;
    state.turn.handoffCanceled = false;
    state.turn.pendingTermination = null;
    state.turn.lastCue = null;
    state.turn.neutralFollowup = false;
  } else if (genuine) {
    delete state.turn.engineAccess;
  }

  if (incoming !== null) {
    if (!Array.isArray(state.turn.promptIds)) state.turn.promptIds = [];
    if (!state.turn.promptIds.includes(incoming)) state.turn.promptIds.push(incoming);
    if (state.turn.promptIds.length > 16) state.turn.promptIds = state.turn.promptIds.slice(-16);
  }

  if (event.toolsAvailable === true) state.turn.toolsAvailable = true;
  if (event.main === true) state.turn.main = true;
  if (typeof event.stepKey === 'string' && event.stepKey !== '') state.turn.stepKey = event.stepKey;
  state.turn.ready = event.ready === true;
  if (state.turn.ready) {
    state.turn.handlerMissing = false;
    state.turn.pendingTermination = null;
  } else if (event.handlerMissing === true || event.reason === 'stop-handler-missing') {
    state.turn.handlerMissing = true;
    state.turn.pendingTermination = {
      reason: boundedText(event.reason) ?? 'stop-handler-missing',
      promptId: state.turn.promptId,
      stepKey: state.turn.stepKey
    };
  }
  return noneAction(state);
}

function beginCompletesLastCue(state, event, lastCue, step) {
  if (!isObject(lastCue) || !['loop', 'stall'].includes(lastCue.guard)) return false;
  const pendingStep = stringValue(lastCue.stepKey);
  if (step === null || pendingStep === null) return false;
  const currentPrompt = stringValue(state.turn.promptId);
  const incomingPrompt = eventPrompt(event);
  if (currentPrompt === null) return false;
  if (incomingPrompt !== null && incomingPrompt !== currentPrompt) return false;
  const sourceSession = stringValue(lastCue.sourceSessionId);
  if (sourceSession !== null && sourceSession !== state.sessionId) return false;
  const logical = stringValue(state.turn.logicalPromptId);
  const pendingLogical = stringValue(lastCue.logicalPromptId);
  if (logical !== null && pendingLogical !== null && logical !== pendingLogical) return false;
  const pendingPrompt = stringValue(lastCue.promptId);
  const handoff = verifiedHandoffSource(state);
  const onHandoffTarget = handoff !== null
    && handoff === pendingLogical
    && currentPrompt === stringValue(state.turn.handoff?.to)
    && (pendingPrompt === null || pendingPrompt === handoff);
  const expectedRow = stringValue(lastCue.assistantRowUuid ?? lastCue.committedAssistantRowUuid);
  if (expectedRow !== null) {
    const native = nativeRowEvidence(event);
    if (native === null || native.rowUuid !== expectedRow) return false;
  }
  if (step === pendingStep) {
    return currentPrompt === pendingPrompt || onHandoffTarget;
  }
  return onHandoffTarget;
}

function mainActor(event) {
  const actor = event.agentId ?? event.agent_id;
  return actor === undefined || actor === null || actor === '' || actor === 'main';
}

// A main begin commits one step. Only an observed marker for that same step
// survives a repeated begin; every other main step starts unobserved.
function beginEngineAccess(state, event, step) {
  const session = eventSession(event);
  const prompt = eventPrompt(event);
  if (state.turn.main !== true || !mainActor(event) || step === null
      || session === null || session !== state.sessionId || prompt === null
      || (state.turn.promptId !== null && prompt !== state.turn.promptId)) {
    return;
  }
  const current = state.turn.engineAccess;
  if (isObject(current) && current.status === 'observed'
      && current.sessionId === session && current.promptId === prompt
      && current.stepKey === step) {
    return;
  }
  state.turn.engineAccess = {
    sessionId: session,
    promptId: prompt,
    stepKey: step,
    status: 'unobserved'
  };
}

function handleBegin(state, event) {
  const incomingCues = [];
  const addIncoming = (mark) => {
    const stored = addMark(state, mark, event);
    if (stored !== null && stored.kind === 'cue' && !incomingCues.includes(stored)) {
      incomingCues.push(stored);
    }
  };
  if (isObject(event.mark)) addIncoming(event.mark);
  if (Array.isArray(event.marks)) {
    for (const mark of event.marks) addIncoming(mark);
  }
  const step = stringValue(event.stepKey ?? event.step_key);

  const lastCue = state.turn.lastCue;
  if (beginCompletesLastCue(state, event, lastCue, step)) {
    commitTrimMark(state, event, {
      guard: lastCue.guard,
      stepKey: lastCue.stepKey,
      trimAt: lastCue.trimAt,
      actionReceipt: lastCue.actionReceipt,
      cueReceipt: lastCue.cueReceipt,
      signature: lastCue.signature,
      promptId: lastCue.promptId,
      logicalPromptId: lastCue.logicalPromptId,
      text: event.text
    });
  }
  bindRecoveryStep(state, incomingCues, step);

  if (step !== null) {
    if (state.turn.pending !== null && state.turn.pending.stepKey !== step) {
      state.turn.pending = null;
    }
    state.turn.stepKey = step;
  }
  state.turn.toolsAvailable = event.toolsAvailable === true;
  state.turn.structured = event.structured === true;
  state.turn.main = event.main !== false;
  state.turn.compactionSupported = event.compactionSupported === true
    || event.compaction === true
    || event.interactive === true;
  state.turn.lastStall = null;
  state.turn.suppressed = null;
  if (Number.isInteger(event.hostCap) && event.hostCap >= 0) {
    state.turn.hostCap = event.hostCap;
  }
  beginEngineAccess(state, event, step);
  return noneAction(state);
}

function engineAccessRequired(event) {
  return event.managedEngineAccessRequired === true
    || event.managed_engine_access_required === true;
}

function observedEngineAccess(state, event) {
  const access = state.turn.engineAccess;
  const session = eventSession(event);
  const prompt = eventPrompt(event);
  const step = stringValue(event.stepKey ?? event.step_key);
  return isObject(access)
    && access.status === 'observed'
    && state.turn.main === true
    && event.main !== false
    && mainActor(event)
    && session !== null && session === state.sessionId
    && session === access.sessionId
    && prompt !== null && prompt === state.turn.promptId
    && prompt === access.promptId
    && step !== null && step === state.turn.stepKey
    && step === access.stepKey;
}

// Registration can promote only the existing marker with the exact ids.
function handleEngineAccess(state, event) {
  const session = eventSession(event);
  const prompt = eventPrompt(event);
  const step = stringValue(event.stepKey ?? event.step_key);
  const current = state.turn.engineAccess;
  const promptMatches = prompt !== null
    && (prompt === state.turn.promptId
      || (state.turn.promptId === null && isObject(current) && current.promptId === prompt));
  if (event.main !== true || !mainActor(event) || event.status !== 'observed'
      || session === null || prompt === null || step === null
      || session !== state.sessionId || !promptMatches
      || step !== state.turn.stepKey || state.turn.main !== true
      || !isObject(current) || current.sessionId !== session
      || current.promptId !== prompt || current.stepKey !== step) {
    return noneAction(state);
  }
  state.turn.engineAccess = {
    sessionId: session,
    promptId: prompt,
    stepKey: step,
    status: 'observed'
  };
  return noneAction(state);
}

function qualifiedLoopSignature(signature) {
  return typeof signature === 'string' && LOOP_SIGNATURES.has(signature);
}

function handleCut(state, event) {
  const step = stringValue(event.stepKey ?? event.step_key) ?? state.turn.stepKey;
  const prompt = eventPrompt(event);
  const baseActive = step !== null && state.turn.stepKey === step
    && (prompt === null || state.turn.promptId === prompt)
    && state.turn.ready === true
    && state.turn.handlerMissing !== true
    && state.turn.main !== false
    && event.main !== false
    && event.capable === true
    && qualifiedLoopSignature(event.signature);
  if (baseActive && state.settings.loop === false) {
    state.turn.suppressed = 'loop';
  }
  const active = baseActive && state.settings.loop !== false;

  if (!active || state.turn.pending !== null || state.turn.terminal) {
    return noneAction(state, null, false);
  }

  const mark = isObject(event.mark) ? clone(event.mark) : null;
  const cueReceipt = stringValue(event.cueReceipt ?? event.receipt)
    ?? `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:${eventId(event) ?? 'cut'}`;
  state.turn.loopHits += 1;
  state.turn.pending = {
    kind: 'loop',
    guard: 'loop',
    stepKey: step,
    signature: event.signature,
    mark,
    cueReceipt
  };
  state.turn.neutralFollowup = false;
  if (mark !== null) {
    addMark(state, {...mark, cueReceipt, stepKey: step}, event);
  }
  return noneAction(state, null, true);
}

function finishStall(event, turn) {
  if (event.synthetic === true || event.summary === true || event.structured === true
      || event.waiting === true || event.aborted === true || event.error === true) {
    return null;
  }
  const explicitStall = isObject(event.stall);
  let candidate = explicitStall ? clone(event.stall) : null;
  if (candidate === null) {
    candidate = classifyStall({
      text: event.text,
      stopReason: event.stopReason ?? event.stop_reason,
      toolCount: event.toolCount ?? event.tool_count,
      aborted: event.aborted,
      error: event.error,
      summary: event.summary,
      afterCompact: event.afterCompact ?? event.after_compact,
      neutralFollowup: turn.neutralFollowup,
      structured: event.structured,
      synthetic: event.synthetic,
      waiting: event.waiting
    });
  }
  if (!isObject(candidate)) return null;
  const signature = stringValue(candidate.signature);
  if (signature === null) return null;
  if (!explicitStall && turn.neutralFollowup === true && candidate.definite !== true) {
    return null;
  }
  return {
    signature,
    trimAt: Number.isFinite(candidate.trimAt) ? candidate.trimAt : null,
    definite: candidate.definite === true,
    steer: boundedText(candidate.steer),
    stepKey: stringValue(event.stepKey ?? event.step_key) ?? turn.stepKey,
    mark: isObject(event.mark) ? clone(event.mark) : null
  };
}

function handleFinish(state, event) {
  const step = stringValue(event.stepKey ?? event.step_key);
  if (step !== null && state.turn.stepKey !== null && step !== state.turn.stepKey) {
    return noneAction(state);
  }
  if (event.aborted === true || event.error === true) {
    state.turn.terminal = true;
    state.turn.terminalReason = event.error === true ? 'provider-failure' : 'turn-aborted';
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    state.turn.lastStall = null;
    state.turn.lastCue = null;
    state.turn.pendingTermination = null;
    state.turn.handoffCanceled = true;
    return noneAction(state, 'step aborted or failed');
  }
  if (event.waiting === true) {
    state.turn.pending = null;
    state.turn.lastStall = null;
    return noneAction(state);
  }
  state.turn.lastStall = finishStall(event, state.turn);
  if (state.turn.lastStall !== null) {
    state.turn.lastStall.stepKey = step ?? state.turn.stepKey;
    if (state.settings.stall === false) state.turn.suppressed = 'stall';
    if (state.settings.stall !== false && isObject(event.mark)) addMark(state, event.mark, event);
  }
  state.turn.finishedStep = step ?? state.turn.stepKey;
  return noneAction(state);
}

function creditStatus(value) {
  return typeof value === 'string'
    ? value.trim().toLowerCase().replace(/[\s-]+/g, '_')
    : '';
}

function recordToolCredit(state, event) {
  if (event.name !== 'TaskUpdate' || !isObject(event.result)) return;
  if (event.result.success !== true || event.shared === true) return;
  const worklist = state.worklist;
  if (!isObject(worklist) || worklist.verified !== true || worklist.shared === true) return;
  if (!Array.isArray(worklist.items)) return;
  const taskId = event.result.taskId ?? event.input?.taskId;
  if (typeof taskId !== 'string' && typeof taskId !== 'number') return;
  const id = String(taskId);
  const item = worklist.items.find((value) => value && String(value.id) === id);
  if (!item) return;
  const active = new Set(['pending', 'in_progress', 'open', 'todo', 'not_started', 'active', 'started', 'working']);
  const completed = new Set(['completed', 'complete', 'done']);
  const previousStatus = creditStatus(item.status);
  if (!active.has(previousStatus)) return;
  const change = isObject(event.result.statusChange) ? event.result.statusChange : null;
  const from = creditStatus(change?.from);
  if (from !== '' && !active.has(from)) return;
  const to = creditStatus(change?.to ?? event.input?.status);
  if (!completed.has(to)) return;
  const fields = Array.isArray(event.result.updatedFields) ? event.result.updatedFields : [];
  if (change === null && !fields.includes('status')) return;
  if (!Array.isArray(state.turn.pendingCredits)) state.turn.pendingCredits = [];
  const credit = {taskId: id, promptId: state.turn.promptId};
  if (!state.turn.pendingCredits.some((value) => isObject(value)
      && String(value.taskId) === id && value.promptId === credit.promptId)) {
    state.turn.pendingCredits.push(credit);
  }
  if (state.turn.pendingCredits.length > 64) state.turn.pendingCredits = state.turn.pendingCredits.slice(-64);
}

function handleTool(state, event) {
  if (event.agentId !== undefined && event.agentId !== null && event.agentId !== ''
      && event.agentId !== 'main') {
    return noneAction(state);
  }
  if (event.main === false) return noneAction(state);
  recordToolCredit(state, event);
  const next = updateWorklist(state.worklist, event);
  if (isObject(next)) {
    state.worklist = next;
    if (event.shared === true || event.ownerUnproven === true) state.worklist.shared = true;
  }
  state.turn.hostConsecutive = 0;
  return noneAction(state);
}

function handleSnapshot(state, event) {
  if (event.agentId !== undefined && event.agentId !== null && event.agentId !== ''
      && event.agentId !== 'main') {
    return noneAction(state);
  }
  if (event.main === false) return noneAction(state);
  const next = updateWorklist(state.worklist, {
    type: 'snapshot',
    id: eventId(event) ?? undefined,
    promptId: eventPrompt(event),
    sessionId: eventSession(event),
    items: event.items ?? event.tasks,
    shared: event.shared === true,
    owner: event.owner,
    agentId: event.agentId
  });
  if (!isObject(next)) return noneAction(state);
  if (event.authoritative === false || event.verified === false || event.shared === true) {
    next.verified = false;
  }
  // A read reconciles the observed list but cannot establish a mutation or a
  // user intent in the current turn. Confirmed native mutations record
  // freshness; nextWork separately accepts an affirmative continuation.
  state.worklist = next;
  return noneAction(state);
}

function handleCompacted(state, event) {
  const status = String(event.status ?? '').toLowerCase();
  const error = String(event.error ?? event.message ?? '');
  if (/compaction canceled|compaction cancelled/i.test(error)
      || status === 'canceled' || status === 'cancelled' || status === 'failed'
      || status === 'error' || event.canceled === true || event.cancelled === true) {
    state.turn.pendingCompaction = null;
    if (/compaction canceled|compaction cancelled/i.test(error)) {
      state.turn.handoffCanceled = true;
    }
    return noneAction(state, 'compaction canceled');
  }
  const completed = event.completed === true || status === 'completed' || status === 'complete'
    || status === 'done' || event.skip === false;
  if (completed) {
    const verified = event.verified !== false && event.ownerVerified !== false;
    if (verified && state.turn.pendingCompaction !== null) {
      state.turn.compactions = Math.min(2, state.turn.compactions + 1);
      state.turn.pendingCompaction = null;
      state.turn.pending = null;
      state.turn.lastStall = null;
      state.turn.lastCue = null;
      for (const mark of state.marks) {
        if (isObject(mark) && mark.kind === 'cue') {
          mark.retired = true;
        }
      }
      if (state.turn.handoff !== null) state.turn.handoff.consumed = true;
    }
  }
  return noneAction(state);
}

function stopContext(state, event) {
  return {
    sessionId: state.sessionId,
    promptId: state.turn.promptId,
    userText: state.turn.userText,
    owner: event.owner,
    assignee: event.assignee,
    agentId: event.agentId,
    actor: event.actor,
    scope: event.scope,
    toolsAvailable: state.turn.toolsAvailable === true,
    main: state.turn.main !== false,
    structured: state.turn.structured === true,
    shared: event.shared === true || state.worklist?.shared === true,
    compactions: state.turn.compactions,
    aborted: event.aborted === true,
    error: event.error === true,
    waiting: event.waiting === true,
    userWaiting: event.userWaiting === true,
    compaction: state.turn.compactionSupported === true && state.turn.pendingCompaction !== null
  };
}

function grantCompletionBudget(state, work) {
  if (!isObject(work) || !Array.isArray(work.completedIds)) return 0;
  const taskIds = [];
  for (const value of state.turn.pendingCredits) {
    if (!isObject(value) || value.promptId !== state.turn.promptId) continue;
    const id = value.taskId === undefined || value.taskId === null ? null : String(value.taskId);
    if (id !== null && !taskIds.includes(id)) taskIds.push(id);
  }
  for (const value of work.completedIds) {
    const id = value === undefined || value === null ? null : String(value);
    if (id !== null && !taskIds.includes(id)) taskIds.push(id);
  }
  let granted = 0;
  for (const id of taskIds) {
    if (!Array.isArray(state.turn.credited)) state.turn.credited = [];
    if (state.turn.credited.includes(id)) continue;
    if (state.turn.resets >= MAX_RESETS) break;
    state.turn.credited.push(id);
    state.turn.resets += 1;
    state.turn.ordinary += 10;
    granted += 1;
  }
  if (state.turn.credited.length > 256) state.turn.credited = state.turn.credited.slice(-256);
  return granted;
}

function strikeAction(state, guard, strike, event) {
  if (strike >= 9) {
    state.turn.terminal = true;
    state.turn.terminalReason = `strike-limit:${guard}`;
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    return {
      kind: 'halt',
      guard,
      reason: `${guard} recovery reached strike ${strike}; terminated the bounded recovery ladder; loop=${state.turn.loopHits} stall=${state.turn.stallHits} continuations=${state.turn.continuations}.`,
      steer: `Recovery halted after ${guard} strike ${strike}; report the open item and remaining work.`,
      budget: budgetOf(state, guard)
    };
  }
  if (strike === 3 || strike === 6) {
    if (state.turn.compactionSupported === true && state.turn.compactions < 2) {
      state.turn.pendingCompaction = {
        guard,
        strike,
        stepKey: state.turn.stepKey,
        cueReceipt: `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:compact:${strike}`
      };
      return {
        kind: 'compact',
        guard,
        reason: `${guard} recovery reached strike ${strike}; compact the session before continuing.`,
        steer: 'Compact the session at this safe boundary, then continue the open work.',
        budget: budgetOf(state, guard)
      };
    }
    state.turn.terminal = true;
    state.turn.terminalReason = `compaction-unavailable:${guard}`;
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    return {
      kind: 'halt',
      guard,
      reason: `${guard} recovery reached strike ${strike}, but a safe compaction is unsupported or exhausted; halt visibly; loop=${state.turn.loopHits} stall=${state.turn.stallHits} continuations=${state.turn.continuations}.`,
      steer: 'Recovery halted because safe compaction is unavailable; report the open item.',
      budget: budgetOf(state, guard)
    };
  }
  return null;
}

function continuationAllowed(state, event) {
  const turn = state.turn;
  const cap = Number.isInteger(event.hostCap) && event.hostCap >= 0
    ? event.hostCap
    : turn.hostCap;
  turn.hostCap = Number.isInteger(cap) ? cap : DEFAULT_HOST_CAP;
  if (Number.isInteger(event.hostConsecutive) && event.hostConsecutive >= 0) {
    turn.hostConsecutive = event.hostConsecutive;
  } else if (event.stopHookActive === true && !Number.isInteger(turn.hostConsecutive)) {
    turn.hostConsecutive = 0;
  }
  if (turn.hostConsecutive >= turn.hostCap) return {allowed: false, reason: 'host-cap'};
  if (turn.continuations >= MAX_CONTINUATIONS) return {allowed: false, reason: 'absolute'};
  const closeoutsLeft = Math.max(0, MAX_CLOSEOUTS - turn.closeouts);
  // Reserve two model-facing closeout requests inside both active ceilings.
  if (turn.ordinary > 0) {
    const hostOrdinaryLimit = turn.hostCap <= 0
      ? 0
      : Math.max(1, turn.hostCap - closeoutsLeft);
    const absoluteOrdinaryLimit = Math.max(1, MAX_CONTINUATIONS - closeoutsLeft);
    if (turn.hostConsecutive < hostOrdinaryLimit
        && turn.continuations < absoluteOrdinaryLimit) {
      return {allowed: true, closeout: false, reason: null};
    }
  }
  if (closeoutsLeft > 0) return {allowed: true, closeout: true, reason: null};
  return {allowed: false, reason: 'closeout'};
}

function haltForLimit(state, reason, openItem) {
  state.turn.terminal = true;
  state.turn.pending = null;
  state.turn.pendingCompaction = null;
  const item = openItem === null || openItem === undefined ? 'none' : String(openItem);
  let detail;
  let code;
  if (reason === 'host-cap') {
    detail = `native Stop continuation cap ${state.turn.hostCap} reached`;
    code = 'host-cap';
  } else if (reason === 'absolute') {
    detail = 'absolute continuation ceiling 110 reached';
    code = 'absolute-limit';
  } else if (reason === 'closeout') {
    detail = 'closeout budget exhausted';
    code = 'closeout-limit';
  } else {
    detail = 'ordinary continuation budget exhausted';
    code = 'ordinary-budget';
  }
  state.turn.terminalReason = `${code}:stop`;
  return {
    kind: 'halt',
    guard: 'stop',
    reason: `${detail}; open item: ${item}; loop=${state.turn.loopHits} stall=${state.turn.stallHits} continuations=${state.turn.continuations}.`,
    steer: `Recovery halted after ${detail}; report the open item and remaining work.`,
    budget: budgetOf(state, 'stop')
  };
}

function spendHostRequest(state, event) {
  state.turn.continuations += 1;
  if (Number.isInteger(event.hostConsecutive) && event.hostConsecutive >= 0) {
    state.turn.hostConsecutive = event.hostConsecutive + 1;
  } else {
    state.turn.hostConsecutive += 1;
  }
}

function spendContinuation(state, event) {
  state.turn.ordinary = Math.max(0, state.turn.ordinary - 1);
  spendHostRequest(state, event);
}

function closeoutTurn(state, event, guard, trimSource = null) {
  const closeout = Math.min(MAX_CLOSEOUTS, state.turn.closeouts + 1);
  state.turn.closeouts = closeout;
  state.turn.pending = null;
  state.turn.neutralFollowup = false;
  const actionReceipt = `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:closeout:${closeout}`;
  const action = {
    kind: 'steer',
    guard,
    closeout: true,
    closeoutIndex: closeout,
    reason: `${guard} recovery entered closeout ${closeout} of ${MAX_CLOSEOUTS}; finish or explicitly block the remaining work.`,
    steer: 'Recovery closeout request: finish every remaining open item, or cancel it with a concrete blocked reason. Do not start new work.',
    cueReceipt: actionReceipt
  };
  spendHostRequest(state, event);
  state.turn.lastCue = {
    guard,
    actionReceipt,
    originReceipt: actionReceipt,
    cueReceipt: actionReceipt,
    steer: action.steer,
    guidance: action.steer,
    stepKey: state.turn.stepKey,
    promptId: state.turn.promptId,
    sourceSessionId: state.sessionId,
    assistantRowUuid: stringValue(event.rowUuid ?? event.row_uuid),
    assistantRowIndex: Number.isInteger(event.rowIndex) ? event.rowIndex : null,
    logicalPromptId: state.turn.logicalPromptId,
    trimAt: trimSource?.trimAt ?? null,
    signature: trimSource?.signature ?? null
  };
  if (trimSource !== null) {
    commitTrimMark(state, event, {
      ...trimSource,
      actionReceipt,
      text: event.text
    });
  }
  action.budget = budgetOf(state, 'closeout');
  return action;
}

function latchStrandedCut(state) {
  const pending = state.turn.pending;
  if (!isObject(pending) || !['loop', 'stall'].includes(pending.guard)) return false;
  if (state.settings[pending.guard] === false) return false;
  const pendingStep = stringValue(pending.stepKey);
  const currentStep = stringValue(state.turn.stepKey);
  if (pendingStep === null || currentStep === null || pendingStep !== currentStep) return false;
  if (stringValue(pending.cueReceipt) === null) return false;
  state.turn.terminal = true;
  state.turn.terminalReason = `recovery-handler-missing:${pending.guard}`;
  return true;
}

function handleStop(state, event) {
  const failure = event.aborted === true || event.error === true || event.failure === true
    || event.interrupted === true || event.userAbort === true
    || ['aborted', 'failed', 'error', 'interrupted'].includes(String(event.status ?? '').toLowerCase());
  if (failure) {
    state.turn.terminal = true;
    const status = String(event.status ?? '').toLowerCase();
    state.turn.terminalReason = event.interrupted === true || event.userAbort === true
        || status === 'interrupted'
      ? 'user-interrupt'
      : event.error === true || event.failure === true || status === 'failed' || status === 'error'
        ? 'provider-failure'
        : 'turn-aborted';
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    state.turn.lastStall = null;
    state.turn.lastCue = null;
    state.turn.pendingTermination = null;
    state.turn.handoffCanceled = true;
    return noneAction(state, 'turn aborted or provider failed');
  }
  if (state.turn.terminal) {
    state.turn.lastCue = null;
    return noneAction(state, 'terminal recovery state');
  }
  // Missing engine evidence abstains before any cue ownership, waiting, or
  // budget decision is changed. Provider failure and terminal latches win.
  if (engineAccessRequired(event) && !observedEngineAccess(state, event)) {
    return noneAction(state, 'engine capability is unobserved for the active main step');
  }
  const prompt = eventPrompt(event);
  if (prompt !== null && state.turn.promptId !== null && prompt !== state.turn.promptId) {
    const knownPrompt = prompt === state.turn.previousPromptId
      || prompt === state.turn.logicalPromptId
      || (Array.isArray(state.turn.promptIds) && state.turn.promptIds.includes(prompt));
    if (!knownPrompt) return noneAction(state);
    if (state.turn.pending !== null || state.turn.pendingCompaction !== null
        || state.turn.lastStall !== null) {
      return noneAction(state);
    }
  }
  if (event.stepKey !== undefined && event.stepKey !== null && state.turn.stepKey !== null
      && event.stepKey !== state.turn.stepKey) {
    return noneAction(state);
  }
  // A new matching Stop decision supersedes any cue from the previous Stop.
  // The bridge reads lastCue before calling this transition.
  state.turn.lastCue = null;
  if (state.turn.handlerMissing || state.turn.ready !== true) {
    latchStrandedCut(state);
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    state.turn.pendingTermination = {
      reason: 'recovery handler is not ready',
      promptId: state.turn.promptId,
      stepKey: state.turn.stepKey
    };
    return noneAction(state, 'recovery handler is not ready');
  }
  if (event.waiting === true || event.userWaiting === true || event.status === 'waiting') {
    state.turn.pending = null;
    state.turn.lastStall = null;
    return noneAction(state);
  }

  if (Number.isInteger(event.hostCap) && event.hostCap >= 0) state.turn.hostCap = event.hostCap;
  if (Number.isInteger(event.hostConsecutive) && event.hostConsecutive >= 0) {
    state.turn.hostConsecutive = event.hostConsecutive;
  }
  if (isObject(event.mark)) addMark(state, event.mark, event);
  if (Array.isArray(event.marks)) {
    for (const mark of event.marks) addMark(state, mark, event);
  }
  if (state.turn.lastStall === null && typeof event.text === 'string') {
    const synthesized = finishStall({
      text: event.text,
      stopReason: event.stopReason ?? event.stop_reason ?? 'end_turn',
      toolCount: event.toolCount ?? event.tool_count ?? 0,
      aborted: event.aborted,
      error: event.error,
      summary: event.summary,
      structured: event.structured,
      synthetic: event.synthetic,
      waiting: event.waiting
    }, state.turn);
    if (synthesized !== null) {
      synthesized.stepKey = state.turn.stepKey;
      state.turn.lastStall = synthesized;
      if (state.settings.stall === false) state.turn.suppressed = 'stall';
    }
  }
  if (event.handlerMissing === true || event.ready === false) {
    latchStrandedCut(state);
    state.turn.handlerMissing = true;
    state.turn.pending = null;
    state.turn.pendingCompaction = null;
    state.turn.pendingTermination = {
      reason: 'recovery handler is missing',
      promptId: state.turn.promptId,
      stepKey: state.turn.stepKey
    };
    return noneAction(state, 'recovery handler is missing');
  }

  if (isObject(event.snapshot) || Array.isArray(event.items) || Array.isArray(event.tasks)) {
    handleSnapshot(state, {
      ...event,
      type: 'snapshot',
      items: event.snapshot?.items ?? event.items ?? event.tasks,
      authoritative: event.snapshot?.authoritative ?? event.authoritative,
      verified: event.snapshot?.verified ?? event.verified
    });
  }

  let work = null;
  if (isObject(state.worklist)) work = nextWork(state.worklist, stopContext(state, event));

  const pendingLoop = state.turn.pending !== null
    && state.turn.pending.kind === 'loop'
    && state.turn.pending.stepKey === state.turn.stepKey
    && state.settings.loop !== false;
  const pendingStall = state.turn.pending !== null
    && state.turn.pending.kind === 'stall'
    && state.settings.stall !== false;
  const definiteStall = state.turn.lastStall !== null
    && state.turn.lastStall.definite === true
    && state.settings.stall !== false;
  const ambiguousStall = state.turn.lastStall !== null
    && state.turn.lastStall.definite !== true
    && state.settings.stall !== false;

  let candidate = null;
  if (pendingLoop) {
    candidate = {kind: 'loop', pending: state.turn.pending};
  } else if (pendingStall) {
    candidate = {kind: 'stall', pending: state.turn.pending};
  } else if (definiteStall) {
    candidate = {kind: 'stall', stall: state.turn.lastStall};
  } else if (work !== null && state.settings.stop !== false) {
    candidate = {kind: 'work', work};
  } else if (ambiguousStall) {
    candidate = {kind: 'stall', stall: state.turn.lastStall};
  }

  if (candidate === null) {
    state.turn.neutralFollowup = false;
    state.turn.pending = null;
    state.turn.lastStall = null;
    return noneAction(state);
  }
  if (candidate.kind === 'work') grantCompletionBudget(state, candidate.work);

  let guard = 'stop';
  let strike = 0;
  let pendingForStall = null;
  if (candidate.kind === 'loop') {
    guard = 'loop';
    strike = state.turn.loopHits;
  } else if (candidate.kind === 'stall') {
    guard = 'stall';
    if (candidate.pending !== undefined) {
      pendingForStall = candidate.pending;
      strike = Math.max(1, state.turn.stallHits + 1);
    } else {
      strike = state.turn.stallHits + 1;
    }
    state.turn.stallHits = strike;
  }

  const trimSource = trimSourceFor(candidate, state);
  const selectedTrimReceipt = trimSource === null
    ? null
    : stringValue(trimSource.cueReceipt)
      ?? `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:${guard}:${strike}`;
  const commitSelectedTrim = (receipt) => {
    if (trimSource === null || receipt === null) return;
    commitTrimMark(state, event, {
      ...trimSource,
      actionReceipt: receipt,
      text: event.text
    });
  };

  const permission = continuationAllowed(state, event);
  if (!permission.allowed) {
    const action = haltForLimit(state, permission.reason, candidate.work?.subject ?? candidate.stall?.signature ?? guard);
    commitSelectedTrim(selectedTrimReceipt);
    return action;
  }

  if (guard === 'loop' || guard === 'stall') {
    const special = strikeAction(state, guard, strike, event);
    if (special !== null) {
      if (special.kind === 'compact') {
        spendContinuation(state, event);
      }
      commitSelectedTrim(selectedTrimReceipt);
      special.budget = budgetOf(state, special.kind);
      return special;
    }
  }
  if (permission.closeout === true) return closeoutTurn(state, event, guard, trimSource);

  let action;
  if (candidate.kind === 'loop') {
    action = {
      kind: 'steer',
      guard: 'loop',
      reason: `loop detector signature ${candidate.pending.signature} repeated on the active step`,
      steer: 'A repeated output loop was detected. Stop repeating that text and continue the requested work with a different, concrete step.',
      cueReceipt: candidate.pending.cueReceipt
    };
    state.turn.pending = null;
    state.turn.neutralFollowup = false;
  } else if (candidate.kind === 'stall') {
    const stall = candidate.stall ?? candidate.pending;
    const definite = stall.definite === true;
    action = {
      kind: 'steer',
      guard: 'stall',
      reason: definite
        ? `definite stranded output signature ${stall.signature} remained at the end of the step`
        : `ambiguous incomplete ending signature ${stall.signature} remained at the end of the step`,
      steer: stringValue(stall.steer)
        ?? 'The response ended before a usable next step. Continue only after making the next action concrete.',
      cueReceipt: stringValue(stall.cueReceipt)
        ?? `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:stall:${strike}`
    };
    state.turn.pending = null;
    state.turn.neutralFollowup = !definite;
  } else {
    action = {
      kind: 'steer',
      guard: 'stop',
      reason: `verified authoritative work remains: ${candidate.work.subject}`,
      steer: `A verified authoritative task remains open: ${candidate.work.subject}. Continue that task before finishing.`,
      cueReceipt: `${state.sessionId ?? 'session'}:${state.turn.promptId ?? 'prompt'}:work:${state.turn.continuations + 1}`
    };
    state.turn.pending = null;
    state.turn.neutralFollowup = false;
  }

  spendContinuation(state, event);
  const actionReceipt = stringValue(action.cueReceipt);
  const actionRow = nativeRowEvidence(event);
  const markedRowAmbiguous = nativeRowMarks(event).length > 0 && actionRow === null;
  state.turn.lastCue = {
    guard,
    actionReceipt,
    originReceipt: actionReceipt,
    cueReceipt: actionReceipt,
    steer: action.steer ?? null,
    guidance: action.steer ?? null,
    stepKey: state.turn.stepKey,
    promptId: state.turn.promptId,
    sourceSessionId: state.sessionId,
    assistantRowUuid: markedRowAmbiguous
      ? null
      : actionRow?.rowUuid ?? stringValue(event.rowUuid ?? event.row_uuid),
    assistantRowIndex: markedRowAmbiguous
      ? null
      : actionRow?.rowIndex ?? (Number.isInteger(event.rowIndex) ? event.rowIndex : null),
    prefixAnchor: actionRow?.prefixAnchor ?? null,
    logicalPromptId: state.turn.logicalPromptId,
    trimAt: trimSource?.trimAt ?? null,
    signature: trimSource?.signature ?? null
  };
  commitSelectedTrim(actionReceipt);
  action.budget = budgetOf(state, action.kind);
  return action;
}

function handleStatus(state) {
  const pending = state.turn.pendingTermination;
  state.turn.pendingTermination = null;
  const terminal = stringValue(state.turn.terminalReason);
  if (isObject(pending)) {
    const reason = `pending termination: ${pending.reason ?? 'unknown'}`;
    return noneAction(state, terminal === null ? reason : `${reason}; terminal: ${terminal}`);
  }
  return noneAction(state, terminal === null ? null : `terminal: ${terminal}`);
}

function handleFork(state, event) {
  if (event.verified !== true || !isObject(event.inheritedSettings)) {
    return noneAction(state, 'unverified fork lineage');
  }
  if (state.turn.promptId !== null || state.turn.stepKey !== null) {
    return noneAction(state, 'fork settings not applied after a turn began');
  }
  for (const guard of GUARDS) {
    if (typeof event.inheritedSettings[guard] === 'boolean') {
      state.settings[guard] = event.inheritedSettings[guard];
    }
  }
  state.turn.parentSessionId = stringValue(event.parentSessionId);
  state.turn.forkVerified = true;
  delete state.turn.engineAccess;
  if (Array.isArray(event.inheritedMarks)) {
    for (const mark of event.inheritedMarks) addMark(state, mark, event);
  }
  return noneAction(state);
}

function handleToggle(state, event) {
  const guard = stringValue(event.guard);
  if (!GUARDS.includes(guard) || typeof event.enabled !== 'boolean') {
    return noneAction(state, 'invalid guard toggle');
  }
  state.settings[guard] = event.enabled;
  if (event.enabled && state.turn.suppressed === guard) {
    state.turn.suppressed = null;
  }
  if (!event.enabled) {
    if (state.turn.pending !== null && state.turn.pending.guard === guard) {
      state.turn.pending = null;
    }
    if (state.turn.pendingCompaction !== null && state.turn.pendingCompaction.guard === guard) {
      state.turn.pendingCompaction = null;
    }
    if (guard === 'stall') {
      state.turn.lastStall = null;
    }
    if (isObject(state.turn.lastCue) && state.turn.lastCue.guard === guard) {
      state.turn.lastCue = null;
    }
  }
  return noneAction(state);
}

function handleFailure(state, event) {
  state.turn.terminal = true;
  state.turn.terminalReason = 'provider-failure';
  state.turn.pending = null;
  state.turn.pendingCompaction = null;
  state.turn.lastStall = null;
  state.turn.handoffCanceled = true;
  state.turn.pendingTermination = null;
  return noneAction(state, boundedText(event.message) ?? 'terminal failure');
}

function handleInterrupt(state, event) {
  state.turn.terminal = true;
  state.turn.terminalReason = 'user-interrupt';
  state.turn.pending = null;
  state.turn.pendingCompaction = null;
  state.turn.lastStall = null;
  state.turn.handoffCanceled = true;
  state.turn.pendingTermination = null;
  return noneAction(state, boundedText(event.reason) ?? 'turn interrupted');
}

function dispatch(state, event) {
  const type = typeof event?.type === 'string' ? event.type : '';
  switch (type) {
    case 'prompt':
    case 'user_prompt':
    case 'UserPromptSubmit':
    case 'userPromptSubmit':
      return handlePrompt(state, event);
    case 'begin':
    case 'step':
      return handleBegin(state, event);
    case 'engineAccess':
      return handleEngineAccess(state, event);
    case 'cut':
      return handleCut(state, event);
    case 'finish':
      return handleFinish(state, event);
    case 'tool':
    case 'PostToolUse':
      return handleTool(state, event);
    case 'snapshot':
    case 'tasks':
      return handleSnapshot(state, event);
    case 'stop':
    case 'Stop':
      return handleStop(state, event);
    case 'compacted':
    case 'compaction':
    case 'compact':
      return handleCompacted(state, event);
    case 'toggle':
      return handleToggle(state, event);
    case 'failure':
    case 'StopFailure':
      return handleFailure(state, event);
    case 'interrupt':
      return handleInterrupt(state, event);
    case 'fork':
    case 'session_start':
    case 'sessionStart':
      return handleFork(state, event);
    case 'status':
      return handleStatus(state);
    default:
      return noneAction(state);
  }
}

/**
 * Fold one normalized lifecycle event into session state.
 *
 * @param {object|null} previous
 * @param {object} event
 * @returns {{state: object, action: object}}
 */
export function transition(previous, event) {
  if (!isObject(event)) throw new Error('transition event must be an object');
  const session = eventSession(event);
  const state = normalizeState(previous, session);
  const incomingSession = session ?? state.sessionId;
  state.sessionId = incomingSession;
  if (typeof event.text === 'string' && event.type === 'prompt') {
    state.turn.userText = boundedText(event.text);
  }

  if (alreadySeen(state, event)) {
    return {state, action: noneAction(state, 'duplicate receipt', false)};
  }

  const action = dispatch(state, event);
  recordReceipt(state, event);
  return {state, action};
}

export default transition;
