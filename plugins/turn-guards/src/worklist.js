/**
 * Pure work-list projection for the stop guard.
 *
 * The module only folds already-confirmed native task observations into a JSON
 * value. It performs no I/O, issues no tool calls, keeps no global state and
 * never mutates a value supplied by its caller.
 */

const SCHEMA = 1;

const ACTIVE_STATUSES = new Set(['pending', 'in_progress', 'open', 'todo', 'not_started', 'active', 'started', 'working']);
const COMPLETED_STATUSES = new Set(['completed', 'complete', 'done']);
const CANCELLED_STATUSES = new Set(['canceled', 'cancelled', 'cancel']);
const FAILED_STATUSES = new Set(['failed', 'failure', 'error']);
const DELETED_STATUSES = new Set(['deleted', 'removed']);
const BLOCKED_STATUSES = new Set(['blocked', 'waiting']);
const RESOLVED_BLOCKER_STATUSES = new Set([
  'completed', 'complete', 'done', 'canceled', 'cancelled', 'cancel', 'deleted', 'removed'
]);

const RESUME_WORDS = ['continue', 'resume', 'finish', 'proceed', 'todo', 'todos'];
const NEGATORS = [
  'not', 'no', 'never', 'none', 'nobody', 'nothing', 'cannot', "can't", "won't",
  "wouldn't", "shouldn't", "couldn't", "isn't", "aren't", "wasn't", "weren't",
  "don't", "doesn't", "didn't", 'avoid', 'skip', 'refuse', 'decline', 'without'
];
const WAIT_WORDS = ['wait', 'waiting', 'pause', 'hold', 'stand'];
const QUESTION_STARTS = [
  'can', 'could', 'would', 'should', 'will', 'do', 'does', 'did', 'is', 'are',
  'am', 'was', 'were', 'why', 'how', 'what', 'when', 'where', 'who', 'whom',
  'whose', 'which', 'may', 'might', 'shall'
];

const UPDATE_FIELD_ALIASES = {
  status: ['status'],
  subject: ['subject'],
  description: ['description'],
  activeForm: ['activeForm', 'active_form'],
  owner: ['owner'],
  metadata: ['metadata'],
  blockedBy: ['blockedBy', 'blocked_by', 'addBlockedBy', 'add_blocked_by'],
  blocks: ['blocks', 'addBlocks', 'add_blocks']
};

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

function asId(value) {
  if (typeof value === 'string' && value.length > 0) return value;
  if (typeof value === 'number' && Number.isFinite(value)) return String(value);
  return null;
}

function asIdentity(value) {
  if (typeof value !== 'string' || value.trim().length === 0) return null;
  return value;
}

function asString(value) {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function unique(values) {
  const result = [];
  const seen = new Set();
  for (const value of values) {
    const id = asId(value);
    if (id === null || seen.has(id)) continue;
    seen.add(id);
    result.push(id);
  }
  return result;
}

function uniqueIdentity(values) {
  const result = [];
  for (const value of values) {
    const id = asIdentity(value);
    if (id === null || result.includes(id)) continue;
    result.push(id);
  }
  return result;
}

function normalizeStatus(value) {
  if (typeof value !== 'string') return null;
  const status = value.trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (ACTIVE_STATUSES.has(status)) {
    return ['in_progress', 'active', 'started', 'working'].includes(status) ? 'in_progress' : 'pending';
  }
  if (COMPLETED_STATUSES.has(status)) return 'completed';
  if (CANCELLED_STATUSES.has(status)) return 'canceled';
  if (FAILED_STATUSES.has(status)) return 'failed';
  if (DELETED_STATUSES.has(status)) return 'deleted';
  if (BLOCKED_STATUSES.has(status)) return 'blocked';
  return null;
}

function normalizeNativeUpdateStatus(value) {
  if (typeof value !== 'string') return null;
  const status = value.trim().toLowerCase().replace(/[\s-]+/g, '_');
  if (['pending', 'open', 'todo', 'not_started'].includes(status)) return 'pending';
  if (['in_progress', 'active', 'started', 'working'].includes(status)) return 'in_progress';
  if (['completed', 'complete', 'done'].includes(status)) return 'completed';
  if (['deleted', 'removed'].includes(status)) return 'deleted';
  return null;
}

function normalizeTodoStatus(value) {
  const status = normalizeNativeUpdateStatus(value);
  return status === 'deleted' ? null : status;
}

function isCompleted(status) {
  return COMPLETED_STATUSES.has(status);
}

function isTerminal(status) {
  return isCompleted(status) || CANCELLED_STATUSES.has(status)
    || FAILED_STATUSES.has(status) || DELETED_STATUSES.has(status);
}

function isResolvedBlocker(status) {
  return RESOLVED_BLOCKER_STATUSES.has(status);
}

function emptyList(sessionId) {
  return {
    schema: SCHEMA,
    sessionId: asIdentity(sessionId),
    items: [],
    seenIds: [],
    freshPromptIds: [],
    completionCredits: [],
    sequence: 0,
    verified: true,
    shared: false,
    owner: null,
    agentId: null
  };
}

function ensureList(previous) {
  if (!isObject(previous)) return emptyList(null);
  const list = clone(previous);
  if (!isObject(list)) return emptyList(null);
  if (!Array.isArray(list.items)) list.items = [];
  if (!Array.isArray(list.seenIds)) list.seenIds = [];
  if (!Array.isArray(list.freshPromptIds)) list.freshPromptIds = [];
  if (!Array.isArray(list.completionCredits)) list.completionCredits = [];
  if (!Number.isFinite(list.sequence)) list.sequence = 0;
  if (typeof list.verified !== 'boolean') list.verified = true;
  if (typeof list.shared !== 'boolean') list.shared = false;
  if (typeof list.owner !== 'string' || list.owner.length === 0) list.owner = null;
  if (typeof list.agentId !== 'string' || list.agentId.length === 0) list.agentId = null;
  list.sessionId = asIdentity(list.sessionId);
  list.freshPromptIds = uniqueIdentity(list.freshPromptIds);
  for (const credit of list.completionCredits) {
    if (isObject(credit)) credit.promptId = asIdentity(credit.promptId);
  }
  for (const item of list.items) {
    if (!isObject(item)) continue;
    if (item.id !== undefined) item.id = asId(item.id) ?? item.id;
    item.blocks = unique(asArray(item.blocks));
    item.blockedBy = unique(asArray(item.blockedBy));
    if (typeof item.status === 'string') {
      const status = normalizeStatus(item.status);
      if (status !== null) item.status = status;
    }
  }
  return list;
}

function eventField(event, name, rawName) {
  if (event[name] !== undefined) return event[name];
  if (rawName && event[rawName] !== undefined) return event[rawName];
  return undefined;
}

function normalizeEvent(event) {
  if (!isObject(event)) return null;
  if (event.type === 'tool' || event.hook_event_name === 'PostToolUse') {
    return {
      kind: 'tool',
      name: event.name ?? event.tool_name ?? event.toolName ?? null,
      input: event.input ?? event.tool_input ?? event.toolInput,
      result: event.result ?? event.tool_response ?? event.toolResponse,
      id: event.id ?? event.tool_use_id ?? event.toolUseId,
      promptId: eventField(event, 'promptId', 'prompt_id'),
      sessionId: eventField(event, 'sessionId', 'session_id'),
      shared: event.shared === true,
      owner: event.owner ?? event.listOwner ?? event.list_owner,
      agentId: event.agentId ?? event.agent_id ?? event.agent
    };
  }
  if (event.type === 'snapshot') {
    return {
      kind: 'snapshot',
      items: event.items ?? event.tasks,
      id: event.id,
      promptId: eventField(event, 'promptId', 'prompt_id'),
      sessionId: eventField(event, 'sessionId', 'session_id'),
      shared: event.shared === true,
      owner: event.owner ?? event.listOwner ?? event.list_owner,
      agentId: event.agentId ?? event.agent_id ?? event.agent
    };
  }
  return null;
}

function resultOf(value) {
  if (isObject(value)) return value;
  if (typeof value === 'string') {
    try {
      const parsed = JSON.parse(value);
      return isObject(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }
  return null;
}

function failedResult(result) {
  if (result.success === false) return true;
  const error = result.error;
  return error !== undefined && error !== null && error !== false && error !== '';
}

function extractOwner(source) {
  if (!isObject(source)) return null;
  return asString(source.owner) ?? asString(source.assignee);
}

function extractMetadata(source) {
  if (!isObject(source) || !isObject(source.metadata)) return null;
  return source.metadata;
}

function copyMetadataValue(item, key, value) {
  if (!isObject(item.metadata)) item.metadata = {};
  if (value === null) delete item.metadata[key];
  else item.metadata[key] = value !== null && typeof value === 'object' ? clone(value) : value;
}

function mergeMetadata(item, metadata) {
  if (!isObject(metadata)) return;
  if (!isObject(item.metadata)) item.metadata = {};
  for (const [key, value] of Object.entries(metadata)) {
    copyMetadataValue(item, key, value);
  }
  if (metadata.scope === null || metadata.scope === '') delete item.scope;
  else if (typeof metadata.scope === 'string') item.scope = metadata.scope;
  if (metadata.assignee === null || metadata.assignee === '') delete item.assignee;
  else if (typeof metadata.assignee === 'string') item.assignee = metadata.assignee;
  if (metadata.owner === null || metadata.owner === '') delete item.owner;
  else if (typeof metadata.owner === 'string') item.owner = metadata.owner;
  if (metadata.agentId === null || metadata.agent_id === null || metadata.agent === null
      || metadata.agentId === '' || metadata.agent_id === '' || metadata.agent === '') {
    delete item.agentId;
  } else if (typeof metadata.agentId === 'string') item.agentId = metadata.agentId;
  else if (typeof metadata.agent_id === 'string') item.agentId = metadata.agent_id;
  else if (typeof metadata.agent === 'string') item.agentId = metadata.agent;
}

function applyExplicitFields(item, source) {
  if (!isObject(source)) return;
  if (Object.prototype.hasOwnProperty.call(source, 'owner')) {
    if (source.owner === null) delete item.owner;
    else if (asString(source.owner)) item.owner = source.owner;
  }
  if (Object.prototype.hasOwnProperty.call(source, 'assignee')) {
    if (source.assignee === null) delete item.assignee;
    else if (asString(source.assignee)) item.assignee = source.assignee;
  }
  if (Object.prototype.hasOwnProperty.call(source, 'scope')) {
    if (source.scope === null) delete item.scope;
    else if (asString(source.scope)) item.scope = source.scope;
  }
  if (Object.prototype.hasOwnProperty.call(source, 'agentId')) {
    if (source.agentId === null) delete item.agentId;
    else if (asString(source.agentId)) item.agentId = source.agentId;
  }
  if (Object.prototype.hasOwnProperty.call(source, 'agent')) {
    if (source.agent === null) delete item.agentId;
    else if (asString(source.agent)) item.agentId = source.agent;
  }
  if (Object.prototype.hasOwnProperty.call(source, 'priority')) {
    if (source.priority !== undefined) item.priority = source.priority !== null && typeof source.priority === 'object' ? clone(source.priority) : source.priority;
  }
  mergeMetadata(item, extractMetadata(source));
}

function createItem(fields) {
  const item = {
    id: fields.id,
    subject: typeof fields.subject === 'string' ? fields.subject : '',
    status: fields.status,
    blocks: unique(fields.blocks ?? []),
    blockedBy: unique(fields.blockedBy ?? [])
  };
  if (typeof fields.description === 'string') item.description = fields.description;
  if (typeof fields.activeForm === 'string') item.activeForm = fields.activeForm;
  if (typeof fields.owner === 'string') item.owner = fields.owner;
  if (typeof fields.assignee === 'string') item.assignee = fields.assignee;
  if (typeof fields.agentId === 'string') item.agentId = fields.agentId;
  if (typeof fields.scope === 'string') item.scope = fields.scope;
  if (fields.priority !== undefined) item.priority = fields.priority !== null && typeof fields.priority === 'object' ? clone(fields.priority) : fields.priority;
  if (isObject(fields.metadata)) item.metadata = clone(fields.metadata);
  return item;
}

function itemFromSnapshot(source) {
  if (!isObject(source)) return null;
  const id = asId(source.id ?? source.taskId);
  const status = normalizeStatus(source.status);
  if (id === null || status === null) return null;
  const subject = typeof source.subject === 'string'
    ? source.subject
    : (typeof source.content === 'string' ? source.content : '');
  if (subject.length === 0) return null;
  const item = createItem({
    id,
    subject,
    status,
    blocks: asArray(source.blocks),
    blockedBy: asArray(source.blockedBy),
    description: source.description,
    activeForm: source.activeForm,
    owner: extractOwner(source),
    assignee: asString(source.assignee),
    agentId: asString(source.agentId) ?? asString(source.agent_id) ?? asString(source.agent),
    scope: asString(source.scope),
    priority: source.priority,
    metadata: extractMetadata(source)
  });
  mergeMetadata(item, extractMetadata(source));
  return item;
}

function addFreshPrompt(list, promptId) {
  const id = asIdentity(promptId);
  if (id === null || list.freshPromptIds.includes(id)) return;
  list.freshPromptIds.push(id);
}

function markSeen(list, eventId) {
  const id = asId(eventId);
  if (id === null || list.seenIds.includes(id)) return false;
  list.seenIds.push(id);
  return true;
}

function isInitialEmpty(list) {
  return list.items.length === 0
    && list.seenIds.length === 0
    && list.freshPromptIds.length === 0
    && list.completionCredits.length === 0
    && list.sequence === 0
    && list.verified === true
    && list.shared === false
    && list.owner === null
    && list.agentId === null;
}

function sessionMatch(list, eventSession) {
  const eventId = asIdentity(eventSession);
  if (eventId === null) return {ok: false, adopt: false, id: null};
  if (list.sessionId === null || list.sessionId === undefined) {
    const empty = isInitialEmpty(list);
    return {ok: empty, adopt: empty, id: eventId};
  }
  return {ok: list.sessionId === eventId, adopt: false, id: eventId};
}

function eventOwned(event) {
  return event.shared !== true;
}

function recomputeInverseBlocks(items) {
  const index = new Map(items.map((item) => [item.id, item]));
  for (const item of items) item.blocks = unique(item.blocks);
  for (const item of items) {
    for (const blockedId of item.blocks) {
      const blocked = index.get(blockedId);
      if (blocked && !blocked.blockedBy.includes(item.id)) blocked.blockedBy.push(item.id);
    }
  }
  for (const item of items) {
    for (const blockerId of item.blockedBy) {
      const blocker = index.get(blockerId);
      if (blocker && !blocker.blocks.includes(item.id)) blocker.blocks.push(item.id);
    }
  }
  for (const item of items) {
    item.blocks = unique(item.blocks);
    item.blockedBy = unique(item.blockedBy);
  }
}

function hasUnknownRelations(list) {
  const ids = new Set(list.items.map((item) => item.id));
  for (const item of list.items) {
    for (const relatedId of [...(item.blocks || []), ...(item.blockedBy || [])]) {
      if (!ids.has(relatedId)) return true;
    }
  }
  return false;
}

function pruneCredits(list) {
  const byId = new Map(list.items.map((item) => [item.id, item]));
  list.completionCredits = list.completionCredits.filter((credit) => {
    const item = byId.get(credit.taskId);
    return item && isCompleted(item.status);
  });
}

function indexOfItem(list, id) {
  return list.items.findIndex((item) => item.id === id);
}

function applyTaskCreate(list, event) {
  const input = isObject(event.input) ? event.input : {};
  const result = resultOf(event.result);
  if (!result || failedResult(result) || !isObject(result.task)) return false;
  const task = result.task;
  const id = asId(task.id);
  const subject = asString(task.subject);
  const status = task.status === undefined ? 'pending' : normalizeNativeUpdateStatus(task.status);
  if (id === null || subject === null || status === null) return false;
  if (indexOfItem(list, id) !== -1) {
    addFreshPrompt(list, event.promptId);
    return true;
  }
  const item = createItem({
    id,
    subject,
    status,
    blocks: asArray(task.blocks),
    blockedBy: asArray(task.blockedBy),
    description: task.description ?? input.description,
    activeForm: task.activeForm,
    owner: extractOwner(task),
    assignee: asString(task.assignee),
    agentId: asString(task.agentId) ?? asString(task.agent_id) ?? asString(task.agent),
    scope: asString(task.scope),
    priority: task.priority,
    metadata: extractMetadata(task)
  });
  applyExplicitFields(item, task);
  list.items.push(item);
  recomputeInverseBlocks(list.items);
  if (hasUnknownRelations(list)) list.verified = false;
  addFreshPrompt(list, event.promptId);
  return true;
}

function addRelation(list, id, relation, otherId) {
  const item = list.items[indexOfItem(list, id)];
  if (!item) return;
  item[relation] = unique([...(item[relation] || []), otherId]);
}

function updateEvidence(result) {
  const fields = new Set();
  const known = new Set(Object.values(UPDATE_FIELD_ALIASES).flat());
  let unknown = false;
  if (Array.isArray(result.updatedFields)) {
    for (const field of result.updatedFields) {
      if (typeof field !== 'string' || !known.has(field)) unknown = true;
      else fields.add(field);
    }
  }
  return {fields, unknown};
}

function fieldWasUpdated(fields, group) {
  return UPDATE_FIELD_ALIASES[group].some((alias) => fields.has(alias));
}

function hasOwn(source, key) {
  return isObject(source) && Object.prototype.hasOwnProperty.call(source, key);
}

function applyTaskUpdate(list, event) {
  const input = isObject(event.input) ? event.input : {};
  const result = resultOf(event.result);
  if (!result || failedResult(result) || result.success !== true) return false;

  const resultTaskId = asId(result.taskId);
  const inputTaskId = asId(input.taskId);
  if (resultTaskId === null) return false;
  if (inputTaskId !== null && inputTaskId !== resultTaskId) return false;
  const id = resultTaskId;
  const index = indexOfItem(list, id);
  if (index === -1) {
    list.verified = false;
    return false;
  }

  const item = list.items[index];
  const oldStatus = item.status;
  const {fields, unknown} = updateEvidence(result);
  const statusChange = isObject(result.statusChange) ? result.statusChange : null;
  const statusTransition = statusChange && statusChange.to !== undefined;
  const statusField = fieldWasUpdated(fields, 'status');
  const statusEvidence = statusField || statusTransition;
  let gap = unknown;
  let appliedAny = false;
  let statusApplied = false;
  let newStatus = null;

  if (statusEvidence) {
    const candidate = statusTransition
      ? normalizeNativeUpdateStatus(statusChange.to)
      : (input.status !== undefined ? normalizeNativeUpdateStatus(input.status) : null);
    if (candidate === null) gap = true;
    else {
      item.status = candidate;
      newStatus = candidate;
      statusApplied = true;
      appliedAny = true;
    }
  }

  if (fieldWasUpdated(fields, 'subject')) {
    if (hasOwn(input, 'subject') && typeof input.subject === 'string') {
      item.subject = input.subject;
      appliedAny = true;
    } else gap = true;
  }
  if (fieldWasUpdated(fields, 'description')) {
    if (hasOwn(input, 'description') && typeof input.description === 'string') {
      item.description = input.description;
      appliedAny = true;
    } else gap = true;
  }
  if (fieldWasUpdated(fields, 'activeForm')) {
    if (hasOwn(input, 'activeForm') && typeof input.activeForm === 'string') {
      item.activeForm = input.activeForm;
      appliedAny = true;
    } else gap = true;
  }
  if (fieldWasUpdated(fields, 'owner')) {
    if (hasOwn(input, 'owner')) {
      if (typeof input.owner === 'string' && input.owner.length > 0) item.owner = input.owner;
      else if (input.owner === null || input.owner === '') delete item.owner;
      else gap = true;
      if (input.owner === null || typeof input.owner === 'string') appliedAny = true;
    } else gap = true;
  }
  if (fieldWasUpdated(fields, 'metadata')) {
    if (isObject(input.metadata)) {
      mergeMetadata(item, input.metadata);
      appliedAny = true;
    } else gap = true;
  }

  if (fieldWasUpdated(fields, 'blocks')) {
    if (Array.isArray(input.addBlocks)) {
      for (const other of input.addBlocks) {
        const otherId = asId(other);
        if (otherId === null) continue;
        addRelation(list, id, 'blocks', otherId);
        addRelation(list, otherId, 'blockedBy', id);
      }
      appliedAny = true;
    } else gap = true;
  }
  if (fieldWasUpdated(fields, 'blockedBy')) {
    if (Array.isArray(input.addBlockedBy)) {
      for (const other of input.addBlockedBy) {
        const otherId = asId(other);
        if (otherId === null) continue;
        addRelation(list, id, 'blockedBy', otherId);
        addRelation(list, otherId, 'blocks', id);
      }
      appliedAny = true;
    } else gap = true;
  }

  const evidenceSeen = fields.size > 0 || statusTransition;
  if (!evidenceSeen) gap = true;

  recomputeInverseBlocks(list.items);
  if (hasUnknownRelations(list)) gap = true;
  if (gap) list.verified = false;

  if (statusApplied) {
    if (isCompleted(newStatus) && oldStatus !== 'completed' && !isTerminal(oldStatus)) {
      const promptId = asIdentity(event.promptId);
      if (!list.completionCredits.some((credit) =>
        credit.taskId === id && credit.promptId === promptId && credit.sequence === list.sequence)) {
        list.sequence += 1;
        list.completionCredits.push({
          taskId: id,
          promptId,
          sequence: list.sequence
        });
      }
    } else if (!isCompleted(newStatus)) {
      list.completionCredits = list.completionCredits.filter((credit) => credit.taskId !== id);
    }
  }

  pruneCredits(list);
  if (appliedAny) addFreshPrompt(list, event.promptId);
  return true;
}

function todoIdFor(index) {
  return `todo:${index + 1}`;
}

function applyTodoWrite(list, event) {
  const input = isObject(event.input) ? event.input : {};
  const rawResult = event.result;
  const result = resultOf(rawResult);
  if (!result || failedResult(result)) return false;
  const hasNewTodos = Array.isArray(result.newTodos);
  const hasOldTodos = Array.isArray(result.oldTodos);
  const inputList = Array.isArray(input.todos) ? input.todos : null;

  let rows = null;
  let responseBacked = false;
  if (hasNewTodos) {
    rows = result.newTodos;
    responseBacked = true;
  } else if (hasOldTodos && inputList !== null) {
    rows = inputList;
  }
  if (rows === null) {
    list.verified = false;
    return true;
  }

  const oldByContent = new Map();
  for (const oldItem of list.items) {
    const key = typeof oldItem.subject === 'string' ? oldItem.subject : '';
    if (!oldByContent.has(key)) oldByContent.set(key, []);
    oldByContent.get(key).push(oldItem);
  }

  const nextItems = [];
  const newCredits = [];
  let sequence = list.sequence;
  for (let index = 0; index < rows.length; index += 1) {
    const row = rows[index];
    if (!isObject(row)) {
      list.verified = false;
      return true;
    }
    const status = normalizeTodoStatus(row.status);
    if (status === null) {
      list.verified = false;
      return true;
    }
    const subject = typeof row.content === 'string'
      ? row.content
      : (typeof row.subject === 'string' ? row.subject : '');
    const matches = oldByContent.get(subject);
    const previous = matches && matches.length ? matches.shift() : null;
    const id = previous ? previous.id : todoIdFor(index);
    const item = createItem({
      id,
      subject,
      status,
      blocks: [],
      blockedBy: [],
      activeForm: row.activeForm,
      priority: row.priority
    });
    if (responseBacked && previous && !isCompleted(previous.status)
        && isCompleted(status) && !isTerminal(previous.status)) {
      sequence += 1;
      newCredits.push({
        taskId: id,
        promptId: asIdentity(event.promptId),
        sequence
      });
    }
    nextItems.push(item);
  }

  list.items = nextItems;
  list.sequence = sequence;
  list.completionCredits.push(...newCredits);
  pruneCredits(list);
  list.verified = true;
  addFreshPrompt(list, event.promptId);
  return true;
}

function applySnapshot(list, event) {
  const rawItems = asArray(event.items);
  if (rawItems.length === 0 && !Array.isArray(event.items)) return false;
  const items = [];
  const ids = new Set();
  for (const raw of rawItems) {
    const item = itemFromSnapshot(raw);
    if (!item || ids.has(item.id)) {
      list.verified = false;
      return false;
    }
    ids.add(item.id);
    items.push(item);
  }
  list.items = items;
  recomputeInverseBlocks(list.items);
  pruneCredits(list);
  list.verified = true;
  for (const item of items) {
    for (const relatedId of [...item.blockedBy, ...item.blocks]) {
      if (!ids.has(relatedId)) {
        list.verified = false;
        break;
      }
    }
    if (list.verified === false) break;
  }
  list.shared = false;
  if (typeof event.owner === 'string' && event.owner.length > 0) list.owner = event.owner;
  if (typeof event.agentId === 'string' && event.agentId.length > 0) list.agentId = event.agentId;
  return true;
}

function applyTaskList(list, event) {
  const result = resultOf(event.result);
  if (!result || failedResult(result) || !Array.isArray(result.tasks)) return false;
  return applySnapshot(list, {
    kind: 'snapshot',
    items: result.tasks,
    promptId: event.promptId,
    owner: event.owner ?? result.owner,
    agentId: event.agentId ?? result.agentId ?? result.agent_id ?? result.agent
  });
}

function applyTaskGet(list, event) {
  const result = resultOf(event.result);
  if (!result || failedResult(result)) return false;
  if (!Object.prototype.hasOwnProperty.call(result, 'task')) return false;
  if (result.task === null) {
    if (asId(event.input?.taskId) === null) return false;
    const id = asId(event.input.taskId);
    list.items = list.items.filter((item) => item.id !== id);
    if (hasUnknownRelations(list)) list.verified = false;
    pruneCredits(list);
    return true;
  }
  const item = itemFromSnapshot(result.task);
  if (!item) return false;
  const index = indexOfItem(list, item.id);
  if (index === -1) list.items.push(item);
  else list.items[index] = item;
  recomputeInverseBlocks(list.items);
  if (hasUnknownRelations(list)) list.verified = false;
  pruneCredits(list);
  return true;
}

function byId(list) {
  const index = new Map();
  for (const item of list.items) index.set(item.id, item);
  return index;
}

function isBlocked(item, index) {
  for (const blockerId of item.blockedBy || []) {
    const blocker = index.get(blockerId);
    if (!blocker) return true;
    if (!isResolvedBlocker(blocker.status)) return true;
  }
  return false;
}

function contextActors(context) {
  return [context.owner, context.assignee, context.agentId, context.agent, context.actor]
    .map(asString)
    .filter((value) => value !== null);
}

function hasMatchingActor(value, context) {
  return contextActors(context).includes(value);
}

function ownerMatches(item, context) {
  for (const field of ['owner', 'assignee', 'agentId']) {
    if (typeof item[field] === 'string' && item[field].length > 0) {
      if (!hasMatchingActor(item[field], context)) return false;
    }
  }
  return true;
}

function listActorMismatch(list, context) {
  if (typeof list.owner === 'string' && list.owner.length > 0 && !hasMatchingActor(list.owner, context)) return true;
  if (typeof list.agentId === 'string' && list.agentId.length > 0 && !hasMatchingActor(list.agentId, context)) return true;
  return false;
}

function scopeMatches(item, context) {
  const scope = asString(context.scope);
  if (scope === null) return true;
  if (typeof item.scope === 'string' && item.scope !== scope) return false;
  return true;
}

function actionable(item, index, context) {
  if (!item || !ACTIVE_STATUSES.has(item.status)) return false;
  if (isBlocked(item, index)) return false;
  if (!ownerMatches(item, context)) return false;
  if (!scopeMatches(item, context)) return false;
  return true;
}

function actionableExists(list, context, excludedId) {
  const index = byId(list);
  for (const item of list.items) {
    if (item.id === excludedId) continue;
    if (actionable(item, index, context)) return true;
  }
  return false;
}

function promptIsFresh(list, promptId) {
  const id = asIdentity(promptId);
  if (id === null) return false;
  return list.freshPromptIds.includes(id);
}

function stripQuoted(text) {
  let value = String(text);
  value = value.replace(/```[\s\S]*?```/g, ' ');
  value = value.replace(/~~~[\s\S]*?~~~/g, ' ');
  value = value.replace(/`[^`\n]*`/g, ' ');
  value = value.replace(/“[^”]*”/g, ' ');
  value = value.replace(/‘[^’]*’/g, ' ');
  value = value.replace(/"[^"\n]*"/g, ' ');
  value = value.replace(/(^|[^\p{L}\p{N}_])'[^'\n]*'(?=$|[^\p{L}\p{N}_])/gu, '$1 ');
  value = value.replace(/^[ \t]*>.*$/gm, ' ');
  return value;
}

function normalizeText(text) {
  return String(text)
    .normalize('NFKC')
    .toLowerCase()
    .replace(/[‘’]/g, "'")
    .replace(/[“”]/g, '"')
    .replace(/\s+/g, ' ')
    .trim();
}

function hasWord(text, word) {
  return new RegExp(`(^|[^a-z0-9_])${word}(?=$|[^a-z0-9_])`, 'i').test(text);
}

function endsWithGo(text) {
  return /(^|[^a-z0-9_])go\s*$/.test(text);
}

function negatedBefore(clause, word) {
  const match = new RegExp(`(^|[^a-z0-9_])${word}(?=$|[^a-z0-9_])`, 'i').exec(clause);
  if (!match) return false;
  const before = clause.slice(0, match.index + match[0].length);
  return NEGATORS.some((negator) => {
    const pattern = new RegExp(`(^|[^a-z0-9_])${negator.replace(/'/g, "['’]")}(?=$|[^a-z0-9_])`, 'i');
    return pattern.test(before);
  });
}

function isWaitClause(clause) {
  for (const word of WAIT_WORDS) {
    if (hasWord(clause, word) && !negatedBefore(clause, word)) return true;
  }
  if (/^(please\s+)?(stop|halt)\b(?!\s+(?:the\s+)?guard\b)/.test(clause) && !negatedBefore(clause, 'stop') && !negatedBefore(clause, 'halt')) return true;
  if (/\bnot yet\b/.test(clause) || /\bleave it\b/.test(clause)) return true;
  if (/\b(give me|let me|i need|i'd like|i'll|i will|i want to)\b/.test(clause)
      && /\b(moment|minute|second|sec|review|check|look|think|consider|confirm)\b/.test(clause)) {
    return true;
  }
  return false;
}

function isWaitRequest(text) {
  if (typeof text !== 'string') return false;
  const cleaned = normalizeText(stripQuoted(text));
  if (cleaned.length === 0) return false;
  for (const clause of cleaned.split(/[.!?;:\n,]+|\s+but\s+|\s+however\s+/)) {
    if (isWaitClause(clause)) return true;
  }
  return false;
}

function clauseHasResume(clause) {
  if (endsWithGo(clause) && !negatedBefore(clause, 'go')) return true;
  for (const word of RESUME_WORDS) {
    if (hasWord(clause, word) && !negatedBefore(clause, word)) return true;
  }
  return false;
}

function mentionsResume(text) {
  if (typeof text !== 'string') return false;
  const cleaned = normalizeText(text);
  if (cleaned.length === 0) return false;
  if (endsWithGo(cleaned)) return true;
  return RESUME_WORDS.some((word) => hasWord(cleaned, word));
}

/**
 * Return true only for a direct affirmative request to continue declared work.
 * Quoted text, code, slash commands, questions, negations and wait requests do
 * not re-arm a stale list.
 */
export function explicitResume(text) {
  if (typeof text !== 'string') return false;
  const raw = text.trim();
  if (raw.length === 0) return false;
  if (/^\s*\//.test(raw)) return false;

  const cleaned = normalizeText(stripQuoted(raw));
  if (cleaned.length === 0) return false;
  if (isWaitRequest(raw)) return false;

  if (/[?]/.test(cleaned)) return false;
  if (/^\s*[!.]*$/.test(cleaned)) return false;
  if (/\b(?:can|could|would|should|will|may|might|do|does|did|is|are|was|were)\s+(?:i|we|you|he|she|they|someone|anyone|one)\b/.test(cleaned)) {
    return false;
  }
  if (/\b(?:wonder|wondering|ask|asking)\b/.test(cleaned) && mentionsResume(cleaned)) return false;

  for (const clause of cleaned.split(/[.!?;:\n,]+|\s+but\s+|\s+however\s+/)) {
    const trimmed = clause.trim();
    if (trimmed.length === 0) continue;
    if (/\b(?:if|whether)\b.*\b(?:continue|resume|finish|proceed|todos?|go)\b/.test(trimmed)) continue;
    const words = trimmed.split(/\s+/);
    const first = words[0];
    const second = words[1] || '';
    if (QUESTION_STARTS.includes(first)) {
      const asksAboutSubject = ['i', 'we', 'you', 'he', 'she', 'they', 'someone', 'anyone', 'one'].includes(second);
      if (first !== 'do' || asksAboutSubject) continue;
    }
    if (clauseHasResume(trimmed)) return true;
  }
  return false;
}

function ownershipUnproven(list, context) {
  return context.shared === true || list.shared === true;
}

function sessionMismatch(list, context) {
  const contextSession = asIdentity(context.sessionId);
  const listSession = asIdentity(list.sessionId);
  if (contextSession === null || listSession === null) return true;
  return listSession !== contextSession;
}

/**
 * Select the next genuinely actionable verified native task, or return null.
 * Selection and completion credit require matching nonempty session identity
 * and a nonempty current prompt identity. A completion credit is reported only
 * for the current prompt and only while another actionable item still exists.
 */
export function nextWork(list, context) {
  if (!isObject(list) || !Array.isArray(list.items)) return null;
  if (!isObject(context)) context = {};
  if (list.verified !== true) return null;
  const contextSession = asIdentity(context.sessionId);
  const contextPrompt = asIdentity(context.promptId);
  if (contextSession === null || contextPrompt === null) return null;
  if (asIdentity(list.sessionId) === null) return null;
  if (context.toolsAvailable !== true) return null;
  if (context.error || context.aborted || context.blocked === true || context.structured === true) return null;
  if (context.compaction === true || context.afterCompact === true) return null;
  if (context.waiting === true || context.userWaiting === true) return null;
  if (ownershipUnproven(list, context)) return null;
  if (listActorMismatch(list, context)) return null;
  if (sessionMismatch(list, context)) return null;

  if (typeof context.userText === 'string' && /^\s*\//.test(context.userText.trim())) return null;
  const resumed = explicitResume(context.userText);
  if (resumed === false && isWaitRequest(context.userText)) return null;
  if (resumed === false && mentionsResume(context.userText)) return null;
  if (resumed === false && !promptIsFresh(list, contextPrompt)) return null;

  const index = byId(list);
  const candidates = list.items.filter((item) => actionable(item, index, context));
  if (candidates.length === 0) return null;
  candidates.sort((a, b) => {
    const rank = (item) => item.status === 'in_progress' ? 0 : 1;
    const difference = rank(a) - rank(b);
    if (difference !== 0) return difference;
    return list.items.indexOf(a) - list.items.indexOf(b);
  });
  const selected = candidates[0];

  const completedIds = [];
  const seen = new Set();
  for (const credit of list.completionCredits) {
    if (asIdentity(credit.promptId) !== contextPrompt) continue;
    const item = index.get(credit.taskId);
    if (!item || !isCompleted(item.status)) continue;
    if (!ownerMatches(item, context) || !scopeMatches(item, context)) continue;
    if (!actionableExists(list, context, credit.taskId)) continue;
    if (seen.has(item.id)) continue;
    seen.add(item.id);
    completedIds.push(item.id);
  }

  return {
    id: selected.id,
    subject: selected.subject,
    completedIds
  };
}

/**
 * Fold one confirmed native work-list observation into a fresh JSON value.
 * Every event requires opaque non-whitespace session and prompt identity; tool
 * events also require a tool-use ID. A session may be adopted only by an
 * initial empty list. TaskUpdate requires success===true plus
 * native field or transition evidence; TaskCreate and TodoWrite require their
 * native response payloads. Snapshots may recover state but never renew
 * freshness or manufacture completion credit.
 */
export function updateWorklist(previous, event) {
  const list = ensureList(previous);
  const normalized = normalizeEvent(event);
  if (!normalized) return list;
  if (normalized.kind === 'tool' && asId(normalized.id) === null) return list;
  if (!eventOwned(normalized)) return list;
  if (asIdentity(normalized.promptId) === null) return list;

  const session = sessionMatch(list, normalized.sessionId);
  if (!session.ok) return list;
  const eventId = asId(normalized.id);
  if (eventId !== null && list.seenIds.includes(eventId)) return list;

  const previousVerified = list.verified;
  let applied = false;
  if (normalized.kind === 'snapshot') {
    applied = applySnapshot(list, normalized);
  } else {
    switch (normalized.name) {
      case 'TaskCreate':
        applied = applyTaskCreate(list, normalized);
        break;
      case 'TaskUpdate':
        applied = applyTaskUpdate(list, normalized);
        break;
      case 'TodoWrite':
        applied = applyTodoWrite(list, normalized);
        break;
      case 'TaskList':
        applied = applyTaskList(list, normalized);
        break;
      case 'TaskGet':
        applied = applyTaskGet(list, normalized);
        break;
      default:
        break;
    }
  }

  if (applied) {
    if (session.adopt) list.sessionId = session.id;
    if (eventId !== null) markSeen(list, eventId);
  } else if (session.adopt) {
    list.verified = previousVerified;
  }
  return list;
}
