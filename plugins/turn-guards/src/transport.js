/*
 * Pure native transport liveness classification.
 *
 * The adapter answers one question: should the step continue normally, wait for
 * a tool, ask the host's native retry policy for another attempt, end with a
 * diagnostic terminal state, or yield to a real host abort?
 *
 * It performs no I/O, starts no timers or retries, and owns no state. The
 * caller supplies the observations for one request and applies the returned
 * action through the host's existing transport policy.
 */

const DEFAULT_REQUEST_IDLE_MS = 300000;

/*
 * Provider finish reasons exposed by the native turn result. A non-null finish
 * outside this set is unknown evidence and must not be read as a clean finish.
 */
const VALID_FINISH_REASONS = new Set([
  "end_turn",
  "max_tokens",
  "stop_sequence",
  "tool_use",
  "pause_turn",
  "compaction",
  "refusal",
  "model_context_window_exceeded",
]);

function isNonNegativeMeasure(value) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function isPositiveMeasure(value) {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

function isCount(value) {
  return Number.isSafeInteger(value) && value >= 0;
}

/*
 * Classification order:
 *  1. A real host abort wins over every other observation.
 *  2. An intentional cut is owned by the recovery path that made it.
 *  3. A settling tool is still awaited, even after a normal provider end; that
 *     positive settle indication outranks the finish until the host reports
 *     settlement.
 *  4. A known provider finish is a normal pass.
 *  5. An in-flight tool suspends the idle cap. After the stream drains without
 *     a finish, an in-flight tool also defers replay until its effects resolve.
 *  6. An exceeded idle cap or a drained stream without a finish uses the
 *     native retry budget, then ends diagnostically.
 *  7. Invalid observations are never read as a clean pass.
 */
function classifyTransport(input = {}) {
  const {
    aborted = false,
    activeTools = 0,
    finishReason = null,
    intentionalCut = false,
    streamEnded = false,
    idleMs = 0,
    thresholdMs = DEFAULT_REQUEST_IDLE_MS,
    retriesRemaining = 0,
    toolSettling = false,
  } = input ?? {};

  if (aborted === true) return "interrupt";
  if (intentionalCut === true) return "pass";
  if (toolSettling === true) return "wait-tool";

  const hasValidFinish =
    finishReason !== null && VALID_FINISH_REASONS.has(finishReason);
  if (hasValidFinish) return "pass";

  const activeToolCountValid = isCount(activeTools);
  const idleValid = isNonNegativeMeasure(idleMs);
  const thresholdValid = isPositiveMeasure(thresholdMs);
  const retriesValid = isCount(retriesRemaining);
  const canRetry = retriesValid && retriesRemaining > 0;
  const retryOrTerminal = () => (canRetry ? "native-retry" : "terminal");

  const overIdle =
    idleValid && thresholdValid && idleMs >= thresholdMs;
  const hasActiveTools = activeToolCountValid && activeTools > 0;

  if (hasActiveTools && (overIdle || streamEnded === true)) {
    return "wait-tool";
  }

  if (overIdle) return retryOrTerminal();
  if (streamEnded === true) return retryOrTerminal();

  /*
   * A non-null finish was not in the valid set. An unknown reason cannot prove
   * a normal end, and an invalid measure cannot prove the stream is still
   * within its idle budget.
   */
  if (finishReason !== null) return retryOrTerminal();
  if (!activeToolCountValid || !idleValid || !thresholdValid || !retriesValid) {
    return retryOrTerminal();
  }

  return "pass";
}

export { classifyTransport };
