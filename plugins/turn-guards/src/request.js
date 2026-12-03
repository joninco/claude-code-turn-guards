/*
 * Pure Messages request projection.
 *
 * Admission and projection are deliberately separate from registration. The
 * caller supplies the host engine origin, the one active main step, the native
 * API message view, and durable marks. This module only decides whether one
 * outbound Messages request is the matching transport copy and, when it is,
 * returns a copy whose serialized body carries the bounded projection.
 *
 * It performs no I/O, owns no session state, and never edits the native view.
 */

const MESSAGES_PATH = "/v1/messages";
const ENGINE_PLUGIN = "engine";
const ENGINE_TIER = "core";
const ANCHOR_VERSION = 1;
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isEngineOrigin(origin) {
  return (
    isObject(origin) &&
    Object.keys(origin).length === 2 &&
    origin.plugin === ENGINE_PLUGIN &&
    origin.tier === ENGINE_TIER
  );
}

function hasOwn(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

function validBoundary(text, index) {
  if (!Number.isSafeInteger(index) || index < 0 || index > text.length) {
    return false;
  }
  if (index === 0 || index === text.length) return true;
  const previous = text.charCodeAt(index - 1);
  const next = text.charCodeAt(index);
  return !(
    previous >= 0xd800 &&
    previous <= 0xdbff &&
    next >= 0xdc00 &&
    next <= 0xdfff
  );
}

function stableStringify(value) {
  if (value === null || typeof value !== "object") {
    const encoded = JSON.stringify(value);
    return encoded === undefined ? "undefined" : encoded;
  }
  if (Array.isArray(value)) {
    return `[${value.map(stableStringify).join(",")}]`;
  }
  const keys = Object.keys(value).sort();
  const fields = [];
  for (const key of keys) {
    fields.push(`${JSON.stringify(key)}:${stableStringify(value[key])}`);
  }
  return `{${fields.join(",")}}`;
}

function isTypedContentArray(value) {
  return (
    Array.isArray(value) &&
    value.every((item) => isObject(item) && typeof item.type === "string")
  );
}

function canonicalContentValue(value) {
  if (isTypedContentArray(value)) return value.map(canonicalBlock);
  if (isObject(value) && typeof value.type === "string") {
    return canonicalBlock(value);
  }
  return value;
}

/*
 * Cache markers are comparison metadata at every typed provider content
 * boundary, including content blocks nested under a tool_result. Free-form
 * objects such as tool_use.input are copied as user data, so a user field
 * named cache_control continues to participate in identity.
 */
function canonicalBlock(block) {
  if (!isObject(block)) return block;
  const copied = {};
  for (const key of Object.keys(block)) {
    if (key === "cache_control") continue;
    const value = block[key];
    copied[key] = key === "content" ? canonicalContentValue(value) : value;
  }
  return copied;
}

function canonicalContent(content) {
  if (typeof content === "string") {
    return [canonicalBlock({ type: "text", text: content })];
  }
  if (Array.isArray(content)) {
    return content.map(canonicalBlock);
  }
  return content;
}

function canonicalMessage(message) {
  if (!isObject(message)) return message;
  const copied = {};
  for (const key of Object.keys(message)) {
    if (key === "cache_control") continue;
    copied[key] = key === "content" ? canonicalContent(message[key]) : message[key];
  }
  return copied;
}

function canonicalMessages(messages) {
  if (!Array.isArray(messages)) return null;
  return messages.map(canonicalMessage);
}

function sameCanonical(left, right) {
  return stableStringify(left) === stableStringify(right);
}

function sameMessages(left, right) {
  const leftCanonical = canonicalMessages(left);
  const rightCanonical = canonicalMessages(right);
  return (
    leftCanonical !== null &&
    rightCanonical !== null &&
    sameCanonical(leftCanonical, rightCanonical)
  );
}

async function sha256Hex(text) {
  const subtle = globalThis.crypto?.subtle;
  const Encoder = globalThis.TextEncoder;
  if (subtle === undefined || typeof Encoder !== "function") return null;
  try {
    const bytes = new Encoder().encode(text);
    const digest = await subtle.digest("SHA-256", bytes);
    return Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0"),
    ).join("");
  } catch {
    return null;
  }
}

/*
 * The anchor binds a mark to the ordered native prefix ending at its target
 * block. Message and block positions remain explicit through the prefix shape.
 * Cache metadata and string/single-text-block representation are ignored for
 * identity only; the anchor contains a digest, not durable prefix text.
 */
async function prefixAnchor(messages, messageIndex, blockIndex) {
  if (
    !Array.isArray(messages) ||
    !Number.isSafeInteger(messageIndex) ||
    messageIndex < 0 ||
    !Number.isSafeInteger(blockIndex) ||
    blockIndex < 0
  ) {
    return null;
  }
  const canonical = canonicalMessages(messages);
  if (canonical === null || messageIndex >= canonical.length) return null;
  const message = canonical[messageIndex];
  if (!isObject(message) || !Array.isArray(message.content)) return null;
  if (blockIndex >= message.content.length) return null;
  if (!isObject(message.content[blockIndex])) return null;

  const target = {};
  for (const key of Object.keys(message)) {
    if (key !== "content") target[key] = message[key];
  }
  target.content = message.content.slice(0, blockIndex + 1);
  const prefix = canonical.slice(0, messageIndex);
  prefix.push(target);
  try {
    return await sha256Hex(
      stableStringify({ version: ANCHOR_VERSION, messages: prefix }),
    );
  } catch {
    return null;
  }
}

function headerValue(headers, name) {
  if (headers === null || headers === undefined) return null;
  if (typeof headers.get === "function") {
    try {
      return headers.get(name);
    } catch {
      return null;
    }
  }
  if (Array.isArray(headers)) {
    for (const pair of headers) {
      if (
        Array.isArray(pair) &&
        pair.length >= 2 &&
        String(pair[0]).toLowerCase() === name.toLowerCase()
      ) {
        return pair[1];
      }
    }
    return null;
  }
  if (!isObject(headers)) return null;
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === name.toLowerCase()) return headers[key];
  }
  return null;
}

function isJsonContentType(value) {
  if (Array.isArray(value)) value = value[0];
  if (typeof value !== "string") return false;
  return value.split(";", 1)[0].trim().toLowerCase() === "application/json";
}

function allowedOrigins(context) {
  if (!Array.isArray(context.allowedOrigins) || context.allowedOrigins.length === 0) {
    return null;
  }
  const origins = new Set();
  for (const value of context.allowedOrigins) {
    if (typeof value !== "string") continue;
    try {
      const parsed = new URL(value);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") continue;
      if (parsed.username !== "" || parsed.password !== "") continue;
      origins.add(parsed.origin);
    } catch {
      // An unparseable configured origin cannot match a real request.
    }
  }
  return origins.size === 0 ? null : origins;
}

function messagesUrl(raw, context) {
  if (typeof raw !== "string") return null;
  let url;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (url.username !== "" || url.password !== "") return null;
  if (url.hash !== "") return null;
  if (url.pathname !== MESSAGES_PATH) return null;
  const configured = allowedOrigins(context);
  if (configured === null || !configured.has(url.origin)) return null;
  return url;
}

function parseBody(event) {
  if (!isObject(event) || !isObject(event.init)) return null;
  if (typeof event.init.body !== "string") return null;
  let body;
  try {
    body = JSON.parse(event.init.body);
  } catch {
    return null;
  }
  return isObject(body) ? body : null;
}

function sessionIdFromBody(body) {
  if (!isObject(body.metadata)) return null;
  const userId = body.metadata.user_id;
  let metadata = null;
  if (isObject(userId)) {
    metadata = userId;
  } else if (typeof userId === "string") {
    try {
      const decoded = JSON.parse(userId);
      if (isObject(decoded)) metadata = decoded;
    } catch {
      return null;
    }
  }
  if (metadata === null) return null;
  const sessionId = metadata.session_id;
  return typeof sessionId === "string" && sessionId !== "" ? sessionId : null;
}

function contentBlocks(content) {
  if (typeof content === "string") return [{ type: "text", text: content }];
  if (Array.isArray(content)) return content;
  return null;
}

function validateMessageList(messages) {
  if (!Array.isArray(messages) || messages.length === 0) return false;
  if (!isObject(messages[0]) || messages[0].role !== "user") return false;
  for (const message of messages) {
    if (!isObject(message)) return false;
    if (message.role !== "user" && message.role !== "assistant") return false;
    if (!hasOwn(message, "content")) return false;
    const content = message.content;
    if (typeof content === "string") {
      if (content.length === 0) return false;
      continue;
    }
    if (!Array.isArray(content) || content.length === 0) return false;
    for (const block of content) {
      if (!isObject(block) || typeof block.type !== "string") return false;
      if (
        block.type === "text" &&
        (typeof block.text !== "string" || block.text.length === 0)
      ) {
        return false;
      }
    }
  }
  return true;
}

/*
 * A Messages transcript has ordered tool_use/tool_result pairs. Unknown block
 * kinds pass through, but an orphan result, a result in the wrong row, a
 * duplicated use id, or a later turn before the pending results is a genuine
 * protocol violation and cannot be certified by this projection.
 */
function validateToolPairs(messages) {
  const open = [];
  const used = new Set();
  for (const message of messages) {
    const blocks = contentBlocks(message.content);
    if (blocks === null) return false;
    if (message.role === "assistant") {
      if (open.length !== 0) return false;
      for (const block of blocks) {
        if (block.type === "tool_result") return false;
        if (block.type !== "tool_use") continue;
        if (typeof block.id !== "string" || block.id === "" || used.has(block.id)) {
          return false;
        }
        used.add(block.id);
        open.push(block.id);
      }
      continue;
    }

    const results = blocks.filter((block) => block.type === "tool_result");
    for (const block of blocks) {
      if (block.type === "tool_use") return false;
    }
    if (open.length === 0) {
      if (results.length !== 0) return false;
      continue;
    }
    if (results.length !== open.length) return false;
    for (let index = 0; index < open.length; index += 1) {
      if (results[index].tool_use_id !== open[index]) return false;
    }
    open.length = 0;
  }
  return open.length === 0;
}

function validateProjectedMessages(messages) {
  if (!validateMessageList(messages)) return false;
  if (messages[0].role !== "user") return false;
  return validateToolPairs(messages);
}

function validateRetryProof(proof, context, url, body, nativeMessages) {
  if (!isObject(proof)) return false;
  if (proof.stepKey !== context.stepKey) return false;
  if (proof.sessionId !== context.sessionId) return false;
  if (proof.model !== context.model) return false;
  if (proof.main !== true) return false;
  if (proof.stream !== undefined && proof.stream !== true) return false;
  if (typeof proof.endpoint !== "string" || proof.endpoint === "") return false;
  let proofEndpoint;
  try {
    proofEndpoint = new URL(proof.endpoint);
  } catch {
    return false;
  }
  if (proofEndpoint.username !== "" || proofEndpoint.password !== "") return false;
  if (proofEndpoint.hash !== "" || url.hash !== "") return false;
  if (proofEndpoint.origin !== url.origin) return false;
  if (proofEndpoint.pathname !== url.pathname) return false;
  if (proofEndpoint.search !== url.search) return false;

  const proofMessages = proof.messages;
  const proofNative = proof.nativeMessages;
  if (proofMessages !== undefined && !Array.isArray(proofMessages)) return false;
  if (proofNative !== undefined && !Array.isArray(proofNative)) return false;
  if (!Array.isArray(proofMessages) && !Array.isArray(proofNative)) return false;
  if (
    Array.isArray(proofMessages) &&
    Array.isArray(proofNative) &&
    !sameMessages(proofMessages, proofNative)
  ) {
    return false;
  }
  const original = Array.isArray(proofMessages) ? proofMessages : proofNative;
  if (!validateMessageList(original)) return false;
  if (!validateToolPairs(original)) return false;
  if (!sameMessages(original, nativeMessages)) return false;
  if (!sameMessages(original, body.messages)) return false;
  return true;
}

function validateSummaryProof(proof, context) {
  return (
    isObject(proof) &&
    proof.sessionId === context.sessionId &&
    proof.model === context.model &&
    proof.activeCompactions === 1 &&
    proof.main === true
  );
}

function sameMessageEnvelope(left, right) {
  const leftCopy = {};
  const rightCopy = {};
  for (const key of Object.keys(left)) {
    if (key !== "content" && key !== "cache_control") leftCopy[key] = left[key];
  }
  for (const key of Object.keys(right)) {
    if (key !== "content" && key !== "cache_control") rightCopy[key] = right[key];
  }
  return sameCanonical(leftCopy, rightCopy);
}

/*
 * The certified summary wire retains the native history through its last user
 * row, omits later native rows, adds one LF to that user's last text block,
 * and appends exactly one separate host summary-text block. No summary wording
 * is interpreted as ownership.
 */
function summaryMessagesMatch(bodyMessages, nativeMessages) {
  if (!Array.isArray(bodyMessages) || !Array.isArray(nativeMessages)) return false;
  let lastUser = -1;
  for (let index = nativeMessages.length - 1; index >= 0; index -= 1) {
    if (nativeMessages[index]?.role === "user") {
      lastUser = index;
      break;
    }
  }
  if (lastUser < 0) return false;
  if (bodyMessages.length !== lastUser + 1) return false;

  for (let index = 0; index < lastUser; index += 1) {
    const bodyMessage = canonicalMessage(bodyMessages[index]);
    const nativeMessage = canonicalMessage(nativeMessages[index]);
    if (!sameCanonical(bodyMessage, nativeMessage)) return false;
  }

  const nativeLast = nativeMessages[lastUser];
  const bodyLast = bodyMessages[lastUser];
  if (!isObject(nativeLast) || !isObject(bodyLast)) return false;
  if (bodyLast.role !== "user" || nativeLast.role !== "user") return false;
  if (!sameMessageEnvelope(bodyLast, nativeLast)) return false;

  const nativeBlocks = contentBlocks(nativeLast.content);
  const bodyBlocks = contentBlocks(bodyLast.content);
  if (nativeBlocks === null || !Array.isArray(bodyBlocks)) return false;
  if (!validateMessageList([nativeLast])) return false;
  if (bodyBlocks.length !== nativeBlocks.length + 1) return false;

  let lastText = -1;
  for (let index = 0; index < nativeBlocks.length; index += 1) {
    if (nativeBlocks[index].type === "text") lastText = index;
  }
  if (lastText < 0) return false;

  for (let index = 0; index < nativeBlocks.length; index += 1) {
    const nativeBlock = nativeBlocks[index];
    const bodyBlock = bodyBlocks[index];
    if (index === lastText) {
      if (!isObject(bodyBlock) || bodyBlock.type !== "text") return false;
      if (
        typeof nativeBlock.text !== "string" ||
        typeof bodyBlock.text !== "string" ||
        bodyBlock.text !== `${nativeBlock.text}\n`
      ) {
        return false;
      }
      const expected = canonicalBlock({ ...nativeBlock, text: `${nativeBlock.text}\n` });
      if (!sameCanonical(canonicalBlock(bodyBlock), expected)) return false;
    } else if (!sameCanonical(canonicalBlock(bodyBlock), canonicalBlock(nativeBlock))) {
      return false;
    }
  }

  const suffix = bodyBlocks[nativeBlocks.length];
  return (
    isObject(suffix) &&
    suffix.type === "text" &&
    typeof suffix.text === "string" &&
    suffix.text.length !== 0
  );
}

function isKnownGuard(value) {
  return value === "loop" || value === "stall" || value === "stop";
}

function anyGuardEnabled(settings) {
  return (
    settings.loop === true ||
    settings.stall === true ||
    settings.stop === true
  );
}

/*
 * An enabled mark participates in admission; a mark owned by a disabled guard
 * is inert history. A malformed or unknown mark cannot be classified as
 * disabled, and an enabled mark of unknown kind is unverified active
 * provenance, so either case fails closed.
 */
function marksAdmitted(context) {
  if (!isObject(context.settings)) return false;
  const marks = context.marks;
  if (marks === undefined) return anyGuardEnabled(context.settings);
  if (!Array.isArray(marks)) return false;
  if (marks.length === 0) return anyGuardEnabled(context.settings);

  let active = 0;
  for (const mark of marks) {
    if (!isObject(mark) || !isKnownGuard(mark.guard)) return false;
    if (context.settings[mark.guard] !== true) continue;
    if (mark.kind !== "trim" && mark.kind !== "cue") return false;
    active += 1;
  }
  return active > 0;
}

function activeMarks(context) {
  const marks = context.marks;
  if (!Array.isArray(marks)) return null;
  const active = [];
  for (const mark of marks) {
    if (!isObject(mark) || !isKnownGuard(mark.guard)) return null;
    if (context.settings[mark.guard] !== true) continue;
    active.push(mark);
  }
  return active;
}

function rejectsMarker(value) {
  return value !== undefined && value !== false;
}

function hasStructuredContext(context) {
  return (
    rejectsMarker(context.structured) ||
    rejectsMarker(context.agent) ||
    rejectsMarker(context.subagent) ||
    rejectsMarker(context.auxiliary) ||
    (context.actor !== undefined && context.actor !== "main")
  );
}

function inspectRequest(event, context) {
  if (!isObject(context) || !isEngineOrigin(context.origin)) return null;
  if (context.main !== true) return null;
  if (context.activeSteps !== 1) return null;
  if (hasStructuredContext(context)) return null;
  if (typeof context.sessionId !== "string" || context.sessionId === "") return null;
  if (typeof context.model !== "string" || context.model === "") return null;
  if (typeof context.stepKey !== "string" || context.stepKey === "") return null;
  if (!isObject(event) || !isObject(event.init)) return null;

  const url = messagesUrl(event.url, context);
  if (url === null) return null;
  if (typeof event.init.method !== "string") return null;
  if (event.init.method.toUpperCase() !== "POST") return null;
  if (!isJsonContentType(headerValue(event.init.headers, "content-type"))) {
    return null;
  }

  const body = parseBody(event);
  if (body === null) return null;
  if (hasOwn(body, "output_format") || hasOwn(body, "response_format")) {
    return null;
  }
  if (
    isObject(body.output_config) &&
    hasOwn(body.output_config, "format")
  ) {
    return null;
  }
  if (body.model !== context.model) return null;
  if (sessionIdFromBody(body) !== context.sessionId) return null;
  if (!Array.isArray(body.messages)) return null;
  if (!validateMessageList(body.messages)) return null;
  if (!Array.isArray(context.nativeMessages)) return null;
  if (!validateMessageList(context.nativeMessages)) return null;
  if (!validateToolPairs(body.messages)) return null;
  if (!validateToolPairs(context.nativeMessages)) return null;

  const stream = body.stream;
  if (stream !== true) {
    if (stream !== false && stream !== undefined) return null;
    if (!validateRetryProof(context.retryOf, context, url, body, context.nativeMessages)) {
      return null;
    }
  }

  const summaryMode = context.summaryOf !== undefined;
  if (summaryMode) {
    if (!validateSummaryProof(context.summaryOf, context)) return null;
    if (!summaryMessagesMatch(body.messages, context.nativeMessages)) return null;
  } else if (!sameMessages(body.messages, context.nativeMessages)) {
    return null;
  }

  if (!marksAdmitted(context)) return null;
  return { body, summaryMode };
}

async function matchesRequest(event, context) {
  try {
    return inspectRequest(event, context) !== null;
  } catch {
    return false;
  }
}

function rawBlockAt(message, blockIndex) {
  if (!isObject(message) || !Number.isSafeInteger(blockIndex) || blockIndex < 0) {
    return null;
  }
  if (typeof message.content === "string") {
    if (blockIndex !== 0) return null;
    return { block: { type: "text", text: message.content }, string: true };
  }
  if (!Array.isArray(message.content)) return null;
  if (blockIndex >= message.content.length) return null;
  const block = message.content[blockIndex];
  if (!isObject(block)) return null;
  return { block, string: false };
}

function validMarkBasics(mark, context, summaryMode) {
  if (!isObject(mark)) return false;
  if (mark.owned !== true) return false;
  if (mark.kind !== "trim" && mark.kind !== "cue") return false;
  if (!isKnownGuard(mark.guard)) return false;
  if (!isObject(context.settings) || context.settings[mark.guard] !== true) {
    return false;
  }
  if (!Number.isSafeInteger(mark.messageIndex) || mark.messageIndex < 0) return false;
  if (!Number.isSafeInteger(mark.blockIndex) || mark.blockIndex < 0) return false;
  if (mark.role !== "user" && mark.role !== "assistant") return false;
  if (mark.kind === "trim" && mark.role !== "assistant") return false;
  if (mark.kind === "cue" && mark.role !== "user") return false;
  if (typeof mark.rowId !== "string" || !UUID_RE.test(mark.rowId)) return false;
  if (typeof mark.anchor !== "string" || mark.anchor === "") return false;
  if (typeof mark.expectedText !== "string" || mark.expectedText === "") return false;

  if (mark.kind === "trim") {
    if (!Number.isSafeInteger(mark.trimAt) || mark.trimAt < 0) return false;
    if (mark.trimAt > mark.expectedText.length) return false;
    if (!validBoundary(mark.expectedText, mark.trimAt)) return false;
  } else {
    if (
      mark.steer !== undefined &&
      (typeof mark.steer !== "string" || mark.steer === "")
    ) {
      return false;
    }
    if (!summaryMode) {
      if (typeof mark.stepKey !== "string" || mark.stepKey === "") return false;
      if (context.stepKey === mark.stepKey) {
        if (typeof mark.steer !== "string" || mark.steer === "") return false;
      }
    }
  }

  if (mark.stepKey !== undefined && (typeof mark.stepKey !== "string" || mark.stepKey === "")) {
    return false;
  }
  return true;
}

function sameAction(left, right) {
  return stableStringify(left) === stableStringify(right);
}

function trimAction(actualText, expectedText, trimAt, summaryTrailingLf) {
  if (summaryTrailingLf) {
    const delimiter = actualText.slice(expectedText.length);
    return `${actualText.slice(0, trimAt)}${delimiter}`;
  }
  return actualText.slice(0, trimAt);
}

function cueRetirement(actualText, expectedText) {
  if (actualText === expectedText) return "";
  if (actualText === `${expectedText}\n`) return "\n";
  return null;
}

function applyMessageActions(message, actions) {
  let changed = false;
  const ordered = actions.slice().sort((left, right) => right.blockIndex - left.blockIndex);

  if (typeof message.content === "string") {
    let text = message.content;
    for (const action of ordered) {
      let next;
      if (action.mode === "trim") {
        next = trimAction(text, action.expectedText, action.trimAt, action.summaryTrailingLf);
      } else if (action.mode === "steer") {
        next = action.steer;
      } else if (action.mode === "remove") {
        return { message: null, changed: true };
      } else if (action.mode === "retire") {
        next = cueRetirement(text, action.expectedText);
        if (next === null) return null;
      } else {
        return null;
      }
      if (next !== text) {
        text = next;
        changed = true;
      }
      if (text.length === 0) {
        return { message: null, changed: true };
      }
    }
    return changed ? { message: { ...message, content: text }, changed: true } : {
      message,
      changed: false,
    };
  }

  if (!Array.isArray(message.content)) return null;
  const blocks = message.content.slice();
  for (const action of ordered) {
    if (action.blockIndex >= blocks.length) return null;
    const block = blocks[action.blockIndex];
    if (!isObject(block) || block.type !== "text" || typeof block.text !== "string") {
      return null;
    }
    let next;
    if (action.mode === "remove") {
      blocks.splice(action.blockIndex, 1);
      changed = true;
      continue;
    }
    if (action.mode === "trim") {
      next = trimAction(
        block.text,
        action.expectedText,
        action.trimAt,
        action.summaryTrailingLf,
      );
    } else if (action.mode === "steer") {
      next = action.steer;
    } else if (action.mode === "retire") {
      next = cueRetirement(block.text, action.expectedText);
      if (next === null) return null;
    } else {
      return null;
    }
    if (next.length === 0) {
      blocks.splice(action.blockIndex, 1);
      changed = true;
    } else if (next !== block.text) {
      blocks[action.blockIndex] = { ...block, text: next };
      changed = true;
    }
  }
  if (blocks.length === 0) return { message: null, changed: true };
  return changed ? { message: { ...message, content: blocks }, changed: true } : {
    message,
    changed: false,
  };
}

async function projectWithMarks(body, context, summaryMode) {
  const marks = activeMarks(context);
  if (marks === null || marks.length === 0) return null;

  const actions = new Map();
  for (const mark of marks) {
    if (!validMarkBasics(mark, context, summaryMode)) return null;
    const message = body.messages[mark.messageIndex];
    if (!isObject(message) || message.role !== mark.role) return null;
    const nativeMessage = context.nativeMessages[mark.messageIndex];
    if (!isObject(nativeMessage) || nativeMessage.role !== mark.role) return null;

    const raw = rawBlockAt(message, mark.blockIndex);
    const nativeRaw = rawBlockAt(nativeMessage, mark.blockIndex);
    if (raw === null || nativeRaw === null) return null;
    if (raw.block.type !== "text" || nativeRaw.block.type !== "text") return null;
    if (typeof raw.block.text !== "string" || typeof nativeRaw.block.text !== "string") {
      return null;
    }
    if (nativeRaw.block.text !== mark.expectedText) return null;

    let summaryTrailingLf = false;
    if (raw.block.text === mark.expectedText) {
      summaryTrailingLf = false;
    } else if (
      summaryMode &&
      raw.block.text === `${mark.expectedText}\n`
    ) {
      summaryTrailingLf = true;
    } else {
      return null;
    }
    if (mark.kind === "trim" && !validBoundary(raw.block.text, mark.trimAt)) {
      return null;
    }

    const nativeAnchor = await prefixAnchor(
      context.nativeMessages,
      mark.messageIndex,
      mark.blockIndex,
    );
    if (nativeAnchor === null || nativeAnchor !== mark.anchor) return null;
    if (!summaryMode) {
      const bodyAnchor = await prefixAnchor(
        body.messages,
        mark.messageIndex,
        mark.blockIndex,
      );
      if (bodyAnchor === null || bodyAnchor !== mark.anchor) return null;
    }

    let action;
    if (mark.kind === "trim") {
      action = {
        kind: "trim",
        mode: "trim",
        blockIndex: mark.blockIndex,
        expectedText: mark.expectedText,
        trimAt: mark.trimAt,
        summaryTrailingLf,
      };
    } else if (summaryMode) {
      action = {
        kind: "cue",
        mode: "retire",
        blockIndex: mark.blockIndex,
        expectedText: mark.expectedText,
      };
    } else if (context.stepKey === mark.stepKey) {
      action = {
        kind: "cue",
        mode: "steer",
        blockIndex: mark.blockIndex,
        expectedText: mark.expectedText,
        steer: mark.steer,
      };
    } else {
      action = {
        kind: "cue",
        mode: "remove",
        blockIndex: mark.blockIndex,
        expectedText: mark.expectedText,
      };
    }

    const key = `${mark.messageIndex}:${mark.blockIndex}`;
    const existing = actions.get(key);
    if (existing !== undefined && !sameAction(existing, action)) return null;
    if (existing === undefined) actions.set(key, action);
  }

  const byMessage = new Map();
  for (const [key, action] of actions) {
    const separator = key.indexOf(":");
    const messageIndex = Number(key.slice(0, separator));
    if (!Number.isSafeInteger(messageIndex)) return null;
    if (!byMessage.has(messageIndex)) byMessage.set(messageIndex, []);
    byMessage.get(messageIndex).push(action);
  }

  const projected = [];
  let changed = false;
  for (let index = 0; index < body.messages.length; index += 1) {
    const message = body.messages[index];
    const messageActions = byMessage.get(index);
    if (messageActions === undefined) {
      projected.push(message);
      continue;
    }
    const result = applyMessageActions(message, messageActions);
    if (result === null) return null;
    if (result.changed) changed = true;
    if (result.message !== null) projected.push(result.message);
  }

  if (!changed) return null;
  if (!validateProjectedMessages(projected)) return null;
  return projected;
}

async function projectRequest(event, context) {
  let admitted;
  try {
    admitted = inspectRequest(event, context);
  } catch {
    return event;
  }
  if (admitted === null) return event;
  if (!Array.isArray(context.marks) || context.marks.length === 0) return event;

  let projectedMessages;
  try {
    projectedMessages = await projectWithMarks(
      admitted.body,
      context,
      admitted.summaryMode,
    );
  } catch {
    return event;
  }
  if (projectedMessages === null) return event;

  const projectedBody = { ...admitted.body, messages: projectedMessages };
  let serialized;
  try {
    serialized = JSON.stringify(projectedBody);
  } catch {
    return event;
  }
  if (serialized === event.init.body) return event;
  return {
    ...event,
    init: {
      ...event.init,
      body: serialized,
    },
  };
}

export { prefixAnchor, matchesRequest, projectRequest };
